from music_bot.models import Track


def metadata_arguments(track: Track) -> list[str]:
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
    return [
        "-map_metadata",
        "-1",
        "-map_metadata:s:a",
        "-1",
        "-map_chapters",
        "-1",
        *[arg for key, value in tags.items() for arg in ("-metadata", f"{key}={value}")],
    ]
