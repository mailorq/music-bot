from typing import Any

import pytest

from music_bot.media.contracts import MAX_SOURCE_BYTES
from music_bot.media.errors import DownloadError
from music_bot.media.selection import select_download_format
from music_bot.models import Provider


def _format(codec: str, **changes: Any) -> dict[str, Any]:
    return {
        "format_id": codec,
        "acodec": codec,
        "vcodec": "none",
        "asr": 48000,
        "audio_channels": 2,
        "quality": 3,
        "language": "en",
        **changes,
    }


@pytest.mark.parametrize(
    "provider,tier", [(Provider.YOUTUBE, 3), (Provider.YOUTUBE, 3.0), (Provider.SOUNDCLOUD, 5)]
)
def test_compatible_format_with_same_advertised_tier(provider: Provider, tier: int) -> None:
    aac, opus = _format("mp4a.40.2", quality=tier), _format("opus", quality=tier)
    assert list(select_download_format({"formats": [aac, opus]}, provider=provider)) == [aac]


@pytest.mark.parametrize(
    "changes",
    [
        {"quality": 2},
        {"asr": 44100},
        {"audio_channels": 1},
        {"language": "de"},
        {"preference": -10},
        {"source_preference": -1},
        {"language_preference": -10},
        {"format_note": "preview"},
    ],
)
def test_different_tiers_or_dimensions_retain_original(changes: dict[str, Any]) -> None:
    aac, opus = _format("aac", **changes), _format("opus")
    assert list(select_download_format({"formats": [aac, opus]}, provider=Provider.YOUTUBE)) == [
        opus
    ]


@pytest.mark.parametrize(
    "provider,tier", [(Provider.BANDCAMP, 3), (Provider.YOUTUBE, 0), (Provider.SOUNDCLOUD, 0)]
)
def test_unknown_quality_mapping_retains_baseline(provider: Provider, tier: int) -> None:
    aac, opus = _format("aac", quality=tier), _format("opus", quality=tier)
    assert list(select_download_format({"formats": [aac, opus]}, provider=provider)) == [opus]


def test_unknown_dimensions_do_not_prove_equivalence() -> None:
    aac, opus = _format("aac", asr=None), _format("opus", asr=None)
    assert list(select_download_format({"formats": [aac, opus]}, provider=Provider.YOUTUBE)) == [
        opus
    ]


def test_known_oversized_original_uses_eligible_alternative() -> None:
    mp3 = _format("mp3")
    oversized = _format("flac", filesize=MAX_SOURCE_BYTES + 1)
    assert list(
        select_download_format({"formats": [mp3, oversized]}, provider=Provider.BANDCAMP)
    ) == [mp3]
    with pytest.raises(DownloadError):
        list(select_download_format({"formats": [oversized]}, provider=Provider.BANDCAMP))


def test_original_with_unknown_codec_is_not_discarded() -> None:
    original = _format("", quality=10)
    assert list(
        select_download_format(
            {"formats": [_format("opus"), original]}, provider=Provider.SOUNDCLOUD
        )
    ) == [original]
