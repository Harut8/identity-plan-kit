"""Admin login lockout: parallel guesses must not get past max_attempts."""

import asyncio
from collections.abc import AsyncGenerator
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from identity_plan_kit.admin.auth import AdminAuthBackend
from identity_plan_kit.shared import security
from identity_plan_kit.shared.state_store import InMemoryStateStore

pytestmark = pytest.mark.anyio

ROOT_EMAIL = "root@example.com"
ROOT_PASSWORD = "root-password-123"  # noqa: S105


def login_request(password: str) -> SimpleNamespace:
    return SimpleNamespace(
        form=AsyncMock(return_value={"username": ROOT_EMAIL, "password": password}),
        client=SimpleNamespace(host="203.0.113.9"),
        session={},
    )


@pytest.fixture
async def store() -> AsyncGenerator[InMemoryStateStore, None]:
    store = InMemoryStateStore()
    await store.start()
    with patch("identity_plan_kit.admin.auth.get_state_store", return_value=store):
        yield store
    await store.stop()


@pytest.fixture
def backend(store: InMemoryStateStore) -> AdminAuthBackend:  # noqa: ARG001
    backend = AdminAuthBackend(
        secret_key="s" * 32,
        admin_email=ROOT_EMAIL,
        admin_password=ROOT_PASSWORD,
        session_factory=MagicMock(),
    )
    # No database admin, so a wrong password costs one real (slow) bcrypt check.
    backend._current_db_admin_hash = AsyncMock(return_value=None)
    return backend


@pytest.fixture
def password_checks() -> AsyncGenerator[MagicMock, None]:
    with patch.object(security, "verify_password", wraps=security.verify_password) as spy:
        yield spy


class TestAdminLoginLockout:
    async def test_parallel_wrong_passwords_get_max_attempts_checks(
        self, backend: AdminAuthBackend, password_checks: MagicMock
    ) -> None:
        results = await asyncio.gather(
            *[backend.login(login_request(f"wrong-{i}")) for i in range(50)]
        )

        assert not any(results)
        assert password_checks.call_count == 5

    async def test_correct_password_on_the_last_attempt_signs_in_and_resets(
        self, backend: AdminAuthBackend
    ) -> None:
        for _ in range(4):
            assert not await backend.login(login_request("wrong"))
        request = login_request(ROOT_PASSWORD)

        assert await backend.login(request)

        assert request.session["admin_authenticated"] is True
        lockout = backend._get_lockout_manager()
        assert await lockout.get_failure_count(ROOT_EMAIL, "203.0.113.9") == 0
        assert await lockout.get_failure_count(ROOT_EMAIL) == 0

    async def test_correct_password_is_refused_after_a_lockout(
        self, backend: AdminAuthBackend, password_checks: MagicMock
    ) -> None:
        for _ in range(5):
            assert not await backend.login(login_request("wrong"))
        password_checks.reset_mock()

        with patch.object(backend, "_authenticate_superadmin") as superadmin:
            assert not await backend.login(login_request(ROOT_PASSWORD))

        superadmin.assert_not_called()
        password_checks.assert_not_called()

    async def test_is_denied_when_the_attempt_cannot_be_counted(
        self,
        backend: AdminAuthBackend,
        store: InMemoryStateStore,
        password_checks: MagicMock,
    ) -> None:
        with (
            patch.object(store, "increment", side_effect=ConnectionError("store down")),
            patch.object(backend, "_authenticate_superadmin") as superadmin,
        ):
            assert not await backend.login(login_request(ROOT_PASSWORD))

        superadmin.assert_not_called()
        password_checks.assert_not_called()
