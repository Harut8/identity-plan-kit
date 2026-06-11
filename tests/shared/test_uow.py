"""Tests for BaseUnitOfWork session lifecycle.

Regression coverage: ``__aexit__`` must close the session and clear the
reference even when commit()/rollback() raises — otherwise the connection
pool slot leaks and ``self._session`` is left stale.
"""

from unittest.mock import AsyncMock, MagicMock

import pytest

from identity_plan_kit.shared.uow import BaseUnitOfWork

pytestmark = pytest.mark.anyio


def _make_uow(session: AsyncMock) -> BaseUnitOfWork:
    """Create a UoW whose factory returns the given mock session."""
    factory = MagicMock(return_value=session)
    return BaseUnitOfWork(session_factory=factory)


class TestAexitSessionCleanup:
    """Session must always be closed and cleared on exit."""

    async def test_successful_exit_commits_and_closes(self):
        session = AsyncMock()
        uow = _make_uow(session)

        async with uow:
            pass

        session.commit.assert_awaited_once()
        session.close.assert_awaited_once()
        assert uow._session is None

    async def test_commit_failure_still_closes_session(self):
        """A raising commit() must not leak the session/pool slot."""
        session = AsyncMock()
        session.commit.side_effect = RuntimeError("commit failed")
        uow = _make_uow(session)

        with pytest.raises(RuntimeError, match="commit failed"):
            async with uow:
                pass

        # Best-effort rollback before close, then close + clear.
        session.rollback.assert_awaited_once()
        session.close.assert_awaited_once()
        assert uow._session is None

    async def test_commit_failure_rollback_failure_still_closes_session(self):
        """Even if the best-effort rollback also fails, close still runs."""
        session = AsyncMock()
        session.commit.side_effect = RuntimeError("commit failed")
        session.rollback.side_effect = RuntimeError("rollback failed")
        uow = _make_uow(session)

        with pytest.raises(RuntimeError, match="commit failed"):
            async with uow:
                pass

        session.close.assert_awaited_once()
        assert uow._session is None

    async def test_body_exception_rollback_failure_still_closes_session(self):
        """A raising rollback() in the exception path must not leak the session."""
        session = AsyncMock()
        session.rollback.side_effect = RuntimeError("rollback failed")
        uow = _make_uow(session)

        with pytest.raises(RuntimeError, match="rollback failed"):
            async with uow:
                raise ValueError("body failed")

        session.close.assert_awaited_once()
        assert uow._session is None

    async def test_body_exception_rolls_back_and_closes(self):
        session = AsyncMock()
        uow = _make_uow(session)

        with pytest.raises(ValueError, match="body failed"):
            async with uow:
                raise ValueError("body failed")

        session.rollback.assert_awaited_once()
        session.commit.assert_not_awaited()
        session.close.assert_awaited_once()
        assert uow._session is None

    async def test_read_only_exit_rolls_back_and_closes(self):
        session = AsyncMock()
        factory = MagicMock(return_value=session)
        uow = BaseUnitOfWork(session_factory=factory, auto_commit=False)

        async with uow:
            pass

        session.rollback.assert_awaited_once()
        session.commit.assert_not_awaited()
        session.close.assert_awaited_once()
        assert uow._session is None

    async def test_external_session_not_closed(self):
        """External sessions are owned by the caller — never closed by UoW."""
        session = AsyncMock()
        factory = MagicMock()
        uow = BaseUnitOfWork(session_factory=factory, session=session)

        async with uow:
            pass

        session.commit.assert_not_awaited()
        session.rollback.assert_not_awaited()
        session.close.assert_not_awaited()
        assert uow._session is session
