# IdentityPlanKit — Final Security & Correctness Audit

**Date:** 2026-06-10
**Scope:** Confirmed findings only — each survived an adversarial verifier and a no-speculative-changes judge. Near-duplicates (same root cause in multiple locations) have been merged.

**Tally after merge:** 2 × P0, 9 × P1, 18 × P2, 15 × P3.

A note on three factual corrections the verifiers surfaced, folded into the relevant findings below: the OAuth-takeover `@gmail.com` illustration is technically wrong (you cannot own a `@gmail.com` address) but the vulnerability is real for federated/Workspace/custom domains; spurious circuit-breaker opens return **503** (`CircuitBreakerError`), not 500; and the dropped-header bug only affects **401 `WWW-Authenticate`** (slowapi's `RateLimitExceeded` subclasses Starlette's `HTTPException` and is not routed through the custom handler, so the 429 `Retry-After` claim does not apply).

---

## P0 — Ship immediately

### Plans

**Quota idempotency cache key is client-controlled and unscoped — quota + feature-gate bypass**
`src/identity_plan_kit/plans/services/plan_service.py:463`
`check_and_consume_quota` builds the state-store key as `f"{QUOTA_IDEMPOTENCY_PREFIX}{idempotency_key}"` with no `user_id`, `feature_code`, or `amount` scoping, and on a cache hit returns the cached `UsageInfo` **before** any plan lookup, expiry check, feature-availability check, or quota consumption. The key comes straight from the client `X-Idempotency-Key` header (only truncated to 128 chars in `dependencies.py:127-128`). The state store is initialized by default (`kit.py:337`, in-memory fallback) and the TTL defaults to 60s. Reachable today by any authenticated user: (a) replay the same header to run a `consume>0` endpoint unlimited times while being charged 1 unit per 60s window; (b) a user with **no plan or without the feature** reuses any key another user consumed within the TTL and passes `requires_feature` for any feature — the cached result is returned without validating user, plan, or even that the cached `feature_code` matches the request.
**Fix:** scope the key server-side — `f"{QUOTA_IDEMPOTENCY_PREFIX}{user_id}:{feature_code}:{amount}:{idempotency_key}"` — and verify `cached.get("feature_code") == feature_code` before returning.

### Auth

**OAuth account linking ignores `email_verified` — account takeover via unverified Google identity**
`src/identity_plan_kit/auth/repositories/user_repo.py:273` (decision point) · `src/identity_plan_kit/auth/services/auth_service.py:286-293` (caller)
`get_or_create_with_provider` links a Google identity to a pre-existing user purely by email match (`get_by_email` → `add_provider` → `return user, False`). `google_user.email_verified` is fetched (`oauth_service.py:384`, defaults to `False`) but used **only** as the stored `is_verified` flag for newly-created users; the link-to-existing path never gates on it. An attacker controlling a Google-federated/Workspace identity that asserts `victim@<domain>` with `email_verified=false` gets their provider `sub` permanently attached to the victim's existing account and is issued the victim's access + refresh tokens. After linking, all future logins succeed via `get_by_provider` with no email check. Google's OIDC guidance mandates trusting the email claim only when `email_verified` is true.
**Fix:** in `authenticate_google`, reject the flow (raise `OAuthError`) when `email_verified` is `False` before calling `get_or_create_with_provider`; only allow email-based auto-linking for verified emails. The `get_by_provider` identity-match path is unaffected.

---

## P1 — High priority

### Auth — refresh / logout / theft detection

**Concurrent duplicate refresh can falsely trip theft detection and deactivate a legitimate account**
`src/identity_plan_kit/auth/services/auth_service.py:447` (loser re-check) · `:570` (winner write)
Two simultaneous refreshes with the same token (multi-tab wakeup — the exact case the idempotency cache exists for). The winner takes the `FOR UPDATE` row lock, revokes, commits, and writes the idempotency entry only **after** commit. The loser, blocked on `get_by_hash_any(..., for_update=True)`, unblocks the instant the winner commits, sees the revoked row, and re-checks the idempotency key. The loser's Redis `GET` races the winner's post-commit Redis `SET` (window = winner's encrypt + SET round-trip, comparable to the loser's wakeup latency). When the loser reads a miss, it falls past the tombstone check into the reuse-detection branch: `revoke_all_for_user` + `deactivate(reason="token_theft_suspected")`. A benign double refresh locks a legitimate user out of their account. The in-code comment claims the re-check closes this race; it only closes the pre-commit half.
**Fix:** before escalating in the revoked branch, treat a token whose `revoked_at` is within a short grace window (e.g. the idempotency TTL) as a benign concurrent retry — raise `TokenInvalidError` without revoke-all/deactivate (optionally re-poll the idempotency key once). Note: writing the idempotency entry *inside* the UoW conflicts with a regression-tested post-commit invariant (`TestIdempotencyCacheWriteOrdering`), so the grace-window approach is preferred.

**`logout(everywhere=True)` writes no tombstones — a stale tab's next refresh deactivates the account**
`src/identity_plan_kit/auth/services/auth_service.py:600`
The everywhere branch calls only `revoke_all_for_user(user_id)`; unlike the single-token branch it writes no logout tombstone and clears no idempotency entries. After "log out of all devices," any other open tab firing its scheduled silent refresh presents a now-revoked token, misses both the idempotency and tombstone checks, and falls into reuse detection → `deactivate(reason="token_theft_suspected")`. A user who clicks "log out everywhere" with a second tab open gets their account auto-deactivated and needs admin reactivation.
**Fix:** in the everywhere branch write a per-user tombstone (`logout_tombstone_user:{user_id}` with the logout timestamp, TTL = refresh-token lifetime) and consult it in the revoked-token branch before escalating: if `revoked_at >=` the user-level logout time, raise `TokenInvalidError("Session ended")` instead of deactivating.

**Single-session logout never revokes the refresh token — cookie path excludes the logout endpoint**
`src/identity_plan_kit/auth/handlers/oauth_routes.py:563` (cookie path) · `:329` (logout reads cookie)
The refresh cookie is scoped `Path=/auth/refresh`, but logout lives at `/auth/logout`. Per RFC 6265 path-matching the browser never sends the cookie to logout, so `refresh_token` is always `None`, and `AuthService.logout` (with the default `everywhere=False`) enters neither the revoke nor the tombstone branch — `tokens_revoked` stays 0. The refresh token remains valid server-side for up to 30 days after logout; only the client-side cookie is cleared, and the entire logout-tombstone/theft-detection mechanism is dead code via the built-in route. Reproducible today: log in, `POST /auth/logout`, replay the saved refresh cookie against `/auth/refresh` — it still rotates. (Verifiers split P1/P2; graded P1 because a designed security control is silently inert for every default-flow consumer.)
**Fix:** scope the refresh cookie to the auth prefix (`path=f"{config.api_prefix}{config.auth_prefix}"`) so it reaches both `/refresh` and `/logout`, and mirror in `_clear_auth_cookies`.

### Auth / Shared — rate limiting

**Redis-backed rate limiting never takes effect — routes bind the in-memory limiter created before `init_rate_limiter()`**
`src/identity_plan_kit/auth/handlers/oauth_routes.py:74` · `src/identity_plan_kit/shared/rate_limiter.py:118` · `src/identity_plan_kit/kit.py:353` (also `plans/handlers/plan_routes.py:31`)
`kit.setup()` builds routers at app-construction time; `create_auth_router`/`create_plans_router` call `get_rate_limiter()` then, lazily creating a default in-memory `Limiter` (`storage_uri=None`). Every `@rate_limiter.limit(...)` decorator binds that instance (slowapi's wrapper calls `self._check_request_limit` on the decorating limiter). `kit.startup()` later calls `init_rate_limiter(storage_uri=redis_url)`, which builds a **new** Redis-backed `Limiter` and replaces the module global — but no route ever consults it. With `IPK_REDIS_URL` set for multi-instance/multi-worker deployment (the exact scenario the startup warning at `kit.py:343-349` prescribes), login/refresh/callback limits are silently per-process: N workers × M replicas multiplies the brute-force budget, limits reset on restart, and the startup log falsely reports `backend=redis`. The codebase already applies lazy resolution to the state store (comment at `oauth_routes.py:75-77`) but missed the limiter.
**Fix:** initialize the limiter before routers are created (call `init_rate_limiter` in `__init__`/`setup` — it does no I/O, storage connects lazily), or resolve the limiter lazily per request.

### RBAC

**Permission cache keyed by `user_id` but populated from caller-supplied `role_id` — role-change revocation defeated**
`src/identity_plan_kit/rbac/services/rbac_service.py:92`
`get_user_permissions(user_id, role_id)` caches by `user_id`, fetches permissions for the `role_id` argument, and returns the cached set on hit regardless of the passed `role_id`. The library's own `requires_permission` dependency passes `role_id = user.role_id` resolved from the auth cache at request time. Sequence: an in-flight request resolves `CurrentUser` with role A; an admin demotes the user to role B, commits, and correctly calls `invalidate_user_cache(user_id)`; the in-flight request then misses the freshly-invalidated cache, captures `fetched_at` *after* the invalidation, fetches role A's still-existing permissions, and the stale-write guard **accepts** the write (the staleness lives in the `role_id` argument, not the fetch timestamp). For the full TTL, every request for that user — including ones freshly authenticated as role B — is authorized with the revoked role A's permissions. The auth cache continuing to serve the old `role_id` makes the re-poisoning near-deterministic, not just a millisecond race.
**Fix:** include `role_id` in the cache key (`f"{user_id}:{role_id}"`), or store `role_id` alongside the set and treat a mismatch on `get()` as a miss.

### Caches — distributed clock

**Cross-process `time.monotonic()` comparison breaks Redis stale-write prevention in all four Redis caches**
`plans/cache/plan_cache.py:709` · `plans/cache/user_plan_cache.py:617` · `auth/cache/auth_cache.py:627` · `rbac/cache/permission_cache.py:601` (plus `invalidate_all` variants and `get_fetch_timestamp()` at e.g. `user_plan_cache.py:86-88`)
All four Redis caches store the invalidating process's `time.monotonic()` into Redis and compare it inside `LUA_SET_WITH_TIMESTAMP_CHECK` against a `fetched_at` produced by `time.monotonic()` on the *caching* process. `CLOCK_MONOTONIC` has an arbitrary per-host epoch (time since boot), so across hosts the comparison resolves stale-vs-fresh by **relative host uptime, not event order** — meaningless in exactly the "multiple instances behind a load balancer" deployment these classes are documented for. Two failure modes: (a) a longer-uptime instance's in-flight stale read passes the guard after a shorter-uptime instance's invalidation → stale plan/limits/permissions (or a deactivated user / revoked permission) served cache-wide for the full TTL — the precise race the guard was built to prevent; (b) reversed uptimes → every `set()` from the shorter-uptime instance is rejected for 2× TTL, silently disabling its cache. The InMemory variants are correct (single process).
**Fix:** source both sides from one clock for the Redis backends — store/compare Redis server time (`redis.call("TIME")` inside the Lua script, and a `TIME`-derived `get_fetch_timestamp()` captured before the DB read), or use `time.time()` (NTP-synced wall clock) on all hosts. Keep `time.monotonic()` for the in-memory backends.

### Shared — circuit breaker

**CircuitBreaker can lock into HALF_OPEN forever — excluded exceptions consume half-open slots that are never released**
`src/identity_plan_kit/shared/circuit_breaker.py:223`
In HALF_OPEN, each allowed call increments `_half_open_calls`, which is reset only on the transition *into* half-open. A call raising an *excluded* exception (`except self.exclude_exceptions: raise`) records neither success nor failure and never releases its slot. `GoogleOAuthService` configures `exclude_exceptions=(OAuthError,)` and `_do_exchange` raises `OAuthError` on any Google 4xx. Sequence: Google outage → 5 failures → OPEN; after 60s → HALF_OPEN; the next 3 OAuth exchanges hit expired/replayed auth codes (`invalid_grant`, common right after an outage) → `_half_open_calls == 3`, no failure recorded → `_should_allow_request()` is permanently `False`, the state never re-OPENs (so the recovery-timeout path never runs), and every OAuth login returns 503 until process restart.
**Fix:** release the half-open slot in the excluded-exception branch (decrement `_half_open_calls` under the lock), i.e. treat any completed probe — success, failure, or excluded — as freeing the slot.

### Plans — billing logic

**Scheduled cancellation (`immediate=False`) revokes access immediately, violating the documented contract**
`src/identity_plan_kit/plans/repositories/plan_repo.py:251`
`cancel_plan` documents that `immediate=False` keeps the plan active until `ends_at` (with a Stripe scheduled-cancellation example). `cancel_user_plan(immediate=False)` sets `is_cancelled=True` while keeping `ends_at`, but every read path excludes cancelled rows: `get_user_active_plan_with_details` hard-codes `is_cancelled.is_(False)` and `get_user_active_plan` applies the same filter by default. After the cache invalidation that `cancel_plan` performs, the next `requires_plan`/`requires_feature`/`check_and_consume_quota` call raises `UserPlanNotFoundError` (402). A user who paid through period-end instantly loses access; `immediate=True` and `immediate=False` are behaviorally identical. This filter was introduced in commit `3c09863` ("fix: many concurrency, efficiency issues") — a silent regression of the public contract, not a deliberate API change. The repo docstring asserts the opposite intent, so the code carries two contradictory documented contracts.
**Fix:** pick one contract. To match the public API and standard billing semantics, treat `is_cancelled` rows as active until `ends_at` on read/quota paths (drop the `is_cancelled` filter from the default read paths; keep it only where re-assignment/renewal logic needs it). If the restrictive behavior is intended instead, fix the `cancel_plan` docstrings and make `immediate=False` meaningful.

### Lifecycle

**Mounted `/health` routes use a checker with zero registered checks — readiness reports "ready" while DB/Redis are down**
`src/identity_plan_kit/kit.py:409`
`kit.setup()` mounts `self.health_checker.router` (HealthChecker A, lazily created via the property). `kit.startup()` then calls `init_health_checker(version=__version__)`, which **always** constructs a fresh HealthChecker B with a fresh router and registers the `database`/`state_store` checks on B. The route handlers close over A, whose `_checks` dict is permanently empty, so `GET /health` returns 200 with `components: []` and `GET /health/ready` returns 200 "ready" even when Postgres and Redis are unreachable — Kubernetes routes traffic to broken pods and rollouts won't halt. Reproduced live by replaying the documented `FastAPI(lifespan=kit.lifespan); kit.setup(app)` sequence. Bonus defect on the same line: the re-init drops `check_timeout=self._config.health_check_timeout_seconds`, so the configured timeout is ignored.
**Fix:** in `startup()` reuse the existing instance (`checker = self.health_checker`, which already passes the configured timeout) and register the checks on it; remove the second `init_health_checker()` call (or make it idempotent for the kit path).

---

## P2 — Should fix

### Auth

**Logout deletes the wrong refresh-idempotency key, so replaying the predecessor token after logout returns live tokens**
`src/identity_plan_kit/auth/services/auth_service.py:618`
The idempotency entry from a rotation A→B is keyed by `hash(A)` (the presented token), but the client's cookie then holds B. At logout the handler computes the key from B and deletes `token_refresh:hash(B)` — never populated — leaving `token_refresh:hash(A)` → {access, B} alive. Within the idempotency TTL (default 30s, max 120s) after logout, replaying token A hits the step-1 idempotency path, which checks only `user.is_active` (not token revocation or tombstone), and returns a working access token plus B. The `everywhere=True` branch does no state-store cleanup at all, so the same replay works after "logout everywhere." Exposure is bounded (B is revoked/tombstoned, so the chain can't be renewed) but a post-logout access token is still issued.
**Fix:** in the step-1 idempotency-hit path, verify the cached refresh token's DB row exists and is unrevoked before returning the cached pair — this closes both the single and everywhere variants regardless of key bookkeeping, and the now-dead delete can be removed.

**Unwrapped `state_store.delete` inside the logout UoW — a Redis outage rolls back token revocation and fails logout**
`src/identity_plan_kit/auth/services/auth_service.py:619`
Inside `logout()`'s UoW block, after revoking the refresh token, `await state_store.delete(idempotency_key)` runs with no exception handling, while the adjacent tombstone write *is* wrapped in best-effort try/except. With `RedisStateStore` in CLOSED circuit state, `delete` re-raises `ConnectionError`/`TimeoutError` after 3 retries; the exception propagates out of the UoW, `__aexit__` rolls back, the token revocation is discarded, and the user gets a 500 with their refresh token still valid. Trigger: Redis unreachable for ~1.5s during a logout.
**Fix:** wrap the delete in the same best-effort try/except as the tombstone write (a missed delete only extends the 30s idempotency window). Fixing the wrong-key finding above makes this call removable entirely.

**Documented "empty string clears `picture_url`" contract is broken — clearing the profile picture is impossible**
`src/identity_plan_kit/auth/handlers/oauth_routes.py:446`
`UpdateProfileRequest` documents `pictureUrl: ""` as "clear," and its validator converts `""` → `None`. But the handler then treats `None` as "field not provided" (`if body.picture_url is not None`), so `picture_url_arg` stays `UNSET` and the repo leaves the column unchanged. `PATCH /auth/profile {"pictureUrl": ""}` alone returns 400 ("at least one field…"); combined with another field it silently keeps the old picture. Explicit `null` maps to `UNSET` too, so no input can clear the picture. The dead `if body.picture_url else None` branch shows the handler predates the validator. (The project's own integration tests `test_clear_picture_url`/`test_clear_then_set_picture` would fail; they need testcontainers, hence the latent regression.)
**Fix:** mirror the metadata handling — `if "picture_url" in body.model_fields_set: picture_url_arg = body.picture_url` (the validator already maps `""` → `None` → clear) — and include that check in the at-least-one-field guard.

### Plans

**`set_all` (all-plans list) bypasses stale-write rejection — stale list re-cached for full TTL after an invalidation races a cold fill**
`src/identity_plan_kit/plans/cache/plan_cache.py:690`
`RedisPlanCache.set_all` writes `ALL_PLANS_KEY` with a plain `SETEX` (no Lua timestamp check); `InMemoryPlanCache.set_all` checks only `_global_invalidated_at`, not the per-key stamps that `invalidate(plan_code)` writes. Sequence: request A fills `get_all_plans()` on a cold cache from the DB (old `pro` limits); an admin updates `pro` and calls `invalidate_plan_cache('pro')` (deletes the all-plans entry, records the per-key stamp); A's `set_all()` is then accepted unconditionally, re-installing the pre-update list for the full TTL — while `get_plan('pro')` correctly returns fresh data (its per-plan `set()` *is* rejected). Inconsistent reads between the two endpoints.
**Fix:** Redis — write `ALL_PLANS_KEY` through a Lua script that rejects when a global/per-plan invalidation stamp is newer than `fetched_at` (or also bump a global stamp in `invalidate(plan_code)`). InMemory — record `_all_plans_invalidated_at` in `invalidate()`/`invalidate_all()` and have `set_all` compare `fetched_at` against it.

**External-session mode breaks "after commit" ordering — quota idempotency record and cache written before the caller's transaction commits**
`src/identity_plan_kit/plans/services/plan_service.py:615`
`check_and_consume_quota` (and `assign_plan`/`cancel_plan`/`extend_plan`/`update_plan_limits`) accept a documented `session=` parameter for transaction participation. With an external session, `BaseUnitOfWork.__aexit__` is a no-op (no commit on block exit), yet the code writes the quota idempotency record (and sets/invalidates the user-plan cache) immediately after the block under a comment claiming it runs "AFTER UoW commit." If an integrator wraps quota consumption plus their own write in one transaction that then rolls back, the quota increment is undone but the idempotency record (in the state store, outside the DB transaction) survives — a retry with the same key returns phantom success with no quota consumed. The same mode caches plan data read through the caller's uncommitted session, and invalidates pre-commit, into the shared cache.
**Fix:** when the UoW does not own the session, defer post-commit side effects — skip the idempotency write/cache mutation in external-session mode (and reject `idempotency_key` together with `session=` via `ValueError`), or register them via SQLAlchemy's `after_commit` event so they run only if/when the caller commits.

**`check_feature_access()` skips the `is_expired` check on cache hit that every sibling method performs**
`src/identity_plan_kit/plans/services/plan_service.py:355`
On a user-plan cache hit, `check_feature_access` returns `limit is not None` using the cached plan and discards the `UserPlan` without checking `is_expired`. The three sibling consumers of the same cache all guard expiry (`check_and_consume_quota:517`, `get_usage_info:687`, `get_user_plan_with_details:1305`). A plan with `ends_at=yesterday` cached mid-TTL is served as granting access while `check_and_consume_quota` for the same user correctly raises `PlanExpiredError` — the service contradicts itself, and an integrator gating a feature on `check_feature_access` grants access to an expired plan for up to the TTL (default 300s). The DB-miss path is correct, so this is purely a cache-hit divergence.
**Fix:** on cache hit, `if user_plan.is_expired: await self._user_plan_cache.invalidate(user_id); return False` before checking the feature limit — mirroring `get_user_plan_with_details`.

**`requires_plan` dependency bypasses `UserPlanCache` — 2 DB queries on every request to every guarded endpoint**
`src/identity_plan_kit/plans/dependencies.py:55`
The per-request `requires_plan()` calls `get_user_plan(user.id)`, which unconditionally opens a UoW and runs `get_user_active_plan` (a SELECT plus a `selectinload` for the plan relationship) with **no cache check** — unlike the sibling `requires_feature`, which reads the same `UserPlanCache` on hit. Every request to a `@requires_plan(...)` endpoint pays 2 DB queries even when the plan was cached milliseconds earlier by `requires_feature`.
**Fix:** route `requires_plan` through `get_user_plan_with_details(user.id)` (raising `UserPlanNotFoundError` on `None`), or add the cache check (including the `is_expired` invalidation) to `get_user_plan`. Preserve the `UserPlanNotFoundError` and cancelled-plan semantics.

### Caches / Shared — resilience

**`redis.ResponseError` propagates raw out of `RedisPlanCache`/`RedisAuthCache` — Redis OOM turns cold-cache reads into 500s**
`src/identity_plan_kit/plans/cache/plan_cache.py:509` (and `auth/cache/auth_cache.py:478`)
`_execute_with_retry` catches only `(ConnectionError, TimeoutError, OSError)`. `ResponseError` — raised by a real Redis at `maxmemory`/`noeviction` ("OOM command not allowed…") on the `SETEX`/`EVAL` write — is not caught, does not trip the circuit breaker, and escapes the cache method. The other two Redis caches handle it (`RedisPermissionCache` records a failure and re-raises by design; `RedisUserPlanCache` retries and swallows). Combined with unwrapped service call sites — `plan_service.py:323` (`get_plan`) and `:1446` (`get_all_plans`) — every cold-cache `GET /plans` raises an unhandled `ResponseError` → HTTP 500, even though the DB data is already in hand. Violates `cache-standards.md` ("best-effort cache writes — wrap in try/except, log failures"); the codebase complies everywhere else (`auth_service.py:207-210`, `plan_service.py:597-609,721-733`).
**Fix:** treat `ResponseError` as a non-retryable failure inside `_execute_with_retry` (record one circuit failure, log, return `None`) as `RedisPermissionCache` does, and/or wrap the `plan_service` cache writes at `:323`/`:1446` in best-effort try/except.

**Redis circuit-breaker failure counter never resets on success while CLOSED — failures accumulate over process lifetime and open the circuit spuriously**
`src/identity_plan_kit/shared/circuit_breaker.py:160` · `shared/state_store.py:414` · `plans/cache/plan_cache.py:467` (also `auth/cache/auth_cache.py:436`, `plans/cache/user_plan_cache.py:398`)
`_record_success` clears the failure counter only on the HALF_OPEN→CLOSED transition; a success while CLOSED never resets it, and `_record_failure` increments unconditionally toward the threshold of 5. So the 5th failure *ever* — even with thousands of interleaved successes over days — opens the circuit for the recovery window (30s/60s) on a perfectly healthy backend. For the shared `CircuitBreaker` (wired into `GoogleOAuthService`) this 503s OAuth logins; for the Redis state store it blocks the `google_login` handler's `state_store.set`; for the caches it dumps read load onto Postgres. `RedisPermissionCache._record_success` was already fixed and documents this as a defect — the other classes diverge. (Graded P2 for the OAuth-login impact; the cache instances are P3.)
**Fix:** when state is CLOSED, reset the failure counter to 0 on success (consecutive-failure semantics) — apply to `CircuitBreaker`, `RedisStateStore`, and the three Redis caches.

### Shared

**`BaseUnitOfWork.__aexit__` leaks the session/connection when `commit()` or `rollback()` raises**
`src/identity_plan_kit/shared/uow.py:149`
There is no try/finally around the commit/rollback branch, so an exception from `commit()` (Postgres failover/dropped connection, `statement_timeout` firing on COMMIT, deferred-constraint violation) skips `await self._session.close()` and never clears `self._session`. The checked-out pool connection is reclaimed only by GC ("garbage collector is trying to clean up non-checked-in connection"; async engines can't await a graceful close). Every feature UoW (Auth/Plans/RBAC) inherits this; during a DB blip with retrying traffic each failed commit strands a pool slot, extending the outage past DB recovery until the pool is exhausted. Contrast `DatabaseManager.session()`, which uses `async with` and always closes.
**Fix:** wrap the commit/rollback in try/finally (`finally: await self._session.close(); self._session = None`); optionally rollback in the except path before close.

**Custom `http_exception_handler` drops `HTTPException.headers`, losing `WWW-Authenticate` on the library's own 401s**
`src/identity_plan_kit/exception_handlers.py:453`
`register_exception_handlers()` replaces Starlette's default handler (which preserves `exc.headers`) with one that builds a fresh `JSONResponse` via `create_error_response()` and never copies `exc.headers`. The auth dependency raises `HTTPException(401, headers={"WWW-Authenticate": "Bearer"})` in four places, so any request with a missing/expired/invalid token returns a 401 **without** the `WWW-Authenticate` header the code explicitly sets (RFC 7235 violation; breaks clients that key on it). Reproduced live. (Note: the original finding's 429 `Retry-After` claim does not hold — slowapi's `RateLimitExceeded` subclasses Starlette's `HTTPException`, not FastAPI's, and is not routed through this handler.)
**Fix:** merge `exc.headers` into the response — `response = create_error_response(...); if exc.headers: response.headers.update(exc.headers); return response`.

**Lockout failure counter is a non-atomic read-modify-write across processes — parallel failed logins lose increments**
`src/identity_plan_kit/shared/lockout.py:229`
`record_failure` serializes `get → +1 → set` with a per-process `asyncio.Lock`. The `StateStore` protocol has no atomic increment, and `RedisStateStore.set` is a plain `SETEX` (last-write-wins). In any multi-worker/multi-instance deployment on Redis — the configuration `kit.py:343-349` explicitly recommends for correctness — concurrent failed logins across workers each read the same `attempts` and write `N+1`, losing increments and delaying the lockout `authenticate_google` relies on (default `max_attempts=5`). An attacker firing parallel invalid OAuth codes across workers undercounts toward the threshold.
**Fix:** add an atomic `increment(key, ttl_seconds) -> int` to the `StateStore` protocol (Redis: `INCR` + `EXPIRE`/small Lua; in-memory: increment under the existing lock) and use it for both the per-`(id,ip)` and id-only counters.

### Admin

**Bundled SQLAdmin panel mutates users/roles/permissions/plans without invalidating any cache**
`src/identity_plan_kit/admin/views.py:179`
`BaseAdminView.insert_model/update_model/delete_model` write directly via SQLAdmin and never touch `AuthCache`/`PermissionCache`/`PlanCache`/`UserPlanCache`; `on_model_change` is an empty stub and the defined `ADMIN_CACHE_INVALIDATED` audit event is never emitted. Through the shipped admin UI today: (1) deactivating a user leaves the cached active user serving full API access for up to `auth_cache_ttl_seconds` (default 60s); (2) changing a user's `role_id` keeps the old role's permissions live (stale `role_id` in auth cache + `user_id`-keyed permission cache); (3) deleting a `RolePermission` leaves the permission granted for the permission-cache TTL; (4) editing a `PlanLimit` keeps the old quota for up to 300s. The service layer treats these invalidations as mandatory (`auth_service.py:549-555`, `rbac_service.py:239-255`).
**Fix:** wire invalidation into the admin write paths — override `on_model_change`/`on_model_delete` per view (`UserAdmin` → `auth_cache.invalidate(pk)` + `permission_cache.invalidate(pk)`; `RolePermissionAdmin`/`PermissionAdmin`/`RoleAdmin` → `permission_cache.invalidate_all()`; plan views → `plan_cache.invalidate_all()` + `user_plan_cache.invalidate_all()`; `UserPlanAdmin` → `user_plan_cache.invalidate(user_id)`), emitting `ADMIN_CACHE_INVALIDATED`.

### Lifecycle / Config

**Startup seeding writes to the DB with raw SQL outside any UoW/repository**
`src/identity_plan_kit/kit.py:465`
`_seed_required_defaults()` opens a bare session, runs raw `text()` `INSERT … ON CONFLICT DO NOTHING` for roles and plans, and calls `session.commit()` directly — bypassing the UoW and repository layers and violating CLAUDE.md ("All DB writes MUST use UoW", "no skipping layers"). Runs on every boot (`seed_required_defaults` defaults to `True`). The code is functionally correct (parameterized, idempotent) but architecturally non-compliant; one verifier argued for P3 on that basis, the other held P2 as a CRITICAL-mandate violation executing on every startup.
**Fix:** add idempotent get-or-create methods (`INSERT … ON CONFLICT DO NOTHING` via the ORM `insert()` construct) on `RBACRepository`/`PlanRepository` and call them inside `RBACUnitOfWork`/`PlansUnitOfWork` blocks.

**`enable_metrics=True` is silently dead under documented usage**
`src/identity_plan_kit/kit.py:600`
`setup()` registers `MetricsMiddleware` and the `/metrics` router only when `_metrics_manager is not None`, but `_metrics_manager` is assigned exclusively in `startup()` (which runs after `setup()` in the lifespan). A consumer who sets `enable_metrics=True` and installs the extra gets no middleware, `/metrics` → 404, zero `ipk_*` metrics — and the setup log even reports `metrics_enabled=False`. No documented call order can fix it (FastAPI middleware can't be added post-start). Reproduced live.
**Fix:** initialize the metrics manager eagerly in `__init__`/`setup()` when `config.enable_metrics and is_prometheus_available()` (it needs no I/O) so the middleware and router register at setup time; keep the startup log line.

**`IdentityPlanKitConfig.from_env(prefix=...)` crashes on list-typed fields (`oauth_allowed_redirect_urls`)**
`src/identity_plan_kit/config.py:627`
`from_env` passes raw `os.environ` strings as init kwargs and calls `cls(**kwargs)`, which goes through plain pydantic validation — that does **not** JSON-decode strings into lists (only the pydantic-settings env source does). So `from_env(prefix="MYAPP_")` with `MYAPP_OAUTH_ALLOWED_REDIRECT_URLS='["https://myapp.com"]'` raises `ValidationError` at startup, while the identical value via `IPK_…` works. The custom-prefix `from_env` path is documented public API; there is no way to configure OAuth redirect URLs (or any list field) through it. Reproduced.
**Fix:** JSON-decode values destined for non-scalar fields before passing as kwargs (try `json.loads` when the field annotation is `list`/`dict`), or implement `from_env` via the pydantic-settings env source so its parsing applies uniformly.

**Global shutdown state is never reset — after `kit.shutdown()`, any subsequent startup in the same process serves 503 on every request**
`src/identity_plan_kit/kit.py:510`
`shutdown()` puts the process-global `ShutdownState` into `DRAINING` and nothing ever restores `NORMAL` (`startup()` doesn't touch it; `exit_degraded_mode` only handles `DEGRADED`). `GracefulShutdownMiddleware` then 503s every request. Standard FastAPI testing patterns — two sequential `with TestClient(app):` blocks, or two lifespan cycles in one pytest process — hit this: the first block's lifespan exit drains, the second block's startup succeeds but every request returns `503 {"error": "Service is shutting down"}`. The project's own integration fixture manually resets the global with the comment "Reset global shutdown state from any prior test" — the authors already worked around it; consumers can't.
**Fix:** at the top of `startup()`, `await get_shutdown_state().set_mode(ServiceMode.NORMAL)` and clear `shutdown_started_at`, or make `ShutdownState` per-kit instead of a module global.

### Shared — lockout window

**Lockout attempt window is not honored — counter TTL is refreshed on every failure, so old attempts still count**
`src/identity_plan_kit/shared/lockout.py:243`
`LockoutConfig.attempt_window_seconds` is documented "failed attempts older than this are not counted," but the implementation stores a single cumulative counter and rewrites it with a fresh TTL on every failure (both backends renew TTL on `set`). The count only resets after a full window of inactivity; no per-attempt timestamps are kept. With defaults (5 attempts / 900s), a user mistyping once every 10 minutes accumulates 5 over 50 minutes and is locked out — even though no 15-minute window held more than one or two failures. The bug fails *closed* (over-strict), so the impact is premature lockout of legitimate slow-failing users, not a security weakening. (Verifiers graded P3.)
**Fix:** store per-attempt timestamps and prune entries older than the window before counting, or set the TTL only on counter creation (preserve remaining TTL on increments), or correct the docstring to describe the actual sliding-inactivity semantics.

> _(Note: the lockout-window finding's final grade is P3; listed here adjacent to its sibling for the maintainer's convenience — it belongs in the P3 tier below.)_

---

## P3 — Low priority / standards compliance

### Models — N+1 prevention (`database-patterns.md` rule)

**Seven relationships do not use `lazy="noload"` as mandated**
`plans/models/plan_limit.py:50` (`plan`) & `:56` (`feature`) · `plans/models/plan_permission.py:40` (`plan`) & `:46` (`permission`) · `plans/models/feature_usage.py:67` (`feature`) · `auth/models/refresh_token.py:64` (`user`) · `auth/models/user_provider.py:42` (`user`)
`database-patterns.md` requires `lazy="noload"` on all relationships with explicit per-query `selectinload`. Four relationships default to `lazy="select"` and three hardcode `lazy="selectin"`. Every other model complies and several cite the rule in comments, so these are drift, not a divergent-by-design pattern. No runtime crash is reachable today — repositories always pass explicit `selectinload`, conversion helpers raise descriptive errors on unloaded relations, and SQLAdmin applies its own eager-load options — so this is standards compliance with a latent `MissingGreenlet` hazard (default-lazy) / minor redundant `SELECT` (selectin).
**Fix:** set `lazy="noload"` on all seven and add explicit `.options(selectinload(...))` to the few queries that need the previously-`selectin` relations (`usage_repo.get_all_usage` already does so).

### Plans

**`update_user_plan` re-fetches the row (2 extra queries) after UPDATE instead of enriching the entity** — `plans/repositories/plan_repo.py:591`
`layer-standards.md` requires "enrich entities directly after update instead of re-fetching." The method does `UPDATE … RETURNING id` then `get_user_plan_by_id` (SELECT + `selectinload`), while both callers (`extend_plan`, `update_plan_limits`) already hold the row-locked, fully-populated `UserPlan`. Each renewal/limits webhook runs ~5 queries where 3 suffice.
**Fix:** build the returned entity via `dataclasses.replace()` on the loaded locked entity (have `update_user_plan` return success/row-count), or use `RETURNING *` and construct from the returned row.

**Service raises bare `ValueError` instead of a `BaseError` subclass** — `plans/services/plan_service.py:453` (also `usage_repo.py:107`, `:163`)
`check_and_consume_quota` raises builtin `ValueError` for `amount <= 0` (and documents it). No handler exists, so a consumer calling the published API with `amount=0` gets a generic 500 instead of the 422 `ValidationError` the hierarchy defines. Internal routes guard `consume > 0`, so only external callers reach it.
**Fix:** raise `ValidationError("amount must be a positive integer")` at the service boundary; align or remove the repository-level duplicates.

**Read-only PlanService/AuthService operations cannot pass `auto_commit=False`** — `plans/services/plan_service.py:201`
`layer-standards.md` requires read-only UoWs to pass `auto_commit=False` (RBACService complies). `PlansUnitOfWork`/`AuthUnitOfWork` don't accept/forward `auto_commit`, so every read-only op (`get_user_plan`, `get_plan`, `get_user_from_token`, …) issues a needless COMMIT round-trip on cache-miss reads. No correctness impact.
**Fix:** forward `auto_commit` through `PlansUnitOfWork`/`AuthUnitOfWork` and `_create_uow`, and pass `auto_commit=False` from read-only methods, mirroring RBACService.

### RBAC

**RBAC models inherit `Base + UUIDPrimaryKeyMixin` instead of the mandated `BaseModel`** — `rbac/models/role.py:15` (also `permission.py:10`, `role_permission.py:17`)
CLAUDE.md's inheritance table mandates `BaseModel` (adds timestamps) for UUID-PK models. These three omit `TimestampMixin`, forcing the dual-shape seeding SQL in `kit.py`. Migration history (`add_plan_timestamps`, `add_auth_timestamps`) shows the project deliberately migrated plans and auth into compliance, leaving RBAC as the sole outlier. No runtime defect — models match the schema.
**Fix:** migrate the three to `BaseModel` (Alembic adds `created_at`/`updated_at`) and simplify the seeding SQL; or, if timestamp-less reference tables are deliberate, document the exception in CLAUDE.md.

### Caches

**Plans cache key prefixes use `ipk:` instead of the `{feature}:{entity}:{identifier}` convention** — `plans/cache/user_plan_cache.py:326`, `plans/cache/plan_cache.py:395`
`cache-standards.md` mandates `plans:user_plan:{user_id}` / `plans:plan:{plan_code}`; the plans caches default to `ipk:user_plan:` / `ipk:plan:`. RBAC (`rbac:permission:`) complies and cites the rule. No collisions or behavior change; TTL-bounded keys self-heal after one window.
**Fix:** change defaults to `plans:plan:` / `plans:user_plan:` (or document an `ipk:` namespace in the rule if intentional).

**`InMemoryPlanCache` stores entries in an unbounded plain `dict` instead of `OrderedDict` with LRU eviction** — `plans/cache/plan_cache.py:166`
`cache-standards.md` requires `OrderedDict` + bounded LRU eviction; the sibling in-memory caches comply. `_max_entries` is applied only to the tombstone dict, never `_cache`. Practical growth is bounded (only existing plan codes are cached), so this is a standards fix, not a production leak.
**Fix:** switch `_cache` to `OrderedDict` and apply the same `popitem(last=False)` eviction `InMemoryAuthCache.set()` uses.

### Auth

**OAuth handlers catch domain exceptions and re-raise `HTTPException` despite registered global handlers** — `auth/handlers/oauth_routes.py:227`
`error-handling.md` forbids handlers catching and re-raising. `google_callback` and `refresh_tokens` convert `OAuthError`/`UserInactiveError`/`TokenExpiredError`/`TokenInvalidError` to `HTTPException` while global handlers for those exact types are already registered — producing different (generic) error `code` fields than the canonical handlers. Observable today: a failed Google code exchange returns code `UNAUTHORIZED` instead of `OAUTH_ERROR`.
**Fix:** remove the catch/re-raise blocks. Caveat: the `refresh_tokens` catches also clear auth cookies — move cookie clearing into the global handlers (or middleware) before removing them.

**`get_optional_user` raises (and logs as "unexpected") for inactive/deleted users instead of returning `None`** — `auth/dependencies.py:129`
The dependency is documented "None otherwise" and catches only `AuthError`, but `UserInactiveError` (an `AuthorizationError`) and `UserNotFoundError` (a `NotFoundError`) fall into `except Exception`, get logged at ERROR as `unexpected_error_in_optional_auth`, and re-raise as 403/404. A user deactivated (e.g. by theft response or operator) while holding a valid 15-min access token hits an optional-auth endpoint and gets an error plus a spurious ERROR stack trace, instead of the anonymous experience. `current_user` already treats both as expected.
**Fix:** catch `(AuthError, UserNotFoundError, UserInactiveError)` and return `None`.

**Metadata size/key limits are bypassable through merge semantics** — `auth/services/auth_service.py:704`
`update_profile` validates only the incoming patch (≤50 keys, ≤16KB), but the repo merges it into existing metadata (`{**existing, **metadata}`) without re-validating. Repeated `PATCH /profile` calls with disjoint 50-key payloads grow stored metadata unboundedly past the documented caps, bloating the users table, every `/me`/`/profile` response, and every auth-cache entry. Self-inflicted by an authenticated user, rate-limited.
**Fix:** validate the post-merge result — have the repo (holding the `FOR UPDATE` row) enforce the key/size limits on the merged dict, or load current metadata in the service and validate `{**existing, **patch}` before the write.

### Shared

**`InMemoryStateStore._enforce_size_limit` always evicts 10% of live entries even when expired-key cleanup already freed space** — `shared/state_store.py:249`
The Phase-2 guard `len(snapshot) >= MAX_ENTRIES - len(expired_keys)` is algebraically `original_size >= MAX_ENTRIES`, which Phase 1 already guaranteed — so eviction always runs at the cap even after cleanup brought the store well under it. At 10000 entries with 4000 expired OAuth-state/CSRF tokens, cleanup frees 4000 slots yet 600 live one-time tokens (10% of 6000) are still deleted, failing affected users' in-flight OAuth callbacks with state-validation errors.
**Fix:** change the condition to `if len(snapshot) >= self.MAX_ENTRIES:`.

**`CleanupScheduler.max_consecutive_failures` is inert — `_run_loop` swallows all exceptions** — `shared/cleanup_scheduler.py:247`
`_consecutive_failures` is only incremented in `_attempt_restart`, reachable only when the task dies with an exception — but `_run_loop` catches every exception, logs, backs off, and continues, so the task never dies. With a real failure (DB down), the scheduler retries forever, the documented stop-after-N behavior never triggers, the wired `cleanup_max_consecutive_failures` config has no effect, and `get_status()` reports `consecutive_failures: 0` to health consumers during a continuous outage. Failures are still logged each cycle, so no silent outage.
**Fix:** increment `_consecutive_failures` in `_run_loop`'s except branch and stop at the threshold (reset on success); or remove the dead `_attempt_restart` path and the inert config knobs.

### CLI

**`ipk info` reports the wrong environment default ("production" instead of "development")** — `cli.py:374`
With `IPK_ENVIRONMENT` unset, `ipk info` prints "Not set (defaults to production)", but `IdentityPlanKitConfig.environment` defaults to `Environment.DEVELOPMENT` (which enables detail-leaking 500 responses). Display-only, but misleads an operator into thinking an unset box is production-safe. Reproduced.
**Fix:** change the fallback text to "Not set (defaults to development)".

---

## Refuted findings worth knowing about

1. **`authenticate_google` loads full plan/role aggregates (~8 queries) per login when only two id columns are needed** (P3) — verified as accurate but rejected as a speculative efficiency refactor on a non-hot path (one login flow), not a correctness or rule violation.
2. **`UsageInfo` DTO is a plain dataclass, not a `BaseResponse` subclass** (P3) — the code is as described, but the harm is unreachable: `UsageInfo` is never serialized to an API response; it's the in-process return value of the `requires_feature` dependency.
3. **Admin DB authentication queries `UserModel` directly, bypassing repository/service layers** (P3) — verified, but `feature-structure.md` classifies `admin` as a Minimal-tier feature with no repository layer, so direct querying is explicitly permitted — not a rule violation.

---

## Overall health assessment

The library's architecture is sound and the team clearly takes concurrency and standards seriously — most caches use correct locking and Lua-based stale-write guards, and the rules are largely followed — but a cluster of high-severity defects sits at the system's trust boundaries: two P0s allow quota/feature-gate bypass and OAuth account takeover, and the P1s reveal a recurring pattern where security-critical mechanisms are silently inert in the exact multi-instance/production deployments they were built for (cross-host `time.monotonic()` comparisons, Redis rate limiting bound to a throwaway in-memory limiter, health checks registered on the wrong instance). A second systemic theme is the `setup()`-before-`startup()` initialization-order trap, which independently breaks rate limiting, metrics, and health checks — fixing that ordering once would retire several findings at their root. Prioritize the two P0s and the auth/session P1s (false-deactivation races and the dead logout-revocation path) first, then the initialization-order and distributed-clock classes; the P3 tier is almost entirely low-risk standards drift that can be batched into a single cleanup pass.