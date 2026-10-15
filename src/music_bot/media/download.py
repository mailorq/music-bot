import math
import re
import subprocess
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlparse

import httpx
from yt_dlp import YoutubeDL
from yt_dlp.utils import DownloadError as YtDlpDownloadError

from music_bot.catalog.url_parser import (
    InvalidTrackUrl,
    UnsupportedTrackResource,
    parse_direct_track_url,
)
from music_bot.models import ARTWORK_HOSTS, Provider, Track

_MAX_SOURCE_BYTES = 100 * 1024 * 1024
_MAX_AUDIO_SECONDS = 20 * 60
_MIN_AUDIO_SECONDS = 30
_MAX_ARTWORK_BYTES = 2 * 1024 * 1024
_MP3_SAMPLE_RATES = frozenset({8000, 11025, 12000, 16000, 22050, 24000, 32000, 44100, 48000})


def valid_mp3_duration(duration: float, sample_rate: int) -> bool:
    # two maximum-size frames cover encoder delay and end padding without extending source limits
    return (
        sample_rate in _MP3_SAMPLE_RATES
        and math.isfinite(duration)
        and _MIN_AUDIO_SECONDS <= duration <= _MAX_AUDIO_SECONDS + 2 * 1152 / sample_rate
    )


class DownloadError(Exception):
    pass


class Mp3Downloader:
    def __init__(self, ffmpeg_path: str = "ffmpeg", ffprobe_path: str = "ffprobe") -> None:
        self._ffmpeg_path = ffmpeg_path
        self._ffprobe_path = ffprobe_path

    def download(self, track: Track, directory: Path) -> Path:
        directory.mkdir(parents=True, exist_ok=True)
        if track.direct and not self._valid_direct_identity(track, track.url):
            raise DownloadError("direct track identity is invalid")
        source_url = self._source_url(track)
        options: dict[str, Any] = {
            "format": "bestaudio/best",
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
            with YoutubeDL(options) as ydl:
                raw_info = ydl.extract_info(source_url, download=False)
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
                    parse_direct_track_url(webpage_url).clean_url
                    if track.direct and track.provider not in {Provider.SPOTIFY, Provider.ITUNES}
                    else webpage_url
                )
                downloaded = ydl.extract_info(download_url, download=True)
                download_info = _single_info(downloaded)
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

        artwork = self._download_artwork(track.artwork_url, directory)
        output = directory / "track.mp3"
        try:
            self._convert(source, output, track, artwork)
        except subprocess.CalledProcessError:
            if artwork is None:
                raise DownloadError("audio conversion failed") from None
            try:
                self._convert(source, output, track, None)
            except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
                raise DownloadError("audio conversion failed") from error
        except (OSError, subprocess.TimeoutExpired) as error:
            raise DownloadError("audio conversion failed") from error
        try:
            probe = subprocess.run(
                [
                    self._ffprobe_path,
                    "-v",
                    "error",
                    "-protocol_whitelist",
                    "file,pipe",
                    "-select_streams",
                    "a:0",
                    "-show_entries",
                    "stream=codec_name,sample_rate:format=duration",
                    "-of",
                    "csv=p=0",
                    str(output),
                ],
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=15,
            )
        except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
            raise DownloadError("audio verification failed") from error
        lines = probe.stdout.strip().splitlines()
        try:
            codec, raw_sample_rate = lines[0].split(",")
            sample_rate = int(raw_sample_rate)
            output_duration = float(lines[1])
        except (IndexError, ValueError) as error:
            raise DownloadError("invalid mp3 duration") from error
        if (
            codec != "mp3"
            or not valid_mp3_duration(output_duration, sample_rate)
            or abs(output_duration - duration) > max(5, duration * 0.02)
            or not output.is_file()
            or output.stat().st_size == 0
        ):
            raise DownloadError("invalid mp3 output")
        if output.stat().st_size > 50 * 1024 * 1024:
            raise DownloadError("mp3 exceeds telegram size limit")
        return output

    def _convert(self, source: Path, output: Path, track: Track, artwork: Path | None) -> None:
        command = [
            self._ffmpeg_path,
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostdin",
            "-y",
            "-protocol_whitelist",
            "file,pipe",
            "-i",
            str(source),
        ]
        if artwork is not None:
            command.extend(["-protocol_whitelist", "file,pipe", "-i", str(artwork)])
        command.extend(["-map", "0:a:0"])
        if artwork is not None:
            command.extend(["-map", "1:v:0", "-c:v", "mjpeg", "-disposition:v", "attached_pic"])
        command.extend(
            [
                "-c:a",
                "libmp3lame",
                "-threads",
                "2",
                "-b:a",
                "192k",
                "-t",
                str(_MAX_AUDIO_SECONDS),
                "-id3v2_version",
                "3",
                "-metadata",
                f"title={track.title}",
                "-metadata",
                f"artist={track.artist}",
                "-f",
                "mp3",
                "-fs",
                str(50 * 1024 * 1024),
                str(output),
            ]
        )
        subprocess.run(
            command,
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=240,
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

    def _source_url(self, track: Track) -> str:
        if track.provider not in {Provider.SPOTIFY, Provider.ITUNES}:
            return track.url
        query = f"{track.artist} {track.title} audio"
        try:
            with YoutubeDL({"quiet": True, "no_warnings": True, "socket_timeout": 10}) as ydl:
                raw = ydl.extract_info(f"ytsearch3:{query}", download=False)
        except YtDlpDownloadError as error:
            raise DownloadError("source search failed") from error
        if not isinstance(raw, dict) or not isinstance(raw.get("entries"), list):
            raise DownloadError("no matching audio source")
        candidates = [item for item in raw["entries"] if isinstance(item, dict)]
        if not candidates:
            raise DownloadError("no matching audio source")
        artist_words = re.findall(r"\w+", track.artist.casefold())
        title_words = re.findall(r"\w+", track.title.casefold())
        if not any(any(character.isalnum() for character in word) for word in artist_words):
            raise DownloadError("no matching audio source")
        if not any(any(character.isalnum() for character in word) for word in title_words):
            raise DownloadError("no matching audio source")
        expected = sorted(artist_words + title_words)
        presentation = {
            "official",
            "music",
            "audio",
            "video",
            "visualizer",
            "lyric",
            "lyrics",
            "hd",
            "hq",
        }
        ignored = presentation - set(expected)
        matches = [
            item
            for item in candidates
            if isinstance(item.get("title"), str)
            and sorted(
                word for word in re.findall(r"\w+", item["title"].casefold()) if word not in ignored
            )
            == expected
        ]
        if not matches:
            raise DownloadError("no matching audio source")
        for item in matches:
            duration = item.get("duration")
            if (
                isinstance(duration, bool)
                or not isinstance(duration, (int, float))
                or not _MIN_AUDIO_SECONDS <= duration <= _MAX_AUDIO_SECONDS
                or not math.isfinite(duration)
                or abs(duration - track.duration_seconds) > max(5, track.duration_seconds * 0.02)
            ):
                continue
            webpage_url = item.get("webpage_url")
            if isinstance(webpage_url, str) and self._valid_source_url(track, webpage_url):
                return webpage_url
        if any(isinstance(item.get("webpage_url"), str) for item in matches):
            raise DownloadError("invalid audio source")
        raise DownloadError("no matching audio source")

    @staticmethod
    def _enforce_source_size(progress: dict[str, Any]) -> None:
        downloaded = progress.get("downloaded_bytes")
        if isinstance(downloaded, int) and downloaded > _MAX_SOURCE_BYTES:
            raise DownloadError("source file exceeds size limit")

    def _download_artwork(self, url: str | None, directory: Path) -> Path | None:
        if url is None:
            return None
        parsed = urlparse(url)
        if parsed.scheme != "https" or parsed.hostname not in ARTWORK_HOSTS:
            return None
        destination = directory / "artwork"
        try:
            with httpx.Client(timeout=10, follow_redirects=False) as client:
                with client.stream("GET", url) as response:
                    response.raise_for_status()
                    if response.headers.get("content-type", "").split(";")[0] not in {
                        "image/jpeg",
                        "image/png",
                        "image/webp",
                    }:
                        return None
                    size = 0
                    with destination.open("wb") as output:
                        for chunk in response.iter_bytes():
                            size += len(chunk)
                            if size > _MAX_ARTWORK_BYTES:
                                return None
                            output.write(chunk)
            return destination
        except httpx.HTTPError, OSError:
            return None


def _single_info(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise DownloadError("source metadata is missing")
    if "entries" in raw:
        raise DownloadError("playlist is not a single track")
    return cast(dict[str, Any], raw)
