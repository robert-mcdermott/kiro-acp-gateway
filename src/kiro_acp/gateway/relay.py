"""Run a turn in its own task so that a client going away cannot leave it half cleaned up.

Starlette cancels a streaming response through an anyio cancel scope, which raises
``CancelledError`` again at *every* ``await`` until the scope is left. Cleanup code such as
"cancel the Kiro turn, then close the process" is therefore interrupted at its first
``await`` when it runs inside the response. :class:`TurnStream` moves the turn to a task of
its own: the response only reads from a queue, and closing the stream cancels that task once,
after which its ``finally`` blocks run to completion.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

from kiro_acp.gateway.turn import OutputDone, OutputEvent

_END = object()


class ClientGone(Exception):
    """The HTTP client disconnected before the turn finished."""


class TurnStream:
    """An async iterator over a turn's events, produced by a separate task."""

    def __init__(self, source: AsyncIterator[OutputEvent], tasks: set[asyncio.Task[Any]]) -> None:
        self._queue: asyncio.Queue[Any] = asyncio.Queue()
        self._peeked: deque[Any] = deque()
        self._ended = False
        self.task = asyncio.create_task(self._pump(source), name="gateway-turn")
        # The event loop keeps only weak references to tasks.
        tasks.add(self.task)
        self.task.add_done_callback(tasks.discard)

    async def _pump(self, source: AsyncIterator[OutputEvent]) -> None:
        try:
            async with contextlib.aclosing(source) as events:  # type: ignore[type-var]
                async for event in events:
                    self._queue.put_nowait(event)
        except asyncio.CancelledError:
            raise
        except BaseException as error:  # noqa: BLE001 - re-raised to the consumer
            self._queue.put_nowait(error)
        finally:
            self._queue.put_nowait(_END)

    async def prime(self, timeout: float) -> None:
        """Wait briefly for the first event so an early failure gets a real HTTP status.

        Once a streaming response has started its status is 200, and SDKs do not apply
        their retry rules (429, 503, ``Retry-After``) to an error sent inside the stream.
        """
        if timeout <= 0:
            return
        with contextlib.suppress(TimeoutError):
            item = await asyncio.wait_for(self._queue.get(), timeout)
            if isinstance(item, BaseException):
                raise item
            self._peeked.append(item)

    @property
    def first_error(self) -> str | None:
        """The error text when the turn failed without producing any output."""
        if self._peeked and isinstance(self._peeked[0], OutputDone):
            done = self._peeked[0]
            if done.finish == "error":
                return done.error or "Kiro turn failed"
        return None

    def __aiter__(self) -> TurnStream:
        return self

    async def __anext__(self) -> OutputEvent:
        if self._ended:
            raise StopAsyncIteration
        item = self._peeked.popleft() if self._peeked else await self._queue.get()
        if item is _END:
            self._ended = True
            raise StopAsyncIteration
        if isinstance(item, BaseException):
            self._ended = True
            raise item
        return item

    async def aclose(self) -> None:
        """Stop the turn. Returns at once; the task finishes its cleanup on its own."""
        self._ended = True
        if not self.task.done():
            self.task.cancel()

    async def result(
        self, is_disconnected: Callable[[], Awaitable[bool]], *, poll: float = 1.0
    ) -> OutputDone:
        """Drain the stream for a non-streaming reply, giving up when the client is gone."""
        done: OutputDone | None = None

        async def drain() -> None:
            nonlocal done
            async for event in self:
                if isinstance(event, OutputDone):
                    done = event

        reader = asyncio.create_task(drain(), name="gateway-turn-reader")
        try:
            while True:
                finished, _ = await asyncio.wait({reader}, timeout=poll)
                if finished:
                    reader.result()
                    break
                if await is_disconnected():
                    raise ClientGone
        finally:
            reader.cancel()
            await self.aclose()
        assert done is not None
        return done
