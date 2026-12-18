"""JSON codec (pydantic-core) for Redis payloads and the structlog renderer."""

import json
from datetime import UTC, datetime
from enum import Enum

import pytest

from identity_plan_kit.shared import json_codec
from identity_plan_kit.shared.logging import _json_dumps


class _Status(Enum):
    ACTIVE = "active"


def test_round_trip_and_stdlib_compatible() -> None:
    payload = {"id": "abc", "limits": {"ai": 10}, "perms": ["a:read", "b:write"], "ok": True, "x": None}

    encoded = json_codec.dumps(payload)

    assert isinstance(encoded, str)
    assert json_codec.loads(encoded) == payload
    assert json_codec.loads(encoded.encode()) == payload
    # Entries written by the previous stdlib serializer stay readable.
    assert json_codec.loads(json.dumps(payload)) == payload


@pytest.mark.parametrize("bad", ["", "{", "nope", '{"a":1}x'])
def test_loads_invalid_raises_value_error(bad: str) -> None:
    with pytest.raises(ValueError):  # noqa: PT011 - the cache handlers catch ValueError
        json_codec.loads(bad)


def test_dumps_unsupported_type_raises_value_error() -> None:
    with pytest.raises(ValueError):  # noqa: PT011 - the cache handlers catch ValueError
        json_codec.dumps({"x": object()})


def test_log_renderer_format() -> None:
    event = {
        "at": datetime(2024, 1, 2, 3, 4, 5, tzinfo=UTC),
        "status": _Status.ACTIVE,
        "obj": ValueError("boom"),
        "name": "é",
    }

    line = _json_dumps(event)

    assert line == '{"at":"2024-01-02T03:04:05Z","status":"active","obj":"boom","name":"é"}'
