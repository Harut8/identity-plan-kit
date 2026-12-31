# Changelog

All notable changes to identity-plan-kit. Versions follow [Semantic Versioning](https://semver.org/).
Migrations ship only in minor and major releases, never in a patch; each release says under
**Database** which revisions it adds, the locks they take, and whether their downgrade loses
data. Lines marked **Action** need something from you.

## [Unreleased]

- **Credits:** set `credit_cost` on a feature and using it also takes that many credits from the
  plan's `credits` limit, both or neither. A plan needs a limit for the feature (`-1`: capped only
  by credits) and one for `credits`. Refunds return the credits charged, `UsageInfo` has
  `credit_cost` and `credits`, `requires_feature` adds `X-Credits-Cost`, `X-Credits-Remaining` and
  `X-Credits-Limit`, the plans and features endpoints return `creditCost`, and the admin panel
  edits it. Features without a cost behave as before.
- `plan_service.change_plan()` switches the active plan in place, keeping usage and the reset day,
  for upgrades and downgrades. `assign_plan` still starts fresh.
- `UsageInfo.resets_on` is the date a limit next resets.
- **Grace periods:** `assign_plan`, `extend_plan` and `change_plan` take `paid_until`, the end of
  the paid time when `ends_at` is later. Monthly limits (credits included) start over only for paid
  time: a month opens only if it starts before `paid_until`, or `ends_at` without one. So neither a
  plan's last day nor a grace day gives a new allowance; the last paid month's counters go on, and
  `resets_on` is `None` until the next month is paid for (with `ends_at` set to the billing date,
  that is until you record the renewal). Once a plan has `paid_until`, a new `ends_at` without it is
  refused. A plan with `paid_until` on or before its start and a later `ends_at` has finite monthly
  limits of 0; unlimited ones stay unlimited. **Action:** if you add grace days to `ends_at`, start passing `paid_until`. Existing rows
  have none, so one whose `ends_at` already includes grace can still refill during it until a call
  passes `paid_until`.
- **Changed:** `monthly` limits reset on the day of the month the user's plan started, not on the
  1st (a plan started on January 30 resets on February 28, then March 30). This applies to every
  monthly limit; daily and lifetime limits are unchanged. **Action:** after upgrading, a user whose
  plan did not start on the 1st gets a fresh monthly allowance once, because the period dates move.
  Code that computes monthly periods itself, or imports `period_range`, must pass the plan's
  `started_at` as `anchor` and its `paid_through` to `period_range`; so must direct callers of
  `UsageRepository`, where `anchor` and `paid_through` are now required keywords (also on
  `reset_usage`, `reset_all_usage` and `get_all_usage`; `release_usage` takes `period_start` and
  `period_end` instead of `period`).
- **Fix:** a daily and a monthly period that start on the same day no longer share a counter, so
  changing a limit's period there and back does not start the monthly usage over.
- **Fix:** a charge that runs across midnight UTC reports the period it charged, so its refund goes
  to the right one.
- **Fix:** `change_plan` and `update_plan_limits` in your own session read the stored plan, not a
  copy the session loaded earlier, so they no longer undo a renewal or a limit set meanwhile.
  `cancel_plan` and `resume_plan` likewise see a cancellation made meanwhile.
- **Database:** `ipk_011_feature_credit_cost` adds the nullable `features.credit_cost` with a check
  constraint. It locks `features` for the time it takes to check its rows. The downgrade drops the
  column, so configured costs are lost. `ipk_012_usage_period_key` adds `end_period` to the unique
  key of `feature_usage` and drops `ix_feature_usage_period_lookup`, which the key now covers. It
  locks `feature_usage` while the index builds. Its downgrade keeps the longer period's counter
  where two start on the same day. `ipk_013_user_plan_paid_until` adds the nullable
  `user_plans.paid_until` (a brief lock; the downgrade drops the dates). `ipk db upgrade` now
  commits each revision on its own, so one revision's locks are released before the next starts; a
  failed upgrade keeps the revisions already applied. If you run these migrations from your own
  Alembic `env.py`, set `transaction_per_migration=True` there. **Action:** run the migrations
  before starting the new code, and set credit costs only once every instance runs this version:
  older ones don't charge credits.
- **Known limit:** in your own transaction, once you have charged a feature without a
  `credit_cost`, any further charge can deadlock with a concurrent `reset_usage` of that user: the
  same feature again, another one, or `credits`. Charge a feature with a cost, or `credits`, first.
  Without either, charge each feature once with its total `amount`, one feature per transaction.
  Postgres aborts one side and no counter is corrupted.

## [1.12.4] - 2026-12-29

- **Docs:** the package page now links to the homepage, source, changelog and issues; the clone
  command and the `env.py` example link work; the README explains how IdentityPlanKit differs from
  ShipyKit. No code changes, no action needed.

## [1.12.3] - 2026-12-27

- **Security:** the admin panel's login lockout could be bypassed by sending guesses in parallel:
  all of them passed the check before any had failed. Each attempt is now counted before the
  password is checked, so only `max_attempts` passwords are checked per window. No action needed.

## [1.12.2] - 2026-12-26

- **Security:** signing out of the admin panel ends the session on the server, and changing an
  admin's password ends their sessions. Before, a copied cookie worked until it expired (8 hours).
  Everyone signed in to the panel signs in once more. **Action:** the panel now needs the state
  store on every page, so with several workers or instances set `IPK_REDIS_URL`. If you set
  `backend.middlewares = []`, pass your cookie's lifetime as `session_max_age_seconds`.
- **Security:** an invalid setting no longer prints secrets into the startup error (a short
  `secret_key` or `admin_password` was shown in full), and `repr(config)` hides `database_url` and
  `redis_url`.
- **Security:** CSV exports from the admin panel escape cells a spreadsheet would run as formulas.
- Password hashing runs in a thread. Before, each admin sign-in attempt froze all other requests of
  that worker for about 0.2 seconds.
- `/auth` responses are sent with `Cache-Control: no-store`.
- In production, a warning (`weak_production_settings`) names `cookie_secure=False`, a `secret_key`
  that repeats a few characters and an `admin_password` under 16 characters.

## [1.12.1] - 2026-12-23

- `GracefulShutdownMiddleware` is now plain ASGI middleware instead of Starlette's
  `BaseHTTPMiddleware`, so it uses less CPU per request. Behavior is the same. **Action** only if
  you subclassed it and overrode `dispatch`: override `__call__(scope, receive, send)` instead.

## [1.12.0] - 2026-12-22

- **Security:** Google sign-in is bound to the browser that started it. Before, an attacker
  could send someone their own callback URL and sign them in to the attacker's account (login
  CSRF). `GET /auth/google/login` now returns a link to the new `GET /auth/google/start`, which
  sets a short-lived HttpOnly cookie (`oauth_browser`) and redirects to Google; the callback
  answers `400` without that cookie. Frontends that navigate to `data.url` need no change, with
  or without `credentials: "include"`.
- New setting `oauth_bind_state_to_browser` (`IPK_OAUTH_BIND_STATE_TO_BROWSER`, default `true`).
  `false` restores the old behavior and the vulnerability.
- **Action:** check your setup if
  - code reads `data.url` expecting a Google address, or uses `data.state`: the URL is now on
    your API's host, and `data.state` is no longer the state sent to Google;
  - a proxy or CDN routes only listed paths: add `/auth/google/start` on the host of
    `google_redirect_uri`;
  - `google_redirect_uri` is a page of your frontend that calls the callback with `fetch`: that
    call must send credentials and be same-site (or use `cookie_samesite="none"`), and if the
    page's path ends in `/google/callback`, the page's host must also route `/google/start` to the API;
  - you serve sign-in over plain `http` on a host other than `localhost`: set `cookie_secure=False`.

  Sign-ins in progress while you deploy fail once with `400`; the user starts again.

Sign-in and sessions:

- **Security:** a Google account whose email matches a user already linked to a different Google
  account is refused (`401 OAUTH_ERROR`) instead of being linked. Users without a Google identity
  are still linked by email.
- Emails match in any casing, so an account created as `ops@x.com` and a Google sign-in as
  `Ops@x.com` are one user. New users are stored in lowercase; existing rows are not changed. If
  several users already differ only in casing, the exact match wins, and without one sign-in
  answers `409 AMBIGUOUS_EMAIL` instead of picking a user. **Action:** look for such users with
  `SELECT lower(email), count(*) FROM users GROUP BY 1 HAVING count(*) > 1`.
- Two first sign-ins of the same person at the same moment (two tabs) both succeed; one of them
  used to answer `500`.
- `PATCH /auth/profile` answers `422` for NUL characters, lone surrogates and `NaN` in the display
  name or metadata, instead of `500`.
- **Security:** logout revokes the whole session, also when the token presented was already
  rotated, and `everywhere=true` no longer misses a token that a refresh is issuing at that moment.
- An old token replayed after logout is no longer reported as theft
  (`refresh_token_reuse_detected`); the log has `refresh_token_used_after_session_end`.
- Google outages are retried, counted by the circuit breaker and answered with
  `503 OAUTH_UNAVAILABLE` (`OAuthUnavailableError`, a subclass of `OAuthError`) instead of `401`,
  and no longer lock out the client's IP.
- Logout deletes the cookies with the attributes they were set with, so it works with
  `cookie_samesite="none"`.
- Google sign-in logs mask the email.

Admin panel:

- **Security:** a database admin who is deactivated or loses the `admin` role loses an open panel
  session at once. This costs one query per panel request.
- **Security:** saving a user as inactive revokes their refresh tokens (reason `deactivated`).
- **Security:** panel login is denied while the lockout store is unavailable. Its failure
  counter is separate from Google sign-in's, so one cannot lock out the other.
- **Security:** `AdminAuthBackend` brings its own session cookie, `ipk_admin_session`: `Strict`,
  limited to the panel's path, `Secure` on https, 8 hours (`session_max_age_seconds`). Admins sign
  in once more after the upgrade. `backend.middlewares = []` still turns it off. **Action:** behind
  a TLS proxy, forward the scheme (uvicorn `--proxy-headers`), or the cookie is not `Secure`.
- Adding a user plan or a usage row works; the forms had no field for the user or the plan.
  A new plan ends the user's current one, as `assign_plan` does.
- Limits and usage accept `0`; custom limits that are not whole numbers from `-1` up are refused.

Redis outages:

- Rate-limited routes (`/auth/*`, `/plans`, ...) no longer answer `500` while Redis is down. With
  `require_redis=False` limits are counted in memory until Redis is back. With `require_redis=True`
  (the production default) they answer `503 SERVICE_UNAVAILABLE` with `Retry-After`, because
  separate counters would multiply the limits by the number of instances.
- A hanging Redis no longer freezes the whole process: rate-limit checks run outside the event loop
  and give up after 1 s.
- With `require_redis=False` the app starts while Redis is down and keeps its state in memory until
  the next restart, as the setting always said.
- A cache invalidation that Redis missed is repeated before that cache is read again. Before, a
  plan cancelled during an outage worked again afterwards until its cache entry expired; the user,
  permission and plan caches had the same flaw. Other instances can still serve such an entry for
  up to the cache's TTL.

Plans and quota:

- `X-Idempotency-Key` accepts any characters and any length. Before, keys with other characters
  than letters, digits and `_-:.` turned idempotency off, so a retry was charged twice, and long
  keys were compared by their first 128 characters.
- `release_quota(..., charge=usage)` refunds the plan and period that were charged, also after a
  plan change, a cancellation or midnight. `refund_on_error` does this by itself. `UsageInfo` has
  new optional fields `user_plan_id`, `feature_id` and `period_start`. **Action:** pass
  `charge=` where you call `release_quota` yourself; without it the current plan and period are
  refunded, as before.
- Changing a limit between daily and monthly on the 1st of a month starts a new counter instead
  of reusing the other period's row, which hid usage and blocked refunds.
- `assign_plan` with a future `started_at` keeps the current plan until the day before, and it
  ends every active plan, not just one.
- `remaining` is `0`, not negative, when usage is above a lowered limit; `-1` means unlimited only.
- `assign_plan` with an unknown user raises `UserNotFoundError` instead of `PlanAssignmentError`.
- Custom limits reject `true` and `false`.
- Cache writes no longer hold a database connection.
- A request cancelled while a circuit breaker was probing no longer keeps the circuit half-open
  until restart (Redis caches, state store, Google).
- `PlanExpiredError.status_code` is `403` and `UserPlanNotFoundError.status_code` is `404`, which is
  what their handlers always answered; the classes said `402`. **Action:** only if you register your
  own handlers and read `status_code`.
- **Database:** none. Upgrading from 1.10 or earlier: `ipk_010_align_schema` stops if a plan has two
  limits for one feature. It names the pair and changes nothing; delete the wrong row in
  `plan_limits` and run the upgrade again.

Examples and packaging:

- `examples/prod`: the image builds again (dependencies only, with Redis support and uvicorn),
  the health check, nginx and Prometheus use the app's `/api/v1` paths and hosts it accepts, and
  the documented migration command is `python -m identity_plan_kit.cli db upgrade`.
- `make publish-test` finds the TestPyPI index (`[[tool.uv.index]]` in `pyproject.toml`). For IPK's
  maintainers; nothing changes for users.

## [1.11.1] - 2026-12-20

- README, "Your own tables and changes next to IPK's": tables that point at users, extra
  fields per user, extra indexes and columns on IPK's tables, which table names are taken,
  and `--depends-on` for a migration that needs a later IPK revision.

## [1.11.0] - 2026-12-20

- Migrations live inside the package (`identity_plan_kit/alembic/`) in wheel and editable
  installs alike, on an Alembic branch labelled `ipk`. Apps that use Alembic can run them
  as one more version location (`identity_plan_kit:alembic/versions`) with
  `alembic upgrade heads`; see the README, "Database Migrations". New constants
  `identity_plan_kit.migrations.VERSION_LOCATION` and `VERSION_TABLE`.
- Revision IDs carry an `ipk_` prefix: `ipk_001_initial` to `ipk_010_align_schema`, and the
  file names match.
- `ipk db` records its revision in its own table, `ipk_alembic_version`, so it no longer
  collides with an app's own `alembic_version`. The first `ipk db upgrade` on 1.11 moves
  and renames an existing row once; it leaves an `alembic_version` that also holds another
  app's revisions alone.
- New `ipk db check`: exits 1 while the database is behind the installed package. Use it in
  a deploy step or a readiness check.
- `ipk db revision` (for IPK's maintainers) names new revisions `ipk_NNN_<slug>`.
- `env.py` uses the URL it is given before `IPK_DATABASE_URL`.
- Package classifier is now "Production/Stable", matching the 1.x line.
- **Database:** `ipk_010_align_schema` makes the schema exactly what the models declare.
  Before it, `ipk db upgrade` built a weaker schema than the models:
  - foreign keys gain their `ON DELETE` rules (CASCADE for plan, feature, role and
    permission links and for a user's plans; RESTRICT for a plan users are on);
  - indexes on foreign-key columns and `user_providers.user_id` are added;
  - duplicate unique constraints are dropped where a unique index already enforces the
    rule (`users.email`, `roles.code`, ...); `uq_plan_feature_limit` is added;
  - `user_plans.custom_limits` becomes NOT NULL (NULLs become `'{}'` first);
  - server defaults the models don't declare are dropped.
  It takes short locks on IPK's tables while indexes build. Its downgrade restores the
  old schema and loses no data.
- **Action:** if you autogenerated IPK's tables into your own migrations (the advice in
  `identity_plan_kit.migrations` before 1.11), switch to IPK's own migrations: README,
  "Upgrading from 1.10 or earlier".

## Earlier releases

Released before this changelog. Releases with migrations, under their 1.11 IDs:

| Version | Date | Highlights | Database |
|---------|------|------------|----------|
| 1.10.0 | 2026-12-18 | `resume_plan` undoes a scheduled cancellation on the same plan row | none |
| 1.9.0 | 2026-12-18 | Caches and logs use pydantic-core's JSON engine | none |
| 1.8.0 | 2026-12-15 | Quota refund when work fails; a reused idempotency key is refused | none |
| 1.7.0 | 2026-12-10 | Token reuse revokes the session family and never deactivates the account | `ipk_009_token_family_id`: nullable `refresh_tokens.family_id` plus an index; older tokens have no family |
| 1.6.0 | 2026-12-09 | Passwords over 72 bytes are rejected instead of truncated | none |
| 1.5.0 | 2026-12-05 | Refresh-token reuse escalates only for rotated tokens | `ipk_008_token_revoked_reason`: nullable `refresh_tokens.revoked_reason` |
| 1.0.1 | | | `ipk_006_add_auth_timestamps`, `ipk_007_add_rbac_timestamps` |
| 1.0.0 | | First stable release | `ipk_005_add_plan_timestamps` |
| 0.x | | | `ipk_001_initial` to `ipk_004_add_user_metadata` |
