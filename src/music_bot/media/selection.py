from collections.abc import Iterator
from typing import Any

from music_bot.media.contracts import MAX_SOURCE_BYTES
from music_bot.media.errors import DownloadError
from music_bot.models import Provider


def select_download_format(
    context: dict[str, Any], *, provider: Provider
) -> Iterator[dict[str, Any]]:
    formats = context.get("formats")
    if not isinstance(formats, list):
        raise DownloadError("source formats are unavailable")
    eligible = [
        item
        for item in formats
        if isinstance(item, dict)
        and item.get("acodec") != "none"
        and not item.get("has_drm")
        and not (
            isinstance(item.get("filesize"), (int, float)) and item["filesize"] > MAX_SOURCE_BYTES
        )
    ]
    audio = [item for item in eligible if item.get("vcodec") == "none"]
    choices = audio or eligible
    if not choices:
        raise DownloadError("no source fits the download limits")
    selected = choices[-1]
    codec = str(selected.get("acodec", "")).casefold()
    tier = selected.get("quality")
    comparable = type(tier) in {int, float} and (
        (provider in {Provider.YOUTUBE, Provider.YOUTUBE_MUSIC} and tier in {1, 2, 3, 4})
        or (provider is Provider.SOUNDCLOUD and tier == 5)
    )
    if (
        codec.startswith("opus")
        and comparable
        and type(selected.get("asr")) is int
        and type(selected.get("audio_channels")) is int
    ):
        compatible = [
            item
            for item in choices
            if str(item.get("acodec", "")).casefold().startswith(("mp3", "mp4a", "aac"))
            and item.get("quality") == tier
            and item.get("language") == selected.get("language")
            and item.get("audio_channels") == selected.get("audio_channels")
            and item.get("asr") == selected.get("asr")
            and item.get("source_preference") == selected.get("source_preference")
            and item.get("preference") == selected.get("preference")
            and item.get("language_preference") == selected.get("language_preference")
            and item.get("format_note") == selected.get("format_note")
        ]
        if compatible:
            selected = compatible[-1]
    yield selected
