"""Bounded retry of transient SQLite lock conflicts on request commits.

``PRAGMA busy_timeout`` does not cover a writer whose read snapshot went stale:
that upgrade fails immediately with the same "database is locked" text used for
plain lock contention. Request handlers read and then write in one transaction,
so the commit path retries those conflicts a few times.
"""

import asyncio

import pytest
from sqlalchemy.exc import OperationalError, ProgrammingError

from rotor import database


class _FakeSession:
    """Minimal AsyncSession stand-in that records commit attempts."""

    def __init__(self, failures):
        self.failures = list(failures)
        self.commits = 0
        self.rollbacks = 0

    async def commit(self):
        self.commits += 1
        if self.failures:
            raise self.failures.pop(0)

    async def rollback(self):
        self.rollbacks += 1


def _locked() -> OperationalError:
    return OperationalError("COMMIT", {}, Exception("database is locked"))


def _other_operational() -> OperationalError:
    return OperationalError("COMMIT", {}, Exception("no such table: tokens"))


@pytest.fixture(autouse=True)
def _fast_backoff(monkeypatch):
    monkeypatch.setattr(database, "_SQLITE_LOCK_BACKOFF_SECONDS", (0.0, 0.0, 0.0))


def test_lock_conflict_is_retried_until_it_succeeds():
    session = _FakeSession([_locked(), _locked()])

    asyncio.run(database._commit_with_lock_retry(session))

    assert session.commits == 3
    assert session.rollbacks == 2


def test_retries_are_bounded_and_the_last_error_propagates():
    session = _FakeSession([_locked() for _ in range(database._SQLITE_LOCK_RETRIES + 1)])

    with pytest.raises(OperationalError) as raised:
        asyncio.run(database._commit_with_lock_retry(session))

    assert "database is locked" in str(raised.value)
    assert session.commits == database._SQLITE_LOCK_RETRIES + 1


def test_non_lock_operational_errors_are_not_retried():
    session = _FakeSession([_other_operational()])

    with pytest.raises(OperationalError) as raised:
        asyncio.run(database._commit_with_lock_retry(session))

    assert "no such table" in str(raised.value)
    assert session.commits == 1
    assert session.rollbacks == 0


def test_non_operational_errors_are_not_retried():
    session = _FakeSession([ProgrammingError("COMMIT", {}, Exception("bad statement"))])

    with pytest.raises(ProgrammingError):
        asyncio.run(database._commit_with_lock_retry(session))

    assert session.commits == 1


def test_lock_detection_ignores_unrelated_messages():
    assert database._is_sqlite_lock_error(_locked())
    assert not database._is_sqlite_lock_error(_other_operational())
    assert not database._is_sqlite_lock_error(ValueError("database is locked"))


def test_cancellation_during_backoff_is_propagated(monkeypatch):
    # A cancelled request must not keep retrying in the background.
    monkeypatch.setattr(database, "_SQLITE_LOCK_BACKOFF_SECONDS", (10.0, 10.0, 10.0))
    session = _FakeSession([_locked()])

    async def scenario():
        task = asyncio.create_task(database._commit_with_lock_retry(session))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert session.commits == 1


def test_failed_rollback_stops_retrying():
    class _RollbackFails(_FakeSession):
        async def rollback(self):
            self.rollbacks += 1
            raise Exception("rollback exploded")

    session = _RollbackFails([_locked()])

    with pytest.raises(OperationalError):
        asyncio.run(database._commit_with_lock_retry(session))

    assert session.commits == 1
