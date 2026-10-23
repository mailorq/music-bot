import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from music_bot.media.contracts import AudioFormat, MediaOptions, OutputMode
from music_bot.media.errors import DownloadError
from music_bot.media.pictures import Pictures, prepare_pictures
from music_bot.media.probe import probe_audio
from music_bot.media.processing import MediaProcessor
from music_bot.models import CatalogMetadata, Provider, Track

pytestmark = pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="native posix runtime is required",
)


def _run(*arguments: str) -> bytes:
    return subprocess.run(arguments, check=True, capture_output=True, timeout=60).stdout


def _track(duration: int = 30) -> Track:
    return Track(
        provider=Provider.SPOTIFY,
        provider_id="11dFghVXANMlKmJXsNCbNl",
        title="Catalog song",
        artist="Artist",
        url="https://open.spotify.com/track/11dFghVXANMlKmJXsNCbNl",
        duration_seconds=duration,
        isrc="USABC2000001",
        metadata=CatalogMetadata(
            artists=("Artist", "Guest"),
            album="Catalog album",
            album_artists=("Various Artists",),
            release_date="2020-02-29",
            track_number=2,
            track_count=12,
            disc_number=1,
            disc_count=2,
            explicit=True,
        ),
    )


def _source(path: Path, codec: str, duration: int = 30, *extra: str) -> None:
    _run(
        "ffmpeg",
        "-v",
        "error",
        "-nostdin",
        "-f",
        "lavfi",
        "-i",
        f"aevalsrc=sin(440*2*PI*t)*0.12+sin(997*2*PI*t)*0.001:d={duration}:s=48000",
        "-metadata",
        "album=Foreign album",
        "-metadata",
        "comment=Foreign comment",
        "-c:a",
        codec,
        "-threads",
        "1",
        *extra,
        str(path),
    )


def _hash(path: Path) -> bytes:
    return _run(
        "ffmpeg",
        "-v",
        "error",
        "-nostdin",
        "-threads",
        "1",
        "-i",
        str(path),
        "-map",
        "0:a:0",
        "-c:a",
        "pcm_s32le",
        "-f",
        "hash",
        "-hash",
        "sha256",
        "-",
    )


@pytest.mark.parametrize(
    "codec,extension,format,depth",
    [
        ("libmp3lame", "mp3", AudioFormat.MP3, None),
        ("aac", "aac", AudioFormat.M4A, None),
        ("flac", "flac", AudioFormat.FLAC, 24),
        ("flac", "flac", AudioFormat.FLAC, 32),
        ("pcm_s16le", "wav", AudioFormat.FLAC, 16),
        ("pcm_s24le", "wav", AudioFormat.FLAC, 24),
        ("alac", "m4a", AudioFormat.FLAC, 24),
    ],
)
def test_native_auto_preserves_samples_and_catalog_metadata(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    codec: str,
    extension: str,
    format: AudioFormat,
    depth: int | None,
) -> None:
    source = tmp_path / f"source.{extension}"
    extra = (
        ("-sample_fmt", "s32", "-bits_per_raw_sample", str(depth), "-strict", "-2")
        if codec == "flac"
        else ("-sample_fmt", "s32")
        if codec == "alac"
        else ()
    )
    _source(source, codec, 30, *extra)
    image = tmp_path / "raw.png"
    _run(
        "ffmpeg",
        "-v",
        "error",
        "-f",
        "lavfi",
        "-i",
        "color=c=red:s=640x640",
        "-frames:v",
        "1",
        "-threads",
        "1",
        "-filter_threads",
        "1",
        str(image),
    )
    monkeypatch.setattr("music_bot.media.pictures.fetch_artwork", lambda *_: image)
    pictures = prepare_pictures("fixture", tmp_path, "ffmpeg", "ffprobe")
    assert pictures.embedded and pictures.thumbnail
    prepared = MediaProcessor().prepare(
        source,
        tmp_path,
        _track(),
        MediaOptions(mode=OutputMode.AUTO, policy_version=1, flac_enabled=True),
        pictures,
    )
    output = tmp_path / prepared.filename
    assert prepared.format is format and prepared.bit_depth == depth
    assert prepared.artwork_bytes and prepared.thumbnail_bytes
    assert _hash(source) == _hash(output)
    info = json.loads(
        _run(
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format_tags:stream=codec_type:stream_disposition=attached_pic",
            "-of",
            "json",
            str(output),
        )
    )
    tags = {key.casefold(): value for key, value in info["format"]["tags"].items()}
    for key, value in {
        "title": "Catalog song",
        "artist": "Artist; Guest",
        "album": "Catalog album",
        "album_artist": "Various Artists",
        "release_date": "2020-02-29",
        "track": "2/12",
        "disc": "1/2",
        "isrc": "USABC2000001",
        "explicit": "1",
        "source_url": _track().url,
    }.items():
        assert tags[key] == value
    assert "comment" not in tags
    assert any(
        s["disposition"]["attached_pic"] for s in info["streams"] if s["codec_type"] == "video"
    )
    assert 30 <= probe_audio(output).duration <= 30.3


def test_actual_source_duration_is_not_hidden_by_trimming(tmp_path: Path) -> None:
    source = tmp_path / "source.flac"
    _source(source, "flac", 1201)
    with pytest.raises(DownloadError, match="duration"):
        MediaProcessor().prepare(source, tmp_path, _track(1200), MediaOptions(), Pictures())
    assert not (tmp_path / "track.mp3").exists()


def test_truncated_mp3_copy_is_rejected(tmp_path: Path) -> None:
    source = tmp_path / "source.mp3"
    _source(source, "libmp3lame")
    with source.open("r+b") as audio:
        audio.truncate(source.stat().st_size // 2)
    with pytest.raises(DownloadError):
        MediaProcessor().prepare(
            source,
            tmp_path,
            _track(),
            MediaOptions(mode=OutputMode.AUTO, policy_version=1),
            Pictures(),
        )


def test_flac_truncated_at_frame_boundary_is_rejected(tmp_path: Path) -> None:
    source = tmp_path / "source.flac"
    _source(source, "flac")
    packets = json.loads(
        _run(
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "a:0",
            "-show_packets",
            "-show_entries",
            "packet=pos,size",
            "-of",
            "json",
            str(source),
        )
    )["packets"]
    with source.open("r+b") as audio:
        audio.truncate(int(packets[-1]["pos"]))
    assert probe_audio(source).duration == 30
    with pytest.raises(DownloadError, match="sample count"):
        MediaProcessor().prepare(
            source,
            tmp_path,
            _track(),
            MediaOptions(mode=OutputMode.AUTO, policy_version=1, flac_enabled=True),
            Pictures(),
        )


def test_unusual_lossless_sample_rate_has_supported_mp3_fallback(tmp_path: Path) -> None:
    source = tmp_path / "source.wav"
    _source(source, "pcm_s24le", 30, "-ar", "44101")
    prepared = MediaProcessor().prepare(
        source, tmp_path, _track(), MediaOptions(mode=OutputMode.AUTO, policy_version=1), Pictures()
    )
    assert prepared.format is AudioFormat.MP3 and prepared.sample_rate == 44100


def test_alac_duration_uses_audio_stream_precision(tmp_path: Path) -> None:
    source = tmp_path / "source.m4a"
    _source(source, "alac", 31, "-af", "atrim=end_sample=1440001", "-sample_fmt", "s32")
    result = MediaProcessor().prepare(
        source,
        tmp_path,
        _track(),
        MediaOptions(mode=OutputMode.AUTO, policy_version=1, flac_enabled=True),
        Pictures(),
    )
    assert result.format is AudioFormat.FLAC
    assert result.duration_seconds == pytest.approx(1440001 / 48000, abs=0.000002)
    assert _hash(source) == _hash(tmp_path / result.filename)


def test_bad_picture_does_not_drop_or_truncate_audio(tmp_path: Path) -> None:
    source = tmp_path / "source.mp3"
    _source(source, "libmp3lame")
    picture = tmp_path / "bad.jpg"
    picture.write_bytes(b"invalid picture")
    result = MediaProcessor().prepare(
        source,
        tmp_path,
        _track(),
        MediaOptions(mode=OutputMode.AUTO, policy_version=1),
        Pictures(picture),
    )
    assert result.artwork_bytes == 0 and _hash(source) == _hash(tmp_path / result.filename)


def test_mp3_truncated_at_frame_boundary_keeps_header_but_is_rejected(tmp_path: Path) -> None:
    source = tmp_path / "source.mp3"
    _source(source, "libmp3lame", 60)
    packets = json.loads(
        _run(
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "a:0",
            "-show_packets",
            "-show_entries",
            "packet=pos",
            "-of",
            "json",
            str(source),
        )
    )["packets"]
    with source.open("r+b") as audio:
        audio.truncate(int(packets[-40]["pos"]))
    assert probe_audio(source).duration >= 60
    with pytest.raises(DownloadError, match="sample count"):
        MediaProcessor().prepare(
            source,
            tmp_path,
            _track(60),
            MediaOptions(mode=OutputMode.AUTO, policy_version=1),
            Pictures(),
        )


def test_media_entrypoint_writes_verified_manifest(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import io

    from music_bot.media import download, job
    from music_bot.media.contracts import MediaRequest, read_prepared

    source = tmp_path / "source.mp3"
    _source(source, "libmp3lame")
    track = Track(
        provider=Provider.YOUTUBE,
        provider_id="abcdefghijk",
        title="Song",
        artist="Artist",
        url="https://www.youtube.com/watch?v=abcdefghijk",
        duration_seconds=30,
        direct=True,
    )

    class Extractor:
        def __init__(self, options: object) -> None:
            pass

        def __enter__(self) -> Extractor:
            return self

        def __exit__(self, *args: object) -> None:
            pass

        def extract_info(self, url: str, download: bool) -> dict[str, object]:
            return {"webpage_url": url, "duration": 30}

        def prepare_filename(self, info: object) -> str:
            return str(source)

    options = MediaOptions(mode=OutputMode.AUTO, policy_version=1)
    payload = MediaRequest(track=track, options=options).model_dump_json().encode()
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(payload)))
    monkeypatch.setattr(sys, "argv", ["job", str(tmp_path)])
    monkeypatch.setattr(download, "YoutubeDL", Extractor)
    job.run()
    prepared = read_prepared(tmp_path)
    assert prepared.mode is OutputMode.AUTO and prepared.processing == "copy"
    assert _hash(source) == _hash(tmp_path / prepared.filename)


def test_compact_result_requires_measured_reduction(tmp_path: Path) -> None:
    from music_bot.media.processing import NoSizeReduction

    source = tmp_path / "source.mp3"
    _source(source, "libmp3lame", 30, "-b:a", "320k")
    options = MediaOptions(
        mode=OutputMode.COMPACT, policy_version=1, compact_reference_bytes=500000
    )
    with pytest.raises(NoSizeReduction):
        MediaProcessor().prepare(source, tmp_path, _track(), options, Pictures())
    assert not (tmp_path / "track.mp3").exists()
