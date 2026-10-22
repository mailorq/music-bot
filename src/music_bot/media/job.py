import sys
from pathlib import Path

from music_bot.media.download import Mp3Downloader
from music_bot.models import Track


def run() -> None:
    if len(sys.argv) != 2:
        raise ValueError("media directory is required")
    payload = sys.stdin.buffer.read(64 * 1024 + 1)
    if len(payload) > 64 * 1024:
        raise ValueError("media request is too large")
    track = Track.model_validate_json(payload)
    directory = Path(sys.argv[1])
    if not directory.is_dir() or directory.is_symlink():
        raise ValueError("media directory is invalid")
    Mp3Downloader().download(track, directory)


if __name__ == "__main__":
    run()
