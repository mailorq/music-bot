import math
import re
import signal
import threading
import unicodedata
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from types import FrameType
from typing import Any

from yt_dlp import YoutubeDL

from music_bot.catalog.providers import YoutubeMusicProvider
from music_bot.catalog.url_parser import (
    InvalidTrackUrl,
    UnsupportedTrackResource,
    parse_direct_track_url,
)
from music_bot.media.errors import DownloadError
from music_bot.models import Provider, Track

_CANDIDATES = 3
_PRESENTATION = frozenset(
    {"official", "audio", "video", "music", "lyric", "lyrics", "hd", "hq", "visualizer"}
)


class SourceMismatch(DownloadError):
    pass


class _SelectionExpired(BaseException):
    # vendor exception handlers must not turn deadline expiry into retries or empty results
    pass


@contextmanager
def selection_deadline(seconds: float = 12) -> Iterator[None]:
    if (
        not hasattr(signal, "setitimer")
        or threading.current_thread() is not threading.main_thread()
    ):
        raise DownloadError("source selection requires a posix main thread")
    if signal.getitimer(signal.ITIMER_REAL)[0]:
        raise DownloadError("source selection cannot replace an active alarm")

    def expire(signum: int, frame: FrameType | None) -> None:
        raise _SelectionExpired()

    previous = signal.signal(signal.SIGALRM, expire)
    try:
        signal.setitimer(signal.ITIMER_REAL, seconds)
        try:
            yield
        except _SelectionExpired:
            raise DownloadError("source selection timed out") from None
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


@dataclass(frozen=True, slots=True)
class AudioSource:
    url: str
    video_id: str
    info: dict[str, Any]


def _words(value: str) -> tuple[str, ...]:
    return tuple(re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", value).casefold()))


def _matches(track: Track, info: dict[str, Any]) -> bool:
    duration = info.get("duration")
    if (
        isinstance(duration, bool)
        or not isinstance(duration, (int, float))
        or not 30 <= duration <= 1200
        or not math.isfinite(duration)
        or abs(duration - track.duration_seconds) > max(5, track.duration_seconds * 0.02)
        or info.get("is_live")
        or info.get("live_status") in {"is_live", "is_upcoming", "post_live"}
        or "entries" in info
    ):
        return False
    artists = (
        track.metadata.artists if track.metadata and track.metadata.artists else (track.artist,)
    )
    artist = _words(" ".join(artists))
    title = _words(track.title)
    if not artist or not title:
        return False
    ignored = _PRESENTATION - set(artist + title)
    raw_title = info.get("title")
    if not isinstance(raw_title, str):
        return False
    actual_title = tuple(word for word in _words(raw_title) if word not in ignored)
    raw_artists = info.get("artists")
    if (
        isinstance(raw_artists, list)
        and raw_artists
        and all(isinstance(x, str) for x in raw_artists)
    ):
        actual_artist = _words(" ".join(raw_artists))
    elif isinstance(info.get("artist"), str):
        actual_artist = _words(info["artist"])
    else:
        actual_artist = ()
    if actual_artist:
        if actual_artist != artist or actual_title not in {title, artist + title, title + artist}:
            return False
    elif actual_title not in {artist + title, title + artist}:
        return False
    if info.get("track") is not None:
        raw_track = info["track"]
        if not isinstance(raw_track, str) or _words(raw_track) != title:
            return False
    explicit = info.get("isExplicit", info.get("explicit"))
    if (
        track.metadata
        and track.metadata.explicit is not None
        and isinstance(explicit, bool)
        and explicit != track.metadata.explicit
    ):
        return False
    source_isrc = info.get("isrc")
    return not (track.isrc and isinstance(source_isrc, str) and source_isrc.upper() != track.isrc)


def _video_url(value: Any) -> tuple[str, str]:
    if not isinstance(value, str):
        raise SourceMismatch("invalid audio source url")
    try:
        direct = parse_direct_track_url(value)
    except (InvalidTrackUrl, UnsupportedTrackResource) as error:
        raise SourceMismatch("invalid audio source url") from error
    if direct.provider not in {Provider.YOUTUBE, Provider.YOUTUBE_MUSIC}:
        raise SourceMismatch("invalid audio source provider")
    return direct.clean_url, direct.track_id


def validate_source(track: Track, info: Any, video_id: str) -> dict[str, Any]:
    if not isinstance(info, dict) or not _matches(track, info):
        raise SourceMismatch("audio source differs from catalog")
    _, resolved_id = _video_url(info.get("webpage_url"))
    if info.get("id") != video_id or resolved_id != video_id:
        raise SourceMismatch("audio source identity changed")
    return info


def select_source(track: Track) -> AudioSource:
    query = f"{track.artist} {track.title}"
    options = {
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 3,
        "retries": 0,
        "extractor_retries": 0,
        "cachedir": False,
        "noplaylist": True,
        "skip_download": True,
    }
    try:
        with selection_deadline():
            with closing(YoutubeMusicProvider()) as provider:
                primary = provider.search(query, _CANDIDATES)
            with YoutubeDL(options) as ydl:
                for candidate in primary[:_CANDIDATES]:
                    info = {
                        "title": candidate.title,
                        "artist": candidate.artist,
                        "artists": list(candidate.metadata.artists)
                        if candidate.metadata and candidate.metadata.artists
                        else None,
                        "duration": candidate.duration_seconds,
                        "explicit": candidate.metadata.explicit if candidate.metadata else None,
                    }
                    if not _matches(track, info):
                        continue
                    try:
                        url, video_id = _video_url(candidate.url)
                        full = validate_source(
                            track, ydl.extract_info(url, download=False), video_id
                        )
                    except SourceMismatch:
                        continue
                    return AudioSource(url, video_id, full)
                # only a successful primary search and semantic rejections permit fallback
                with YoutubeDL({**options, "extract_flat": True}) as search:
                    result = search.extract_info(f"ytsearch{_CANDIDATES}:{query}", download=False)
                if not isinstance(result, dict) or not isinstance(result.get("entries"), list):
                    raise DownloadError("invalid audio search response")
                for candidate in result["entries"][:_CANDIDATES]:
                    if not isinstance(candidate, dict) or not _matches(track, candidate):
                        continue
                    try:
                        url, video_id = _video_url(
                            candidate.get("webpage_url") or candidate.get("url")
                        )
                        full = validate_source(
                            track, ydl.extract_info(url, download=False), video_id
                        )
                    except SourceMismatch:
                        continue
                    return AudioSource(url, video_id, full)
    except DownloadError:
        raise
    except Exception as error:
        raise DownloadError("audio source search failed") from error
    raise DownloadError("no matching audio source")
