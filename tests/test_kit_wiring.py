"""Regression tests for kit lifecycle wiring (audit 2026-06).

Systemic theme under test: setup() consumes objects at app-construction time
while startup() creates runtime objects. The corrected pattern is
CONSTRUCT eagerly in __init__/setup() (no I/O), CONNECT in startup().

Covers:
- Rate limiter is initialized with the configured storage BEFORE routers are
  built, so @rate_limiter.limit decorators bind the configured instance.
- startup() registers health checks on the SAME HealthChecker instance whose
  router setup() mounted (not a fresh orphaned one).
- enable_metrics=True registers middleware + /metrics router at setup().
- The process-global shutdown state is reset at startup(), so a second
  lifecycle in the same process does not serve 503 on every request.
- Caches are constructed eagerly, exposed as public properties, and the SAME
  instances are injected into the services at startup.
- Startup seeding goes through the repositories inside UoW blocks.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import APIRouter, FastAPI

from identity_plan_kit.config import IdentityPlanKitConfig
from identity_plan_kit.kit import IdentityPlanKit
from identity_plan_kit.shared import rate_limiter as rate_limiter_module
from identity_plan_kit.shared.graceful_shutdown import (
    ServiceMode,
    get_shutdown_state,
)
from identity_plan_kit.shared.metrics import MetricsMiddleware
from identity_plan_kit.shared.rate_limiter import get_rate_limiter


def _make_config(**overrides) -> IdentityPlanKitConfig:
    defaults: dict = {
        "database_url": "postgresql+asyncpg://test:test@localhost:5432/test",
        "secret_key": "test-secret-key-that-is-at-least-32-chars",
        "google_client_id": "test-client-id",
        "google_client_secret": "test-client-secret",
        "google_redirect_uri": "http://localhost:8000/auth/google/callback",
        # Seeding hits the database; lifecycle tests run without one.
        "seed_required_defaults": False,
    }
    defaults.update(overrides)
    return IdentityPlanKitConfig(**defaults)


def _make_kit(**config_overrides) -> IdentityPlanKit:
    """Kit with an external session factory so startup() needs no database."""
    return IdentityPlanKit(
        _make_config(**config_overrides),
        session_factory=MagicMock(),
        shutdown_drain_timeout=0.5,
    )


# =============================================================================
# Item 1 — Redis-backed rate limiting takes effect on the routers
# =============================================================================


class TestRateLimiterInitializedBeforeRouters:
    def test_kit_init_initializes_limiter_with_configured_storage(self) -> None:
        """__init__ must initialize the limiter with the configured storage."""
        rate_limiter_module._limiter = None  # reset module global
        IdentityPlanKit(_make_config(redis_url="redis://localhost:6399/0"))

        limiter = get_rate_limiter()
        assert limiter._storage_uri == "redis://localhost:6399/0"

    def test_route_decorators_bind_the_configured_limiter(self) -> None:
        """setup() builds routers AFTER the limiter is configured, so the
        @rate_limiter.limit decorators register on the configured instance."""
        rate_limiter_module._limiter = None
        kit = IdentityPlanKit(_make_config(redis_url="redis://localhost:6399/0"))
        configured = get_rate_limiter()

        app = FastAPI()
        kit.setup(app)

        # Router build must not have created/replaced the limiter ...
        assert get_rate_limiter() is configured
        # ... and the route decorators registered their limits on it.
        assert any(
            "google_login" in key or "refresh_tokens" in key
            for key in configured._route_limits
        )


# =============================================================================
# Items 2, 4, 9 — full lifecycle without a database
# =============================================================================


class TestKitLifecycleWiring:
    async def test_startup_registers_checks_on_mounted_health_checker(self) -> None:
        """startup() must register checks on the SAME instance whose router
        setup() mounted — not on a fresh orphaned HealthChecker."""
        kit = _make_kit(health_check_timeout_seconds=2.5)
        app = FastAPI()
        kit.setup(app)
        mounted = kit.health_checker

        await kit.startup()
        try:
            assert kit.health_checker is mounted
            assert "state_store" in mounted._checks
            # The configured timeout must survive startup (the old re-init
            # dropped it back to the 5s default).
            assert mounted._check_timeout == 2.5
        finally:
            await kit.shutdown()

    async def test_readiness_reflects_registered_checks(self) -> None:
        """/health/ready must actually run the registered checks."""
        kit = _make_kit()
        app = FastAPI()
        kit.setup(app)

        await kit.startup()
        try:
            health = await kit.health_checker.check_health()
            assert [c.name for c in health.components] == ["state_store"]
        finally:
            await kit.shutdown()

    async def test_shutdown_state_resets_on_next_startup(self) -> None:
        """A second lifecycle in the same process must not stay DRAINING."""
        kit = _make_kit()

        await kit.startup()
        await kit.shutdown()
        assert get_shutdown_state().mode is ServiceMode.DRAINING

        await kit.startup()
        try:
            state = get_shutdown_state()
            assert state.mode is ServiceMode.NORMAL
            assert state.shutdown_started_at is None
        finally:
            await kit.shutdown()

    async def test_services_receive_the_kit_cache_instances(self) -> None:
        """The caches exposed on the kit are the SAME objects the services
        use, so admin-panel invalidation through them actually works."""
        kit = _make_kit()

        await kit.startup()
        try:
            assert kit.rbac_service._cache is kit.permission_cache
            assert kit.plan_service._plan_cache is kit.plan_cache
            assert kit.plan_service._user_plan_cache is kit.user_plan_cache
            assert kit.auth_service._auth_cache is kit.auth_cache
        finally:
            await kit.shutdown()


# =============================================================================
# Item 3 — enable_metrics=True takes effect at setup()
# =============================================================================


class TestMetricsConstructedEagerly:
    def test_metrics_manager_constructed_in_init_and_wired_in_setup(self) -> None:
        metrics_manager = MagicMock()
        metrics_manager.enabled = True
        metrics_router = APIRouter()

        @metrics_router.get("")
        async def metrics() -> dict:
            return {}

        metrics_manager.create_router.return_value = metrics_router

        with (
            patch("identity_plan_kit.kit.is_prometheus_available", return_value=True),
            patch(
                "identity_plan_kit.kit.init_metrics_manager",
                return_value=metrics_manager,
            ),
        ):
            kit = IdentityPlanKit(_make_config(enable_metrics=True))

        # Constructed at __init__ — BEFORE startup().
        assert kit.metrics_manager is metrics_manager

        app = FastAPI()
        kit.setup(app)

        # Middleware registered ...
        assert any(m.cls is MetricsMiddleware for m in app.user_middleware)
        # ... and the /metrics router mounted.
        # (FastAPI >=0.16x mounts included routers lazily, so app.routes no
        # longer lists their paths; the OpenAPI schema still does.)
        assert kit.config.metrics_path in app.openapi()["paths"]

    def test_metrics_disabled_when_prometheus_unavailable(self) -> None:
        with patch("identity_plan_kit.kit.is_prometheus_available", return_value=False):
            kit = IdentityPlanKit(_make_config(enable_metrics=True))

        assert kit.metrics_manager is None

        app = FastAPI()
        kit.setup(app)
        assert not any(m.cls is MetricsMiddleware for m in app.user_middleware)


# =============================================================================
# Item 9 — cache accessors
# =============================================================================


class TestKitCacheAccessors:
    def test_caches_available_immediately_after_init(self) -> None:
        kit = IdentityPlanKit(_make_config())

        assert kit.auth_cache is not None
        assert kit.permission_cache is not None
        assert kit.plan_cache is not None
        assert kit.user_plan_cache is not None

    def test_auth_cache_is_none_when_disabled(self) -> None:
        kit = IdentityPlanKit(_make_config(auth_cache_ttl_seconds=0))
        assert kit.auth_cache is None


# =============================================================================
# Item 5 — startup seeding goes through repositories inside UoW blocks
# =============================================================================


class TestSeedRequiredDefaults:
    async def test_seeding_uses_uow_and_repository_methods(self) -> None:
        kit = IdentityPlanKit(
            _make_config(seed_required_defaults=True),
            session_factory=MagicMock(),
        )
        kit._session_factory = kit._external_session_factory

        rbac_uow = MagicMock()
        rbac_uow.rbac.ensure_role_exists = AsyncMock()
        rbac_uow_cls = MagicMock()
        rbac_uow_cls.return_value.__aenter__.return_value = rbac_uow

        plans_uow = MagicMock()
        plans_uow.plans.ensure_plan_exists = AsyncMock()
        plans_uow_cls = MagicMock()
        plans_uow_cls.return_value.__aenter__.return_value = plans_uow

        with (
            patch("identity_plan_kit.rbac.uow.RBACUnitOfWork", rbac_uow_cls),
            patch("identity_plan_kit.plans.uow.PlansUnitOfWork", plans_uow_cls),
        ):
            await kit._seed_required_defaults()

        seeded_roles = {
            call.kwargs["code"]: call.kwargs["name"]
            for call in rbac_uow.rbac.ensure_role_exists.await_args_list
        }
        assert seeded_roles == {
            "admin": "Administrator",
            kit.config.default_role_code: (
                kit.config.default_role_code.replace("_", " ").title()
            ),
        }

        seeded_plans = {
            call.kwargs["code"]: call.kwargs["name"]
            for call in plans_uow.plans.ensure_plan_exists.await_args_list
        }
        plan_code = kit.config.default_plan_code
        assert seeded_plans == {
            plan_code: f"{plan_code.replace('_', ' ').title()} Plan",
        }

    async def test_repo_seeding_methods_emit_on_conflict_do_nothing(self) -> None:
        from sqlalchemy.dialects import postgresql

        from identity_plan_kit.plans.repositories.plan_repo import PlanRepository
        from identity_plan_kit.rbac.repositories.rbac_repo import RBACRepository

        session = AsyncMock()
        rbac_repo = RBACRepository(session)
        await rbac_repo.ensure_role_exists(code="admin", name="Administrator")
        stmt = session.execute.call_args[0][0]
        sql = str(stmt.compile(dialect=postgresql.dialect()))
        assert "INSERT INTO roles" in sql
        assert "ON CONFLICT (code) DO NOTHING" in sql

        session = AsyncMock()
        plan_repo = PlanRepository(session)
        await plan_repo.ensure_plan_exists(code="free", name="Free Plan")
        stmt = session.execute.call_args[0][0]
        sql = str(stmt.compile(dialect=postgresql.dialect()))
        assert "INSERT INTO plans" in sql
        assert "ON CONFLICT (code) DO NOTHING" in sql


if __name__ == "__main__":
    pytest.main([__file__, "-v"])


# =============================================================================
# Logging ownership — a host app that configures logging keeps its setup
# =============================================================================


def test_kit_configures_logging_by_default() -> None:
    with patch("identity_plan_kit.kit.configure_logging") as configure:
        _make_kit()
    configure.assert_called_once()


def test_kit_leaves_logging_alone_when_host_owns_it() -> None:
    with patch("identity_plan_kit.kit.configure_logging") as configure:
        _make_kit(configure_logging=False)
    configure.assert_not_called()


# =============================================================================
# Token cleanup — revoked tokens survive until expiry + retention
# =============================================================================


async def test_cleanup_expired_tokens_passes_configured_retention() -> None:
    from datetime import timedelta

    kit = _make_kit(token_cleanup_retention_days=10)
    uow = MagicMock()
    uow.tokens.cleanup_expired = AsyncMock(return_value=3)
    uow_cm = MagicMock()
    uow_cm.__aenter__ = AsyncMock(return_value=uow)
    uow_cm.__aexit__ = AsyncMock(return_value=False)

    with patch("identity_plan_kit.auth.uow.AuthUnitOfWork", return_value=uow_cm):
        deleted = await kit.cleanup_expired_tokens(batch_size=50)

    assert deleted == 3
    uow.tokens.cleanup_expired.assert_awaited_once_with(batch_size=50, retention=timedelta(days=10))


def test_token_cleanup_retention_defaults_to_seven_days() -> None:
    assert _make_config().token_cleanup_retention_days == 7
