"""Helpers shared by protocol adapters."""

from __future__ import annotations

import asyncio
import base64
import copy
import json
import logging
import re
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

from fastapi import Request
from fastapi.responses import StreamingResponse
from starlette.types import Receive, Scope, Send

from kiro_acp.gateway.backend import GatewayError, KiroBackend, TurnOptions
from kiro_acp.gateway.conversation import JSON, Conversation, ImagePart, ToolCallPart, ToolDef
from kiro_acp.gateway.inline_agent import InlineAgentError, parse_inline_agent
from kiro_acp.gateway.relay import TurnStream
from kiro_acp.gateway.turn import OutputDone

LOG = logging.getLogger("kiro_acp.gateway.protocols")

_DATA_URL_RE = re.compile(
    r"^data:(?P<mime>[\w.+-]+/[\w.+-]+)?(?:;charset=[\w-]+)?;base64,(?P<data>.+)$", re.DOTALL
)

SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"}


def new_id(prefix: str) -> str:
    return f"{prefix}{uuid.uuid4().hex[:24]}"


def now() -> int:
    return int(time.time())


def sse(data: Any, event: str | None = None) -> str:
    payload = (
        data
        if isinstance(data, str)
        else json.dumps(data, separators=(",", ":"), ensure_ascii=False)
    )
    if event:
        return f"event: {event}\ndata: {payload}\n\n"
    return f"data: {payload}\n\n"


class TurnResponse(StreamingResponse):
    """A streaming response that stops its turn when the client leaves, however it leaves."""

    def __init__(self, turn: TurnStream, content: AsyncIterator[str]) -> None:
        super().__init__(content, media_type="text/event-stream", headers=SSE_HEADERS)
        self.turn = turn

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            # Also covers a client that left before the first byte, when the body generator
            # never started and so never gets to clean up.
            await self.turn.aclose()


def sse_response(
    turn: TurnStream,
    generator: AsyncIterator[str],
    *,
    keepalive: float = 0.0,
    ping: str = ": keepalive\n\n",
) -> StreamingResponse:
    if keepalive and keepalive > 0:
        generator = with_keepalive(generator, keepalive, ping)
    return TurnResponse(turn, generator)


async def start_stream(
    backend: KiroBackend, conversation: Conversation, opts: TurnOptions
) -> TurnStream:
    """Start a turn and wait briefly for its first event.

    A turn that fails right away raises here, while the response can still carry a real
    status code and ``Retry-After``; SDKs do not retry an error sent inside a stream.
    """
    turn = backend.open_turn(conversation, opts)
    try:
        await turn.prime(backend.settings.stream_start_grace)
        if turn.first_error is not None:
            raise GatewayError.from_kiro(turn.first_error)
    except BaseException:
        await turn.aclose()
        raise
    return turn


async def finished_turn(
    request: Request, backend: KiroBackend, conversation: Conversation, opts: TurnOptions
) -> OutputDone:
    """Run a turn for a non-streaming reply; stops it if the client disconnects."""
    done = await backend.open_turn(conversation, opts).result(request.is_disconnected)
    if done.finish == "error":
        raise GatewayError.from_kiro(done.error or "Kiro turn failed")
    return done


def in_stream_failure(
    backend: KiroBackend, opts: TurnOptions, error: GatewayError | str
) -> GatewayError:
    """Record a failure reported inside a stream (no exception handler sees those)."""
    if isinstance(error, str):
        error = GatewayError.from_kiro(error)
    LOG.error("Turn %s failed mid-stream: %s", opts.request_id, error.message)
    backend.record_failure(error, where="stream", model=opts.model or "")
    return error


_UNWINDING: set[asyncio.Task[Any]] = set()


async def with_keepalive(
    source: AsyncIterator[str], interval: float, ping: str
) -> AsyncIterator[str]:
    """Yield from ``source``, inserting ``ping`` whenever it is silent for ``interval`` seconds.

    Kiro emits nothing while one of its tools runs, and some clients (Claude Code) abort a
    stream that is silent for too long.
    """
    iterator = source.__aiter__()
    pending: asyncio.Task[str] | None = None
    try:
        while True:
            if pending is None:
                pending = asyncio.ensure_future(iterator.__anext__())
            done, _ = await asyncio.wait({pending}, timeout=interval)
            if not done:
                yield ping
                continue
            task, pending = pending, None
            try:
                item = task.result()
            except StopAsyncIteration:
                return
            yield item
    finally:
        if pending is not None and not pending.done():
            # Cancelling __anext__ also finishes the generator. Not awaited: this runs in a
            # response being cancelled, where every await raises again (see relay.py).
            pending.cancel()
            _UNWINDING.add(pending)
            pending.add_done_callback(_finish_unwinding)
        else:
            await source.aclose()  # type: ignore[attr-defined]


def _finish_unwinding(task: asyncio.Task[Any]) -> None:
    _UNWINDING.discard(task)
    if not task.cancelled():
        task.exception()  # retrieved, so asyncio does not report it


def stream_error_body(error: GatewayError) -> JSON:
    return {"error": {"message": error.message, "type": error.error_type, "code": error.code}}


def image_from_data_url(url: str, *, default_mime: str = "image/png") -> ImagePart:
    match = _DATA_URL_RE.match(url.strip())
    if not match:
        raise GatewayError(
            "Only base64 data: URLs are supported for images (remote image URLs are not fetched)",
            code="unsupported_image",
        )
    data = match.group("data").strip()
    try:
        base64.b64decode(data, validate=True)
    except ValueError as error:
        raise GatewayError("Invalid base64 image data", code="invalid_image") from error
    return ImagePart(mime_type=match.group("mime") or default_mime, data_base64=data)


def header_options(request: Request, opts: TurnOptions, body: JSON | None = None) -> TurnOptions:
    """Apply ``X-Kiro-*`` request headers and the ``kiro`` body extension.

    Body form (usable through the SDKs' ``extra_body``)::

        "kiro": {"agent": "<name>" | {"prompt": ..., "tools": [...]}, "mcp_servers": ["name", {...}],
                 "effort": "high", "workspace": "/path", "permissions": "allow-all"}

    Headers: ``X-Kiro-Agent``, ``X-Kiro-Effort``, ``X-Kiro-Permissions``, ``X-Kiro-Workspace``,
    ``X-Kiro-MCP-Servers`` (comma-separated catalogue names). Headers win over the body.
    """
    extension = body.get("kiro") if isinstance(body, dict) else None
    if isinstance(extension, dict):
        agent = extension.get("agent")
        if isinstance(agent, str) and agent:
            opts.agent = agent
        elif isinstance(agent, dict):
            try:
                opts.inline_agent = parse_inline_agent(agent)
            except InlineAgentError as error:
                raise GatewayError(str(error), code="invalid_agent") from error
        servers = extension.get("mcp_servers")
        if isinstance(servers, str):
            servers = [s.strip() for s in servers.split(",") if s.strip()]
        if isinstance(servers, list):
            opts.mcp_servers = list(servers)
        elif isinstance(servers, dict):
            opts.mcp_servers = [{"name": k, **v} for k, v in servers.items() if isinstance(v, dict)]
        if isinstance(extension.get("effort"), str):
            opts.effort = extension["effort"]
        if isinstance(extension.get("workspace"), str):
            opts.workspace = extension["workspace"]
        if isinstance(extension.get("permissions"), str):
            opts.permissions = extension["permissions"].strip().lower()
    agent = request.headers.get("x-kiro-agent")
    effort = request.headers.get("x-kiro-effort")
    permissions = request.headers.get("x-kiro-permissions")
    if agent:
        opts.agent = agent
    if effort:
        opts.effort = effort
    if permissions:
        opts.permissions = permissions.strip().lower()
    workspace = request.headers.get("x-kiro-workspace")
    if workspace:
        opts.workspace = workspace.strip()
    header_servers = request.headers.get("x-kiro-mcp-servers")
    if header_servers:
        opts.mcp_servers = [s.strip() for s in header_servers.split(",") if s.strip()]
    opts.request_id = request.headers.get("x-request-id") or new_id("req_")
    return opts


def stop_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value] if value else []
    if isinstance(value, list):
        return [str(v) for v in value if isinstance(v, str) and v]
    return []


def int_or_none(value: Any) -> int | None:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


async def read_json(request: Request) -> JSON:
    try:
        body = await request.json()
    except json.JSONDecodeError as error:
        raise GatewayError(f"Invalid JSON body: {error}", code="invalid_json") from error
    if not isinstance(body, dict):
        raise GatewayError("Request body must be a JSON object", code="invalid_json")
    return body


def text_of_content(content: Any) -> str:
    """Flatten string / list-of-parts content into text (parts of unknown type are ignored)."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        pieces: list[str] = []
        for part in content:
            if isinstance(part, str):
                pieces.append(part)
            elif isinstance(part, dict):
                kind = part.get("type")
                if kind in ("text", "input_text", "output_text") and isinstance(
                    part.get("text"), str
                ):
                    pieces.append(part["text"])
                elif kind == "refusal" and isinstance(part.get("refusal"), str):
                    pieces.append(part["refusal"])
        return "".join(pieces)
    return str(content)


StreamFactory = Callable[[], Awaitable[None]]


CUSTOM_INPUT_SCHEMA: JSON = {
    "type": "object",
    "properties": {
        "input": {
            "type": "string",
            "description": "The complete raw tool input as plain text. Freeform: not JSON-encoded, "
            "not quoted, no code fences.",
        }
    },
    "required": ["input"],
}


def custom_tool(raw: JSON) -> ToolDef:
    """OpenAI *custom* (freeform) tool: the model sends one raw text input instead of JSON.

    Codex's code mode exposes its whole workspace (``exec_command``, ``apply_patch``...) through a
    single custom tool named ``exec`` that takes JavaScript source, so dropping these leaves the
    model without any way to touch files. They are modelled as a function with a single ``input``
    string and rendered back to the client as ``custom_tool_call`` items.
    """
    description = str(raw.get("description") or "").rstrip()
    notes = [
        "This is a freeform tool: pass the entire raw input text as the single `input` string argument.",
    ]
    fmt = raw.get("format")
    if isinstance(fmt, dict) and fmt.get("type") == "grammar" and fmt.get("definition"):
        syntax = fmt.get("syntax") or "grammar"
        notes.append(f"The input must conform to this {syntax} grammar:\n{fmt['definition']}")
    return ToolDef(
        name=str(raw["name"]),
        description=(description + "\n\n" if description else "") + "\n".join(notes),
        parameters=copy.deepcopy(CUSTOM_INPUT_SCHEMA),
        kind="custom",
    )


def custom_input(call: ToolCallPart) -> str:
    """Recover the raw text of a custom tool call from the model's JSON arguments."""
    args = call.arguments
    if isinstance(args, str):
        return args
    if isinstance(args, dict):
        if not args:
            return ""
        if isinstance(args.get("input"), str):
            return args["input"]
        if len(args) == 1:
            (value,) = args.values()
            return value if isinstance(value, str) else json_dumps(value)
    return json_dumps(args)
