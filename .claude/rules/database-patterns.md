# Database Patterns

## Avoiding N+1

```python
# BAD
for user in users:
    user.movies = await get_movies(user.id)  # N queries

# GOOD - Eager loading
stmt = select(UserModel).options(selectinload(UserModel.movies))

# GOOD - Two-phase batch fetch (for search + eager load)
# Phase 1: lightweight ID-only query
ids = [await repo.search_id_by_title(t) for t in titles]
# Phase 2: single batch fetch with eager loading
entities = await repo.get_by_ids(ids)
```

## Model Conversion

```python
class EntityModel(DbBaseModel):
    def to_domain(self) -> Entity:
        return Entity(id=self.id, name=self.name, ...)

    @classmethod
    def from_domain(cls, entity: Entity) -> "EntityModel":
        return cls(id=entity.id, name=entity.name, ...)
```

**Note:** `upsert_one_core()` expects `dict[str, Any]`, not ORM model instances. Convert via:
```python
{c.key: getattr(model, c.key) for c in model.__table__.columns}
```

## Concurrency Patterns

### Pessimistic Locking (Primary Strategy)
```python
# update_from_domain() uses SELECT FOR UPDATE to prevent lost updates
# Acquires row-level lock that blocks other transactions until commit/rollback
stmt = select(Model).where(...).with_for_update()
```

### Atomic get_or_create
```python
# Prevents race conditions on insert
INSERT ... ON CONFLICT DO NOTHING
# Then SELECT FOR UPDATE if conflict occurred
```
