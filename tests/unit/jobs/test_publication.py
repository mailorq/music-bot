import signal
import socket
import struct
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from unittest.mock import MagicMock

import pytest
from amqp import Channel, Message
from celery.beat import PersistentScheduler
from celery.schedules import schedule
from kombu.exceptions import OperationalError

from music_bot.jobs.publication import BoundedScheduler, publication_deadline, publisher_connection
from music_bot.jobs.queue import create_celery

pytestmark = pytest.mark.skipif(not hasattr(signal, "setitimer"), reason="posix deadlines")


@contextmanager
def _partial_broker() -> Iterator[tuple[int, threading.Event]]:
    stopped = threading.Event()
    closed = threading.Event()
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        server.settimeout(2)

        def serve() -> None:
            with server.accept()[0] as peer:
                peer.recv(8)
                peer.sendall(struct.pack(">BHI", 1, 0, 100) + b"x")
                peer.settimeout(1)
                if peer.recv(1) == b"":
                    closed.set()
                stopped.wait(2)

        thread = threading.Thread(target=serve)
        thread.start()
        try:
            yield server.getsockname()[1], closed
        finally:
            stopped.set()
            thread.join(timeout=3)
            assert not thread.is_alive()


def test_partial_amqp_frame_cannot_hold_publication(monkeypatch: pytest.MonkeyPatch) -> None:
    previous = signal.getsignal(signal.SIGALRM)
    monkeypatch.setattr(
        "music_bot.jobs.publication.publication_deadline", lambda: publication_deadline(0.2)
    )
    with _partial_broker() as (port, closed):
        app = create_celery(f"amqp://guest:guest@127.0.0.1:{port}//")
        started = time.monotonic()
        with pytest.raises(TimeoutError), publisher_connection(app) as connection:
            app.send_task("music_bot.download", connection=connection, retry=False)
        assert time.monotonic() - started < 1
        assert not connection.connected
        assert closed.wait(0.2)
    assert signal.getsignal(signal.SIGALRM) == previous
    assert signal.getitimer(signal.ITIMER_REAL) == (0.0, 0.0)


def test_scheduler_discards_connection_after_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    scheduler = BoundedScheduler(app=create_celery("memory://"), lazy=True)
    connection = MagicMock()
    scheduler.__dict__["connection"] = connection
    scheduler.__dict__["producer"] = object()
    monkeypatch.setattr(PersistentScheduler, "tick", lambda self: time.sleep(2))
    monkeypatch.setattr(
        "music_bot.jobs.publication.publication_deadline", lambda: publication_deadline(0.1)
    )
    assert scheduler.tick() == 1
    connection.collect.assert_called_once()
    assert "producer" not in scheduler.__dict__


def test_publish_preflight_cannot_swallow_deadline() -> None:
    channel = Channel.__new__(Channel)
    channel.connection = MagicMock()
    channel.connection.client_properties = {"capabilities": {"connection.blocked": True}}
    channel.connection.drain_events.side_effect = lambda **kwargs: time.sleep(2)
    channel.send_method = MagicMock()
    with pytest.raises(TimeoutError), publication_deadline(0.1):
        channel._basic_publish(Message("sample"))
    channel.send_method.assert_not_called()


def test_scheduler_restores_due_entry_after_interrupted_publication(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scheduler = BoundedScheduler(app=create_celery("memory://"), lazy=True)
    scheduler._store = {"entries": {}}
    scheduler.update_from_dict(
        {"dispatch": {"task": "music_bot.dispatch_downloads", "schedule": schedule(0)}}
    )
    scheduler.__dict__["connection"] = MagicMock()
    scheduler.__dict__["producer"] = object()
    monkeypatch.setattr(scheduler, "apply_entry", lambda *args, **kwargs: time.sleep(2))
    monkeypatch.setattr(
        "music_bot.jobs.publication.publication_deadline", lambda: publication_deadline(0.1)
    )
    assert scheduler.tick() == 1
    assert scheduler._heap is None
    publish = MagicMock()
    monkeypatch.setattr(scheduler, "apply_entry", publish)
    scheduler.__dict__["producer"] = object()
    assert scheduler.tick() == 0
    publish.assert_called_once()
    assert len(scheduler._heap) == 1


@pytest.mark.parametrize("registered", [False, True])
def test_scheduler_rebuilds_producer_after_publish_disconnect(
    monkeypatch: pytest.MonkeyPatch,
    registered: bool,
) -> None:
    scheduler = BoundedScheduler(app=create_celery("memory://"), lazy=True)
    task_name = f"fixture.scheduler_probe.{uuid.uuid4().hex}"
    scheduler._store = {"entries": {}}
    scheduler._last_sync = time.monotonic()
    scheduler.update_from_dict(
        {
            "dispatch": {
                "task": task_name,
                "schedule": schedule(0),
            }
        }
    )
    connection = MagicMock()
    scheduler.__dict__["connection"] = connection
    scheduler.__dict__["producer"] = MagicMock()
    send = MagicMock(side_effect=[OperationalError("connection closed"), None])
    if registered:

        def scheduled_probe() -> None:
            return None

        task = scheduler.app.task(name=task_name)(scheduled_probe)
        monkeypatch.setattr(task, "apply_async", send)
    else:
        monkeypatch.setattr(scheduler, "send_task", send)
    assert scheduler.tick() == 1
    connection.collect.assert_called_once()
    assert "producer" not in scheduler.__dict__ and "connection" not in scheduler.__dict__
    assert scheduler._heap is None
    assert scheduler.tick() == 0
    assert "producer" in scheduler.__dict__ and "connection" in scheduler.__dict__
    assert send.call_count == 2 and len(scheduler._heap) == 1


def test_scheduler_recovers_from_producer_connection_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scheduler = BoundedScheduler(app=create_celery("memory://"), lazy=True)
    scheduler._store = {"entries": {}}
    scheduler._last_sync = time.monotonic()
    scheduler.update_from_dict(
        {
            "dispatch": {
                "task": "music_bot.dispatch_downloads",
                "schedule": schedule(0),
            }
        }
    )
    connection = MagicMock()
    scheduler.__dict__["connection"] = connection
    monkeypatch.setattr(
        scheduler, "_ensure_connected", MagicMock(side_effect=OperationalError("dns"))
    )
    assert scheduler.tick() == 1
    connection.collect.assert_called_once()
    assert "producer" not in scheduler.__dict__ and "connection" not in scheduler.__dict__
    assert scheduler._heap is None
