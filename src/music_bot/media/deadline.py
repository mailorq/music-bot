import signal
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from types import FrameType

from music_bot.media.errors import DownloadError


class _MediaExpired(BaseException):
    # vendor exception handlers must not turn deadline expiry into retries or empty results
    pass


@contextmanager
def media_deadline(seconds: float = 12) -> Iterator[None]:
    if (
        not hasattr(signal, "setitimer")
        or threading.current_thread() is not threading.main_thread()
    ):
        raise DownloadError("media operation requires a posix main thread")
    if signal.getitimer(signal.ITIMER_REAL)[0]:
        raise DownloadError("media operation cannot replace an active alarm")

    def expire(signum: int, frame: FrameType | None) -> None:
        raise _MediaExpired()

    previous = signal.signal(signal.SIGALRM, expire)
    try:
        signal.setitimer(signal.ITIMER_REAL, seconds)
        try:
            yield
        except _MediaExpired:
            raise DownloadError("media operation timed out") from None
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
