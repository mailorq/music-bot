import json
import os
from pathlib import Path

import pytest
from pydantic import ValidationError

from music_bot.media.contracts import (
    MAX_OUTPUT_BYTES,
    AudioFormat,
    MediaOptions,
    OutputMode,
    PreparedMedia,
    open_regular,
    read_prepared,
    useful_reduction,
    write_prepared,
)
from music_bot.media.errors import DownloadError


def prepared(**changes: object) -> PreparedMedia:
    return PreparedMedia.model_validate(
        {
            "format": AudioFormat.MP3,
            "codec": "mp3",
            "duration_seconds": 180.0,
            "sample_rate": 44100,
            "channels": 2,
            "size_bytes": 20,
            "processing": "copy",
            "reason": "preserved",
            "mode": OutputMode.AUTO,
            **changes,
        }
    )


@pytest.mark.parametrize(
    "fields",
    [
        {"mode": OutputMode.AUTO},
        {"policy_version": 1},
        {"mode": OutputMode.COMPACT, "policy_version": 1},
        {"compact_reference_bytes": 100},
        {"flac_enabled": True},
        {"mode": OutputMode.AUTO, "policy_version": True},
        {"policy_version": False},
        {"mode": OutputMode.AUTO, "policy_version": 1.0},
    ],
)
def test_invalid_policy_combinations(fields: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        MediaOptions.model_validate(fields)


def test_legacy_and_current_options_roundtrip() -> None:
    assert MediaOptions().mode is OutputMode.LEGACY_MP3
    auto = MediaOptions(mode=OutputMode.AUTO, policy_version=1, flac_enabled=True)
    assert MediaOptions.model_validate_json(auto.model_dump_json()) == auto
    compact = MediaOptions(
        mode=OutputMode.COMPACT, policy_version=1, compact_reference_bytes=MAX_OUTPUT_BYTES
    )
    assert not compact.flac_enabled


@pytest.mark.parametrize(
    "fields",
    [
        {"size_bytes": MAX_OUTPUT_BYTES + 1},
        {"duration_seconds": float("nan")},
        {"duration_seconds": float("inf")},
        {"sample_rate": True},
        {"channels": 999},
        {"filename": "../../secret"},
        {"format": AudioFormat.M4A},
        {"format": AudioFormat.FLAC, "codec": "flac"},
        {"bit_depth": 24},
        {"processing": "lossless"},
        {"version": True},
        {"version": 1.0},
        {"sample_rate": 192000},
        {"duration_seconds": 1200.1},
        {"format": AudioFormat.FLAC, "codec": "flac", "bit_depth": 24.0},
        {"format": AudioFormat.M4A, "codec": "aac", "duration_seconds": 1200.001},
        {"format": AudioFormat.M4A, "codec": "aac", "mode": OutputMode.COMPACT},
    ],
)
def test_manifest_rejects_untrusted_fields(fields: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        prepared(**fields)


def test_manifest_checks_actual_file_size(tmp_path: Path) -> None:
    result = prepared()
    (tmp_path / result.filename).write_bytes(b"a" * result.size_bytes)
    write_prepared(tmp_path, result)
    assert read_prepared(tmp_path) == result
    (tmp_path / result.filename).write_bytes(b"a")
    with pytest.raises(DownloadError, match="artifact"):
        read_prepared(tmp_path)


@pytest.mark.parametrize("body", [b"x" * 8193, b"{", b'{"version":999}'])
def test_bad_or_oversized_manifest(tmp_path: Path, body: bytes) -> None:
    (tmp_path / "prepared.json").write_bytes(body)
    with pytest.raises((DownloadError, ValidationError)):
        read_prepared(tmp_path)


def test_nonregular_artifact_rejected(tmp_path: Path) -> None:
    with pytest.raises((DownloadError, OSError)), open_regular(tmp_path):
        pytest.fail("directories cannot be media")


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="posix fifo required")
def test_fifo_does_not_block(tmp_path: Path) -> None:
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    with pytest.raises(DownloadError), open_regular(fifo):
        pytest.fail("fifo cannot be media")


def test_smaller_file_requires_useful_actual_savings() -> None:
    assert useful_reduction(1_000_000, 2_000_000)
    assert not useful_reduction(1_900_000, 2_000_000)
    assert not useful_reduction(1000, 2000)
    assert not prepared(size_bytes=1_000_000).smaller_available
    assert prepared(size_bytes=8_000_000).smaller_available
    fields = json.loads(prepared().model_dump_json())
    assert "filename" not in fields and "mime_type" not in fields
