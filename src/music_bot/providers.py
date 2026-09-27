import re
import subprocess
import sys
from contextlib import closing
from functools import partial
from itertools import islice
from math import isfinite
from typing import Any, Protocol

import httpx
import orjson
import requests
import spotipy
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError
from soundcloud import SoundCloud
from soundcloud.resource.track import Track as SoundcloudTrack
from spotipy.cache_handler import MemoryCacheHandler
from spotipy.oauth2 import SpotifyClientCredentials
from yt_dlp import YoutubeDL
from ytmusicapi import YTMusic

from music_bot.models import DirectTrackUrl, Provider, Track
from music_bot.url_parser import InvalidTrackUrl, parse_direct_track_url


class SearchProvider(Protocol):
    name: Provider

    def search(self, query: str, limit: int) -> list[Track]: ...


class _ProviderPayload(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")


class _YtArtist(_ProviderPayload):
    name: str


class _YtThumbnail(_ProviderPayload):
    url: str


class _YtSong(_ProviderPayload):
    video_id: str = Field(alias="videoId")
    title: str
    artists: list[_YtArtist]
    thumbnails: list[_YtThumbnail] = Field(default_factory=list)
    duration_seconds: int


class YoutubeMusicProvider:
    name = Provider.YOUTUBE_MUSIC

    def __init__(self) -> None:
        session = requests.Session()
        session.__dict__["request"] = partial(session.request, timeout=3)
        self._client = YTMusic(requests_session=session)

    def search(self, query: str, limit: int) -> list[Track]:
        raw_results = self._client.search(query, filter="songs", limit=limit)
        tracks: list[Track] = []
        for item in raw_results:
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
                        artist=", ".join(artist.name for artist in song.artists),
                        url=f"https://music.youtube.com/watch?v={song.video_id}",
                        artwork_url=artwork,
                        duration_seconds=song.duration_seconds,
                    )
                )
            except ValidationError:
                continue
        return tracks

    def close(self) -> None:
        self._client._session.close()


class _SpotifyArtist(_ProviderPayload):
    name: str


class _SpotifyImage(_ProviderPayload):
    url: str


class _SpotifyAlbum(_ProviderPayload):
    images: list[_SpotifyImage] = Field(default_factory=list)


class _SpotifyUrls(_ProviderPayload):
    spotify: str


class _SpotifyTrack(_ProviderPayload):
    id: str
    name: str
    artists: list[_SpotifyArtist]
    album: _SpotifyAlbum
    external_urls: _SpotifyUrls
    duration_ms: int


class SpotifyProvider:
    name = Provider.SPOTIFY

    def __init__(self, client_id: str, client_secret: str) -> None:
        credentials = SpotifyClientCredentials(
            client_id=client_id,
            client_secret=client_secret,
            cache_handler=MemoryCacheHandler(),
            requests_timeout=3,
        )
        self._credentials = credentials
        self._client = spotipy.Spotify(
            client_credentials_manager=credentials,
            requests_timeout=3,
            retries=0,
        )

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
                artwork = parsed.album.images[0].url if parsed.album.images else None
                tracks.append(
                    Track(
                        provider=self.name,
                        provider_id=parsed.id,
                        title=parsed.name,
                        artist=", ".join(artist.name for artist in parsed.artists),
                        url=parsed.external_urls.spotify,
                        artwork_url=artwork,
                        duration_seconds=parsed.duration_ms // 1000,
                    )
                )
            except ValidationError:
                continue
        return tracks

    def lookup(self, direct: DirectTrackUrl) -> Track:
        if direct.provider is not self.name:
            raise ValueError("provider mismatch")
        parsed = _SpotifyTrack.model_validate(self._client.track(direct.track_id))
        if (
            parsed.id != direct.track_id
            or not parsed.artists
            or not 30_000 <= parsed.duration_ms <= 1_200_000
        ):
            raise ValueError("spotify track metadata is invalid")
        return Track(
            provider=self.name,
            provider_id=direct.track_id,
            title=parsed.name,
            artist=", ".join(artist.name for artist in parsed.artists),
            url=direct.clean_url,
            artwork_url=parsed.album.images[0].url if parsed.album.images else None,
            duration_seconds=parsed.duration_ms // 1000,
            direct=True,
        )

    def close(self) -> None:
        self._client._session.close()
        self._credentials._session.close()


class SoundcloudProvider:
    name = Provider.SOUNDCLOUD

    def __init__(self, client_id: str) -> None:
        self._client_id = client_id

    def search(self, query: str, limit: int) -> list[Track]:
        tracks: list[Track] = []
        client = SoundCloud(client_id=self._client_id)
        client._session.timeout = 3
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
        if direct.provider is not self.name:
            raise ValueError("provider mismatch")
        client = SoundCloud(client_id=self._client_id)
        client._session.timeout = 3
        with closing(client._session):
            item = client.resolve(direct.clean_url)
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

    def search(self, query: str, limit: int) -> list[Track]:
        with httpx.Client(timeout=3, follow_redirects=False) as client:
            response = client.get(
                "https://itunes.apple.com/search",
                params={"term": query, "media": "music", "entity": "song", "limit": min(limit, 10)},
            )
            response.raise_for_status()
            payload = _ItunesResponse.model_validate(response.json())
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

    def search(self, query: str, limit: int) -> list[Track]:
        completed = subprocess.run(
            [sys.executable, "-m", "music_bot.bandcamp_search"],
            input=orjson.dumps({"query": query, "limit": min(limit, 3)}),
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=4,
        )
        return TypeAdapter(list[Track]).validate_json(completed.stdout)


class YoutubeSearchProvider:
    name = Provider.YOUTUBE

    def search(self, query: str, limit: int) -> list[Track]:
        options = {"quiet": True, "no_warnings": True, "socket_timeout": 3, "retries": 0}
        with YoutubeDL(options) as ydl:
            payload = ydl.extract_info(f"ytsearch{min(limit, 5)}:{query}", download=False)
        if not isinstance(payload, dict) or not isinstance(payload.get("entries"), list):
            return []
        tracks: list[Track] = []
        for item in payload["entries"]:
            if not isinstance(item, dict):
                continue
            duration = item.get("duration")
            url = item.get("webpage_url")
            identifier = item.get("id")
            if (
                isinstance(duration, bool)
                or not isinstance(duration, (int, float))
                or not isfinite(duration)
                or not 30 <= duration <= 1200
                or not isinstance(url, str)
                or not isinstance(identifier, str)
            ):
                continue
            try:
                tracks.append(
                    Track(
                        provider=self.name,
                        provider_id=identifier,
                        title=item["title"],
                        artist=item["uploader"],
                        url=url,
                        artwork_url=item.get("thumbnail"),
                        duration_seconds=int(duration),
                    )
                )
            except KeyError, ValidationError:
                continue
        return tracks
