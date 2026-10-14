import asyncio
import io
import json
import logging
import os
import select
import signal
import subprocess
import sys
import threading
import time
import warnings
from collections.abc import Iterator
from pathlib import Path

import pytest

from music_bot.runtime import logging as logging_config
from music_bot.runtime.logging import configure_logging, shutdown_logging
from music_bot.runtime.metrics import LOG_DROPPED, LOG_SINK_ERRORS


@pytest.fixture(autouse=True)
def close_writer(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv("LOG_SERVICE", raising=False)
    yield
    assert shutdown_logging()


class BlockingStream(io.StringIO):
    def __init__(self) -> None:
        super().__init__()
        self.entered = threading.Event()
        self.release = threading.Event()

    def write(self, text: str) -> int:
        self.entered.set()
        self.release.wait(timeout=5)
        return super().write(text)


def test_full_queue_counts_loss_without_producer_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stream = BlockingStream()
    original = logging_config._StreamOutput
    monkeypatch.setattr(logging_config, "_StreamOutput", lambda: original(stream))
    monkeypatch.setattr(logging_config, "_QUEUE_SIZE", 2)
    before = LOG_DROPPED.labels("queue_full")._value.get()
    configure_logging("secret-token")
    try:
        logging.warning("first")
        assert stream.entered.wait(timeout=1)
        for _ in range(5):
            logging.error("value=%s", "secret-token")
        assert not stream.release.is_set()
        assert LOG_DROPPED.labels("queue_full")._value.get() - before == 3
        assert stream.getvalue() == ""
        assert shutdown_logging(timeout=0.01) is False
        logging.shutdown()
    finally:
        stream.release.set()
        assert shutdown_logging()
    assert "secret-token" not in stream.getvalue()
    assert "[redacted]" in stream.getvalue()
    assert "dropped 3 records" in stream.getvalue()


async def test_blocked_writer_does_not_block_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    stream = BlockingStream()
    original = logging_config._StreamOutput
    monkeypatch.setattr(logging_config, "_StreamOutput", lambda: original(stream))
    configure_logging("")
    try:
        logging.warning("writer blocked")
        assert await asyncio.to_thread(stream.entered.wait, 1)

        async def produce() -> None:
            for _ in range(20):
                logging.warning("queued")
            await asyncio.sleep(0)

        await asyncio.wait_for(produce(), timeout=0.5)
        assert not stream.release.is_set()
    finally:
        stream.release.set()


def test_sink_and_prepare_errors_do_not_print_raw_records(monkeypatch: pytest.MonkeyPatch) -> None:
    class BrokenStream(io.StringIO):
        def write(self, text: str) -> int:
            raise OSError("unavailable")

    original = logging_config._StreamOutput
    monkeypatch.setattr(logging_config, "_StreamOutput", lambda: original(BrokenStream()))
    errors = LOG_SINK_ERRORS.labels("stderr")._value.get()
    rejected = LOG_DROPPED.labels("prepare_error")._value.get()
    configure_logging("secret-token")
    logging.warning("%s %s", "secret-token")
    logging.error("secret-token")
    assert shutdown_logging()
    assert LOG_DROPPED.labels("prepare_error")._value.get() == rejected + 1
    assert LOG_SINK_ERRORS.labels("stderr")._value.get() == errors + 1


def test_reconfiguration_refuses_a_stalled_writer(monkeypatch: pytest.MonkeyPatch) -> None:
    stream = BlockingStream()
    original = logging_config._StreamOutput
    monkeypatch.setattr(logging_config, "_StreamOutput", lambda: original(stream))
    configure_logging("")
    listener = logging_config._listener
    try:
        logging.warning("blocked")
        assert stream.entered.wait(timeout=1)
        with pytest.raises(RuntimeError, match="previous log writer"):
            configure_logging("")
        assert logging_config._listener is listener
    finally:
        stream.release.set()
        assert shutdown_logging()
    configure_logging("")
    assert logging_config._listener is not listener


def test_celery_owns_task_logging_and_shutdown(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("BOT_TOKEN", "123456:testtoken")
    from music_bot.jobs import worker

    worker.celery_app.log.already_setup = False
    worker.celery_app.log.setup(loglevel="INFO")
    logger = logging.getLogger("celery.task")
    assert logger.handlers == [] and logger.propagate
    logger.warning("123456:testtoken")
    process_logger = worker.get_multiprocessing_logger()
    assert process_logger.handlers == [] and process_logger.propagate
    process_logger.error("123456:testtoken")
    worker.worker_process_shutdown.send(sender=None)
    assert logging_config._listener is None
    output = capsys.readouterr().err
    assert "123456:testtoken" not in output
    assert "[redacted]" in output


def test_snapshot_redacts_before_truncation_and_drops_traceback_references() -> None:
    records: list[str] = []

    class Stream(io.StringIO):
        def write(self, text: str) -> int:
            records.append(text)
            return len(text)

    output = logging_config._StreamOutput(Stream())
    output.owner_pid = os.getpid()
    output.setFormatter(logging_config.JsonFormatter("secret-token"))
    source = logging_config._LogQueueHandler(logging_config.queue.Queue(maxsize=2), "secret-token")
    record = logging.LogRecord(
        "test", logging.WARNING, "", 0, "x" * 4090 + "secret-token", (), None
    )
    record.unused_payload = bytearray(1024 * 1024)
    prepared = source.prepare(record)
    assert not hasattr(prepared, "unused_payload")
    assert prepared.args == () and prepared.exc_info is None
    listener = logging_config._LogListener(source, [output])
    listener.start()
    source.handle(record)
    assert listener.drain(timeout=1)
    payload = json.loads("".join(records))
    assert len(payload["message"]) == 4096
    assert "secret" not in payload["message"]


def test_blocked_writer_cannot_hang_interpreter_exit(tmp_path: Path) -> None:
    script = tmp_path / "exit.py"
    script.write_text(
        "import logging,threading\n"
        "from music_bot.runtime import logging as c\n"
        "from music_bot.runtime.logging import configure_logging,shutdown_logging\n"
        "entered=threading.Event()\n"
        "class Blocked:\n"
        " def write(self,text): entered.set(); threading.Event().wait()\n"
        " def flush(self): pass\n"
        "original=c._StreamOutput\n"
        "c._StreamOutput=lambda: original(Blocked())\n"
        "configure_logging('secret')\n"
        "logging.warning('secret')\n"
        "assert entered.wait(1)\n"
        "assert not shutdown_logging(timeout=.01)\n"
        "print('exit reached')\n"
    )
    result = subprocess.run(
        [sys.executable, str(script)], capture_output=True, text=True, timeout=5, check=True
    )
    assert result.stdout.strip() == "exit reached"
    assert result.stderr == ""


@pytest.mark.skipif(os.name != "posix", reason="requires posix pipe control")
def test_full_stderr_pipe_cannot_hang_interpreter_exit(tmp_path: Path) -> None:
    script = tmp_path / "pipe_exit.py"
    script.write_text(
        "import logging,os,threading,time\n"
        "from music_bot.runtime import logging as c\n"
        "from music_bot.runtime.logging import configure_logging,shutdown_logging\n"
        "read_fd,write_fd=os.pipe()\n"
        "os.dup2(write_fd,2); os.close(write_fd)\n"
        "os.set_blocking(2,False)\n"
        "try:\n"
        " while True: os.write(2,b'x'*65536)\n"
        "except BlockingIOError: pass\n"
        "os.set_blocking(2,True)\n"
        "entered=threading.Event()\n"
        "class Output(c._StreamOutput):\n"
        " def emit(self,record): entered.set(); super().emit(record)\n"
        "c._StreamOutput=Output\n"
        "configure_logging('')\n"
        "logging.warning('full pipe')\n"
        "assert entered.wait(1)\n"
        "time.sleep(.05)\n"
        "assert not shutdown_logging(timeout=.01)\n"
        "print('exit reached')\n"
    )
    result = subprocess.run(
        [sys.executable, str(script)], capture_output=True, text=True, timeout=5, check=True
    )
    assert result.stdout.strip() == "exit reached"
    assert result.stderr == ""


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires linux fork")
def test_child_does_not_unlock_inherited_parent_rotation_lock(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import fcntl

    monkeypatch.setenv("LOG_SERVICE", "worker")
    entered = threading.Event()
    release = threading.Event()
    original = logging_config._FileOutput.do_write

    def blocked_write(handler: logging_config._FileOutput, message: str) -> None:
        entered.set()
        release.wait(timeout=5)
        original(handler, message)

    monkeypatch.setattr(logging_config._FileOutput, "do_write", blocked_write)
    configure_logging("secret", log_directory=tmp_path)
    logging.warning("parent secret")
    assert entered.wait(timeout=1)
    read_fd, write_fd = os.pipe()
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message=".*multi-threaded.*", category=DeprecationWarning)
        pid = os.fork()
    if pid == 0:
        os.close(read_fd)
        try:
            logging_config._FileOutput.do_write = original
            configure_logging("secret", log_directory=tmp_path)
            os.write(write_fd, b"ready")
            logging.getLogger("celery.task").warning("child secret")
            if not shutdown_logging():
                os._exit(2)
            os._exit(0)
        except BaseException:
            os._exit(3)
    os.close(write_fd)
    reaped = False
    try:
        assert select.select([read_fd], [], [], 3)[0]
        assert os.read(read_fd, 5) == b"ready"
        with (tmp_path / ".__worker.lock").open("a") as lock:
            with pytest.raises(BlockingIOError):
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        release.set()
        deadline = time.monotonic() + 4
        while True:
            finished, status = os.waitpid(pid, os.WNOHANG)
            if finished:
                reaped = True
                break
            assert time.monotonic() < deadline
            time.sleep(0.01)
        assert os.waitstatus_to_exitcode(status) == 0
    finally:
        release.set()
        os.close(read_fd)
        if not reaped:
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
        assert shutdown_logging()
    data = (tmp_path / "worker.log").read_text()
    assert "parent [redacted]" in data and "child [redacted]" in data
    assert "secret" not in data
