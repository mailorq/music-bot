import math
import sys
from typing import Any

import httpx
import orjson
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from yt_dlp import YoutubeDL
from yt_dlp.utils import DownloadError as YtDlpDownloadError

from music_bot.catalog.url_parser import InvalidTrackUrl, parse_direct_track_url
from music_bot.models import Provider, SearchQuery, Track


class _Request(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    query: str
    limit: int = Field(ge=1, le=3)


class _Payload(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")


class _Item(_Payload):
    type: str
    id: int
    name: str
    band_name: str
    item_url_path: str
    img: str | None = None


class _Auto(_Payload):
    results: list[dict[str, Any]]


class _Response(_Payload):
    auto: _Auto


def search(query: str, limit: int) -> list[Track]:
    with httpx.Client(timeout=2, follow_redirects=False, trust_env=False) as client:
        response = client.post(
            "https://bandcamp.com/api/bcsearch_public_api/1/autocomplete_elastic",
            json={"search_text": query, "search_filter": "t", "full_page": False},
        )
        response.raise_for_status()
        payload = _Response.model_validate(response.json())
    tracks: list[Track] = []
    for item in payload.auto.results[:limit]:
        try:
            parsed = _Item.model_validate(item)
            if parsed.type != "t":
                continue
            direct = parse_direct_track_url(parsed.item_url_path)
            if direct.provider is not Provider.BANDCAMP:
                continue
            options = {
                "quiet": True,
                "no_warnings": True,
                "socket_timeout": 2,
                "retries": 0,
                "proxy": "",
            }
            with YoutubeDL(options) as ydl:
                info = ydl.extract_info(direct.clean_url, download=False)
            if not isinstance(info, dict) or info.get("extractor_key") != "Bandcamp":
                continue
            source_url = info.get("webpage_url")
            if not isinstance(source_url, str):
                continue
            source = parse_direct_track_url(source_url)
            if source != direct:
                continue
            duration = info.get("duration")
            if (
                isinstance(duration, bool)
                or not isinstance(duration, (int, float))
                or not math.isfinite(duration)
                or not 30 <= duration <= 1200
            ):
                continue
            tracks.append(
                Track(
                    provider=Provider.BANDCAMP,
                    provider_id=str(parsed.id),
                    title=parsed.name,
                    artist=parsed.band_name,
                    url=direct.clean_url,
                    artwork_url=parsed.img,
                    duration_seconds=int(duration),
                )
            )
        except InvalidTrackUrl, ValidationError, YtDlpDownloadError, OSError, ValueError:
            continue
    return tracks


def run() -> None:
    request = _Request.model_validate_json(sys.stdin.buffer.read(1024))
    query = SearchQuery(text=request.query).text
    tracks = search(query, request.limit)
    sys.stdout.buffer.write(orjson.dumps([track.model_dump(mode="json") for track in tracks]))


if __name__ == "__main__":
    run()
