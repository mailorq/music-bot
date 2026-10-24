import math
from functools import partial
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlparse

from yt_dlp import YoutubeDL
from yt_dlp.utils import DownloadError as YtDlpDownloadError

from music_bot.catalog.url_parser import (
    InvalidTrackUrl,
    UnsupportedTrackResource,
    parse_direct_track_url,
)
from music_bot.media.contracts import LEGACY_OPTIONS, MediaOptions, PreparedMedia
from music_bot.media.errors import DownloadError
from music_bot.media.matching import select_source, validate_source
from music_bot.media.pictures import prepare_pictures
from music_bot.media.processing import MediaProcessor
from music_bot.media.selection import select_download_format
from music_bot.models import Provider, Track

_MAX_SOURCE_BYTES = 100 * 1024 * 1024
_MAX_AUDIO_SECONDS = 20 * 60
_MIN_AUDIO_SECONDS = 30
_MP3_SAMPLE_RATES = frozenset({8000, 11025, 12000, 16000, 22050, 24000, 32000, 44100, 48000})


def valid_mp3_duration(duration: float, sample_rate: int) -> bool:
    # two maximum-size frames cover encoder delay and end padding without extending source limits
    return (
        sample_rate in _MP3_SAMPLE_RATES
        and math.isfinite(duration)
        and _MIN_AUDIO_SECONDS <= duration <= _MAX_AUDIO_SECONDS + 2 * 1152 / sample_rate
    )


class MediaDownloader:
    def __init__(self, ffmpeg_path: str = "ffmpeg", ffprobe_path: str = "ffprobe") -> None:
        self._ffmpeg_path = ffmpeg_path
        self._ffprobe_path = ffprobe_path

    def download(
        self, track: Track, directory: Path, options: MediaOptions = LEGACY_OPTIONS
    ) -> PreparedMedia:
        directory.mkdir(parents=True, exist_ok=True)
        if track.direct and not self._valid_direct_identity(track, track.url):
            raise DownloadError("direct track identity is invalid")
        selected = (
            select_source(track) if track.provider in {Provider.SPOTIFY, Provider.ITUNES} else None
        )
        source_url = selected.url if selected is not None else track.url
        source_provider = Provider.YOUTUBE if selected is not None else track.provider
        download_options: dict[str, Any] = {
            "proxy": "",
            "format": partial(select_download_format, provider=source_provider),
            "outtmpl": str(directory / "source.%(ext)s"),
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "socket_timeout": 10,
            "retries": 2,
            "fragment_retries": 2,
            "max_filesize": _MAX_SOURCE_BYTES,
            "external_downloader_args": {"ffmpeg_o": ["-fs", str(_MAX_SOURCE_BYTES)]},
            "concurrent_fragment_downloads": 1,
            "progress_hooks": [self._enforce_source_size],
            "cachedir": False,
            "restrictfilenames": True,
        }
        try:
            with YoutubeDL(download_options) as ydl:
                raw_info = (
                    selected.info
                    if selected is not None
                    else ydl.extract_info(source_url, download=False)
                )
                info = _single_info(raw_info)
                duration = info.get("duration")
                if (
                    isinstance(duration, bool)
                    or not isinstance(duration, (int, float))
                    or duration < _MIN_AUDIO_SECONDS
                    or duration > _MAX_AUDIO_SECONDS
                    or not math.isfinite(duration)
                ):
                    raise DownloadError("track exceeds duration limit")
                if info.get("is_live") or info.get("live_status") in {"is_live", "is_upcoming"}:
                    raise DownloadError("live audio is not supported")
                if track.provider in {Provider.SPOTIFY, Provider.ITUNES} and abs(
                    duration - track.duration_seconds
                ) > max(5, track.duration_seconds * 0.02):
                    raise DownloadError("audio source duration differs from catalog")
                webpage_url = info.get("webpage_url")
                if not isinstance(webpage_url, str) or not self._valid_source_url(
                    track, webpage_url
                ):
                    raise DownloadError("invalid source url")
                if (
                    track.direct
                    and track.provider not in {Provider.SPOTIFY, Provider.ITUNES}
                    and not self._valid_direct_identity(track, webpage_url)
                ):
                    raise DownloadError("direct source identity changed")
                download_url = (
                    selected.url
                    if selected is not None
                    else parse_direct_track_url(webpage_url).clean_url
                    if track.direct
                    else webpage_url
                )
                downloaded = ydl.extract_info(download_url, download=True)
                download_info = _single_info(downloaded)
                if selected is not None:
                    validate_source(track, download_info, selected.video_id)
                downloaded_url = download_info.get("webpage_url")
                if (
                    track.direct
                    and track.provider not in {Provider.SPOTIFY, Provider.ITUNES}
                    and (
                        not isinstance(downloaded_url, str)
                        or not self._valid_direct_identity(track, downloaded_url)
                    )
                ):
                    raise DownloadError("downloaded source identity changed")
                source = Path(ydl.prepare_filename(download_info)).resolve()
        except YtDlpDownloadError as error:
            raise DownloadError("source download failed") from error

        if not source.is_relative_to(directory.resolve()) or not source.is_file():
            raise DownloadError("source file is missing")
        if source.stat().st_size > _MAX_SOURCE_BYTES:
            raise DownloadError("source file exceeds size limit")

        pictures = prepare_pictures(
            track.artwork_url, directory, self._ffmpeg_path, self._ffprobe_path
        )
        return MediaProcessor(self._ffmpeg_path, self._ffprobe_path).prepare(
            source, directory, track, options, pictures
        )

    @staticmethod
    def _valid_direct_identity(track: Track, url: str) -> bool:
        try:
            direct = parse_direct_track_url(url)
        except InvalidTrackUrl, UnsupportedTrackResource:
            return False
        return (
            direct.track_id == track.provider_id
            and (
                direct.provider is track.provider
                or {direct.provider, track.provider} == {Provider.YOUTUBE, Provider.YOUTUBE_MUSIC}
            )
            and (
                track.provider is Provider.ITUNES
                or url != track.url
                or direct.clean_url == track.url
            )
        )

    @staticmethod
    def _valid_source_url(track: Track, url: str) -> bool:
        parsed = urlparse(url)
        hosts = {
            Provider.YOUTUBE_MUSIC: {"music.youtube.com", "www.youtube.com", "youtube.com"},
            Provider.SOUNDCLOUD: {"soundcloud.com", "www.soundcloud.com"},
            Provider.SPOTIFY: {"music.youtube.com", "www.youtube.com", "youtube.com"},
            Provider.ITUNES: {"music.youtube.com", "www.youtube.com", "youtube.com"},
            Provider.YOUTUBE: {"www.youtube.com", "youtube.com"},
        }
        try:
            return (
                parsed.scheme == "https"
                and (
                    parsed.hostname in hosts.get(track.provider, set())
                    or (
                        track.provider is Provider.BANDCAMP
                        and parsed.hostname is not None
                        and parsed.hostname.endswith(".bandcamp.com")
                        and parsed.path.startswith("/track/")
                    )
                )
                and parsed.port is None
                and parsed.username is None
                and parsed.password is None
            )
        except ValueError:
            return False

    @staticmethod
    def _enforce_source_size(progress: dict[str, Any]) -> None:
        downloaded = progress.get("downloaded_bytes")
        if isinstance(downloaded, int) and downloaded > _MAX_SOURCE_BYTES:
            raise DownloadError("source file exceeds size limit")


def _single_info(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise DownloadError("source metadata is missing")
    if "entries" in raw:
        raise DownloadError("playlist is not a single track")
    return cast(dict[str, Any], raw)
