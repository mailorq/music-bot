import asyncio
import re
from html.parser import HTMLParser
from typing import Literal
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from music_bot.catalog.direct import DirectMetadataBusy, DirectMetadataInvalid
from music_bot.catalog.gate import ProviderGate, ProviderUnavailable
from music_bot.catalog.url_parser import (
    InvalidTrackUrl,
    UnsupportedTrackResource,
    parse_direct_track_url,
    parse_soundcloud_short_url,
    parse_spotify_short_url,
)
from music_bot.models import DirectTrackUrl, Provider

_EMBED_TRACK = re.compile(r"/embed/track/([A-Za-z0-9]{22})\Z")
_MAX_BODY_BYTES = 16 * 1024


class _SpotifyOembed(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")

    provider_name: Literal["Spotify"]
    html: str = Field(max_length=8192)


class _EmbedParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.sources: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "iframe":
            self.sources.extend(value for name, value in attrs if name == "src" and value)


def _canonical_spotify_track(html: str) -> DirectTrackUrl:
    parser = _EmbedParser()
    parser.feed(html)
    if len(parser.sources) != 1:
        raise DirectMetadataInvalid("spotify short link did not identify one track")
    try:
        source = urlsplit(parser.sources[0])
        port = source.port
    except ValueError as error:
        raise DirectMetadataInvalid("invalid spotify embed source") from error
    matched = _EMBED_TRACK.fullmatch(source.path)
    if (
        source.scheme != "https"
        or source.hostname != "open.spotify.com"
        or port is not None
        or source.username is not None
        or source.password is not None
        or source.fragment
        or matched is None
    ):
        raise DirectMetadataInvalid("spotify short link is not a track")
    return parse_direct_track_url(f"https://open.spotify.com/track/{matched.group(1)}")


class SpotifyShortResolver:
    def __init__(self, parallelism: int = 4, gate: ProviderGate | None = None) -> None:
        self._slots = asyncio.Semaphore(parallelism)
        self._gate = gate or ProviderGate(parallelism=parallelism)

    async def resolve(self, short_url: str) -> DirectTrackUrl:
        try:
            if parse_spotify_short_url(short_url) != short_url:
                raise DirectMetadataInvalid("spotify short link is not canonical")
        except InvalidTrackUrl as error:
            raise DirectMetadataInvalid("spotify short link is invalid") from error
        try:
            await asyncio.wait_for(self._slots.acquire(), timeout=0.05)
        except TimeoutError as error:
            raise DirectMetadataBusy("spotify short link resolver is busy") from error
        try:
            host = await self._gate.acquire(Provider.SPOTIFY, timeout=0.05)
        except ProviderUnavailable as error:
            self._slots.release()
            raise DirectMetadataBusy("spotify is busy") from error
        except BaseException:
            self._slots.release()
            raise
        try:
            try:
                async with asyncio.timeout(2):
                    async with httpx.AsyncClient(
                        timeout=2, follow_redirects=False, trust_env=False
                    ) as client:
                        async with client.stream(
                            "GET", "https://open.spotify.com/oembed", params={"url": short_url}
                        ) as response:
                            if response.status_code == 404:
                                raise DirectMetadataInvalid("spotify short link was not found")
                            if response.status_code != 200:
                                raise DirectMetadataBusy("spotify oembed is unavailable")
                            body = bytearray()
                            async for chunk in response.aiter_bytes(chunk_size=4096):
                                body.extend(chunk)
                                if len(body) > _MAX_BODY_BYTES:
                                    raise DirectMetadataInvalid(
                                        "spotify oembed response is too large"
                                    )
            except (httpx.HTTPError, TimeoutError) as error:
                raise DirectMetadataBusy("spotify oembed request failed") from error
            try:
                payload = _SpotifyOembed.model_validate_json(body)
            except ValidationError as error:
                raise DirectMetadataInvalid("invalid spotify oembed response") from error
            direct = _canonical_spotify_track(payload.html)
            self._gate.succeeded(Provider.SPOTIFY)
            return direct
        except DirectMetadataBusy:
            self._gate.failed(Provider.SPOTIFY)
            raise
        finally:
            self._gate.release(host)
            self._slots.release()


class SoundcloudShortResolver:
    def __init__(self, parallelism: int = 4, gate: ProviderGate | None = None) -> None:
        self._slots = asyncio.Semaphore(parallelism)
        self._gate = gate or ProviderGate(parallelism=parallelism)

    async def resolve(self, short_url: str) -> DirectTrackUrl:
        try:
            if parse_soundcloud_short_url(short_url) != short_url:
                raise DirectMetadataInvalid("soundcloud short link is not canonical")
        except InvalidTrackUrl as error:
            raise DirectMetadataInvalid("soundcloud short link is invalid") from error
        try:
            await asyncio.wait_for(self._slots.acquire(), timeout=0.05)
        except TimeoutError as error:
            raise DirectMetadataBusy("soundcloud short link resolver is busy") from error
        try:
            host = await self._gate.acquire(Provider.SOUNDCLOUD, timeout=0.05)
        except ProviderUnavailable as error:
            self._slots.release()
            raise DirectMetadataBusy("soundcloud is busy") from error
        except BaseException:
            self._slots.release()
            raise
        try:
            try:
                async with asyncio.timeout(2):
                    async with httpx.AsyncClient(
                        timeout=2, follow_redirects=False, trust_env=False
                    ) as client:
                        async with client.stream("HEAD", short_url) as response:
                            if response.status_code == 404:
                                raise DirectMetadataInvalid("soundcloud short link was not found")
                            if response.status_code not in {301, 302, 303, 307, 308}:
                                raise DirectMetadataBusy("soundcloud short link did not redirect")
                            location = response.headers.get("location")
            except (httpx.HTTPError, TimeoutError) as error:
                raise DirectMetadataBusy("soundcloud short link request failed") from error
            if location is None:
                raise DirectMetadataInvalid("soundcloud short link has no destination")
            try:
                direct = parse_direct_track_url(location)
            except (InvalidTrackUrl, UnsupportedTrackResource) as error:
                raise DirectMetadataInvalid(
                    "soundcloud short link is not a public track"
                ) from error
            if direct.provider is not Provider.SOUNDCLOUD:
                raise DirectMetadataInvalid("soundcloud short link changed provider")
            self._gate.succeeded(Provider.SOUNDCLOUD)
            return direct
        except DirectMetadataBusy:
            self._gate.failed(Provider.SOUNDCLOUD)
            raise
        finally:
            self._gate.release(host)
            self._slots.release()
