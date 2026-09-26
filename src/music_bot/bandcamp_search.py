import math
import sys
from typing import Any
from urllib.parse import urlparse

import httpx
import orjson
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from yt_dlp import YoutubeDL
from yt_dlp.utils import DownloadError as YtDlpDownloadError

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
    with httpx.Client(timeout=2, follow_redirects=False) as client:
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
            url = urlparse(parsed.item_url_path)
            if (
                parsed.type != "t"
                or url.scheme != "https"
                or url.hostname is None
                or not url.hostname.endswith(".bandcamp.com")
                or not url.path.startswith("/track/")
                or url.port is not None
                or url.username is not None
                or url.password is not None
            ):
                continue
            options = {"quiet": True, "no_warnings": True, "socket_timeout": 2, "retries": 0}
            with YoutubeDL(options) as ydl:
                info = ydl.extract_info(parsed.item_url_path, download=False)
            if not isinstance(info, dict):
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
                    url=parsed.item_url_path,
                    artwork_url=parsed.img,
                    duration_seconds=int(duration),
                )
            )
        except ValidationError, YtDlpDownloadError, OSError, ValueError:
            continue
    return tracks


def run() -> None:
    request = _Request.model_validate_json(sys.stdin.buffer.read(1024))
    query = SearchQuery(text=request.query).text
    tracks = search(query, request.limit)
    sys.stdout.buffer.write(orjson.dumps([track.model_dump(mode="json") for track in tracks]))


if __name__ == "__main__":
    run()
