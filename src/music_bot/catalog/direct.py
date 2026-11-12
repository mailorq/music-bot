import asyncio
import logging
import re
import subprocess
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from typing import Any
from urllib.parse import urlsplit

import httpx
import orjson
from pydantic import BaseModel, ConfigDict, Field

from music_bot.catalog.gate import ProviderGate, ProviderUnavailable
from music_bot.catalog.metadata import apple_metadata
from music_bot.catalog.sdk.provider import SDKBusy, SDKProvider, SDKUnavailable
from music_bot.models import DirectTrackUrl, Provider, Track
from music_bot.runtime.metrics import DIRECT_PROVIDER_REQUESTS
from music_bot.runtime.processes import METADATA_PROCESS_PARALLELISM, ProcessBusy, run_python

logger = logging.getLogger(__name__)


class DirectMetadataBusy(Exception):
    pass


class DirectMetadataInvalid(Exception):
    pass


class _TrackExtractionUnavailable(DirectMetadataBusy):
    pass


class _AppleSong(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")

    kind: str
    track_id: int = Field(alias="trackId")
    track_name: str = Field(alias="trackName")
    artist_name: str = Field(alias="artistName")
    track_time_millis: int = Field(alias="trackTimeMillis")
    artwork_url: str | None = Field(default=None, alias="artworkUrl100")
    isrc: str | None = None


class _AppleLookup(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")

    results: list[dict[str, Any]]


class DirectResolver:
    def __init__(
        self,
        spotify: SDKProvider | None,
        soundcloud: SDKProvider | None,
        parallelism: int = 8,
        gate: ProviderGate | None = None,
        admit: Callable[[Provider], Awaitable[bool]] | None = None,
        extractor_slots: asyncio.Semaphore | None = None,
    ) -> None:
        self._spotify = spotify
        self._soundcloud = soundcloud
        self._slots = asyncio.Semaphore(parallelism)
        self._gate = gate or ProviderGate()
        self._admit = admit
        self._extractor_slots = (
            extractor_slots
            if extractor_slots is not None
            else asyncio.Semaphore(METADATA_PROCESS_PARALLELISM)
        )
        self._running: set[asyncio.Task[Track]] = set()
        self._closing = False

    async def resolve(self, direct: DirectTrackUrl) -> Track:
        if self._closing:
            raise DirectMetadataBusy("direct metadata is shutting down")
        try:
            await asyncio.wait_for(self._slots.acquire(), timeout=0.05)
        except TimeoutError as error:
            DIRECT_PROVIDER_REQUESTS.labels(direct.provider.value, "busy").inc()
            raise DirectMetadataBusy from error
        try:
            host = await self._gate.acquire(direct.provider, timeout=0.05)
        except ProviderUnavailable as error:
            self._slots.release()
            DIRECT_PROVIDER_REQUESTS.labels(direct.provider.value, "busy").inc()
            raise DirectMetadataBusy("provider is busy") from error
        except BaseException:
            self._slots.release()
            raise
        try:
            if self._closing:
                raise DirectMetadataBusy("direct metadata is shutting down")
            if self._admit is not None and not await asyncio.wait_for(
                self._admit(direct.provider), timeout=1.1
            ):
                raise DirectMetadataBusy("provider quota is exhausted")
            if self._closing:
                raise DirectMetadataBusy("direct metadata is shutting down")
        except BaseException as error:
            self._gate.release(host)
            self._slots.release()
            if not isinstance(error, asyncio.CancelledError):
                outcome = (
                    "busy"
                    if isinstance(error, (DirectMetadataBusy, TimeoutError))
                    else "admission_error"
                )
                DIRECT_PROVIDER_REQUESTS.labels(direct.provider.value, outcome).inc()
            raise

        task = asyncio.create_task(self._resolve(direct))
        self._running.add(task)

        def release(done: asyncio.Task[Track]) -> None:
            self._running.discard(done)
            self._gate.release(host)
            self._slots.release()
            if not done.cancelled():
                done.exception()

        task.add_done_callback(release)
        try:
            track = await asyncio.wait_for(task, timeout=9)
            self._gate.succeeded(direct.provider)
            DIRECT_PROVIDER_REQUESTS.labels(direct.provider.value, "ok").inc()
            return track
        except (SDKBusy, ProcessBusy) as error:
            DIRECT_PROVIDER_REQUESTS.labels(direct.provider.value, "busy").inc()
            raise DirectMetadataBusy("provider is busy") from error
        except _TrackExtractionUnavailable:
            DIRECT_PROVIDER_REQUESTS.labels(direct.provider.value, "error").inc()
            raise
        except TimeoutError as error:
            self._gate.failed(direct.provider)
            DIRECT_PROVIDER_REQUESTS.labels(direct.provider.value, "timeout").inc()
            raise DirectMetadataBusy from error
        except DirectMetadataInvalid:
            self._gate.succeeded(direct.provider)
            DIRECT_PROVIDER_REQUESTS.labels(direct.provider.value, "invalid").inc()
            raise
        except Exception:
            self._gate.failed(direct.provider)
            DIRECT_PROVIDER_REQUESTS.labels(direct.provider.value, "error").inc()
            raise

    async def _resolve(self, direct: DirectTrackUrl) -> Track:
        if direct.provider is Provider.SPOTIFY:
            if self._spotify is None:
                raise DirectMetadataBusy("spotify credentials are not configured")
            try:
                return await self._spotify.alookup(direct)
            except SDKUnavailable as error:
                raise DirectMetadataBusy("spotify is unavailable") from error
            except ValueError as error:
                raise DirectMetadataInvalid("spotify metadata is invalid") from error
        if direct.provider is Provider.SOUNDCLOUD:
            if self._soundcloud is None:
                raise DirectMetadataBusy("soundcloud credentials are not configured")
            try:
                return await self._soundcloud.alookup(direct)
            except SDKUnavailable as error:
                raise DirectMetadataBusy("soundcloud is unavailable") from error
            except ValueError as error:
                raise DirectMetadataInvalid("soundcloud metadata is invalid") from error
        if direct.provider is Provider.ITUNES:
            return await self._apple_lookup(direct)
        return await self._extract(direct)

    @staticmethod
    async def _apple_lookup(direct: DirectTrackUrl) -> Track:
        country = urlsplit(direct.clean_url).path.split("/")[1]
        async with asyncio.timeout(3):
            async with httpx.AsyncClient(
                timeout=3, follow_redirects=False, trust_env=False
            ) as client:
                async with client.stream(
                    "GET",
                    "https://itunes.apple.com/lookup",
                    params={
                        "id": direct.track_id,
                        "country": country,
                        "entity": "song",
                        "limit": 1,
                    },
                ) as response:
                    response.raise_for_status()
                    body = bytearray()
                    async for chunk in response.aiter_bytes(chunk_size=4096):
                        body.extend(chunk)
                        if len(body) > 64 * 1024:
                            raise DirectMetadataInvalid("apple lookup response is too large")
        payload = _AppleLookup.model_validate_json(body)
        for item in payload.results:
            try:
                song = _AppleSong.model_validate(item)
            except ValueError:
                continue
            if (
                song.kind != "song"
                or str(song.track_id) != direct.track_id
                or not 30_000 <= song.track_time_millis <= 1_200_000
            ):
                continue
            return Track(
                provider=Provider.ITUNES,
                provider_id=direct.track_id,
                title=song.track_name,
                artist=song.artist_name,
                url=direct.clean_url,
                artwork_url=song.artwork_url,
                duration_seconds=song.track_time_millis // 1000,
                isrc=(
                    song.isrc
                    if song.isrc is not None
                    and re.fullmatch(r"[A-Z]{2}[A-Z0-9]{3}[0-9]{7}", song.isrc)
                    else None
                ),
                direct=True,
                metadata=apple_metadata(item),
            )
        raise DirectMetadataInvalid("apple lookup did not return the requested song")

    async def _extract(self, direct: DirectTrackUrl) -> Track:
        try:
            output = await run_python(
                "music_bot.catalog.direct_extract",
                orjson.dumps(direct.model_dump(mode="json")),
                timeout=8,
                slots=self._extractor_slots,
            )
        except subprocess.CalledProcessError as error:
            if error.returncode == 2:
                raise DirectMetadataInvalid("track metadata is invalid") from error
            if error.returncode == 3:
                # yt-dlp cannot reliably distinguish a missing track from an upstream failure
                raise _TrackExtractionUnavailable("track extraction failed") from error
            raise DirectMetadataBusy("track extractor is unavailable") from error
        except ValueError as error:
            raise DirectMetadataBusy("track extractor response is invalid") from error
        track = Track.model_validate_json(output)
        if (
            not track.direct
            or track.provider is not direct.provider
            or track.provider_id != direct.track_id
            or track.url != direct.clean_url
        ):
            raise DirectMetadataInvalid("extracted track identity changed")
        return track

    async def aclose(self) -> None:
        self._closing = True
        running = list(self._running)
        for task in running:
            task.cancel()
        if running:
            await asyncio.gather(*running, return_exceptions=True)
        async with AsyncExitStack() as stack:
            for provider in (self._spotify, self._soundcloud):
                if provider is not None:
                    stack.push_async_callback(provider.aclose)
