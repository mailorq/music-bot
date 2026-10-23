import subprocess
from pathlib import Path

import pytest

from music_bot.media import processing
from music_bot.media.contracts import AudioFormat, MediaOptions, OutputMode
from music_bot.media.probe import AudioProbe


def _probe(codec: str, **changes: object) -> AudioProbe:
    return AudioProbe.model_validate(
        {
            "codec": codec,
            "container": "fixture",
            "duration": 30.0,
            "sample_rate": 48000,
            "channels": 2,
            "sample_fmt": "s16",
            **changes,
        }
    )


@pytest.mark.parametrize(
    "codec,changes,format,kind",
    [
        ("mp3", {}, AudioFormat.MP3, "copy"),
        ("aac", {"profile": "LC"}, AudioFormat.M4A, "copy"),
        ("aac", {"profile": "HE-AAC"}, AudioFormat.MP3, "transcoded"),
        ("opus", {}, AudioFormat.MP3, "transcoded"),
        ("flac", {"bit_depth": 24}, AudioFormat.FLAC, "copy"),
        ("pcm_s24le", {"bit_depth": 24}, AudioFormat.FLAC, "lossless"),
        ("alac", {"bit_depth": 16}, AudioFormat.FLAC, "lossless"),
    ],
)
def test_auto_plan_uses_actual_codec(
    codec: str, changes: dict[str, object], format: AudioFormat, kind: str
) -> None:
    result = processing.processing_plan(
        _probe(codec, **changes),
        MediaOptions(mode=OutputMode.AUTO, policy_version=1, flac_enabled=True),
    )
    assert (result.format, result.processing) == (format, kind)


@pytest.mark.parametrize("codec", ["pcm_s32le", "pcm_f32le", "pcm_f64le", "unknown"])
def test_unsupported_auto_profiles_are_explicit(codec: str) -> None:
    with pytest.raises(processing.UnsupportedAudioProfile):
        processing.processing_plan(
            _probe(codec, bit_depth=32), MediaOptions(mode=OutputMode.AUTO, policy_version=1)
        )


def test_flac_gate_and_explicit_profiles() -> None:
    source = _probe("flac", bit_depth=24)
    assert (
        processing.processing_plan(
            source, MediaOptions(mode=OutputMode.AUTO, policy_version=1)
        ).bitrate
        == 320
    )
    assert processing.processing_plan(source, MediaOptions()).bitrate == 192
    compact = MediaOptions(
        mode=OutputMode.COMPACT, policy_version=1, compact_reference_bytes=1000000
    )
    assert processing.processing_plan(source, compact).bitrate == 128


def test_commands_never_silently_truncate_audio(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from music_bot.models import Provider, Track

    calls: list[list[str]] = []
    monkeypatch.setattr(processing.subprocess, "run", lambda command, **_: calls.append(command))
    track = Track(
        provider=Provider.YOUTUBE,
        provider_id="abcdefghijk",
        title="Song",
        artist="Artist",
        url="https://www.youtube.com/watch?v=abcdefghijk",
        duration_seconds=30,
    )
    processing.MediaProcessor().convert(
        tmp_path / "source",
        tmp_path / "track.mp3",
        track,
        _probe("opus"),
        processing.ProcessingPlan(AudioFormat.MP3, "transcoded", "compatibility", 320),
        None,
    )
    assert "-t" not in calls[0] and "-fs" not in calls[0] and "-frames:v" not in calls[0]


@pytest.mark.parametrize(
    "failure",
    [subprocess.CalledProcessError(1, "ffmpeg"), subprocess.TimeoutExpired("ffmpeg", 240)],
)
def test_picture_failure_retries_audio_without_picture(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, failure: Exception
) -> None:
    from music_bot.media.pictures import Pictures
    from music_bot.models import Provider, Track

    source = tmp_path / "source.mp3"
    source.write_bytes(b"source")
    picture = tmp_path / "picture.jpg"
    picture.write_bytes(b"picture")
    monkeypatch.setattr(processing, "probe_audio", lambda *_: _probe("mp3"))
    monkeypatch.setattr(processing, "verify_decode", lambda *_: 30.0)
    calls: list[Path | None] = []

    def convert(
        self: object,
        source: Path,
        output: Path,
        track: object,
        probe: object,
        plan: object,
        image: Path | None,
    ) -> None:
        calls.append(image)
        if image is not None:
            raise failure
        output.write_bytes(b"audio")

    monkeypatch.setattr(processing.MediaProcessor, "convert", convert)
    track = Track(
        provider=Provider.YOUTUBE,
        provider_id="abcdefghijk",
        title="Song",
        artist="Artist",
        url="https://www.youtube.com/watch?v=abcdefghijk",
        duration_seconds=30,
    )
    prepared = processing.MediaProcessor().prepare(
        source,
        tmp_path,
        track,
        MediaOptions(mode=OutputMode.AUTO, policy_version=1),
        Pictures(picture),
    )
    assert calls == [picture, None] and prepared.artwork_bytes == 0
