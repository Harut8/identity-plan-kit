"""Shared exceptions for plan cache modules."""


class RedisRequiredError(Exception):
    """Raised when Redis is required but not available."""

    pass
