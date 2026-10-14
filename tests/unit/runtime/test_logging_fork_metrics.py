import io
import logging
import os
import select
import signal

import pytest

from music_bot.runtime import logging as logging_config
from music_bot.runtime.logging import configure_logging, shutdown_logging
from music_bot.runtime.metrics import LOG_DROPPED, LOG_SINK_ERRORS


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires linux fork")
def test_child_errors_skip_inherited_metric_mutexes() -> None:
    assert shutdown_logging()
    read_fd, write_fd = os.pipe()
    drop_lock = LOG_DROPPED._lock
    sink_lock = LOG_SINK_ERRORS.labels("stderr")._value._lock
    drop_lock.acquire()
    sink_lock.acquire()
    pid = os.fork()
    if pid == 0:
        os.close(read_fd)
        try:

            class BrokenStream(io.StringIO):
                def write(self, text: str) -> int:
                    raise OSError("unavailable")

            original = logging_config._StreamOutput
            logging_config._StreamOutput = lambda: original(BrokenStream())
            configure_logging("")
            listener = logging_config._listener
            assert listener is not None
            logging.warning("%s %s", "invalid")
            logging.warning("output failure")
            assert shutdown_logging()
            assert listener.source.prepare_errors == 1
            assert listener.outputs[0].failures == 1
            os.write(write_fd, b"done")
            os._exit(0)
        except BaseException:
            os._exit(3)
    os.close(write_fd)
    reaped = False
    try:
        assert select.select([read_fd], [], [], 3)[0]
        assert os.read(read_fd, 4) == b"done"
        _, status = os.waitpid(pid, 0)
        reaped = True
        assert os.waitstatus_to_exitcode(status) == 0
    finally:
        sink_lock.release()
        drop_lock.release()
        os.close(read_fd)
        if not reaped:
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
