import sys
from pathlib import Path

from music_bot.media.contracts import MediaRequest, write_prepared
from music_bot.media.download import MediaDownloader
from music_bot.media.processing import NoSizeReduction


def run() -> None:
    if len(sys.argv) != 2:
        raise ValueError("media directory is required")
    payload = sys.stdin.buffer.read(64 * 1024 + 1)
    if len(payload) > 64 * 1024:
        raise ValueError("media request is too large")
    request = MediaRequest.model_validate_json(payload)
    directory = Path(sys.argv[1])
    if not directory.is_dir() or directory.is_symlink():
        raise ValueError("media directory is invalid")
    prepared = MediaDownloader().download(request.track, directory, request.options)
    write_prepared(directory, prepared)


if __name__ == "__main__":
    try:
        run()
    except NoSizeReduction:
        raise SystemExit(4) from None
