# IdentityPlanKit

Modern FastAPI library for authentication, RBAC, subscription plans, and usage tracking.

> **Want the whole backend, not just the library?** [ShipyKit](https://shipykit.com/?ref=ipk-readme) is a paid FastAPI
> boilerplate for SaaS and AI backends, built on this library by the same author. [See what it adds](#identityplankit-or-shipykit).

## Features

- **OAuth Authentication**: Google OAuth (extensible for other providers)
- **Role-Based Access Control (RBAC)**: Fine-grained permissions system
- **Subscription Plans**: Plan management with feature limits and quotas
- **Usage Tracking**: Track feature usage against plan limits
- **Credits**: One pool per plan that features draw from at their own cost
- **Production-Ready**: Health checks, graceful shutdown, connection retry
- **Audit Logging**: Security event logging
- **Account Lockout**: Brute-force protection
- **CLI Tools**: Database migrations and management

---

## What IPK Provides vs What You Must Implement

### Provided Out of the Box

| Feature | Description |
|---------|-------------|
| **Google OAuth Authentication** | Complete OAuth 2.0 flow with CSRF protection |
| **JWT Token Management** | Access/refresh token generation, validation, and rotation |
| **Token Theft Detection** | Ends the session (token family) when a rotated refresh token is reused |
| **Default Roles** | Pre-configured `admin` and `user` roles |
| **Default Plans** | Pre-configured `free` and `pro` plans |
| **Permission Infrastructure** | `check_permission()`, `require_permission()` methods |
| **Atomic Quota Checking** | Race-condition safe quota consumption (TOCTOU protected) |
| **Credits** | A per-feature credit cost, taken from the plan's `credits` limit together with the feature's own quota |
| **Account Lockout** | Brute-force protection with configurable thresholds |
| **Token Cleanup** | `kit.cleanup_expired_tokens()` + `CleanupScheduler` (you start it). Deletes tokens `token_cleanup_retention_days` after expiry; revoked tokens are kept until then so reuse is still detected |
| **Health Checks** | Kubernetes-ready `/health/live` and `/health/ready` probes |
| **Graceful Shutdown** | Request draining before shutdown |
| **Database Migrations** | Shipped in the package: `ipk db upgrade`, or one more version location in your own Alembic setup |
| **Prometheus Metrics** | Optional observability (requires `[metrics]` extra) |
| **Audit Logging** | Security events logged automatically |
| **Idempotent Token Refresh** | Duplicate refresh requests return same tokens (30s window) |
| **Idempotent Quota Consumption** | When `idempotency_key` provided, prevents double-deduction |
| **Rate Limiting** | Configurable per-endpoint rate limits |

### You Must Implement

| Responsibility | Why | Example |
|----------------|-----|---------|
| **Define Features** | IPK doesn't know what features your app has | `"api_calls"`, `"ai_generations"`, `"storage_gb"` |
| **Assign Features to Plans** | Business decision about what's included | Free: 100 API calls, Pro: unlimited |
| **Set Plan Limits** | Your pricing/quota decisions | `{"api_calls": 1000, "ai_generations": 50}` |
| **Define Permission Codes** | App-specific access control | `"admin.users.delete"`, `"reports.export"` |
| **Assign Permissions to Roles** | Which roles can do what | Admin gets `"admin.*"`, User gets `"feature.use"` |
| **Payment Webhook Integration** | IPK doesn't handle payments | Call `plan_service.assign_plan()` or `change_plan()` from Stripe webhook |
| **Webhook Deduplication** | Payment providers retry webhooks | Check `event_id` before processing (see below) |
| **Quota Checks in Routes** | IPK doesn't auto-enforce quotas | Call `check_and_consume_quota()` in your endpoints |
| **Authorization for Plan Ops** | IPK doesn't verify callers by default | Verify webhook signatures, check admin role |

---

## Critical Warnings

### Production Deployments (Multi-Instance)

> **Redis is REQUIRED for multi-instance deployments**

**Installation with Redis support:**
```bash
pip install identity-plan-kit[redis]
```

Without Redis, each instance has its own:
- OAuth state storage (login fails if callback hits different instance)
- Rate limit counters (users bypass limits via different instances)
- Permission cache (inconsistent permissions across instances)

```bash
# Set Redis URL for production
IPK_REDIS_URL=redis://localhost:6379/0
IPK_REQUIRE_REDIS=true  # Fail-fast if Redis unavailable
```

### Admin Panel Sign-in

`AdminAuthBackend` brings its own session cookie (`ipk_admin_session`: HttpOnly, Strict, limited to
the panel's path, Secure on https, 8 hours; change it with `session_max_age_seconds`). Behind a TLS
proxy, forward the scheme (uvicorn `--proxy-headers`), or the cookie is not Secure. If your app runs
its own `SessionMiddleware` for the panel, set `backend.middlewares = []`. and pass the
same lifetime as `session_max_age_seconds`.

Each sign-in is also recorded in the state store and checked on every request, so signing out or
changing the password ends the session even for a copied cookie. With several workers or instances
the panel therefore needs `IPK_REDIS_URL`; while Redis is down, nobody can open it.

Database admins are checked on every request: deactivating one, changing their password, or taking
the `admin` role away, closes their panel session. Saving a user as inactive also revokes their refresh tokens.

### Token Theft Protection

When a **rotated** refresh token is replayed after the concurrency grace window
(`token_refresh_idempotency_ttl_seconds`), IPK treats it as possible theft:
1. Every token of that session (its *token family*: all tokens rotated from one
   sign-in, linked by `refresh_tokens.family_id`) is revoked, so whoever holds
   one — attacker or real client — is signed out
2. The user's other sessions (other devices) keep working
3. The account stays **active**: the user signs in again; a critical
   `refresh_token_reuse_detected` log and audit event are emitted

The account is not deactivated because a browser that never received a
refresh response (closed tab, dropped network, proxy 502) replays a rotated
token exactly like a thief would. Tokens issued before migration
`ipk_009_token_family_id` have no family; reuse of one ends all of the user's
sessions instead.

Many tabs refreshing with the same cookie at once all get the same new token
pair: one request rotates, the others wait (up to 2 s) for its result instead of
getting a 401 that would log the browser out of every tab.

Tokens revoked on purpose — logout, "log out everywhere", or a previous theft
response — are recorded with a `revoked_reason`. Replaying one of those (a stale
tab, an idle device) only returns `401 Session ended` and revokes nothing
else. Tokens revoked before migration `ipk_008_token_revoked_reason` have no
reason and are treated the same way.

### Webhook Idempotency (NOT Auto-Handled)

**Plan management methods do NOT handle idempotency.** If your webhook provider retries requests (Stripe retries on timeout), duplicate calls will create issues.

**You MUST implement deduplication:**

```python
@app.post("/webhooks/stripe")
async def stripe_webhook(request: Request):
    event = stripe.Webhook.construct_event(...)

    # CRITICAL: Check if already processed
    if await is_event_processed(event.id):
        return {"status": "already_processed"}

    if event.type == "checkout.session.completed":
        await kit.plan_service.assign_plan(
            user_id=UUID(event.data.object.client_reference_id),
            plan_code="pro",
        )

    await mark_event_processed(event.id)
    return {"status": "ok"}
```

Pick the method by what was bought:

| Event | Call | Usage and reset day |
| ----- | ---- | ------------------- |
| First purchase (also from the free default plan), or buying again after the plan ended | `assign_plan(user_id, "pro", ends_at=...)` | Start fresh: usage is zero and the month starts today |
| Upgrade or downgrade between paid plans | `change_plan(user_id, "business", ends_at=...)` | Kept: 80 of 100 used becomes 80 of 500 |
| Renewal that keeps the billing day | `extend_plan(user_id, new_ends_at)` | Kept. The next month starts on the reset day |
| A late payment that starts a new billing cycle | `assign_plan(user_id, "pro", ends_at=...)`, once per payment | Start fresh |

Don't use `extend_plan` for a new cycle: a plan started on February 9, paid on May 1 for May 1 to
June 1, would open a month on May 1 and another on May 9. `assign_plan` doesn't deduplicate, so do
that yourself.

New users are on the default plan, which ends in 100 years. `change_plan` without `ends_at` keeps
that date, so a first purchase made with it would never end.

Usage carries over per period: give a feature (and `credits`) the same `period` in every plan users
can switch between, because a daily and a monthly limit are counted separately.

`change_plan` also clears custom limits (unless you pass new ones) and a scheduled cancellation.
Without `ends_at` the current end date stays. It raises `UserPlanNotFoundError` if the user has no
active plan.

### Authorization is Your Responsibility

Plan management methods (`assign_plan`, `change_plan`, `cancel_plan`, `resume_plan`, `extend_plan`, `update_plan_limits`, `reset_usage`) are **privileged operations**. IPK does NOT verify the caller is authorized.

**You MUST verify authorization before calling:**

```python
# Option 1: Verify in your code before calling
@app.post("/admin/users/{user_id}/plan")
async def admin_assign_plan(user_id: UUID, current_user: User = Depends(CurrentUser(kit))):
    # Verify caller is admin
    await kit.rbac_service.require_permission(
        current_user.id, current_user.role_id, "admin.plans.manage"
    )
    await kit.plan_service.assign_plan(user_id=user_id, plan_code="pro")

# Option 2: Configure authorization callback
async def check_authorization(operation: str, target_user_id: UUID, context: dict | None) -> bool:
    if context and context.get("is_webhook"):
        return True  # Verified webhooks are authorized
    if context and context.get("is_admin"):
        return True
    return False

kit = IdentityPlanKit(config, authorization_callback=check_authorization)
```

---

## Integration Examples

### Quota Tracking in Routes

```python
from typing import Annotated
from identity_plan_kit import CurrentUser, UsageInfo
from identity_plan_kit.plans import requires_feature

@app.post("/generate")
async def generate(
    user: CurrentUser,
    usage: Annotated[
        UsageInfo, requires_feature("ai_generations", consume=1, refund_on_error=True)
    ],
):
    result = await call_llm(...)  # raises -> the credit goes back
    return {"result": result, "remaining": usage.remaining}
```

The credit is taken before the endpoint runs. Over the limit, the request gets
429 `QUOTA_EXCEEDED` and the endpoint does not run.

### Refunds When Work Fails

| Option | When the endpoint... | Default |
| ------ | -------------------- | ------- |
| `refund_on_error=True` | raises any exception (provider timeout, `HTTPException`, a bug) | off: the credit stays spent |
| `refund_on_cancel=True` | is cancelled (server shutdown, client disconnect on a streaming response) | off: the credit stays spent |

A cancelled request keeps its charge by default because the work already ran and
may have cost you money (the same rule Replicate bills by). Turn on
`refund_on_cancel` if you would rather give it back. A process that is killed
outright cannot run its refund, so that charge stays.

Outside a route (a worker, a service), charge and refund by hand:

```python
usage, charged = await kit.plan_service.charge_quota(user_id, "ai_generations")
try:
    result = await call_llm(...)
except Exception:
    if charged:
        await kit.plan_service.release_quota(user_id, "ai_generations", charge=usage)
    raise
```

`charge=usage` sends the refund to the plan and period that paid, even if the plan
changed or a new day began meanwhile. Without it, the current ones are refunded.

`charged` is False when an `idempotency_key` replayed an earlier charge: that
call took nothing, so it must not refund. `release_quota` never takes usage
below zero, and it drops the key's cached charge so a retry with the same key
is charged again.

### When Limits Reset

| `period` | Usage starts over |
| -------- | ----------------- |
| `daily` | Every day at 00:00 UTC |
| `monthly` | On the day of the month the user's plan started (`user_plans.started_at`, UTC). A shorter month uses its last day: a plan started on January 30 resets on February 28, then March 30. Only for [paid time](#last-day-and-grace-periods) |
| none (lifetime) | Never |

`UsageInfo.resets_on` is the next reset date. It is `None` for lifetime limits, and for a monthly
limit whose next month is not paid for yet.

#### Last day and grace periods

`ends_at` is the last day of access, inclusive. A new month opens only if it starts **before** the
paid-through date, which is `ends_at` unless `paid_until` says otherwise. So a plan from
February 9 to March 9 gets nothing new on March 9: what is used that day still counts against the
month that began on February 9, even if the user cancelled.

To keep access open while a payment is late, give both dates:

```python
paid = date(2030, 3, 9)  # your provider's current period end
await kit.plan_service.assign_plan(
    user_id, "pro", ends_at=paid + timedelta(days=3), paid_until=paid
)

# The renewal is paid, on time or during the grace days: the next month opens, once.
await kit.plan_service.extend_plan(
    user_id, date(2030, 4, 12), paid_until=date(2030, 4, 9)
)
```

- Grace days continue the last paid month: same counters, no new credits.
- A plan with nothing paid (`paid_until` on or before its start, `ends_at` later) gives access,
  but its finite monthly limits are 0 until a later `paid_until` is set. Unlimited, daily and
  lifetime limits are unchanged.
- Sending the same renewal again changes nothing.
- Once a plan has `paid_until`, `extend_plan` and `change_plan` need it with every new `ends_at`
  (pass the old value to only extend access). Without it they raise `InvalidPlanDatesError`, so a
  stale date can neither hold back a renewal nor be dropped and refill a grace period.
- `change_plan` without `ends_at` keeps both dates. `assign_plan` without `paid_until` stores none.

Also good to know:

- `extend_plan` stores what you pass: an old renewal delivered late undoes a newer one, so skip
  events older than the last one you applied.
- `extend_plan` running at the same moment as `assign_plan` for the same user can raise
  `UserPlanNotFoundError` ("no active plan"). Retry it.
- After a plan lapses, `assign_plan` starts a new one: the monthly reset day follows its start date,
  not your provider's billing day.

### Credits

Give a plan one pool of credits and let each feature take its own share: with 100 credits,
an image costs 5 and a video 16.

1. Create a feature with the code `credits`. Its plan limit is the pool (for example 100, `monthly`).
2. Set **credit_cost** on each feature that draws from the pool (admin panel, Features).
3. Give each plan a limit for the feature and one for `credits`.

| Feature | `credit_cost` | Limit in the `pro` plan |
| ------- | ------------- | ----------------------- |
| `credits` | empty | 100, `monthly` |
| `image` | 5 | -1: capped only by credits |
| `video` | 16 | 3, `daily`: capped by both |

```python
@app.post("/videos")
async def create_video(
    user: CurrentUser,
    usage: Annotated[UsageInfo, requires_feature("video", consume=1, refund_on_error=True)],
):
    ...  # 16 credits and 1 of today's 3 videos are taken
    return {"credits_left": usage.credits.remaining, "resets_on": usage.credits.resets_on}
```

- Using a feature `amount` times takes `amount * credit_cost` credits. The feature's quota and
  the credits are charged together: both or neither.
- Out of credits is 429 `QUOTA_EXCEEDED` with the feature `"credits"`.
- A plan with a limit for the feature but none for `credits` doesn't grant it (`FEATURE_NOT_AVAILABLE`).
- A refund with `charge=usage` (and `refund_on_error`) returns exactly the credits that were charged,
  even if the cost changed since. Without it, the current cost is used. Release a charge once.
- `usage.credit_cost` is the cost of one use and `usage.credits` is the pool. Both are `None` for
  features without a cost.
- When the cost is only known per request (tokens, seconds), charge `credits` itself:
  `await kit.plan_service.charge_quota(user_id, "credits", amount=37)`.
- A user's balance is `await kit.plan_service.get_usage_info(user_id, "credits")`. The public plans
  and features endpoints include `creditCost` for pricing pages.

`requires_feature` adds these headers:

| Header | Value |
| ------ | ----- |
| `X-Quota-Limit`, `X-Quota-Used`, `X-Quota-Remaining`, `X-Quota-Period` | The feature's own quota |
| `X-Credits-Cost` | Credits this request took (with `consume=0`, the cost of one use) |
| `X-Credits-Remaining`, `X-Credits-Limit` | The pool |

The `X-Credits-*` headers are sent only for features with a cost. `include_headers=False` turns
all of them off. On a 429 the `X-Quota-*` headers describe the limit that ran out, which is the
pool when the feature in the error is `credits`.

### Permission Enforcement

```python
@app.delete("/admin/users/{user_id}")
async def delete_user(user_id: UUID, current_user: User = Depends(CurrentUser(kit))):
    await kit.rbac_service.require_permission(
        user_id=current_user.id,
        role_id=current_user.role_id,
        permission_code="admin.users.delete",
    )
    # Delete logic here
```

### Idempotency for Quota Consumption

With `requires_feature`, clients send `X-Idempotency-Key: <one value per action>`.
The first request with a key is charged and runs. A repeat of that key (a
double-click, a proxy retry) gets 409 `IDEMPOTENCY_KEY_REUSED` and the endpoint
does not run, so one charge never pays for two runs. Any characters and length work. Repeats that arrive while
the first request is still charging wait for it, then get the same 409. A
duplicate still waiting after 10 s gets 409 `IDEMPOTENCY_KEY_IN_PROGRESS`.

With `refund_on_error=True`, a failed request frees its key: retry the action
with the same key and it is charged again.

With the service, a repeated key returns the first charge's result without
charging. Use `charge_quota` and stop when `charged` is False, or the work runs
twice for one charge:

```python
usage, charged = await kit.plan_service.charge_quota(
    user_id=user.id,
    feature_code="ai_generation",
    idempotency_key=f"{user.id}:{request_id}:generate_image",
)
if not charged:
    return  # this action already ran
```

---

## Installation

### Development Install

```bash
pip install identity-plan-kit
```

Or with uv:

```bash
uv pip install identity-plan-kit
```

### Production Install (Recommended)

For production deployments, use source-built `psycopg2` instead of `psycopg2-binary` to avoid potential segfault issues:

**First, install PostgreSQL development libraries:**

**Ubuntu/Debian:**
```bash
sudo apt-get install libpq-dev python3-dev
```

**RHEL/CentOS/Fedora:**
```bash
sudo yum install postgresql-devel python3-devel
```

**macOS:**
```bash
brew install postgresql
```

**Then install with production extras:**
```bash
pip install identity-plan-kit[production]
```

This will install `psycopg2` (source) instead of `psycopg2-binary`.

## Quick Start

### 1. Set Environment Variables

Create a `.env` file:

```bash
IPK_DATABASE_URL=postgresql+asyncpg://user:password@localhost:5432/mydb
IPK_SECRET_KEY=your-super-secret-key-at-least-32-characters-long
IPK_GOOGLE_CLIENT_ID=your-google-client-id
IPK_GOOGLE_CLIENT_SECRET=your-google-client-secret
IPK_GOOGLE_REDIRECT_URI=http://localhost:8000/auth/google/callback
IPK_ENVIRONMENT=development
```

### 2. Run Database Migrations

IPK's tables are created by IPK's own migrations, which ship inside the package. If your
app has no Alembic setup of its own:

```bash
ipk db upgrade      # before the app starts, on every deploy
```

If your app already uses Alembic, add IPK's migrations to it instead: see
[Database Migrations](#database-migrations).

### 3. Create Your FastAPI Application

```python
from fastapi import FastAPI, Depends
from identity_plan_kit import (
    IdentityPlanKit,
    IdentityPlanKitConfig,
    CurrentUser,
)
from identity_plan_kit.auth.domain.entities import User

# Configure the library
config = IdentityPlanKitConfig()

# Create IdentityPlanKit instance
kit = IdentityPlanKit(
    config,
    startup_timeout=30.0,
    shutdown_drain_timeout=30.0,
)

# Create FastAPI app with lifespan
app = FastAPI(lifespan=kit.lifespan)

# Setup routes and middleware
kit.setup(
    app,
    register_error_handlers=True,
    include_health_routes=True,
    include_request_id=True,
)


# Use authentication in your routes
@app.get("/protected")
async def protected_route(user: User = Depends(CurrentUser(kit))):
    return {"message": f"Hello {user.email}"}


# Check user permissions
@app.get("/admin-only")
async def admin_only(user: User = Depends(CurrentUser(kit))):
    # Check if user has admin role
    has_permission = await kit.rbac_service.check_user_permission(
        user.id,
        "admin.access"
    )

    if not has_permission:
        raise HTTPException(status_code=403, detail="Forbidden")

    return {"message": "Admin access granted"}


# Track feature usage
@app.post("/generate")
async def generate(user: User = Depends(CurrentUser(kit))):
    # Check and track feature usage
    usage = await kit.plan_service.check_and_track_usage(
        user.id,
        "api_calls",
        increment=1,
    )

    if not usage.has_access:
        raise HTTPException(
            status_code=429,
            detail=f"Quota exceeded. Used {usage.usage}/{usage.limit}"
        )

    # Your feature logic here
    return {"remaining": usage.limit - usage.usage}
```

### 4. Run Your Application

```bash
uvicorn main:app --reload
```

Your app will have these endpoints automatically:

- `GET /auth/google/login` - Get the URL that starts Google sign-in (JSON, for `fetch`)
- `GET /auth/google/start` - Navigate the browser here: sets a short-lived cookie, redirects to Google
- `GET /auth/google/callback` - OAuth callback
- `POST /auth/refresh` - Refresh access token
- `POST /auth/logout` - Logout (`?everywhere=true` for every device). Works with the access token, or with only the refresh cookie once the access token has expired; always clears both cookies
- `GET /health` - Full health check
- `GET /health/live` - Liveness probe
- `GET /health/ready` - Readiness probe

### Google sign-in from a frontend

Call `GET /auth/google/login?redirect_url=...` and send the browser to `data.url`
(`window.location.href = data.url`, never `fetch`). The URL points at `/auth/google/start`,
which sets the `oauth_browser` cookie and redirects to Google. The callback accepts the
sign-in only from the browser holding that cookie, so nobody can sign a user in to someone
else's account by sending them a link. The login call itself needs no cookies or credentials.

`data.url` is on the host of `IPK_GOOGLE_REDIRECT_URI`, so a proxy must route
`/auth/google/start` to the API like `/auth/google/callback`. If Google returns to a page of
your frontend that then calls the callback with `fetch`, send credentials with that call.
`IPK_OAUTH_BIND_STATE_TO_BROWSER=false` turns the check off and brings the login CSRF risk back.

## Database Migrations

IPK owns its tables (users, roles, plans, quotas, ...) and ships the migrations for them
inside the package: revisions `ipk_001_initial`, `ipk_002_...`, on an Alembic branch labelled
`ipk`. Upgrading the package brings any new migration with it; you apply it on your next
deploy. You never write a migration for IPK's tables yourself.

Pick the way that matches your app.

### A. Your app has no Alembic: the `ipk` CLI

```bash
export IPK_DATABASE_URL=postgresql+asyncpg://user:pass@host/db
ipk db upgrade      # before the app starts, on every deploy
ipk db check        # exits 1 while the database is behind the installed package
```

`ipk db` records its revision in its own table, `ipk_alembic_version`, so it never meets
another tool's `alembic_version`.

### B. Your app uses Alembic: one more version location (recommended)

One `alembic upgrade heads` then runs IPK's migrations and yours, in one version table.

1. In `alembic.ini`, add IPK's migrations next to yours:

   ```ini
   version_path_separator = newline
   version_locations =
       identity_plan_kit:alembic/versions
       %(here)s/migrations/versions
   ```

2. In `env.py`, include IPK's models, so foreign keys to `users` resolve and `alembic check`
   covers IPK's tables too:

   ```python
   from identity_plan_kit.migrations import get_ipk_metadata

   target_metadata = [Base.metadata, get_ipk_metadata()]
   ```

3. Start your own branch after IPK's first revision, so `users` exists before your tables:

   ```bash
   alembic revision --head base --branch-label app --version-path migrations/versions \
       --depends-on ipk_001_initial -m "app base"
   ```

4. Create your migrations on your branch, and deploy with `heads` (plural):

   ```bash
   alembic revision --autogenerate --head app@head -m "add orders"
   alembic upgrade heads
   ```

A full `env.py` is in [`examples/integration/sample_alembic_env.py`](https://github.com/Harut8/identity-plan-kit/blob/main/examples/integration/sample_alembic_env.py).
[ShipyKit](https://shipykit.com) runs IPK this way.

> **Don't autogenerate IPK's tables into your own migrations.** A copy skips IPK's seed
> data (the `admin` and `user` roles, the `free` and `pro` plans) and its data steps, and
> turns every later rename into a drop and an add. Use A or B.

### What the migrations create

| Revision | What |
|----------|------|
| `ipk_001_initial` | All tables; roles `admin` and `user`; plans `free` and `pro` |
| `ipk_002` to `ipk_009` | Password hash, profile fields, user metadata, timestamps, refresh-token `revoked_reason` and `family_id` |
| `ipk_010_align_schema` | The schema exactly as the models declare it: foreign-key `ON DELETE` rules, indexes, constraint names |
| `ipk_011_feature_credit_cost` | `features.credit_cost` |
| `ipk_012_usage_period_key` | `end_period` in the unique key of `feature_usage` |
| `ipk_013_user_plan_paid_until` | `user_plans.paid_until` |

[CHANGELOG.md](https://github.com/Harut8/identity-plan-kit/blob/main/CHANGELOG.md) lists each release's migrations, the locks they take, and
whether their downgrade loses data. Migrations only ship in minor and major releases, never
in a patch. A new IPK feature (another sign-in provider, a new quota type) arrives the same
way: upgrade the package, apply its migrations on the next deploy.

### Your own tables and changes next to IPK's (way B)

IPK's tables stay IPK's: its code and its later migrations expect exactly what its models
declare. Everything you add goes in your own migrations, on your branch.

| You want | Do this |
|----------|---------|
| Your own tables that point at users | A foreign key to `users.id` (`ondelete="CASCADE"` if rows go with the user). Import IPK's models to query or join them: `from identity_plan_kit.auth.models.user import UserModel` |
| A few loose fields per user (country, theme) | `users.metadata` (JSONB, `user_metadata` on the model). No migration. The user can change it through `PATCH /auth/profile`, so never keep anything there they must not edit |
| Typed fields per user you query or validate (company, onboarding step) | Your own 1:1 table: `user_id` with a foreign key to `users.id`, `unique=True`, `ondelete="CASCADE"` |
| An extra index on an IPK table | Declare it in your models module: `Index("app_ix_users_created_at", UserModel.__table__.c.created_at)`. Autogenerate puts it in your migration |
| An extra column on an IPK table | `UserModel.__table__.append_column(Column("app_referral_code", String(32), nullable=True))` in your models module. Nullable or with a server default: IPK's inserts don't set it, and IPK's ORM never loads it (read it with `select(UserModel.__table__.c.app_referral_code)`). Prefer a 1:1 table |
| To remove, rename or retype an IPK table, column or index | Not supported. A feature you don't use (plans, quotas) can stay empty |

- **Prefix what you add to IPK's tables** (`app_ix_...`, `app_...`): IPK never uses that
  prefix, so a later IPK migration can't collide with it.
- **IPK's table names are taken:** `users`, `user_providers`, `refresh_tokens`, `roles`,
  `permissions`, `role_permissions`, `plans`, `features`, `plan_limits`, `plan_permissions`,
  `user_plans`, `feature_usage`. Name yours differently (`project_features`, not `features`).
- **A fresh database may run the branches in any order.** A migration of yours that uses
  something a later IPK migration added (an index on `refresh_tokens.family_id`, added in
  `ipk_009`) must say so, or a new database runs it too early: add
  `--depends-on <IPK's newest revision>` (`alembic heads` shows it) to
  `alembic revision --autogenerate --head app@head`.

### Upgrading from 1.10 or earlier

Before 1.11, revision IDs had no `ipk_` prefix (`009_token_family_id`), and `ipk db`
recorded them in `alembic_version`. The next `ipk db upgrade` moves the row to
`ipk_alembic_version` and renames it, then applies the new migrations. It does nothing to
an `alembic_version` that also holds your app's revisions.

If you autogenerated IPK's tables into your own migrations (the old advice), your database
already has them, built from the models. Switch to B: add IPK's version location, record
IPK's migrations as applied once, and check:

```bash
alembic stamp ipk@head      # IPK's tables exist already; record IPK's newest revision
alembic check               # confirms the schema matches every model, IPK's included
```

If `alembic check` reports differences in IPK's tables, your copy was made from an older
IPK: generate a migration for them on your own branch
(`alembic revision --autogenerate --head app@head -m "match ipk"`), review it, apply it.
Keep your old migrations that created IPK's tables: they have run and must stay.

### CLI reference

All commands take `--env-file` (`-e`); without it the CLI loads `.env` from the current
directory if there is one.

| Command | Description |
|---------|-------------|
| `ipk db upgrade [revision]` | Apply migrations (default: `head`). `--sql` prints the SQL instead |
| `ipk db check` | Exit 1 unless the database is at the installed package's newest revision |
| `ipk db downgrade <revision>` | Roll back (`-1`, a revision, or `base`, which deletes all IPK data) |
| `ipk db current` | Show the database's revision |
| `ipk db history` | List IPK's migrations |
| `ipk db heads` | Show the newest revision in the package |
| `ipk db stamp <revision>` | Record a revision without running migrations |
| `ipk version` | Show the installed version |
| `ipk info` | Show configuration and environment |

### Troubleshooting

| Symptom | Fix |
|---------|-----|
| `IPK_DATABASE_URL environment variable not set` | `export IPK_DATABASE_URL=postgresql+asyncpg://user:pass@host/db`, or pass `--env-file` |
| `relation "users" already exists` | The tables exist but `ipk db` has no record of them: they came from your own migrations. See [Upgrading from 1.10 or earlier](#upgrading-from-110-or-earlier) |
| `Multiple head revisions are present` (way B) | Run `alembic upgrade heads`, plural |
| `ipk_010_align_schema` fails on `uq_plan_feature_limit` | Two `plan_limits` rows share a plan and feature. Delete the duplicate, then upgrade again |

## Advanced Usage

### Custom Cleanup Schedule

```python
from identity_plan_kit.shared import create_cleanup_scheduler_for_kit

# Nothing cleans tokens automatically: start a scheduler (or call
# kit.cleanup_expired_tokens() from your own cron / job runner).
# With several worker processes, prefer one external scheduled job.
scheduler = create_cleanup_scheduler_for_kit(kit)

@asynccontextmanager
async def lifespan(app: FastAPI):
    await kit.startup()
    scheduler.start()  # Start background cleanup
    yield
    scheduler.stop()   # Stop cleanup
    await kit.shutdown()

app = FastAPI(lifespan=lifespan)
```

### Health Checks

```python
# Add custom health checks
kit.health_checker.register_check(
    "external_api",
    my_api_health_check,
    critical=False,
)
```

### RBAC

```python
# Check user permission
has_access = await kit.rbac_service.check_user_permission(
    user_id=user.id,
    permission_code="feature.access",
)

# Get user roles
roles = await kit.rbac_service.get_user_roles(user.id)
```

### Plans and Usage

```python
# Get user's active plan
plan = await kit.plan_service.get_user_active_plan(user.id)

# Check feature limit
usage_info = await kit.plan_service.check_and_track_usage(
    user.id,
    feature_code="api_calls",
    increment=1,
)

if usage_info.has_access:
    # User has quota remaining
    print(f"Remaining: {usage_info.limit - usage_info.usage}")
else:
    # Quota exceeded
    raise HTTPException(status_code=429, detail="Quota exceeded")
```

## Configuration

All configuration is via environment variables or `IdentityPlanKitConfig`:

| Variable | Description | Default |
|----------|-------------|---------|
| `IPK_DATABASE_URL` | PostgreSQL connection URL (async) | Required |
| `IPK_SECRET_KEY` | Secret key for JWT signing | Required |
| `IPK_GOOGLE_CLIENT_ID` | Google OAuth client ID | Required for OAuth |
| `IPK_GOOGLE_CLIENT_SECRET` | Google OAuth secret | Required for OAuth |
| `IPK_GOOGLE_REDIRECT_URI` | OAuth callback URL | Required for OAuth |
| `IPK_ENVIRONMENT` | Environment (development/production) | `production` |
| `IPK_REDIS_URL` | Redis URL for caching/sessions | Optional |
| `IPK_ACCESS_TOKEN_EXPIRE_MINUTES` | Access token TTL | `15` |
| `IPK_REFRESH_TOKEN_EXPIRE_DAYS` | Refresh token TTL | `30` |
| `IPK_ENABLE_METRICS` | Enable Prometheus metrics endpoint | `false` |
| `IPK_METRICS_PATH` | Path for metrics endpoint | `/metrics` |
| `IPK_TOKEN_CLEANUP_INTERVAL_HOURS` | Interval used by `create_cleanup_scheduler_for_kit` | `6` |
| `IPK_TOKEN_CLEANUP_BATCH_SIZE` | Rows deleted per cleanup batch | `1000` |
| `IPK_TOKEN_CLEANUP_RETENTION_DAYS` | Days to keep a token after it expires (revoked ones too) | `7` |
| `IPK_DATABASE_STATEMENT_TIMEOUT_MS` | PostgreSQL statement timeout | `30000` |
| `IPK_TOKEN_REFRESH_IDEMPOTENCY_TTL_SECONDS` | Token refresh idempotency / reuse-detection grace window (5-600) | `300` |
| `IPK_QUOTA_IDEMPOTENCY_TTL_SECONDS` | Quota consumption idempotency window | `60` |
| `IPK_REQUIRE_REDIS` | `true`: no start without Redis, and rate-limited routes answer 503 while it is down. `false`: fall back to memory, for a single instance only | Auto (true in prod) |

### Important Configuration Notes

**Database Statement Timeout**: Long-running queries are killed after 30s by default. Adjust for migrations:

```bash
# For API servers (shorter timeout)
IPK_DATABASE_STATEMENT_TIMEOUT_MS=10000  # 10 seconds

# For migration scripts (longer timeout)
IPK_DATABASE_STATEMENT_TIMEOUT_MS=300000  # 5 minutes
```

**Token Refresh Idempotency**: Duplicate refresh requests within 30s return the same tokens. This prevents "token revoked" errors when clients retry due to network issues.

**Quota Idempotency**: When `idempotency_key` is provided to `check_and_consume_quota()`, duplicate requests within 60s return cached results without double-deducting.

## Prometheus Metrics (Optional)

IdentityPlanKit supports Prometheus metrics for production observability.

### Installation

```bash
# Install with metrics support
pip install identity-plan-kit[metrics]
```

### Configuration

```bash
# Enable metrics via environment variable
IPK_ENABLE_METRICS=true
IPK_METRICS_PATH=/metrics  # optional, defaults to /metrics
```

Or in code:

```python
config = IdentityPlanKitConfig(
    enable_metrics=True,
    metrics_path="/metrics",
)
```

### Available Metrics

| Metric | Type | Description |
|--------|------|-------------|
| `ipk_http_requests_total` | Counter | Total HTTP requests by method, endpoint, status |
| `ipk_http_request_duration_seconds` | Histogram | Request latency (p50, p95, p99) |
| `ipk_http_requests_in_progress` | Gauge | Currently processing requests |
| `ipk_auth_attempts_total` | Counter | Auth attempts by provider and result |
| `ipk_token_operations_total` | Counter | Token operations (refresh, revoke, cleanup) |
| `ipk_tokens_cleaned_total` | Counter | Expired tokens cleaned up |
| `ipk_circuit_breaker_state` | Gauge | Circuit breaker state (0=closed, 1=open, 2=half_open) |
| `ipk_db_connections_active` | Gauge | Active database connections |
| `ipk_quota_checks_total` | Counter | Quota checks by feature and result |
| `ipk_rate_limit_hits_total` | Counter | Rate limit hits by endpoint |
| `ipk_component_health_status` | Gauge | Component health (1=healthy, 0=unhealthy) |

### Example Prometheus Scrape Config

```yaml
scrape_configs:
  - job_name: 'identity-plan-kit'
    static_configs:
      - targets: ['localhost:8000']
    metrics_path: /metrics
```

## Token Cleanup

Expired tokens are automatically cleaned up in the background (enabled by default).

```python
# Disable auto cleanup
config = IdentityPlanKitConfig(
    enable_auto_cleanup=False,
)

# Or configure interval
config = IdentityPlanKitConfig(
    cleanup_interval_hours=12.0,  # Run every 12 hours
)
```

Manual cleanup is also available:

```python
# Manual cleanup
deleted = await kit.cleanup_expired_tokens()
print(f"Cleaned up {deleted} expired tokens")
```

## IdentityPlanKit or ShipyKit?

IdentityPlanKit is free, MIT licensed and complete on its own: add it to a FastAPI app you already have.
[ShipyKit](https://shipykit.com/?ref=ipk-readme) is a paid, ready-made backend that already has it wired in.

| | IdentityPlanKit | ShipyKit |
|---|---|---|
| **What you get** | A Python package | The source code of a full FastAPI backend |
| **Google sign-in, roles, plans, usage limits** | Yes | Yes, through IdentityPlanKit |
| **Payments** | You connect your provider's webhooks | Polar or Stripe billing |
| **Background jobs** | No | Yes, stored in Postgres |
| **Deployment** | You set it up | Docker and nginx, one-command deploy to your own server |
| **Coding agents** | No | Set up for Claude Code |
| **Frontend** | No | No |
| **Price** | Free | One-time payment |

## Development

```bash
# Clone repository
git clone https://github.com/Harut8/identity-plan-kit.git
cd identity-plan-kit

# Install with dev dependencies
uv pip install -e ".[dev]"

# Run tests
pytest

# Type checking
ty check src

# Linting
ruff check src
```

## License

MIT License - see LICENSE file for details.

## Contributing

Contributions welcome! Please open an issue or submit a PR.
