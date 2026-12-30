"""Per-connection "request lane".

A connection processes its requests one after another (Client.recv awaits the handler), which keeps the order a
client relies on (invokeAfterMsg, send-then-edit, ...).  The price: a handler that sits and waits for somebody else
- the bot that has to answer a pressed inline button / an inline query / a shipping query - used to freeze EVERY other
request of that connection for up to VELKRYN_BOT_TIMEOUT seconds (a message sent meanwhile hung on the clock, a
chat opened meanwhile showed nothing).

A handler that is about to wait for an external event calls :func:`wait_external` (or :func:`release_lane`
before it starts waiting).  That hands the lane back to the connection: it goes on reading and answering the next
requests while this handler keeps waiting in the background and sends its own answer when it is done.
"""
from __future__ import annotations

import asyncio
import contextvars
from typing import Any, Awaitable

# set by Client._dispatch for the duration of one request; None outside a connection (tests, internal calls)
LANE_RELEASE: contextvars.ContextVar["asyncio.Event | None"] = contextvars.ContextVar("velkryn_lane_release", default=None)


def release_lane() -> None:
    """Let the connection serve its next request while the current handler keeps running (idempotent)."""
    ev = LANE_RELEASE.get()
    if ev is not None:
        ev.set()


async def wait_external(aw: Awaitable[Any], timeout: float | None = None) -> Any:
    """``await asyncio.wait_for(aw, timeout)`` that first releases the connection's lane (see module docstring)."""
    release_lane()
    return await asyncio.wait_for(aw, timeout)
