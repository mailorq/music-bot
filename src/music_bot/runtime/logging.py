import atexit
import io
import logging
import os
import queue
import re
import sys
import threading
from datetime import UTC, datetime
from logging.handlers import QueueHandler, QueueListener
from pathlib import Path
from time import monotonic
from typing import TextIO

import orjson
from concurrent_log_handler import ConcurrentRotatingFileHandler

from music_bot.runtime.metrics import LOG_DROPPED, LOG_SINK_ERRORS

_QUEUE_SIZE = 1024
_SHUTDOWN_SECONDS = 2.0
_METRICS_PID = os.getpid()
_LOG_FIELDS = ("provider", "error_type", "job_id", "queue_wait_seconds", "duration_seconds")


def _count_drop(reason: str) -> None:
    # prefork children have local accounting; inherited prometheus mutexes are unsafe
    if os.getpid() == _METRICS_PID:
        LOG_DROPPED.labels(reason).inc()


class JsonFormatter(logging.Formatter):
    def __init__(self, secret: str) -> None:
        super().__init__()
        self._secret = secret

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, str] = {
            "time": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname.lower(),
            "logger": record.name,
            "message": record.getMessage(),
        }
        for field in _LOG_FIELDS:
            value = getattr(record, field, None)
            if value is not None:
                payload[field] = str(value)
        if self._secret:
            payload = {
                key: value.replace(self._secret, "[redacted]") for key, value in payload.items()
            }
        return orjson.dumps(payload).decode()


class _LogQueueHandler(QueueHandler):
    def __init__(self, records: queue.Queue[logging.LogRecord], secret: str) -> None:
        super().__init__(records)
        self.records = records
        self.secret = secret
        self.pid = os.getpid()
        self.accepting = True
        self.dropped = 0
        self.prepare_errors = 0

    def prepare(self, record: logging.LogRecord) -> logging.LogRecord:
        def clean(value: str, limit: int) -> str:
            return (value.replace(self.secret, "[redacted]") if self.secret else value)[:limit]

        # snapshot only the fields consumed by the formatter, without traceback references
        prepared = logging.LogRecord(
            clean(record.name, 128),
            record.levelno,
            "",
            0,
            clean(record.getMessage(), 4096),
            (),
            None,
        )
        prepared.created = record.created
        for field in _LOG_FIELDS:
            value = getattr(record, field, None)
            if value is not None:
                setattr(prepared, field, clean(str(value), 128))
        return prepared

    def emit(self, record: logging.LogRecord) -> None:
        if self.pid != os.getpid() or not self.accepting:
            return
        try:
            prepared = self.prepare(record)
        except Exception:
            self.prepare_errors += 1
            _count_drop("prepare_error")
            return
        try:
            self.records.put_nowait(prepared)
        except queue.Full:
            self.dropped += 1
            _count_drop("queue_full")

    def close(self) -> None:
        self.acquire()
        try:
            self.accepting = False
        finally:
            self.release()
        super().close()


class _ListenerOutput(logging.Handler):
    owner_pid = 0
    writer: threading.Thread | None = None
    sink_name: str
    failures = 0

    # only the writer owns io; stdlib file close still requires its context lock
    def acquire(self) -> None:
        return None

    def release(self) -> None:
        return None

    def handle(self, record: logging.LogRecord) -> bool:
        if not self._owns_output():
            return False
        filtered = self.filter(record)
        if isinstance(filtered, logging.LogRecord):
            record = filtered
        if not filtered:
            return False
        self.emit(record)
        return True

    def _owns_output(self) -> bool:
        return self.owner_pid == os.getpid() and self.writer is threading.current_thread()

    def handleError(self, record: logging.LogRecord) -> None:
        _sink_failed(self)

    def flush(self) -> None:
        if self._owns_output():
            super().flush()

    def close(self) -> None:
        # inherited handlers and logging.shutdown must never touch writer-owned io
        if self._owns_output():
            super().close()
        else:
            logging.Handler.close(self)


class _StreamOutput(_ListenerOutput, logging.StreamHandler[TextIO]):
    sink_name = "stderr"

    def __init__(self, stream: TextIO | None = None) -> None:
        self.owns_stream = False
        if stream is None:
            stream = sys.stderr
            try:
                descriptor = stream.fileno()
            except AttributeError, io.UnsupportedOperation:
                pass
            else:
                # a stuck writer must not hold the global stderr buffer during finalization
                stream = os.fdopen(os.dup(descriptor), "w", buffering=1, encoding="utf-8")
                self.owns_stream = True
        try:
            super().__init__(stream)
        except BaseException:
            if self.owns_stream and stream is not None:
                stream.close()
            raise

    def close(self) -> None:
        try:
            if self.owns_stream and self._owns_output():
                self.stream.close()
        finally:
            super().close()


class _FileOutput(_ListenerOutput, ConcurrentRotatingFileHandler):
    sink_name = "file"


def _sink_failed(output: _ListenerOutput) -> None:
    output.failures += 1
    if os.getpid() == _METRICS_PID:
        LOG_SINK_ERRORS.labels(output.sink_name).inc()


class _LogListener(QueueListener):
    def __init__(self, source: _LogQueueHandler, outputs: list[_ListenerOutput]) -> None:
        super().__init__(source.records, *outputs)
        self.source = source
        self.outputs = outputs
        self.pid = os.getpid()
        self.stopping = threading.Event()
        self.reported_drops = 0
        self.next_notice = 0.0

    def handle(self, record: logging.LogRecord) -> None:
        for output in self.outputs:
            try:
                output.handle(record)
            except Exception:
                _sink_failed(output)

    def _report_drops(self, force: bool = False) -> None:
        if not force and monotonic() < self.next_notice:
            return
        self.source.acquire()
        try:
            dropped = self.source.dropped
        finally:
            self.source.release()
        if dropped > self.reported_drops:
            self.handle(
                logging.LogRecord(
                    "music_bot.logging",
                    logging.WARNING,
                    "",
                    0,
                    "log queue overflow dropped %d records",
                    (dropped - self.reported_drops,),
                    None,
                )
            )
            self.reported_drops = dropped
            self.next_notice = monotonic() + 1

    def _monitor(self) -> None:
        for output in self.outputs:
            output.writer = threading.current_thread()
        try:
            while True:
                try:
                    record = self.source.records.get(timeout=0.1)
                except queue.Empty:
                    if self.stopping.is_set():
                        break
                    continue
                try:
                    self.handle(record)
                    self._report_drops()
                finally:
                    self.source.records.task_done()
            self._report_drops(force=True)
        finally:
            for output in self.outputs:
                try:
                    output.flush()
                    output.close()
                except Exception:
                    _sink_failed(output)

    def drain(self, timeout: float) -> bool:
        self.source.close()
        self.stopping.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)
            return not self._thread.is_alive()
        return True

    def stop(self) -> None:
        self.drain(_SHUTDOWN_SECONDS)


_listener: _LogListener | None = None
_inherited_listeners: list[_LogListener] = []


def shutdown_logging(timeout: float = _SHUTDOWN_SECONDS) -> bool:
    global _listener
    if _listener is None:
        return True
    if _listener.pid != os.getpid():
        # retain inherited streams so finalizers cannot flush locks held across fork
        _inherited_listeners.append(_listener)
        _listener = None
        return True
    if not _listener.drain(timeout):
        return False
    _listener = None
    return True


def configure_logging(secret: str, log_directory: Path | None = None) -> None:
    global _listener
    service = os.getenv("LOG_SERVICE", "")
    if service and re.fullmatch(r"[a-z0-9_-]+", service) is None:
        raise ValueError("invalid log service")
    if not shutdown_logging():
        raise RuntimeError("previous log writer did not stop")
    outputs: list[_ListenerOutput] = [_StreamOutput()]
    if service:
        path = (log_directory or Path("/var/log/music-bot")) / f"{service}.log"
        outputs.append(
            _FileOutput(path, maxBytes=10 * 1024 * 1024, backupCount=3, encoding="utf-8")
        )
    for output in outputs:
        output.owner_pid = os.getpid()
        output.setFormatter(JsonFormatter(secret))
    source = _LogQueueHandler(queue.Queue(maxsize=_QUEUE_SIZE), secret)
    listener = _LogListener(source, outputs)
    listener.start()
    _listener = listener
    logging.basicConfig(level=logging.INFO, handlers=[source], force=True)
    for name in ("celery", "celery.task", "celery.redirected", "multiprocessing"):
        logger = logging.getLogger(name)
        for handler in logger.handlers[:]:
            logger.removeHandler(handler)
            handler.close()
        logger.propagate = True
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("aiogram.event").setLevel(logging.WARNING)


atexit.register(shutdown_logging)
