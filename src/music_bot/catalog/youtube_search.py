import math
import sys

import orjson
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from yt_dlp import YoutubeDL

from music_bot.catalog.url_parser import InvalidTrackUrl, parse_direct_track_url
from music_bot.models import Provider, SearchQuery, Track


class _Request(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    query: str
    limit: int = Field(ge=1, le=5)


def search(query: str, limit: int) -> list[Track]:
    options = {
        "proxy": "",
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 3,
        "retries": 0,
        "extract_flat": "in_playlist",
    }
    with YoutubeDL(options) as ydl:
        payload = ydl.extract_info(f"ytsearch{limit}:{query}", download=False)
    if not isinstance(payload, dict) or not isinstance(payload.get("entries"), list):
        return []
    tracks: list[Track] = []
    for item in payload["entries"]:
        if not isinstance(item, dict):
            continue
        duration = item.get("duration")
        url = item.get("webpage_url") or item.get("url")
        identifier = item.get("id")
        if (
            isinstance(duration, bool)
            or not isinstance(duration, (int, float))
            or not 30 <= duration <= 1200
            or not math.isfinite(duration)
            or not isinstance(url, str)
            or not isinstance(identifier, str)
            or item.get("is_live")
            or item.get("live_status") in {"is_live", "is_upcoming"}
        ):
            continue
        try:
            direct = parse_direct_track_url(url)
            if direct.provider is not Provider.YOUTUBE or direct.track_id != identifier:
                continue
            thumbnails = item.get("thumbnails")
            artwork = item.get("thumbnail")
            if not isinstance(artwork, str) and isinstance(thumbnails, list):
                artwork = next(
                    (
                        thumbnail["url"]
                        for thumbnail in reversed(thumbnails)
                        if isinstance(thumbnail, dict) and isinstance(thumbnail.get("url"), str)
                    ),
                    None,
                )
            tracks.append(
                Track(
                    provider=Provider.YOUTUBE,
                    provider_id=identifier,
                    title=item["title"],
                    artist=item["uploader"],
                    url=direct.clean_url,
                    artwork_url=artwork,
                    duration_seconds=int(duration),
                )
            )
        except InvalidTrackUrl, KeyError, ValidationError:
            continue
    return tracks


def run() -> None:
    request = _Request.model_validate_json(sys.stdin.buffer.read(1024))
    query = SearchQuery(text=request.query).text
    tracks = search(query, request.limit)
    sys.stdout.buffer.write(orjson.dumps([track.model_dump(mode="json") for track in tracks]))


if __name__ == "__main__":
    run()
