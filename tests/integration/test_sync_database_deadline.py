import os
import select
import socket
import subprocess
import sys
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from socketserver import BaseRequestHandler, ThreadingTCPServer
from threading import Event, Thread
from time import monotonic
from unittest.mock import patch

import pytest
from sqlalchemy import event, text
from sqlalchemy.engine import Connection, Engine, make_url
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from music_bot.storage.sync_database import create_sync_sessions, database_session
from tests.media_fixtures import prepare_fixture

pytestmark = pytest.mark.integration


@contextmanager
def _proxy(url: str) -> Iterator[tuple[str, Event]]:
    target = make_url(url)
    blackhole = Event()
    stopped = Event()

    class Handler(BaseRequestHandler):
        def handle(self) -> None:
            with socket.create_connection(
                (target.host, target.port or 5432), timeout=2
            ) as upstream:
                downstream = self.request
                downstream.settimeout(0.2)
                upstream.settimeout(0.2)
                try:
                    while not stopped.is_set():
                        readable, _, _ = select.select([downstream, upstream], [], [], 0.05)
                        for source in readable:
                            data = source.recv(65536)
                            if not data:
                                return
                            if source is downstream:
                                upstream.sendall(data)
                            elif not blackhole.is_set():
                                downstream.sendall(data)
                except OSError:
                    return

    with ThreadingTCPServer(("127.0.0.1", 0), Handler) as server:
        server.daemon_threads = True
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
        thread.start()
        try:
            endpoint = target.set(host="127.0.0.1", port=server.server_address[1])
            yield endpoint.render_as_string(hide_password=False), blackhole
        finally:
            stopped.set()
            server.shutdown()
            thread.join(timeout=2)
            assert not thread.is_alive()


def _check_deadline(url: str, case: str) -> None:
    if case == "delivery":
        _check_delivery(url)
        return
    with _proxy(url) as (endpoint, blackhole):
        if case == "connect_many":
            target = make_url(endpoint)
            endpoint = target.set(
                query={
                    **target.query,
                    "host": ",".join(["127.0.0.1"] * 3),
                    "hostaddr": ",".join(["127.0.0.1"] * 3),
                    "port": ",".join([str(target.port)] * 3),
                }
            ).render_as_string(hide_password=False)
        sessions = create_sync_sessions(endpoint)
        engine: Engine = sessions.kw["bind"]
        driver = None

        def stop_replies(connection: Connection) -> None:
            blackhole.set()

        try:
            if not case.startswith("connect"):
                with database_session(sessions) as session:
                    assert session.scalar(text("select 1")) == 1
                    driver = session.connection().connection.driver_connection
            if case in {"ping", "connect", "connect_many"}:
                blackhole.set()
            elif case in {"commit", "rollback", "close"}:
                event.listen(engine, "commit" if case == "commit" else "rollback", stop_replies)

            started = monotonic()
            with pytest.raises(SQLAlchemyError):
                with database_session(sessions) as session:
                    if case == "query":
                        assert session.scalar(text("select 1")) == 1
                        blackhole.set()
                        session.execute(text("select 1"))
                    elif case in {"commit", "rollback", "close"}:
                        assert session.scalar(text("select 1")) == 1
                        if case == "commit":
                            session.commit()
                        elif case == "rollback":
                            session.rollback()
                    elif case == "shared":
                        for _ in range(3):
                            session.execute(text("select pg_sleep(2.2)"))
                    else:
                        session.execute(text("select 1"))
            elapsed = monotonic() - started
            assert 2.5 < elapsed < 7, (case, elapsed)
            if case == "shared":
                assert elapsed < 5.8, elapsed
            if driver is not None:
                assert driver.closed
            assert engine.pool.checkedout() == 0
            blackhole.clear()
            if case in {"commit", "rollback", "close"}:
                event.remove(engine, "commit" if case == "commit" else "rollback", stop_replies)
            with database_session(sessions) as session:
                assert session.scalar(text("select 1")) == 1
            assert engine.pool.checkedout() == 0
            print(f"{case}: {elapsed:.3f}s, connection discarded, pool recovered")
        finally:
            engine.dispose()


def _check_delivery(url: str) -> None:
    os.environ["BOT_TOKEN"] = "123456:testtoken"
    from music_bot.jobs import worker
    from music_bot.models import Provider, Track
    from music_bot.storage.postgres import DownloadJob

    track = Track(
        provider=Provider.YOUTUBE,
        provider_id="dQw4w9WgXcQ",
        title="sample",
        artist="sample",
        duration_seconds=30,
        url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        direct=True,
    )
    job_id = uuid.uuid4()
    now = datetime.now(UTC)
    direct = create_sync_sessions(url)
    try:
        with database_session(direct) as session, session.begin():
            session.add(
                DownloadJob(
                    id=job_id,
                    request_key=uuid.uuid4().hex,
                    user_id=42,
                    chat_id=42,
                    track_data=track.model_dump(mode="json"),
                    media_options={},
                    status="pending",
                    attempts=0,
                    created_at=now,
                    updated_at=now,
                    available_at=now,
                    next_dispatch_at=now,
                )
            )
        with _proxy(url) as (endpoint, blackhole):
            sessions = create_sync_sessions(endpoint)
            engine = sessions.kw["bind"]
            original = worker.finish_download
            lost_ack = False

            def stop_replies(connection: Connection) -> None:
                blackhole.set()

            def persist(
                session: Session, identifier: uuid.UUID, attempt: int, file_id: str
            ) -> None:
                nonlocal lost_ack
                if lost_ack:
                    with database_session(direct) as verification:
                        row = verification.get(DownloadJob, job_id)
                        assert row is not None and row.status == "sent"
                        assert row.file_id == "confirmed-file"
                    original(session, identifier, attempt, file_id)
                    return
                event.listen(engine, "commit", stop_replies)
                try:
                    original(session, identifier, attempt, file_id)
                except SQLAlchemyError:
                    lost_ack = True
                    raise
                finally:
                    event.remove(engine, "commit", stop_replies)
                    blackhole.clear()

            try:
                with (
                    patch.object(worker, "sessions", sessions),
                    patch.object(worker, "_prepare_media", side_effect=prepare_fixture),
                    patch.object(worker, "_send_audio", return_value="confirmed-file") as send,
                    patch.object(worker, "_notify_failure") as notify,
                    patch.object(worker, "finish_download", side_effect=persist) as finish,
                ):
                    started = monotonic()
                    worker.run_download(str(job_id))
                    elapsed = monotonic() - started
                    assert elapsed < 8, elapsed
                    assert lost_ack
                    send.assert_called_once()
                    assert finish.call_count == 2
                    notify.assert_not_called()
                    assert engine.pool.checkedout() == 0
                print(f"delivery: {elapsed:.3f}s, lost commit ack recovered without resend")
            finally:
                engine.dispose()
    finally:
        with database_session(direct) as session, session.begin():
            row = session.get(DownloadJob, job_id)
            if row is not None:
                session.delete(row)
        direct.kw["bind"].dispose()


@pytest.mark.parametrize(
    "case",
    [
        "query",
        "ping",
        "connect",
        "connect_many",
        "commit",
        "rollback",
        "close",
        "shared",
        "delivery",
    ],
)
def test_sync_database_network_wait_is_bounded(case: str) -> None:
    # a broken deadline must fail this test without hanging the entire test process
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            'import os, runpy, sys; f = runpy.run_path(sys.argv[1])["_check_deadline"]; '
            'f(os.environ["TEST_DATABASE_SYNC_URL"], sys.argv[2])',
            str(Path(__file__).resolve()),
            case,
        ],
        capture_output=True,
        text=True,
        timeout=12,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    print(result.stdout.strip())
