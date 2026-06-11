# IdentityPlanKit
<PREFER SIMPLICITY OVER COMPLEX>
Modern FastAPI library for authentication, RBAC, subscription plans, and usage tracking (FastAPI + PostgreSQL + Redis).

## Naming Conventions

- `snake_case`: variables, functions, methods, modules, files
- `PascalCase`: classes, exceptions, type aliases
- `SCREAMING_SNAKE_CASE`: constants
- Prefix private with `_`
- Suffixes: `Model`, `Repository`, `Service`, `Error`

## Base Class Inheritance

| Layer | Base Class | Provides |
| ----- | ---------- | -------- |
| Domain Entity | Plain `@dataclass` | No shared base class; define `id`, timestamps per entity |
| Model (UUID PK) | `BaseModel` | UUID7 pk, timestamps via `UUIDPrimaryKeyMixin` + `TimestampMixin` |
| Model (Int PK) | `BaseIntModel` | BigInt auto-increment pk, timestamps |
| Repository | `BaseRepository[M, E]` | Generic model/entity mapping, field extraction |
| UoW | `BaseUnitOfWork` | Transaction management, session handling |
| Request DTO | `BaseRequest` | camelCase serialization, `from_attributes=True` |
| Response DTO | `BaseResponse` | camelCase serialization, `from_attributes=True` |
| API Envelope | `ResponseModel[T]` | `success`, `data`, `meta`, `message` |
| Exceptions | `BaseError` | `code`, `message`, `status_code`, `to_dict()` |

## Architecture

**CRITICAL:** Follow Clean/Hexagonal + DDD architecture strictly.

- Handler → Service → Repository → Database (no skipping layers)
- All DB writes MUST use UoW; reads via repositories with `BaseRepository` methods
- Cache operations via per-feature abstract caches (Redis/InMemory implementations)
- All rate limits and TTLs from `IdentityPlanKitConfig` — never hardcode
- Config via single `IdentityPlanKitConfig` class (env prefix: `IPK_`)
- Large services/repos split by concern; large cache logic split into `cache/` folder when needed

<!-- Full standards in .claude/rules/: feature-structure, layer-standards, error-handling, cache-standards, database-patterns, crud-operations -->

## Build Commands

- `make lint` - Linting + type checking
- `make test` - Run test suite
- `make check` - All checks (lint + test)
- `make format` - Format code
- `make dev` - Start dev server
- `make migrate` - Database migration
- Use `uv` for Python package management

## Tool Usage (Token Efficiency)

**ALWAYS prefer Serena MCP tools over stock Read/Grep for code navigation** — they are semantic and save 60-90% tokens on symbol lookups.

- Use `find_symbol` / `get_symbols_overview` instead of Read for discovering classes/methods
- Use `find_referencing_symbols` instead of grep for finding callers
- Use `replace_symbol_body` / `insert_after_symbol` instead of Edit for whole-symbol rewrites
- Fall back to grep/Read only for string literals, env vars, or file-name globs (see `.claude/rules/serena-tool-selection.md`)

## Verification Requirements

1. **ALWAYS** run `make lint` before completing tasks
2. Use **Architect agent** for non-trivial architectural changes
3. Use **Reviewer agent** for quality audits (modes: `code`, `pattern`, `arch`, `security`, `full`)
