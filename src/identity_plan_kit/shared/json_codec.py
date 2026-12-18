"""Compact JSON for Redis payloads and logs, backed by pydantic-core (jiter)."""

from typing import Any

import pydantic_core


def dumps(value: object) -> str:
    """Serialize to compact JSON. Raises ``ValueError`` for an unsupported type."""
    return pydantic_core.to_json(value).decode()


def loads(data: str | bytes) -> Any:
    """Parse JSON from ``str`` or ``bytes``. Raises ``ValueError`` on invalid input."""
    return pydantic_core.from_json(data)
