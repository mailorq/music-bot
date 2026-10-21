from unittest.mock import MagicMock

import pytest
from psycopg import OperationalError, errors

from music_bot.storage import sync_database as db


def test_nested_database_scopes_keep_earliest_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = MagicMock(return_value=100.0)
    monkeypatch.setattr(db, "monotonic", clock)
    sessions = MagicMock()
    with db.database_session(sessions):
        assert db._remaining() == 5
        clock.return_value = 102
        with db.database_session(sessions):
            assert db._remaining() == 3
        assert db._remaining() == 3
    assert db._deadline.get() is None


@pytest.mark.parametrize("failure", ["open", "close"])
def test_database_scope_resets_deadline_after_context_failure(failure: str) -> None:
    sessions = MagicMock()
    context = sessions.return_value
    method = context.__enter__ if failure == "open" else context.__exit__
    method.side_effect = RuntimeError(failure)
    with pytest.raises(RuntimeError, match=failure), db.database_session(sessions):
        pass
    assert db._deadline.get() is None


def test_database_cleanup_uses_original_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = MagicMock(return_value=100.0)
    monkeypatch.setattr(db, "monotonic", clock)
    sessions = MagicMock()
    remaining = []
    sessions.return_value.__exit__.side_effect = lambda *args: remaining.append(db._remaining())
    with db.database_session(sessions):
        clock.return_value = 104
    assert remaining == [1]
    assert db._deadline.get() is None


def test_expired_deadline_prevents_new_connections(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = MagicMock(return_value=100.0)
    monkeypatch.setattr(db, "monotonic", clock)
    connect = MagicMock()
    monkeypatch.setattr(db._DeadlineConnection, "connect", connect)
    with db.database_session(MagicMock()):
        clock.return_value = 106
        with pytest.raises(OperationalError, match="deadline exceeded"):
            db._connect(MagicMock(), MagicMock(), [], {})
    connect.assert_not_called()


@pytest.mark.parametrize(
    "error",
    [errors._WaitTimeout("timeout"), OperationalError("socket failed"), KeyboardInterrupt()],
)
def test_failed_wait_aborts_without_network_cancellation(
    monkeypatch: pytest.MonkeyPatch, error: BaseException
) -> None:
    connection = db._DeadlineConnection(MagicMock())
    close = MagicMock()
    monkeypatch.setattr(connection, "close", close)
    monkeypatch.setattr(db.waiting, "wait", MagicMock(side_effect=error))
    generator = MagicMock()
    expected = KeyboardInterrupt if isinstance(error, KeyboardInterrupt) else OperationalError
    with pytest.raises(expected):
        connection.wait(generator)
    close.assert_called_once()
    generator.close.assert_called_once()
