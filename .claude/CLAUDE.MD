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
- `make check` - All static checks (ruff lint + format check + ty); tests are `make test`
- `make format` - Format code
- `make dev` - Start dev server
- `make migrate` - Database migration
- Use `uv` for Python package management

## JSON

- Redis payloads, the state store and logs go through `shared/json_codec.py` (`dumps` → `str`,
  `loads` from `str`/`bytes`), backed by `pydantic_core.to_json`/`from_json` (jiter). No new
  dependency, and about 2x faster than stdlib `json`.
- Never add `orjson` (unpatched CVEs, PYSEC-2026-4403..4406). Don't add `jiter` as a direct dependency either;
  pydantic-core already ships it.
- Decode errors are plain `ValueError`, not `json.JSONDecodeError`: catch `ValueError`.
- Stdlib `json` stays in `config.py` (env parsing) and the user-metadata size checks
  (`user_repo.py`, `auth_service.py`). They must reject what SQLAlchemy's JSONB (stdlib) can't
  store, and the byte limit they enforce must not change.

## Releasing

1. Feature commits green: `make check`, then `make test` with Docker running (testcontainers).
2. `make bump-minor` (or `bump-patch` / `bump-major`) commits `Bump version: X → Y` and tags `vY`.
   It does not update `uv.lock`: run `uv lock` and commit `chore: sync uv.lock to Y`.
3. Push `main` and the tag: `git push origin main && git push origin vY`.
4. `make publish` builds and uploads to PyPI (credentials from `.pypirc`). A version can't be
   re-uploaded, so publish only after step 1 is green. Check https://pypi.org/project/identity-plan-kit/.
5. No GitHub Releases for this repo (tags + PyPI only). Then bump the pin in startup-kit.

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
