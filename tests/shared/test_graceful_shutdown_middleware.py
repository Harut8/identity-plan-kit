"""GracefulShutdownMiddleware: what a client and the drain counter see."""

import asyncio
import json

import pytest

from identity_plan_kit.shared import graceful_shutdown
from identity_plan_kit.shared.graceful_shutdown import (
    GracefulShutdownMiddleware,
    ServiceMode,
    ShutdownState,
)

pytestmark = pytest.mark.asyncio

START = {"type": "http.response.start", "status": 200, "headers": []}


@pytest.fixture
def state(monkeypatch: pytest.MonkeyPatch) -> ShutdownState:
    state = ShutdownState()
    monkeypatch.setattr(graceful_shutdown, "_shutdown_state", state)
    return state


async def run(app, messages: list | None = None) -> list:
    messages = [] if messages is None else messages
    scope = {
        "type": "http",
        "method": "GET",
        "scheme": "http",
        "path": "/x",
        "raw_path": b"/x",
        "query_string": b"",
        "headers": [],
        "server": ("test", 80),
        "client": ("203.0.113.7", 1),
    }

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        messages.append(message)

    await GracefulShutdownMiddleware(app)(scope, receive, send)
    return messages


async def test_request_is_counted_while_it_runs(state: ShutdownState):
    seen = []

    async def app(scope, receive, send):
        seen.append(state.active_requests)
        await send(START)
        await send({"type": "http.response.body", "body": b"ok"})

    messages = await run(app)

    assert seen == [1]
    assert state.active_requests == 0
    assert messages[0]["status"] == 200
    assert b"".join(m.get("body", b"") for m in messages) == b"ok"


@pytest.mark.parametrize("mode", [ServiceMode.DRAINING, ServiceMode.SHUTDOWN])
async def test_new_requests_get_a_503_while_draining(state: ShutdownState, mode: ServiceMode):
    await state.set_mode(mode)

    async def app(scope, receive, send):
        raise AssertionError("the app must not be called")

    messages = await run(app)

    assert messages[0]["status"] == 503
    assert dict(messages[0]["headers"])[b"retry-after"] == b"30"
    body = json.loads(b"".join(m.get("body", b"") for m in messages))
    assert body == {"error": "Service is shutting down", "retry_after": 30}
    assert state.active_requests == 0


async def test_count_is_released_when_the_app_raises(state: ShutdownState):
    async def app(scope, receive, send):
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        await run(app)
    assert state.active_requests == 0


async def test_count_is_released_when_the_request_is_cancelled(state: ShutdownState):
    async def app(scope, receive, send):
        await asyncio.sleep(5)

    task = asyncio.create_task(run(app))
    await asyncio.sleep(0.02)
    assert state.active_requests == 1

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert state.active_requests == 0


async def test_an_open_stream_does_not_hold_up_the_shutdown(state: ShutdownState):
    finish = asyncio.Event()

    async def app(scope, receive, send):
        await send(START)
        await send({"type": "http.response.body", "body": b"a", "more_body": True})
        await finish.wait()
        await send({"type": "http.response.body", "body": b"b"})

    messages: list = []
    task = asyncio.create_task(run(app, messages))
    await asyncio.sleep(0.02)
    assert messages[0]["status"] == 200
    assert state.active_requests == 0

    finish.set()
    await task
    assert state.active_requests == 0  # released once, not twice
    assert b"".join(m.get("body", b"") for m in messages) == b"ab"


async def test_other_scopes_pass_through(state: ShutdownState):
    seen = []

    async def app(scope, receive, send):
        seen.append((scope["type"], state.active_requests))

    await GracefulShutdownMiddleware(app)({"type": "websocket"}, None, None)
    assert seen == [("websocket", 0)]
