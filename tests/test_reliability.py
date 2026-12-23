"""Failures seen under heavy use by coding harnesses, over a real HTTP server.

A real server matters: Starlette cancels a disconnected response through an anyio scope that
raises at every ``await``, which in-process test transports do not reproduce.
"""

from __future__ import annotations

import asyncio
import contextlib
import socket
import sys
from collections.abc import AsyncIterator, Callable
from pathlib import Path

import httpx
import pytest
import uvicorn

from kiro_acp.acp import ACPRemoteError
from kiro_acp.gateway.app import create_app
from tests.test_gateway import FakeKiroBackend, make_settings

TOOLS = [
    {"name": name, "input_schema": {"type": "object", "properties": {}}} for name in ("a", "b")
]


class TrackingBackend(FakeKiroBackend):
    spawn_delay = 0.0

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.agents: list = []

    def _make_agent(self, **kwargs):
        agent = super()._make_agent(**kwargs)
        self.agents.append(agent)
        if self.spawn_delay:
            create = agent.new_session

            async def slow(**options):
                await asyncio.sleep(self.spawn_delay)
                return await create(**options)

            agent.new_session = slow
        return agent

    @property
    def processes(self) -> int:
        return sum(agent.client.is_running for agent in self.agents)


@contextlib.asynccontextmanager
async def gateway(
    workspace: Path, **overrides
) -> AsyncIterator[tuple[httpx.AsyncClient, TrackingBackend]]:
    settings = make_settings(workspace, **{"warmup": False, "max_concurrency": 4, **overrides})
    backend = TrackingBackend(settings)
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    server = uvicorn.Server(
        uvicorn.Config(create_app(settings, backend=backend), log_level="critical")
    )
    task = asyncio.create_task(server.serve([sock]))
    while not server.started:  # noqa: ASYNC110
        await asyncio.sleep(0.01)
    try:
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{sock.getsockname()[1]}",
            headers={"x-api-key": "secret"},
            timeout=20,
        ) as http:
            await backend.models()
            yield http, backend
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, 20)
    assert backend.processes == 0, "every Kiro process ends with the gateway"


def body(text: str, *, stream: bool = False, **extra) -> dict:
    return {
        "model": "claude-opus-4.8",
        "max_tokens": 99,
        "stream": stream,
        "messages": [{"role": "user", "content": text}],
        **extra,
    }


async def abandon(http: httpx.AsyncClient, payload: dict, after: float) -> None:
    """Send a request and hang up after ``after`` seconds."""
    with contextlib.suppress(TimeoutError):
        async with asyncio.timeout(after):
            await http.post("/v1/messages", json=payload)


async def eventually(condition: Callable[[], bool], timeout: float = 8.0) -> bool:
    with contextlib.suppress(TimeoutError):
        async with asyncio.timeout(timeout):
            while not condition():  # noqa: ASYNC110
                await asyncio.sleep(0.05)
    return condition()


@pytest.mark.parametrize(
    ("text", "stream", "after", "spawn_delay"),
    [
        ("slow", True, 0.6, 1.5),  # during the cold start
        ("slow", True, 1.0, 0.0),  # while streaming
        ("stall", False, 1.0, 0.0),  # non-streaming, Kiro silent
    ],
    ids=["cold-start", "mid-stream", "non-streaming"],
)
async def test_disconnect_frees_the_slot_and_the_process(
    workspace: Path, text: str, stream: bool, after: float, spawn_delay: float
) -> None:
    async with gateway(workspace) as (http, backend):
        backend.spawn_delay = spawn_delay
        await asyncio.gather(
            *(abandon(http, body(f"{text}{' ' * i}", stream=stream), after) for i in range(4))
        )
        assert await eventually(lambda: backend.processes == 0)
        gauges = backend.stats()["gauges"]
        assert (gauges["active_turns"], gauges["queue_slots_free"]) == (0, 4)
        backend.spawn_delay = 0.0
        after_all = await http.post("/v1/messages", json=body("echo: fine"))
        assert after_all.json()["content"][0]["text"] == "fine"


async def tool_turn(http: httpx.AsyncClient, text: str) -> tuple[list[dict], list[dict]]:
    reply = (await http.post("/v1/messages", json=body(text, tools=TOOLS))).json()
    calls = [block for block in reply["content"] if block["type"] == "tool_use"]
    return [
        {"role": "user", "content": text},
        {"role": "assistant", "content": reply["content"]},
    ], calls


def results(*calls: dict) -> dict:
    return {
        "role": "user",
        "content": [
            {"type": "tool_result", "tool_use_id": call["id"], "content": "one"} for call in calls
        ],
    }


async def test_missing_parallel_tool_result_does_not_hang_the_turn(workspace: Path) -> None:
    async with gateway(workspace, tool_mode="mcp") as (http, _):
        history, calls = await tool_turn(http, "mcp2")
        assert len(calls) == 2
        async with asyncio.timeout(5):
            reply = await http.post(
                "/v1/messages",
                json={**body("", tools=TOOLS), "messages": [*history, results(calls[0])]},
            )
        text = reply.json()["content"][0]["text"]
        assert "one" in text and "No result was provided" in text


async def test_open_tool_turn_survives_edited_history(workspace: Path) -> None:
    async with gateway(workspace, tool_mode="mcp") as (http, _):
        history, calls = await tool_turn(http, "mcp:a:{}")
        history[0]["content"] += "\n<system-reminder>added later</system-reminder>"
        reply = await http.post(
            "/v1/messages",
            json={**body("", tools=TOOLS), "messages": [*history, results(*calls)]},
        )
        assert reply.json()["kiro"]["reused_session"] is True


async def test_kiro_death_during_a_client_tool_is_replayed(workspace: Path) -> None:
    async with gateway(workspace, tool_mode="mcp") as (http, backend):
        history, calls = await tool_turn(http, "mcp:a:{}")
        next(iter(backend._pool.values())).agent.client.process.kill()
        reply = await http.post(
            "/v1/messages",
            json={**body("", tools=TOOLS), "messages": [*history, results(*calls)]},
        )
        assert reply.status_code == 200 and reply.json()["kiro"]["reused_session"] is False


async def test_harness_turn_stall_is_reported_and_cleaned_up(workspace: Path) -> None:
    async with gateway(workspace, tool_mode="mcp", stall_timeout=0.5) as (http, backend):
        reply = await http.post("/v1/messages", json=body("stall", tools=TOOLS))
        assert reply.status_code == 504 and "stalled" in reply.json()["error"]["message"]
        assert await eventually(lambda: backend.processes == 0)


async def test_broken_reused_session_is_replaced_once(workspace: Path) -> None:
    async with gateway(workspace) as (http, backend):
        first = (await http.post("/v1/messages", json=body("hello"))).json()
        client = next(iter(backend._pool.values())).session.client
        send = client.request

        async def expired(method, params=None, **options):
            if method == "session/prompt":
                raise ACPRemoteError(-32603, "session has expired")
            return await send(method, params, **options)

        client.request = expired
        messages = [
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": first["content"]},
            {"role": "user", "content": "echo: ok"},
        ]
        reply = await http.post("/v1/messages", json={**body(""), "messages": messages})
        assert reply.status_code == 200 and reply.json()["content"][0]["text"] == "ok"
        assert backend.metrics.snapshot()["retries"] == [{"session": "reused", "value": 1}]


async def test_catalogue_refresh_failure_keeps_serving(workspace: Path) -> None:
    async with gateway(workspace, models_cache_ttl=0.1) as (http, backend):
        await asyncio.sleep(0.2)
        working, backend._command = backend._command, [sys.executable, "-c", "raise SystemExit(1)"]
        assert (await http.get("/v1/models")).status_code == 200
        backend._command = working
        assert (await http.post("/v1/messages", json=body("echo: hi"))).status_code == 200


async def test_full_pool_evicts_finished_conversations_before_waiting_ones(
    workspace: Path,
) -> None:
    async with gateway(workspace, tool_mode="mcp", max_sessions=2) as (http, _):
        history, calls = await tool_turn(http, "mcp:a:{}")
        for text in ("echo: 1", "echo: 2", "echo: 3"):
            await http.post("/v1/messages", json=body(text))
        reply = await http.post(
            "/v1/messages",
            json={**body("", tools=TOOLS), "messages": [*history, results(*calls)]},
        )
        assert reply.json()["kiro"]["reused_session"] is True
