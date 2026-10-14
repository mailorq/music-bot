import logging
import signal
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from types import FrameType
from typing import cast

from celery import Celery
from celery.beat import PersistentScheduler
from kombu import Connection

logger = logging.getLogger(__name__)
PUBLICATION_TIMEOUT_SECONDS = 5


class _PublicationExpired(OSError):
    # connect cleanup handles os errors while publish preflight swallows socket timeouts
    pass


@contextmanager
def publication_deadline(seconds: float = PUBLICATION_TIMEOUT_SECONDS) -> Iterator[None]:
    if (
        not hasattr(signal, "setitimer")
        or threading.current_thread() is not threading.main_thread()
    ):
        raise RuntimeError("broker publication requires a posix main thread")
    if signal.getitimer(signal.ITIMER_REAL)[0]:
        raise RuntimeError("broker publication cannot replace an active alarm")
    expired = False

    def expire(signum: int, frame: FrameType | None) -> None:
        nonlocal expired
        expired = True
        raise _PublicationExpired("broker publication exceeded its deadline")

    previous = signal.signal(signal.SIGALRM, expire)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
        # the scheduler may log and swallow a publication exception
        if expired:
            raise TimeoutError("broker publication exceeded its deadline")


@contextmanager
def publisher_connection(app: Celery) -> Iterator[Connection]:
    connection = app.connection_for_write()
    try:
        with publication_deadline():
            yield connection
    finally:
        connection.collect()


class BoundedScheduler(PersistentScheduler):  # type: ignore[misc]
    def tick(self) -> float:
        try:
            with publication_deadline():
                return cast(float, super().tick())
        except TimeoutError:
            self.connection.collect()
            self.__dict__.pop("producer", None)
            self._heap = None
            logger.warning("broker scheduling timed out")
            return 1.0
