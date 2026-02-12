# Cache Standards

## Key Convention
```
{feature}:{entity}:{identifier}
```
Examples: `user:preferences:{user_id}`, `shared:movie:{token}`

## Secure Keys
Use `generate_secure_key()` for user-generated content to prevent enumeration:

```python
# Simple key - UUIDs, known tokens
key = f"user:profile:{user_id}"

# Secure key - user input, search queries, share tokens
key = cache.generate_secure_key("search", query)  # Hashed
key = cache.generate_secure_key("shared", share_token)  # Hashed
# Store cache keys under constants folder for each feature
```

## TTL Settings
All TTLs in `settings.py`, never hardcode:

```python
ttl = SETTINGS.FEATURE.ENTITY_CACHE_TTL
Use is_timestamp_stale() helper function
```

## Feature Settings Standards

- Each feature has its own settings class: `FeatureSettings(CustomSettings)`
- Field aliases: `{FEATURE}_{FIELD_NAME}` (e.g., `USER_RATE_LIMIT_READ`)
- All cache TTLs in **seconds** (never minutes)
- Never hardcode rate limits - use `SETTINGS.FEATURE.RATE_LIMIT_*`
- Group settings by: rate limits, cache TTLs, limits/constraints

| Feature | Settings Class |
| ------- | -------------- |
| User | `SETTINGS.USER` |
| Movie | `SETTINGS.MOVIE` |
| Config | `SETTINGS.CONFIG` |
| System | `SETTINGS.SYSTEM` |
| TagExtraction | `SETTINGS.TAG_EXTRACTION` |
