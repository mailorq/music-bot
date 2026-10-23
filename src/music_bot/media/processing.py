import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from music_bot.media.artwork import image_input_arguments
from music_bot.media.contracts import (
    MAX_OUTPUT_BYTES,
    MP3_SAMPLE_RATES,
    AudioFormat,
    MediaOptions,
    OutputMode,
    PreparedMedia,
    useful_reduction,
)
from music_bot.media.errors import DownloadError
from music_bot.media.pictures import Pictures
from music_bot.media.probe import AudioProbe, probe_audio, valid_duration, verify_decode
from music_bot.media.tags import metadata_arguments, write_m4a_tags
from music_bot.models import Track


class UnsupportedAudioProfile(DownloadError):
    pass


class NoSizeReduction(DownloadError):
    pass


@dataclass(frozen=True, slots=True)
class ProcessingPlan:
    format: AudioFormat
    processing: Literal["copy", "lossless", "transcoded"]
    reason: Literal["preserved", "compatibility", "size", "compact", "legacy"]
    bitrate: int | None = None


def processing_plan(source: AudioProbe, options: MediaOptions) -> ProcessingPlan:
    if options.mode is OutputMode.LEGACY_MP3:
        return ProcessingPlan(AudioFormat.MP3, "transcoded", "legacy", 192)
    if options.mode is OutputMode.COMPACT:
        return ProcessingPlan(AudioFormat.MP3, "transcoded", "compact", 128)
    if source.codec == "mp3" and source.channels <= 2 and source.sample_rate in MP3_SAMPLE_RATES:
        return ProcessingPlan(AudioFormat.MP3, "copy", "preserved")
    if (
        source.codec == "aac"
        and source.profile == "LC"
        and source.channels <= 2
        and source.sample_rate <= 96000
    ):
        return ProcessingPlan(AudioFormat.M4A, "copy", "preserved")
    if source.codec == "flac" and source.bit_depth in {16, 24, 32}:
        if options.flac_enabled:
            return ProcessingPlan(AudioFormat.FLAC, "copy", "preserved")
        return ProcessingPlan(AudioFormat.MP3, "transcoded", "compatibility", 320)
    if source.codec in {
        "pcm_s16le",
        "pcm_s16be",
        "pcm_s24le",
        "pcm_s24be",
        "alac",
    } and source.bit_depth in {16, 24}:
        if options.flac_enabled:
            return ProcessingPlan(AudioFormat.FLAC, "lossless", "preserved")
        return ProcessingPlan(AudioFormat.MP3, "transcoded", "compatibility", 320)
    if source.codec in {"mp3", "aac", "opus", "vorbis", "mp2", "ac3"}:
        return ProcessingPlan(AudioFormat.MP3, "transcoded", "compatibility", 320)
    raise UnsupportedAudioProfile("source audio profile is not supported")


class MediaProcessor:
    def __init__(self, ffmpeg: str = "ffmpeg", ffprobe: str = "ffprobe") -> None:
        self.ffmpeg = ffmpeg
        self.ffprobe = ffprobe

    def prepare(
        self, source: Path, directory: Path, track: Track, options: MediaOptions, pictures: Pictures
    ) -> PreparedMedia:
        actual = probe_audio(source, self.ffprobe)
        decoded_duration = verify_decode(source, self.ffmpeg)
        header_tolerance = (
            max(0.000002, 1 / actual.sample_rate)
            if actual.codec in {"flac", "alac"}
            else 2 * 1152 / actual.sample_rate
        )
        if actual.container != "aac" and abs(decoded_duration - actual.duration) > header_tolerance:
            raise DownloadError("source sample count differs from header")
        actual = actual.model_copy(update={"duration": decoded_duration})
        if not valid_duration(actual, encoded=True) or abs(
            actual.duration - track.duration_seconds
        ) > max(5, track.duration_seconds * 0.02):
            raise DownloadError("actual source duration differs from track")
        plan = processing_plan(actual, options)
        current = pictures.embedded
        while True:
            output = directory / f"track.{plan.format.value}"
            output.unlink(missing_ok=True)
            try:
                self.convert(source, output, track, actual, plan, current)
            except (OSError, subprocess.SubprocessError) as error:
                if current is None:
                    raise DownloadError("audio preparation failed") from error
                current = None
                output.unlink(missing_ok=True)
                try:
                    self.convert(source, output, track, actual, plan, None)
                except (OSError, subprocess.SubprocessError) as retry_error:
                    raise DownloadError("audio preparation failed") from retry_error
            if plan.format is AudioFormat.M4A:
                write_m4a_tags(output, track)
            size = output.stat().st_size
            if size == 0:
                raise DownloadError("prepared audio is empty")
            if 0 < size <= MAX_OUTPUT_BYTES:
                break
            output.unlink(missing_ok=True)
            if current is not None and size - current.stat().st_size <= MAX_OUTPUT_BYTES:
                current = pictures.thumbnail if current != pictures.thumbnail else None
            elif plan.format is AudioFormat.FLAC:
                plan = ProcessingPlan(AudioFormat.MP3, "transcoded", "size", 320)
            elif current is not None:
                current = pictures.thumbnail if current != pictures.thumbnail else None
            elif plan.format is not AudioFormat.MP3 or plan.bitrate is None:
                plan = ProcessingPlan(AudioFormat.MP3, "transcoded", "size", 320)
            elif plan.bitrate == 320:
                plan = ProcessingPlan(AudioFormat.MP3, "transcoded", "size", 256)
            else:
                raise DownloadError("audio exceeds telegram size limit")
        verified = probe_audio(output, self.ffprobe)
        codecs: dict[AudioFormat, Literal["mp3", "aac", "flac"]] = {
            AudioFormat.MP3: "mp3",
            AudioFormat.M4A: "aac",
            AudioFormat.FLAC: "flac",
        }
        expected_codec = codecs[plan.format]
        if (
            verified.codec != expected_codec
            or not valid_duration(verified, encoded=True)
            or abs(verified.duration - actual.duration) > max(0.3, 2 * 1152 / actual.sample_rate)
        ):
            raise DownloadError("prepared audio is incomplete")
        if plan.processing in {"copy", "lossless"} and (
            verified.sample_rate != actual.sample_rate
            or verified.channels != actual.channels
            or (plan.format is AudioFormat.FLAC and verified.bit_depth != actual.bit_depth)
        ):
            raise DownloadError("preserved audio profile changed")
        decoded_output = verify_decode(output, self.ffmpeg)
        tolerance = (
            max(0.000002, 1 / actual.sample_rate)
            if plan.processing in {"copy", "lossless"}
            else 2 * 1152 / verified.sample_rate
        )
        if abs(decoded_output - decoded_duration) > tolerance:
            raise DownloadError("prepared audio sample count changed")
        if (
            options.mode is OutputMode.COMPACT
            and options.compact_reference_bytes is not None
            and not useful_reduction(size, options.compact_reference_bytes)
        ):
            output.unlink(missing_ok=True)
            raise NoSizeReduction("original audio is already compact")
        return PreparedMedia(
            format=plan.format,
            codec=expected_codec,
            duration_seconds=decoded_output,
            sample_rate=verified.sample_rate,
            channels=verified.channels,
            bit_depth=verified.bit_depth if plan.format is AudioFormat.FLAC else None,
            size_bytes=size,
            processing=plan.processing,
            reason=plan.reason,
            mode=options.mode,
            artwork_bytes=current.stat().st_size if current else 0,
            thumbnail_bytes=pictures.thumbnail.stat().st_size if pictures.thumbnail else 0,
        )

    def convert(
        self,
        source: Path,
        output: Path,
        track: Track,
        probe: AudioProbe,
        plan: ProcessingPlan,
        picture: Path | None,
    ) -> None:
        command = [
            self.ffmpeg,
            "-hide_banner",
            "-v",
            "error",
            "-nostdin",
            "-y",
            "-xerror",
            "-err_detect",
            "explode",
            "-threads",
            "1",
            "-protocol_whitelist",
            "file,pipe",
            "-i",
            str(source),
        ]
        if picture is not None:
            command.extend(image_input_arguments(picture))
        command.extend(["-map", "0:a:0"])
        if picture is not None:
            command.extend(["-map", "1:v:0", "-c:v", "copy", "-disposition:v:0", "attached_pic"])
        if plan.processing == "copy":
            command.extend(["-c:a", "copy"])
        elif plan.processing == "lossless":
            command.extend(
                [
                    "-c:a",
                    "flac",
                    "-compression_level",
                    "5",
                    "-sample_fmt",
                    "s16" if probe.bit_depth == 16 else "s32",
                    "-bits_per_raw_sample",
                    str(probe.bit_depth),
                    "-threads:a",
                    "1",
                ]
            )
        else:
            rate = max(rate for rate in MP3_SAMPLE_RATES if rate <= probe.sample_rate)
            command.extend(
                [
                    "-c:a",
                    "libmp3lame",
                    "-b:a",
                    f"{plan.bitrate}k",
                    "-threads:a",
                    "2",
                    "-ar",
                    str(rate),
                    "-ac",
                    str(min(probe.channels, 2)),
                ]
            )
        command.extend(metadata_arguments(track))
        if plan.format is AudioFormat.MP3:
            command.extend(["-id3v2_version", "3", "-f", "mp3"])
        elif plan.format is AudioFormat.M4A:
            command.extend(["-movflags", "+faststart", "-f", "ipod"])
        else:
            command.extend(["-f", "flac"])
        command.append(str(output))
        subprocess.run(
            command, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=240
        )
