import asyncio
import re
from contextlib import ExitStack, closing
from functools import partial
from itertools import islice
from typing import Any, Protocol, runtime_checkable
from urllib.parse import parse_qs, urlsplit

import httpx
import orjson
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from music_bot.catalog.metadata import apple_metadata, isrc, spotify_metadata, youtube_metadata
from music_bot.catalog.url_parser import InvalidTrackUrl, parse_direct_track_url
from music_bot.models import DirectTrackUrl, Provider, Track
from music_bot.runtime.processes import METADATA_PROCESS_PARALLELISM, run_python


@runtime_checkable
class AsyncSearchProvider(Protocol):
    name: Provider

    async def asearch(self, query: str, limit: int) -> list[Track]: ...


type SearchBackend = AsyncSearchProvider


class _ProviderPayload(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")


class _YtArtist(_ProviderPayload):
    name: str


class _YtThumbnail(_ProviderPayload):
    url: str


class _YtSong(_ProviderPayload):
    video_id: str = Field(alias="videoId", pattern=r"^[A-Za-z0-9_-]{11}$")
    title: str
    artists: list[_YtArtist]
    thumbnails: list[_YtThumbnail] = Field(default_factory=list)
    duration_seconds: int


class YoutubeMusicProvider:
    name = Provider.YOUTUBE_MUSIC

    def __init__(self) -> None:
        import requests
        from ytmusicapi import YTMusic

        def validate_search(response: requests.Response, **kwargs: Any) -> None:
            if response.status_code >= 400:
                with response:
                    response.raise_for_status()
            if urlsplit(response.url).path.rstrip("/").endswith("/youtubei/v1/search"):
                # hooks run before requests owns cleanup of a fully consumed response
                with response:
                    response.raise_for_status()
                    payload = response.json()
                    request_body = response.request.body
                    request_payload = (
                        orjson.loads(request_body) if isinstance(request_body, (str, bytes)) else {}
                    )
                    continuation = "continuation" in request_payload or "continuation" in parse_qs(
                        urlsplit(response.url).query
                    )
                    key = "continuationContents" if continuation else "contents"
                    if (
                        not isinstance(payload, dict)
                        or "error" in payload
                        or not isinstance(payload.get(key), dict)
                    ):
                        raise RuntimeError("invalid youtube music search response")

        with ExitStack() as lifetime:
            session = lifetime.enter_context(requests.Session())
            session.trust_env = False
            session.hooks["response"].append(validate_search)
            session.__dict__["request"] = partial(session.request, timeout=3)
            self._client = YTMusic(requests_session=session)
            self._lifetime = lifetime.pop_all()

    def search(self, query: str, limit: int) -> list[Track]:
        raw_results = self._client.search(query, filter="songs", limit=limit)
        tracks: list[Track] = []
        for item in raw_results[:limit]:
            try:
                song = _YtSong.model_validate(item)
                if not song.artists or not song.video_id or not 30 <= song.duration_seconds <= 1200:
                    continue
                artwork = song.thumbnails[-1].url if song.thumbnails else None
                tracks.append(
                    Track(
                        provider=self.name,
                        provider_id=song.video_id,
                        title=song.title,
                        artist=", ".join(artist.name for artist in song.artists)[:250],
                        url=f"https://music.youtube.com/watch?v={song.video_id}",
                        artwork_url=artwork,
                        duration_seconds=song.duration_seconds,
                        metadata=youtube_metadata(item),
                    )
                )
            except ValidationError:
                continue
        return tracks

    def close(self) -> None:
        self._lifetime.close()


class _SpotifyArtist(_ProviderPayload):
    name: str


class _SpotifyImage(_ProviderPayload):
    url: str


class _SpotifyAlbum(_ProviderPayload):
    images: list[_SpotifyImage] = Field(default_factory=list)


class _SpotifyUrls(_ProviderPayload):
    spotify: str


class _SpotifyTrack(_ProviderPayload):
    id: str = Field(pattern=r"^[A-Za-z0-9]{22}$")
    name: str
    artists: list[_SpotifyArtist]
    album: _SpotifyAlbum
    external_urls: _SpotifyUrls
    duration_ms: int


class SpotifyProvider:
    name = Provider.SPOTIFY

    def __init__(self, client_id: str, client_secret: str) -> None:
        import requests
        import spotipy
        from spotipy.cache_handler import MemoryCacheHandler
        from spotipy.oauth2 import SpotifyClientCredentials

        with ExitStack() as lifetime:
            token_session = lifetime.enter_context(requests.Session())
            api_session = lifetime.enter_context(requests.Session())
            token_session.trust_env = api_session.trust_env = False
            credentials = SpotifyClientCredentials(
                client_id=client_id,
                client_secret=client_secret,
                cache_handler=MemoryCacheHandler(),
                requests_timeout=3,
                requests_session=token_session,
            )
            self._credentials = credentials
            self._client = spotipy.Spotify(
                client_credentials_manager=credentials,
                requests_timeout=3,
                retries=0,
                requests_session=api_session,
            )
            self._lifetime = lifetime.pop_all()

    def search(self, query: str, limit: int) -> list[Track]:
        response: Any = self._client.search(q=query, type="track", limit=limit)
        raw_items: Any = response.get("tracks", {}).get("items", [])
        tracks: list[Track] = []
        if not isinstance(raw_items, list):
            return tracks
        for item in raw_items:
            try:
                parsed = _SpotifyTrack.model_validate(item)
                if not parsed.artists or not 30_000 <= parsed.duration_ms <= 1_200_000:
                    continue
                direct = parse_direct_track_url(parsed.external_urls.spotify)
                if direct.provider is not self.name or direct.track_id != parsed.id:
                    continue
                artwork = parsed.album.images[0].url if parsed.album.images else None
                tracks.append(
                    Track(
                        provider=self.name,
                        provider_id=parsed.id,
                        title=parsed.name,
                        artist=", ".join(artist.name for artist in parsed.artists)[:250],
                        url=direct.clean_url,
                        artwork_url=artwork,
                        duration_seconds=parsed.duration_ms // 1000,
                        metadata=spotify_metadata(item),
                        isrc=isrc(item.get("external_ids", {}).get("isrc"))
                        if isinstance(item.get("external_ids"), dict)
                        else None,
                    )
                )
            except ValueError:
                continue
        return tracks

    def lookup(self, direct: DirectTrackUrl) -> Track:
        from spotipy.exceptions import SpotifyException

        if direct.provider is not self.name:
            raise ValueError("provider mismatch")
        try:
            metadata = self._client.track(direct.track_id)
        except SpotifyException as error:
            if error.http_status in {400, 404}:
                raise ValueError("spotify track identifier is invalid or missing") from error
            raise
        parsed = _SpotifyTrack.model_validate(metadata)
        linked = metadata.get("linked_from")
        relinked = isinstance(linked, dict) and linked.get("id") == direct.track_id
        if (
            (parsed.id != direct.track_id and not relinked)
            or not parsed.artists
            or not 30_000 <= parsed.duration_ms <= 1_200_000
            or metadata.get("is_playable") is False
            or bool(metadata.get("restrictions"))
        ):
            raise ValueError("spotify track metadata is invalid")
        return Track(
            provider=self.name,
            provider_id=direct.track_id,
            title=parsed.name,
            artist=", ".join(artist.name for artist in parsed.artists)[:250],
            url=direct.clean_url,
            artwork_url=parsed.album.images[0].url if parsed.album.images else None,
            duration_seconds=parsed.duration_ms // 1000,
            direct=True,
            metadata=spotify_metadata(metadata),
            resolved_provider_id=parsed.id if parsed.id != direct.track_id else None,
            isrc=isrc(metadata.get("external_ids", {}).get("isrc"))
            if isinstance(metadata.get("external_ids"), dict)
            else None,
        )

    def close(self) -> None:
        self._lifetime.close()


class SoundcloudProvider:
    name = Provider.SOUNDCLOUD

    def __init__(self, client_id: str) -> None:
        from soundcloud import SoundCloud

        self._client_id = client_id
        self._client_type = SoundCloud

    def search(self, query: str, limit: int) -> list[Track]:
        tracks: list[Track] = []
        client = self._client_type(client_id=self._client_id)
        client._session.trust_env = False
        client._session.proxies = {"all": ""}
        client._session.timeout = 3
        # enforce status checks before the sdk can return an empty result on http 500
        client._session.raise_for_status = True
        with closing(client._session):
            for item in islice(client.search_tracks(query, limit=limit), limit):
                try:
                    if (
                        isinstance(item.duration, bool)
                        or not isinstance(item.duration, int)
                        or not 30_000 <= item.duration <= 1_200_000
                    ):
                        continue
                    tracks.append(
                        Track(
                            provider=self.name,
                            provider_id=item.urn,
                            title=item.title,
                            artist=item.user.username,
                            url=item.permalink_url,
                            artwork_url=item.artwork_url,
                            duration_seconds=item.duration // 1000,
                        )
                    )
                except AttributeError, ValidationError:
                    continue
        return tracks

    def lookup(self, direct: DirectTrackUrl) -> Track:
        from curl_cffi.requests.exceptions import HTTPError
        from soundcloud.resource.track import Track as SoundcloudTrack

        if direct.provider is not self.name:
            raise ValueError("provider mismatch")
        client = self._client_type(client_id=self._client_id)
        client._session.trust_env = False
        client._session.proxies = {"all": ""}
        client._session.timeout = 3
        client._session.raise_for_status = True
        with closing(client._session):
            try:
                item = client.resolve(direct.clean_url)
            except HTTPError as error:
                if error.response is not None and error.response.status_code == 404:
                    raise ValueError("soundcloud track was not found") from error
                raise
            if not isinstance(item, SoundcloudTrack):
                raise ValueError("soundcloud url is not a track")
            try:
                resolved = parse_direct_track_url(item.permalink_url)
            except InvalidTrackUrl as error:
                raise ValueError("soundcloud permalink is invalid") from error
            if (
                resolved.provider is not self.name
                or resolved.track_id != direct.track_id
                or isinstance(item.duration, bool)
                or not isinstance(item.duration, int)
                or not 30_000 <= item.duration <= 1_200_000
                or getattr(item, "streamable", True) is False
            ):
                raise ValueError("soundcloud track metadata is invalid")
            return Track(
                provider=self.name,
                provider_id=direct.track_id,
                title=item.title,
                artist=item.user.username,
                url=direct.clean_url,
                artwork_url=item.artwork_url,
                duration_seconds=item.duration // 1000,
                direct=True,
            )


class _ItunesTrack(_ProviderPayload):
    track_id: int = Field(alias="trackId")
    track_name: str = Field(alias="trackName")
    artist_name: str = Field(alias="artistName")
    track_time_millis: int = Field(alias="trackTimeMillis")
    track_view_url: str = Field(alias="trackViewUrl")
    artwork_url: str | None = Field(default=None, alias="artworkUrl100")
    isrc: str | None = None


class _ItunesResponse(_ProviderPayload):
    results: list[dict[str, Any]]


class iTunesSearchAdapter:
    name = Provider.ITUNES

    async def asearch(self, query: str, limit: int) -> list[Track]:
        async with asyncio.timeout(3):
            async with httpx.AsyncClient(
                timeout=3, follow_redirects=False, trust_env=False
            ) as client:
                async with client.stream(
                    "GET",
                    "https://itunes.apple.com/search",
                    params={
                        "term": query,
                        "media": "music",
                        "entity": "song",
                        "limit": min(limit, 10),
                    },
                ) as response:
                    response.raise_for_status()
                    body = bytearray()
                    async for chunk in response.aiter_bytes(chunk_size=4096):
                        body.extend(chunk)
                        if len(body) > 64 * 1024:
                            raise ValueError("itunes search response is too large")
        payload = _ItunesResponse.model_validate_json(body)
        tracks: list[Track] = []
        for item in payload.results:
            try:
                parsed = _ItunesTrack.model_validate(item)
                if not 30_000 <= parsed.track_time_millis <= 1_200_000:
                    continue
                tracks.append(
                    Track(
                        provider=self.name,
                        provider_id=str(parsed.track_id),
                        title=parsed.track_name,
                        artist=parsed.artist_name,
                        url=parsed.track_view_url,
                        artwork_url=parsed.artwork_url,
                        duration_seconds=parsed.track_time_millis // 1000,
                        metadata=apple_metadata(item),
                        isrc=(
                            parsed.isrc
                            if parsed.isrc is not None
                            and re.fullmatch(r"[A-Z]{2}[A-Z0-9]{3}[0-9]{7}", parsed.isrc)
                            else None
                        ),
                    )
                )
            except ValidationError:
                continue
        return tracks


class BandcampAdapter:
    name = Provider.BANDCAMP

    def __init__(self, slots: asyncio.Semaphore | None = None) -> None:
        self._slots = (
            slots if slots is not None else asyncio.Semaphore(METADATA_PROCESS_PARALLELISM)
        )

    async def asearch(self, query: str, limit: int) -> list[Track]:
        output = await run_python(
            "music_bot.catalog.bandcamp_search",
            orjson.dumps({"query": query, "limit": min(limit, 3)}),
            timeout=4,
            slots=self._slots,
        )
        return TypeAdapter(list[Track]).validate_json(output)


class YoutubeSearchProvider:
    name = Provider.YOUTUBE

    def __init__(self, slots: asyncio.Semaphore | None = None) -> None:
        self._slots = (
            slots if slots is not None else asyncio.Semaphore(METADATA_PROCESS_PARALLELISM)
        )

    async def asearch(self, query: str, limit: int) -> list[Track]:
        output = await run_python(
            "music_bot.catalog.youtube_search",
            orjson.dumps({"query": query, "limit": min(limit, 5)}),
            timeout=4,
            slots=self._slots,
        )
        return TypeAdapter(list[Track]).validate_json(output)
