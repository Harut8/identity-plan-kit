# Resilience Patterns

| Pattern | Where | How |
| ------- | ----- | --- |
| Rate Limiting | Handlers | `@limiter.limit(SETTINGS.FEATURE.RATE_LIMIT_*)` |
| Circuit Breaker | External API calls | `SimpleCircuitBreaker` from `core.security.circuit_breaker` |
| Timeout + Retry | DB calls | `@repository_method` decorator (auto-applied) |
| Tracing | Services | `create_span()` from `core.observability.tracing` |

## Best Practices

- **Circuit breakers belong in DI container** — not module-level globals
- **Scope retry decorators narrowly** — only wrap the retryable operation, not the entire method
- **Use `RATE_LIMIT_READ` for GET, `RATE_LIMIT_WRITE` for POST/PUT/DELETE** — never hardcode
