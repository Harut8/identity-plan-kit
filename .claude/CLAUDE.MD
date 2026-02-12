# IdentityPlanKit

Modern FastAPI library for authentication, RBAC, subscription plans, and usage tracking.

## Project Overview

Production-ready authentication and authorization library providing:
- OAuth authentication (Google, extensible)
- Role-Based Access Control (RBAC)
- Subscription plan management
- Feature usage tracking and quota enforcement
- Audit logging and security monitoring

## Naming Conventions

- `snake_case`: variables, functions, methods, modules, files
- `PascalCase`: classes, exceptions, type aliases
- `SCREAMING_SNAKE_CASE`: constants
- Prefix private with `_`
- Suffixes: `Model`, `Repository`, `Service`, `Error`

## Architecture Patterns

**CRITICAL:** Follow Clean/Hexagonal + DDD architecture strictly.

### Layer Responsibilities

| Layer | Purpose | Rules |
|-------|---------|-------|
| **Handlers** | HTTP/FastAPI endpoints | Thin layer, call services, return DTOs |
| **Services** | Business logic | Orchestrate repos via UoW, enforce business rules |
| **Repositories** | Data access | Return domain entities, wrap IntegrityError as domain exceptions |
| **Models** | ORM/SQLAlchemy | Never exposed outside repository layer |
| **Entities** | Domain objects | Pure business logic, no ORM dependencies |
| **UnitOfWork** | Transaction boundary | Coordinate multiple repos in single transaction |

### Base Classes (Actual)

| Layer | Base Class | Provides |
|-------|-----------|----------|
| Model | `BaseModel` or `Base` + `UUIDPrimaryKeyMixin` | UUID primary key, timestamps |
| Repository | `Generic[M, E]` | Type-safe model/entity mapping |
| UoW | `BaseUnitOfWork` | Transaction management, session handling |
| Domain Exceptions | `BaseError` | HTTP status code, error code, message |

**Note:** There is NO `BaseDomain`, `PgBaseRepository`, or `@repository_method` decorator in this codebase. Repositories use generic types directly.

## Architecture Directives

- **Handler → Service → Repository → Database** (no layer skipping)
- All DB writes MUST use UoW (Unit of Work)
- Repository methods return domain entities (NEVER expose ORM models)
- Wrap `IntegrityError` as domain exceptions (NEVER leak SQLAlchemy details)
- Services check repository results and raise `NotFoundError` (NOT repositories)
- Cache operations use dedicated cache classes (Redis/InMemory)
- All rate limits from config (never hardcode)
- All TTLs in **seconds** from config (never hardcode)

See detailed patterns in:
- @.claude/rules/layer-patterns.md
- @.claude/rules/cache-standards.md
- @.claude/rules/resilience.md
- @.claude/rules/database-patterns.md
- @.claude/rules/error-handling.md

## Module Structure

```
identity_plan_kit/
├── auth/           # Authentication (OAuth, JWT, sessions)
├── rbac/           # Role-Based Access Control
├── plans/          # Subscription plans & usage tracking
├── admin/          # Admin panel (SQLAdmin integration)
└── shared/         # Cross-cutting (database, cache, health, metrics)
```

### Per-Module Organization

```
module/
├── domain/
│   ├── entities.py      # Domain entities (User, Plan, Role, etc.)
│   └── exceptions.py    # Domain exceptions (UserNotFoundError, etc.)
├── models/
│   ├── user.py         # SQLAlchemy ORM models
│   └── ...
├── repositories/
│   ├── user_repo.py    # Data access (Generic[M, E])
│   └── ...
├── services/
│   ├── auth_service.py # Business logic
│   └── ...
├── handlers/
│   ├── oauth_routes.py # FastAPI route handlers
│   └── ...
├── cache/
│   └── *_cache.py      # Redis/InMemory cache implementations
├── dto/                # Data transfer objects (optional)
└── uow.py             # Unit of Work (transaction coordinator)
```

## Key Patterns

### Repository Pattern

```python
# Repositories use Generic[M, E] for type safety
class UserRepository(Generic[M, E]):
    """M = Model type, E = Entity type"""

    async def get_by_id(self, user_id: UUID) -> E | None:
        # Return None if not found (service decides if error)
        model = await self._session.execute(...)
        return model.to_entity() if model else None
```

### Service Pattern

```python
class AuthService:
    async def get_user(self, user_id: UUID) -> User:
        async with self._create_uow() as uow:
            user = await uow.users.get_by_id(user_id)
            if not user:
                raise UserNotFoundError()  # Service raises, not repo
            return user
```

### Unit of Work Pattern

```python
async with AuthUnitOfWork(session_factory) as uow:
    user = await uow.users.get_by_id(user_id)
    user.email = new_email
    await uow.users.update(user)
    # Auto-commit on exit
```

### Cache Pattern

```python
# Check cache first
cached = await self._cache.get(key)
if cached:
    return cached

# Fetch from DB
async with uow:
    data = await uow.repo.get(...)
    await self._cache.set(key, data)
    return data
```

## Security Patterns

- **Never expose error details to clients** - log internally, return generic messages
- **Mask PII in logs** - use `mask_email()` helper
- **Hash sensitive data** - use SHA256 for IP addresses in audit logs
- **Validate all inputs** - use Pydantic models
- **Rate limit all endpoints** - use `@limiter.limit()` decorator
- **Use generic 403 messages** - don't reveal permission/role codes

## Performance Patterns

- **Cache stampede protection** - per-key locking to prevent concurrent DB queries
- **LRU cache eviction** - bounded in-memory caches with size limits
- **Circuit breakers** - Redis operations protected with failure thresholds
- **Connection pooling** - SQLAlchemy async pool with retry logic
- **Timeouts** - health checks, Redis ops, DB statements all have timeouts

## Configuration

All config via environment variables or `IdentityPlanKitConfig`:
- `IPK_DATABASE_URL` - PostgreSQL connection string
- `IPK_REDIS_URL` - Redis connection string (optional)
- `IPK_JWT_SECRET_KEY` - JWT signing key
- `IPK_OAUTH_GOOGLE_CLIENT_ID` - Google OAuth credentials
- See `config.py` for full list

## Testing

- Use `pytest` with `pytest-asyncio`
- Use `testcontainers` for integration tests (Postgres + Redis)
- Mock external services (OAuth providers)
- Test race conditions for quota/plan operations

## Common Pitfalls

- ❌ Don't raise `NotFoundError` from repositories (return None instead)
- ❌ Don't expose ORM models outside repository layer
- ❌ Don't use `or` for custom limit checks (0 is falsy, use `is not None`)
- ❌ Don't use Ellipsis (`...`) as sentinel (use `_UNSET = object()`)
- ❌ Don't hardcode TTLs or rate limits (use config)
- ❌ Don't leak error details to clients (sanitize messages)
- ❌ Don't use module-level globals for stateful objects (use DI)

## Recent Improvements (Phase 3)

- Added password complexity requirements
- Sanitized error messages (no DB schema/permission code exposure)
- Added cache stampede protection (per-key locking)
- Added LRU eviction to in-memory caches
- Aligned shutdown grace period with statement timeout
- Hashed IP addresses in audit logs
- Consolidated duplicate exceptions
