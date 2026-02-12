# Error Handling Standards

## Layer Responsibilities

| Layer | Returns None? | Raises NotFoundError? | Business Logic? |
| ----- | ------------- | --------------------- | --------------- |
| **Repository** | ✅ Yes | ❌ **NEVER** | ❌ No |
| **Service** | ❌ No (raises instead) | ✅ **YES** | ✅ Yes |
| **Handler** | ❌ No (lets service raise) | ❌ **NEVER** | ❌ No |

## Repository

**DO:**
- Return `None` or empty results when data not found
- Return `False` from delete/update when entity not found
- Wrap `IntegrityError` as domain exceptions

**DON'T:**
- ❌ **NEVER raise `NotFoundError`** - this is business logic

```python
# ❌ WRONG
async def update(self, entity: Entity) -> Entity:
    result = await self.update_from_domain(entity)
    if not result:
        raise NotFoundError("Not found")  # ❌ WRONG
    return result.to_domain()

# ✅ CORRECT
async def update(self, entity: Entity) -> Entity | None:
    result = await self.update_from_domain(entity)
    return result.to_domain() if result else None
```

## Service

**DO:**
- Check repository results (None checks)
- Raise `NotFoundError` for missing entities
- Enforce business rules

```python
# ✅ CORRECT
async def update_entity(self, entity_id: UUID) -> Entity:
    async with EntityUnitOfWork(...) as uow:
        entity = await uow.repo.get_by_id(entity_id)
        if not entity:
            raise NotFoundError(f"Entity {entity_id} not found")

        result = await uow.repo.update(entity)
        if not result:
            raise NotFoundError(f"Entity {entity_id} not found")

        return result
```

## Handler

**DO:**
- Call service methods
- Let exceptions propagate

**DON'T:**
- ❌ **NEVER check for None and raise NotFoundError**

```python
# ❌ WRONG
async def get_entity(entity_id: UUID):
    entity = await service.get_entity(entity_id)
    if not entity:  # ❌ WRONG
        raise NotFoundError("Not found")
    return ResponseModel.ok(data=entity_to_dto(entity))

# ✅ CORRECT
async def get_entity(entity_id: UUID):
    entity = await service.get_entity(entity_id)  # Service raises if not found
    return ResponseModel.ok(data=entity_to_dto(entity))
```

## Golden Rule

**"Not found" is a business decision, not a data access concern.**

Services decide what's an error. Repositories just report what exists.