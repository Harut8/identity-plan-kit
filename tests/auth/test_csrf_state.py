"""Tests for CSRF state validation (P0 security fix)."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi import FastAPI
from httpx2 import ASGITransport, AsyncClient, Response

from identity_plan_kit.auth.handlers import oauth_routes
from identity_plan_kit.auth.handlers.oauth_routes import OAUTH_BROWSER_COOKIE, create_auth_router
from identity_plan_kit.auth.services.oauth_service import GoogleOAuthService
from identity_plan_kit.config import IdentityPlanKitConfig
from identity_plan_kit.shared.state_store import InMemoryStateStore

pytestmark = pytest.mark.anyio


class TestCSRFStateValidation:
    """Test suite for OAuth CSRF state management."""

    @pytest.fixture
    async def store(self) -> InMemoryStateStore:
        """Create a fresh state store for each test."""
        store = InMemoryStateStore()
        await store.start()
        yield store
        await store.stop()

    async def test_state_storage_and_retrieval(self, store: InMemoryStateStore):
        """Test that state can be stored and retrieved."""
        state = "test_state_12345"
        data = {"ip": "192.168.1.1"}

        await store.set(f"oauth_state:{state}", data, ttl_seconds=300)
        retrieved = await store.get(f"oauth_state:{state}")

        assert retrieved == data

    async def test_state_one_time_use(self, store: InMemoryStateStore):
        """Test that state can only be used once (get_and_delete)."""
        state = "test_state_12345"
        data = {"ip": "192.168.1.1"}

        await store.set(f"oauth_state:{state}", data, ttl_seconds=300)

        # First retrieval should succeed
        first_retrieval = await store.get_and_delete(f"oauth_state:{state}")
        assert first_retrieval == data

        # Second retrieval should return None (state deleted)
        second_retrieval = await store.get_and_delete(f"oauth_state:{state}")
        assert second_retrieval is None

    async def test_state_expiry(self, store: InMemoryStateStore):
        """Test that expired state returns None."""
        import asyncio

        state = "test_state_12345"
        data = {"ip": "192.168.1.1"}

        # Store with very short TTL
        await store.set(f"oauth_state:{state}", data, ttl_seconds=1)

        # Wait for expiry
        await asyncio.sleep(1.5)

        # Should return None after expiry
        retrieved = await store.get(f"oauth_state:{state}")
        assert retrieved is None

    async def test_invalid_state_not_found(self, store: InMemoryStateStore):
        """Test that unknown state returns None."""
        result = await store.get("oauth_state:nonexistent_state")
        assert result is None

    async def test_state_deletion(self, store: InMemoryStateStore):
        """Test explicit state deletion."""
        state = "test_state_12345"
        data = {"ip": "192.168.1.1"}

        await store.set(f"oauth_state:{state}", data)

        # Delete should return True
        deleted = await store.delete(f"oauth_state:{state}")
        assert deleted is True

        # Second delete should return False
        deleted_again = await store.delete(f"oauth_state:{state}")
        assert deleted_again is False

    async def test_concurrent_state_access(self, store: InMemoryStateStore):
        """Test concurrent access to same state (race condition simulation)."""
        import asyncio

        state = "test_state_12345"
        data = {"ip": "192.168.1.1"}

        await store.set(f"oauth_state:{state}", data)

        # Simulate two concurrent get_and_delete calls
        results = await asyncio.gather(
            store.get_and_delete(f"oauth_state:{state}"),
            store.get_and_delete(f"oauth_state:{state}"),
        )

        # Only one should succeed, the other should get None
        successful = [r for r in results if r is not None]
        assert len(successful) == 1
        assert successful[0] == data


FRONTEND = "https://app.example.com/home"
CODE = "4/0AY0e-valid-code"


class TestLoginCSRF:
    """Only the browser that started a Google sign-in can finish it."""

    @pytest.fixture
    async def make_browser(self, monkeypatch: pytest.MonkeyPatch):
        """Factory of browsers (own cookie jars) on one app. Google itself is mocked."""
        store = InMemoryStateStore()
        await store.start()
        monkeypatch.setattr(oauth_routes, "get_state_store", lambda: store)
        browsers: list[AsyncClient] = []

        def build(**overrides):
            config = IdentityPlanKitConfig(
                **{
                    "database_url": "postgresql+asyncpg://test:test@localhost:5432/test",
                    "secret_key": "test-secret-key-that-is-at-least-32-chars",
                    "google_client_id": "test-client-id",
                    "google_client_secret": "test-client-secret",
                    "google_redirect_uri": "https://api.example.com/auth/google/callback",
                    "oauth_allowed_redirect_urls": ["https://app.example.com"],
                    "rate_limit_login": "1000/minute",
                    "rate_limit_callback": "1000/minute",
                    **overrides,
                }
            )
            app = FastAPI()
            app.include_router(create_auth_router(config), prefix="/auth")
            app.state.identity_plan_kit = SimpleNamespace(
                auth_service=SimpleNamespace(
                    google_oauth=GoogleOAuthService(config),
                    authenticate_google=AsyncMock(return_value=(None, "access", "refresh")),
                )
            )

            def browser() -> AsyncClient:
                client = AsyncClient(
                    transport=ASGITransport(app=app), base_url="https://api.example.com"
                )
                browsers.append(client)
                return client

            return browser

        yield build
        for client in browsers:
            await client.aclose()
        await store.stop()

    @staticmethod
    async def _login_url(client: AsyncClient) -> str:
        resp = await client.get("/auth/google/login", params={"redirect_url": FRONTEND})
        assert resp.status_code == 200
        return resp.json()["data"]["url"]

    @staticmethod
    def _state(start: Response) -> str:
        assert start.status_code == 302
        location = urlparse(start.headers["location"])
        assert location.netloc == "accounts.google.com"
        return parse_qs(location.query)["state"][0]

    @staticmethod
    async def _callback(client: AsyncClient, state: str) -> Response:
        return await client.get("/auth/google/callback", params={"code": CODE, "state": state})

    async def test_normal_flow_signs_in(self, make_browser):
        browser = make_browser()()

        start = await browser.get(await self._login_url(browser))
        resp = await self._callback(browser, self._state(start))

        assert resp.status_code == 302
        assert resp.headers["location"] == FRONTEND
        assert "access_token=access" in str(resp.headers.get_list("set-cookie"))

    async def test_login_fetched_without_credentials_still_works(self, make_browser):
        """A cross-origin fetch may drop cookies; only the navigation needs them."""
        new_browser = make_browser()
        login = await new_browser().get("/auth/google/login")
        assert "set-cookie" not in login.headers

        browser = new_browser()
        start = await browser.get(login.json()["data"]["url"])
        assert (await self._callback(browser, self._state(start))).status_code == 200

    async def test_attackers_callback_url_is_rejected(self, make_browser):
        new_browser = make_browser()
        attacker, victim = new_browser(), new_browser()
        state = self._state(await attacker.get(await self._login_url(attacker)))

        resp = await self._callback(victim, state)

        assert resp.status_code == 400
        assert "set-cookie" not in resp.headers

    async def test_attack_fails_when_victim_has_own_browser_cookie(self, make_browser):
        """The attacker can make the victim open /google/start first; it doesn't help."""
        new_browser = make_browser()
        attacker, victim = new_browser(), new_browser()
        url = await self._login_url(attacker)
        state = self._state(await attacker.get(url))
        await victim.get(url)
        assert victim.cookies.get(OAUTH_BROWSER_COOKIE)

        resp = await self._callback(victim, state)

        assert resp.status_code == 400
        assert "set-cookie" not in resp.headers

    async def test_state_from_login_response_is_not_usable(self, make_browser):
        """The caller of /google/login must not learn a state the callback accepts."""
        browser = make_browser()()
        login = await browser.get("/auth/google/login")
        await browser.get(login.json()["data"]["url"])

        resp = await self._callback(browser, login.json()["data"]["state"])
        assert resp.status_code == 400

    async def test_two_tabs_can_sign_in_in_parallel(self, make_browser):
        browser = make_browser()()
        url = await self._login_url(browser)
        first = self._state(await browser.get(url))
        second = self._state(await browser.get(url))

        assert (await self._callback(browser, first)).status_code == 302
        assert (await self._callback(browser, second)).status_code == 302

    async def test_start_rejects_foreign_redirect_url(self, make_browser):
        resp = await make_browser()().get(
            "/auth/google/start", params={"redirect_url": "https://evil.com/steal"}
        )
        assert resp.status_code == 400
        assert "set-cookie" not in resp.headers

    @pytest.mark.parametrize(
        ("samesite", "expected"), [("lax", "lax"), ("strict", "lax"), ("none", "none")]
    )
    async def test_cookie_reaches_the_callback(self, make_browser, samesite, expected):
        """The callback is a navigation from Google, which never carries a Strict cookie."""
        start = await make_browser(cookie_samesite=samesite)().get("/auth/google/start")
        cookie = start.headers["set-cookie"].lower()
        assert f"samesite={expected}" in cookie
        assert "httponly" in cookie
        assert "secure" in cookie

    @pytest.mark.parametrize(
        ("redirect_uri", "expected"),
        [
            (
                "https://public.example.com/api/auth/google/callback",
                "https://public.example.com/api/auth/google/start",
            ),
            ("https://app.example.com/signed-in", "https://api.example.com/auth/google/start"),
        ],
    )
    async def test_start_url_host(self, make_browser, redirect_uri, expected):
        browser = make_browser(google_redirect_uri=redirect_uri)()
        login = await browser.get("/auth/google/login")
        assert login.json()["data"]["url"] == expected

    async def test_opt_out_returns_google_url_and_usable_state(self, make_browser):
        new_browser = make_browser(oauth_bind_state_to_browser=False)
        login = await new_browser().get("/auth/google/login")
        data = login.json()["data"]
        assert urlparse(data["url"]).netloc == "accounts.google.com"

        assert (await self._callback(new_browser(), data["state"])).status_code == 200
