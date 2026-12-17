"""SQLite lock conflicts on commit must propagate and roll back, never silently drop writes."""

import asyncio
from unittest.mock import patch

import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from rotor import database
from rotor.models.admin_auth import AdminUser  # noqa: F401
from rotor.models.token import Token


def _locked() -> OperationalError:
    return OperationalError("COMMIT", {}, Exception("database is locked"))


def _other_operational() -> OperationalError:
    return OperationalError("COMMIT", {}, Exception("no such table: tokens"))


@pytest.mark.parametrize("flush_before_commit", [False, True])
def test_sqlite_lock_error_propagates_and_rolls_back_without_silent_data_loss(flush_before_commit):
    async def scenario():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await connection.run_sync(Token.__table__.create)

        try:
            with patch.object(database, "async_session_maker", sessions):
                dependency = database.get_db()
                session = await anext(dependency)
                session.add(Token(key="k-lock", name="must-not-vanish"))
                if flush_before_commit:
                    await session.flush()

                real_commit = session.commit
                real_rollback = session.rollback
                commit_calls = 0
                rollback_calls = 0

                async def fail_once_then_commit():
                    nonlocal commit_calls
                    commit_calls += 1
                    if commit_calls == 1:
                        raise _locked()
                    return await real_commit()

                async def tracked_rollback():
                    nonlocal rollback_calls
                    rollback_calls += 1
                    return await real_rollback()

                with (
                    patch.object(session, "commit", fail_once_then_commit),
                    patch.object(session, "rollback", tracked_rollback),
                ):
                    with pytest.raises(OperationalError, match="database is locked"):
                        await anext(dependency)

                assert commit_calls == 1
                assert rollback_calls == 1

            async with sessions() as verify:
                rows = list((await verify.scalars(select(Token.name))).all())
            assert rows == []
        finally:
            await engine.dispose()

    asyncio.run(scenario())


def test_non_lock_operational_error_propagates_and_rolls_back():
    async def scenario():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await connection.run_sync(Token.__table__.create)

        try:
            with patch.object(database, "async_session_maker", sessions):
                dependency = database.get_db()
                session = await anext(dependency)
                session.add(Token(key="k-other", name="other"))

                commit_calls = 0

                async def fail_commit():
                    nonlocal commit_calls
                    commit_calls += 1
                    raise _other_operational()

                with patch.object(session, "commit", fail_commit):
                    with pytest.raises(OperationalError, match="no such table"):
                        await anext(dependency)

                assert commit_calls == 1

            async with sessions() as verify:
                rows = list((await verify.scalars(select(Token.name))).all())
            assert rows == []
        finally:
            await engine.dispose()

    asyncio.run(scenario())
