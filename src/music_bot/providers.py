from functools import partial
from itertools import islice
from typing import Any, Protocol

import requests
import spotipy
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from soundcloud import SoundCloud
from spotipy.cache_handler import MemoryCacheHandler
from spotipy.oauth2 import SpotifyClientCredentials
from ytmusicapi import YTMusic

from music_bot.models import Provider, Track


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
    duration_seconds: int | None = None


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
                if not song.artists or not song.video_id:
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
    duration_ms: int | None = None


class SpotifyProvider:
    name = Provider.SPOTIFY

    def __init__(self, client_id: str, client_secret: str) -> None:
        credentials = SpotifyClientCredentials(
            client_id=client_id,
            client_secret=client_secret,
            cache_handler=MemoryCacheHandler(),
            requests_timeout=3,
        )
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
                if not parsed.artists:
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
                        duration_seconds=(
                            parsed.duration_ms // 1000 if parsed.duration_ms is not None else None
                        ),
                    )
                )
            except ValidationError:
                continue
        return tracks


class SoundcloudProvider:
    name = Provider.SOUNDCLOUD

    def __init__(self, client_id: str) -> None:
        self._client = SoundCloud(client_id=client_id)
        # soundcloud-v2 exposes no timeout setting and its curl session defaults to 30 seconds
        self._client._session.timeout = 3

    def search(self, query: str, limit: int) -> list[Track]:
        tracks: list[Track] = []
        for item in islice(self._client.search_tracks(query, limit=limit), limit):
            try:
                if isinstance(item.duration, bool) or not isinstance(item.duration, int):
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
