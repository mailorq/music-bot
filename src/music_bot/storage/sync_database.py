from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from time import monotonic
from typing import Any, Self

from psycopg import Connection, OperationalError, errors, waiting
from psycopg.abc import PQGen, PQGenConn
from sqlalchemy import create_engine, event
from sqlalchemy.engine import Dialect
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import ConnectionPoolEntry

_SESSION_SECONDS = 5.0
_deadline: ContextVar[float | None] = ContextVar("database_deadline", default=None)


def _remaining() -> float:
    deadline = _deadline.get()
    remaining = _SESSION_SECONDS if deadline is None else deadline - monotonic()
    if remaining <= 0:
        raise OperationalError("database client deadline exceeded")
    return remaining


class _DeadlineConnection(Connection[tuple[Any, ...]]):
    @classmethod
    def _connect_gen(cls, conninfo: str = "") -> PQGenConn[Self]:
        # psycopg attempts each resolved address outside connection.wait
        _remaining()
        return (yield from super()._connect_gen(conninfo))

    def wait[T](self, gen: PQGen[T], interval: float = 0.1, timeout: float | None = None) -> T:
        try:
            remaining = _remaining()
            limit = remaining if timeout is None else min(timeout, remaining)
            return waiting.wait(gen, self.pgconn.socket, interval=interval, timeout=limit)
        except errors._WaitTimeout as error:
            self.close()
            raise OperationalError("database client deadline exceeded") from error
        except BaseException:
            # abort before sqlalchemy can attempt rollback on an unavailable socket
            self.close()
            raise
        finally:
            gen.close()


def _connect(
    dialect: Dialect,
    connection_record: ConnectionPoolEntry,
    cargs: list[Any],
    cparams: dict[str, Any],
) -> _DeadlineConnection:
    _remaining()
    connection = _DeadlineConnection.connect(*cargs, **cparams)
    try:
        _remaining()
    except OperationalError:
        connection.close()
        raise
    return connection


def create_sync_sessions(url: str) -> sessionmaker[Session]:
    engine = create_engine(
        url,
        pool_pre_ping=True,
        pool_size=4,
        max_overflow=4,
        pool_timeout=1,
        connect_args={"connect_timeout": 3, "options": "-c statement_timeout=3000"},
    )
    event.listen(engine, "do_connect", _connect)
    return sessionmaker(engine, expire_on_commit=False)


@contextmanager
def database_session(sessions: sessionmaker[Session]) -> Iterator[Session]:
    previous = _deadline.get()
    deadline = monotonic() + _SESSION_SECONDS
    token = _deadline.set(deadline if previous is None else min(previous, deadline))
    try:
        with sessions() as session:
            yield session
    finally:
        _deadline.reset(token)
