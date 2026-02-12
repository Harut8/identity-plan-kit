# Layer Patterns

## Handler
- Thin layer, HTTP concerns only
- Rate limiting on all endpoints
- Call service → map to DTO → return
- Use `Annotated[str, Path(...)]` for path params with constraints (avoids mypy errors)

## Service
- Cache check before DB query
- UoW for all DB operations
- Invalidate cache after writes (both L1 Redis + L2 DB if applicable)
- All TTLs from `SETTINGS`
- Cache serialization/deserialization in dedicated CacheService (not scattered)
- Use `TypedDict` parameter objects when methods have >10 params
- Enrich entities directly after update instead of re-fetching from DB
- Scope retry decorators narrowly — only wrap the retryable operation

## Domain
- Use `BaseDomain` as base class
- Use this for validation and business logic
- Extract `_validate_range()` helpers to reduce `__post_init__` complexity
- Split entity file when >500 lines OR >3 concerns (see Entity Organization below)

## Repository
- Always use `@repository_method` decorator
- Return domain entities (not models)
- Explicit eager loading via `load_*` parameters
- Use base repository methods for common queries
- Wrap `IntegrityError` as domain exceptions (never leak SQLAlchemy)
- Use atomic `get_or_create` with `ON CONFLICT DO NOTHING` for race conditions

### Repository Organization (User Feature Example)
When a repository grows to >10 methods spanning multiple concerns, split by responsibility:

**User-Movie repositories split by concern:**
- `UserMovieInteractionRepository` - CRUD operations (get, create, update, get_or_create, update_share_token)
- `UserMovieLibraryRepository` - Query operations (paginated list, stats, removed IDs)
- `UserMovieShareRepository` - Share operations (get by token, shared movie data)

**Benefits:** Single responsibility, easier testing, clearer dependencies, service alignment

## DTO

- Split when file >400 lines OR handles >3 concerns
- Match DTO files to service concerns for alignment
- Group related request/response DTOs together
- Use `__init__.py` to re-export for backward compatibility

### DTO Organization (User Feature Example)

**Current state:** Monolithic `user_dto.py` (342 lines, 5 concerns)

**Recommended split:**
- `preference_dto.py` - UserPreferenceRequestDto, UserPreferenceResponseDto
- `interaction_dto.py` - UserMovieResponseDto, RateMovieRequestDto, UpdateNotesRequestDto, LibraryStatsResponseDto
- `recommendation_dto.py` - RecommendationRequestDto, RecommendationSessionResponseDto, MovieRecommendationDto, RecommendationResultResponseDto
- `share_dto.py` - ShareLinkResponseDto, SharedMovieResponseDto
- `profile_dto.py` - ProfileStatsResponseDto

**Benefits:** Matches service layer structure, clearer imports, easier navigation

## Domain Entities

- Split when file >500 lines OR handles >3 concerns
- Match entity files to bounded contexts (DDD principle)
- Keep value objects with their related entity
- Keep enums with their related entity
- Use `__init__.py` to re-export for backward compatibility

### Entity Organization (User Feature Example)

**Current state:** Monolithic `entities.py` (580 lines, 6 concerns)

**Recommended split:**
- `preference_entity.py` - UserPreference, PreferenceData (TypedDict)
- `interaction_entity.py` - UserMovie, LibraryStats, LibrarySortOption, LibraryFilterOption
- `recommendation_entity.py` - RecommendationSession, SessionRecommendation
- `share_entity.py` - SharedMovieData (value object)
- `profile_entity.py` - ProfileStats (value object)

**Benefits:** Single bounded context per file, matches service/repository splits, clearer domain boundaries

## UoW Usage

```python
# Standard (auto-commit)
async with EntityUnitOfWork(session_factory=sf) as uow:
    entity = await uow.repo.get_by_id(id)

# Read-only
async with EntityUnitOfWork(session_factory=sf, auto_commit=False) as uow:
    return await uow.repo.get_by_id(id)

# Shared session (multi-UoW transaction)
async with MainUoW(session_factory=sf) as main:
    async with ChildUoW().configure_for_shared_session(main.session) as child:
        pass
```

### UoW Organization (User Feature Example)
Match UoW classes to service concerns for clear responsibility boundaries:

- `UserMovieUnitOfWork` - Interaction operations (interaction_repo, profile_stats_repo, movie_repo)
- `LibraryUnitOfWork` - Library queries (library_repo, movie_repo)
- `ShareUnitOfWork` - Share operations (share_repo, interaction_repo, movie_repo)
- `SharedMovieUnitOfWork` - Public shared viewing (share_repo, movie_repo)
- `RecommendationUnitOfWork` - Recommendations (interaction_repo, library_repo, movie_repo, etc.)
