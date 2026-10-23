from pathlib import Path

from music_bot.media.errors import DownloadError
from music_bot.models import Track


def metadata_values(track: Track) -> dict[str, str]:
    tags = {"title": track.title, "artist": track.artist, "source_url": track.url}
    if track.isrc:
        tags["ISRC"] = track.isrc
    metadata = track.metadata
    if metadata is not None:
        if metadata.artists:
            tags["artist"] = "; ".join(metadata.artists)
        if metadata.album:
            tags["album"] = metadata.album
        if metadata.album_artists:
            tags["album_artist"] = "; ".join(metadata.album_artists)
        if metadata.release_date:
            tags["date"] = metadata.release_date
            # id3v2.3 date frames cannot represent every partial catalog date
            tags["release_date"] = metadata.release_date
        for key, number, count in (
            ("track", metadata.track_number, metadata.track_count),
            ("disc", metadata.disc_number, metadata.disc_count),
        ):
            if number is not None:
                tags[key] = f"{number}/{count}" if count else str(number)
        if metadata.explicit is not None:
            tags["explicit"] = "1" if metadata.explicit else "0"
    return tags


def metadata_arguments(track: Track) -> list[str]:
    return [
        "-map_metadata",
        "-1",
        "-map_metadata:s:a",
        "-1",
        "-map_chapters",
        "-1",
        *[
            arg
            for key, value in metadata_values(track).items()
            for arg in ("-metadata", f"{key}={value}")
        ],
    ]


def write_m4a_tags(path: Path, track: Track) -> None:
    from mutagen import MutagenError
    from mutagen.mp4 import MP4, MP4FreeForm

    try:
        with path.open("r+b") as source:
            audio = MP4(source)  # type: ignore[no-untyped-call]
            if audio.tags is None:
                raise ValueError("m4a tags are missing")
            for key, value in metadata_values(track).items():
                audio.tags[f"----:com.apple.iTunes:{key}"] = [MP4FreeForm(value.encode())]
            audio.save(source)
    except (MutagenError, OSError, ValueError) as error:
        raise DownloadError("m4a metadata preparation failed") from error
