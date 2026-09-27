import asyncio
import re
from html.parser import HTMLParser
from typing import Literal
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from music_bot.direct import DirectMetadataBusy, DirectMetadataInvalid
from music_bot.models import DirectTrackUrl
from music_bot.url_parser import parse_direct_track_url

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
    def __init__(self, parallelism: int = 4) -> None:
        self._slots = asyncio.Semaphore(parallelism)

    async def resolve(self, short_url: str) -> DirectTrackUrl:
        try:
            await asyncio.wait_for(self._slots.acquire(), timeout=0.05)
        except TimeoutError as error:
            raise DirectMetadataBusy("spotify short link resolver is busy") from error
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
            return _canonical_spotify_track(payload.html)
        finally:
            self._slots.release()
