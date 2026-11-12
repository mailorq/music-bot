import math
import sys
from typing import Any

import orjson
from yt_dlp import YoutubeDL
from yt_dlp.utils import DownloadError as YtDlpDownloadError

from music_bot.catalog.metadata import extracted_metadata
from music_bot.catalog.url_parser import parse_direct_track_url
from music_bot.models import DirectTrackUrl, Provider, Track


def extract(direct: DirectTrackUrl) -> Track:
    parsed = parse_direct_track_url(direct.clean_url)
    if parsed != direct or direct.provider not in {
        Provider.YOUTUBE_MUSIC,
        Provider.YOUTUBE,
        Provider.BANDCAMP,
    }:
        raise ValueError("invalid direct extractor request")
    options: dict[str, Any] = {
        "proxy": "",
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "socket_timeout": 3,
        "retries": 0,
        "extractor_retries": 0,
        "cachedir": False,
    }
    with YoutubeDL(options) as ydl:
        info = ydl.extract_info(direct.clean_url, download=False)
    if not isinstance(info, dict) or "entries" in info:
        raise ValueError("direct url is not a single track")
    expected_extractor = "Bandcamp" if direct.provider is Provider.BANDCAMP else "Youtube"
    if info.get("extractor_key") != expected_extractor:
        raise ValueError("unexpected extractor")
    duration = info.get("duration")
    if (
        isinstance(duration, bool)
        or not isinstance(duration, (int, float))
        or not math.isfinite(duration)
        or not 30 <= duration <= 1200
        or info.get("is_live")
        or info.get("live_status") in {"is_live", "is_upcoming"}
    ):
        raise ValueError("track duration or status is invalid")
    webpage_url = info.get("webpage_url")
    if not isinstance(webpage_url, str):
        raise ValueError("source url is missing")
    source = parse_direct_track_url(webpage_url)
    if source.track_id != direct.track_id or (
        source.provider is not direct.provider
        and {source.provider, direct.provider} != {Provider.YOUTUBE, Provider.YOUTUBE_MUSIC}
    ):
        raise ValueError("source identity changed")
    if direct.provider is not Provider.BANDCAMP and info.get("id") != direct.track_id:
        raise ValueError("video identity changed")
    artist = info.get("artist") or info.get("uploader") or info.get("channel")
    title = info.get("title")
    if not isinstance(artist, str) or not isinstance(title, str):
        raise ValueError("track metadata is incomplete")
    return Track(
        provider=direct.provider,
        provider_id=direct.track_id,
        title=title,
        artist=artist,
        url=direct.clean_url,
        artwork_url=info.get("thumbnail"),
        duration_seconds=int(duration),
        direct=True,
        metadata=extracted_metadata(info),
    )


def run() -> None:
    direct = DirectTrackUrl.model_validate_json(sys.stdin.buffer.read(4097))
    try:
        track = extract(direct)
    except YtDlpDownloadError:
        raise SystemExit(3) from None
    except ValueError:
        raise SystemExit(2) from None
    sys.stdout.buffer.write(orjson.dumps(track.model_dump(mode="json")))


if __name__ == "__main__":
    run()
