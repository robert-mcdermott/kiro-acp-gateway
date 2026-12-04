from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from kiro_acp.acp import (
    ACPRemoteError,
    ClientHandlers,
    KiroAgent,
    KiroLaunchOptions,
    LocalFileSystem,
    LocalTerminals,
    PermissionDecision,
    PermissionPolicy,
    PermissionRule,
    StopReason,
    TextDelta,
    ThoughtDelta,
    ToolCallEvent,
    TurnComplete,
)
from kiro_acp.acp.session import EffortNotSupported
from tests.conftest import fake_agent_command


def make_agent(workspace: Path, engine: str, **handler_kwargs) -> KiroAgent:
    handlers = ClientHandlers(**handler_kwargs)
    return KiroAgent(
        KiroLaunchOptions(engine=engine, raw_command=fake_agent_command()),
        cwd=workspace,
        handlers=handlers,
    )


async def test_initialize_and_session_info(workspace: Path, engine: str) -> None:
    async with make_agent(workspace, engine) as agent:
        assert agent.info.agent_info.name == "Fake ACP Agent"
        session = await agent.new_session()
        assert session.model_id == "claude-opus-4.8"
        assert "claude-sonnet-4.6" in session.info.model_ids
        assert session.mode_id == "kiro_default"
        assert session.info.mode_ids == ["kiro_default", "kiro_planner"]


async def test_prompt_streams_text_and_metadata(workspace: Path, engine: str) -> None:
    async with make_agent(workspace, engine) as agent:
        session = await agent.new_session()
        result = await session.prompt_text("echo: hello streaming world")
        assert result.text == "hello streaming world"
        assert result.stop_reason == StopReason.END_TURN
        assert result.metadata["meteringUsage"][0]["value"] == 0.01
        assert result.ok


async def test_set_model_and_mode(workspace: Path, engine: str) -> None:
    async with make_agent(workspace, engine) as agent:
        session = await agent.new_session(model="claude-sonnet-4.6", mode="kiro_planner")
        assert session.model_id == "claude-sonnet-4.6"
        assert session.mode_id == "kiro_planner"
        result = await session.prompt_text("anything")
        assert result.text.startswith("[claude-sonnet-4.6]")
        session.catalogue_settle = 0.2
        with pytest.raises(ACPRemoteError, match="Unknown model"):
            await session.set_model("nope")


async def test_effort(workspace: Path, engine: str) -> None:
    async with make_agent(workspace, engine) as agent:
        session = await agent.new_session()
        await session.set_effort("xhigh")
        assert session.effort == "xhigh"
        # Applied without a prompt turn (config option on v3, commands/execute on v2).
        assert (await session.prompt_text("echo: ping")).text == "ping"
        # A level the model lacks becomes the nearest one it offers.
        await session.set_effort("none")
        assert session.effort == "low"
        await session.set_effort("minimal")
        assert session.effort == "low"
        with pytest.raises(ValueError, match="Unknown effort level"):
            await session.set_effort("medium-rare")
        if engine == "v3":
            assert session.info.config_option("effortLevel").current_value == "low"
            # The effort option follows the model; one without it reports the gap.
            await session.set_model("gpt-5.6-terra")
            with pytest.raises(EffortNotSupported, match="no effort setting"):
                await session.set_effort("high")


def test_nearest_effort() -> None:
    from kiro_acp.acp.session import nearest_effort, normalize_effort

    claude = ["low", "medium", "high", "xhigh", "max"]
    assert nearest_effort("none", claude) == "low"
    assert nearest_effort("xhigh", claude) == "xhigh"
    assert nearest_effort("xhigh", ["low", "medium", "high", "max"]) == "max"
    assert nearest_effort("max", ["low", "medium"]) == "medium"
    assert nearest_effort("high", []) == "high"
    assert normalize_effort("Extra-High") == "xhigh" and normalize_effort("none") == "none"


def test_launch_flags_per_engine() -> None:
    v2 = KiroLaunchOptions(engine="v2", effort="high", trust_tools=["fs_read"]).command()
    assert v2[v2.index("--effort") + 1] == "high" and "--trust-tools" in v2
    # Levels older CLIs or some models reject are applied per session, not at launch.
    assert "--effort" not in KiroLaunchOptions(engine="v2", effort="xhigh").command()
    assert "--effort" not in KiroLaunchOptions(engine="v2", effort="none").command()
    # kiro-cli 3.x refuses to start v3 with any v2-only flag.
    v3 = KiroLaunchOptions(
        engine="v3", model="m", effort="high", agent="a", trust_all_tools=True, trust_tools=["x"]
    ).command()
    assert v3 == ["kiro-cli", "acp", "--agent-engine", "v3", "--auth-method", "cli"]


async def test_v2_launch_effort_outside_flag_is_applied_per_session(
    workspace: Path, monkeypatch
) -> None:
    monkeypatch.setenv("FAKE_ACP_ENGINE", "v2")
    agent = KiroAgent(
        KiroLaunchOptions(engine="v2", raw_command=fake_agent_command(), effort="xhigh"),
        cwd=workspace,
    )
    async with agent:
        session = await agent.new_session()
        assert session.effort == "xhigh" and not session.effort_error


async def test_v3_partial_catalogue_is_completed_by_update(workspace: Path, monkeypatch) -> None:
    """kiro-cli 3.8: session/new may list only the current model; the rest follows in an update."""
    monkeypatch.setenv("FAKE_ACP_ENGINE", "v3")
    monkeypatch.setenv("FAKE_ACP_PARTIAL_CATALOGUE", "1")
    async with make_agent(workspace, "v3") as agent:
        # A model missing from the first answer is selectable once the update lands.
        session = await agent.new_session(model="claude-sonnet-4.6")
        assert session.model_id == "claude-sonnet-4.6" and len(session.info.model_ids) == 3
        assert (await session.prompt_text("who")).text.startswith("[claude-sonnet-4.6]")
        # Discovery reports the whole catalogue, not the one-model first answer.
        info = await agent.discover()
        assert info.model_ids == ["claude-opus-4.8", "claude-sonnet-4.6", "gpt-5.6-terra"]
        # A model that never appears is still rejected, after the settle window.
        other = await agent.new_session()
        other.catalogue_settle = 0.3
        with pytest.raises(ACPRemoteError, match="Unknown model"):
            await other.set_model("nope")


async def test_model_metadata_from_v3(workspace: Path, engine: str) -> None:
    async with make_agent(workspace, engine) as agent:
        info = await agent.discover()
    opus = next(m for m in info.available_models if m.model_id == "claude-opus-4.8")
    terra = next(m for m in info.available_models if m.model_id == "gpt-5.6-terra")
    if engine == "v3":
        assert opus.rate_multiplier == 2 and opus.default_effort == "medium"
        assert opus.effort_levels == ["low", "medium", "high", "xhigh", "max"]
        assert terra.effort_levels == [] and not terra.is_default
    else:  # v2 sends id, name and description only
        assert opus.rate_multiplier is None and opus.effort_levels == [] and opus.kiro == {}


async def test_effort_from_launch_is_not_fatal(workspace: Path, engine: str) -> None:
    agent = KiroAgent(
        KiroLaunchOptions(engine=engine, raw_command=fake_agent_command(), effort="high"),
        cwd=workspace,
    )
    async with agent:
        session = await agent.new_session()
        assert session.effort == "high" and not session.effort_error


async def test_effort_without_v3_option_is_not_fatal(workspace: Path, monkeypatch) -> None:
    """kiro-cli 2.x KAS has no effort option: the session still starts, with a warning."""
    monkeypatch.setenv("FAKE_ACP_ENGINE", "v3")
    monkeypatch.setenv("FAKE_ACP_EFFORT_OPTION", "0")
    agent = KiroAgent(
        KiroLaunchOptions(engine="v3", raw_command=fake_agent_command(), effort="high"),
        cwd=workspace,
    )
    async with agent:
        session = await agent.new_session()
        assert session.effort_error and session.effort is None


async def test_tool_call_with_permission_allow(workspace: Path, engine: str) -> None:
    async with make_agent(workspace, engine, permissions=PermissionPolicy("allow-once")) as agent:
        session = await agent.new_session()
        events = [e async for e in session.prompt([{"type": "text", "text": "tool"}])]
        phases = [e.phase for e in events if isinstance(e, ToolCallEvent)]
        assert phases[0] == "announced"
        assert "started" in phases and phases[-1] == "completed"
        decision = next(e for e in events if isinstance(e, PermissionDecision))
        assert decision.granted and decision.request.title == "Running: ls"
        assert decision.request.tool_name == "shell"
        text = "".join(e.text for e in events if isinstance(e, TextDelta))
        assert text == "done"
        completed = [e for e in events if isinstance(e, ToolCallEvent) and e.phase == "completed"][
            0
        ]
        assert "a.txt" in completed.call.output_text()


async def test_tool_call_denied_by_policy(workspace: Path, engine: str) -> None:
    async with make_agent(workspace, engine, permissions=PermissionPolicy("deny")) as agent:
        session = await agent.new_session()
        result = await session.prompt_text("tool")
        assert result.text == "permission denied"
        assert result.permissions and not result.permissions[0].granted


async def test_permission_rules(workspace: Path, engine: str) -> None:
    policy = PermissionPolicy("deny", rules=[PermissionRule.parse("allow:kind=execute;tool=sh*")])
    async with make_agent(workspace, engine, permissions=policy) as agent:
        session = await agent.new_session()
        result = await session.prompt_text("tool")
        assert result.text == "done"
        assert result.permissions[0].reason == "rule:allow"


def test_claude_code_style_rules() -> None:
    from kiro_acp.acp.types import PermissionRequest, ToolKind

    def request(
        title: str, kind: str, raw: dict, tool_name: str | None = None
    ) -> PermissionRequest:
        return PermissionRequest(
            session_id="s",
            tool_call_id="c",
            title=title,
            kind=ToolKind(kind),
            tool_name=tool_name,
            raw_input=raw,
            options=[],
            raw={},
        )

    ls = request("Running: ls -la", "execute", {"command": "ls -la"}, "shell")
    rm = request("Running: rm -rf /", "execute", {"command": "rm -rf /"}, "shell")
    read_etc = request("Reading /etc/passwd", "read", {"path": "/etc/passwd"}, "read")
    write_src = request("Creating src/a.py", "edit", {"path": "src/a.py"}, "write")
    assert PermissionRule.parse("allow:Bash(ls*)").matches(ls)
    assert not PermissionRule.parse("allow:Bash(ls*)").matches(rm)
    assert PermissionRule.parse("deny:Bash(rm *)").matches(rm)
    assert PermissionRule.parse("allow:Bash").matches(rm) and not PermissionRule.parse(
        "allow:Bash"
    ).matches(read_etc)
    assert PermissionRule.parse("deny:Read(/etc/*)").matches(read_etc)
    assert PermissionRule.parse("allow:Write(src/*)").matches(write_src)
    assert not PermissionRule.parse("allow:Edit(tests/*)").matches(write_src)
    mcp = request("query", "other", {}, "@db/query")
    assert PermissionRule.parse("allow:mcp__db__query").matches(mcp)
    with pytest.raises(ValueError, match="Unknown tool"):
        PermissionRule.parse("allow:Teleport(x)")


async def test_ask_callback(workspace: Path, engine: str) -> None:
    seen = []

    async def ask(request):
        seen.append(request.title)
        return {"outcome": {"outcome": "selected", "optionId": request.options[0].option_id}}

    async with make_agent(
        workspace, engine, permissions=PermissionPolicy("ask", callback=ask)
    ) as agent:
        session = await agent.new_session()
        result = await session.prompt_text("tool")
        assert result.text == "done" and seen == ["Running: ls"]


async def test_thoughts(workspace: Path, engine: str) -> None:
    async with make_agent(workspace, engine) as agent:
        session = await agent.new_session()
        events = [e async for e in session.prompt([{"type": "text", "text": "thought"}])]
        assert any(isinstance(e, ThoughtDelta) and e.text == "thinking hard" for e in events)
        result = await session.collect(session.prompt([{"type": "text", "text": "thought"}]))
        assert result.thoughts == "thinking hard" and result.text == "after thinking"


async def test_remote_error_becomes_turn_error(workspace: Path, engine: str) -> None:
    async with make_agent(workspace, engine) as agent:
        session = await agent.new_session()
        result = await session.prompt_text("error")
        assert result.stop_reason == StopReason.ERROR
        assert "Encountered an error" in (result.error or "")


async def test_cancel_and_timeout(workspace: Path, engine: str) -> None:
    async with make_agent(workspace, engine) as agent:
        session = await agent.new_session()
        result = await session.prompt_text("slow", timeout=0.7)
        assert result.stop_reason == StopReason.CANCELLED
        assert result.text.startswith("one two")
        # A follow-up turn still works after a cancelled one.
        result = await session.prompt_text("echo: ok")
        assert result.text == "ok"


async def test_explicit_cancel(workspace: Path, engine: str) -> None:
    async with make_agent(workspace, engine) as agent:
        session = await agent.new_session()
        chunks: list[str] = []
        async for event in session.prompt([{"type": "text", "text": "slow"}]):
            if isinstance(event, TextDelta):
                chunks.append(event.text)
                if len(chunks) == 2:
                    await session.cancel()
            if isinstance(event, TurnComplete):
                assert event.stop_reason == StopReason.CANCELLED
        assert len(chunks) < 6


async def test_agent_crash_mid_turn(workspace: Path, engine: str) -> None:
    async with make_agent(workspace, engine) as agent:
        session = await agent.new_session()
        result = await session.prompt_text("crash")
        assert result.stop_reason == StopReason.ERROR
        assert "exit status: 3" in (result.error or "")


async def test_filesystem_and_terminal_handlers(workspace: Path, engine: str) -> None:
    async with make_agent(
        workspace,
        engine,
        filesystem=LocalFileSystem(workspace),
        terminals=LocalTerminals(workspace),
    ) as agent:
        assert agent.client.handlers.capabilities() == {
            "fs": {"readTextFile": True, "writeTextFile": True},
            "terminal": True,
        }
        session = await agent.new_session()
        assert (await session.prompt_text("fs")).text == "file says: hello from notes\n"
        assert (await session.prompt_text("terminal")).text == "terminal says: hi"


async def test_filesystem_confined_to_root(tmp_path: Path) -> None:
    fs = LocalFileSystem(tmp_path / "root")
    (tmp_path / "root").mkdir()
    (tmp_path / "secret.txt").write_text("nope")
    with pytest.raises(Exception, match="outside the workspace"):
        await fs.read_text_file({"path": str(tmp_path / "secret.txt")})
    await fs.write_text_file({"path": "sub/new.txt", "content": "x"})
    assert (tmp_path / "root" / "sub" / "new.txt").read_text() == "x"
    assert (await fs.read_text_file({"path": "sub/new.txt", "line": 1, "limit": 1}))[
        "content"
    ] == "x"


async def test_load_session_replays_history(workspace: Path, engine: str) -> None:
    async with make_agent(workspace, engine) as agent:
        first = await agent.new_session()
        await first.prompt_text("echo: one")
        loaded = await agent.load_session(first.session_id)
        assert loaded.session_id == first.session_id
        result = await loaded.prompt_text("history?")
        assert "echo: one" in result.text


async def test_session_list(workspace: Path, engine: str) -> None:
    async with make_agent(workspace, engine) as agent:
        await agent.new_session()
        if engine == "v3":
            assert agent.supports_session_list
            assert len(await agent.list_sessions()) == 1
        else:
            assert not agent.supports_session_list


async def test_delete_session(workspace: Path, engine: str) -> None:
    async with make_agent(workspace, engine) as agent:
        session = await agent.new_session()
        if engine == "v3":
            assert agent.supports_session_delete
            assert await agent.delete_session(session.session_id) is True
            assert await agent.list_sessions() == []
            info = await agent.discover()
            assert info.model_ids and await agent.list_sessions() == []
        else:
            assert await agent.delete_session(session.session_id) is False


async def test_image_prompt_block(workspace: Path, engine: str) -> None:
    from kiro_acp.acp.session import image_block

    async with make_agent(workspace, engine) as agent:
        session = await agent.new_session()
        result = await session.collect(session.prompt([image_block("aGk=", "image/png")]))
        assert result.text == "saw 1 image(s): image/png"


async def test_concurrent_turns_are_serialized(workspace: Path, engine: str) -> None:
    async with make_agent(workspace, engine) as agent:
        session = await agent.new_session()
        results = await asyncio.gather(
            session.prompt_text("echo: a"), session.prompt_text("echo: b")
        )
        assert sorted(r.text for r in results) == ["a", "b"]


async def test_replay_recorded_kiro_v3_session(workspace: Path) -> None:
    """A real kiro-cli 2.22 v3 recording replayed through the client (no Kiro needed)."""
    import sys

    fixture = Path(__file__).parent / "fixtures" / "acp_frames" / "kiro-cli-2.22.0-v3-hello.jsonl"
    replay = [sys.executable, str(Path(__file__).parent / "fake_agent" / "replay.py"), str(fixture)]
    agent = KiroAgent(
        KiroLaunchOptions(engine="v3", raw_command=replay, model="gpt-5.6-luna"), cwd=workspace
    )
    await agent.start()
    try:
        assert agent.info.agent_info.name  # initialize parsed
        session = await agent.new_session()
        assert "gpt-5.6-luna" in session.info.model_ids and len(session.info.model_ids) >= 10
        assert session.info.config_option("model") is not None
        assert session.model_id == "gpt-5.6-luna"
        result = await session.prompt_text("Reply with exactly the single word: hello")
        assert result.ok and result.text.strip() == "hello"
        assert result.metadata.get("meteringUsage") or result.metadata.get("credits") is not None
        # The CLI run that was recorded did not delete its session, so the replay has no
        # `_kiro/session/delete` frame and the client reports "cannot delete" rather than failing.
        assert await agent.delete_session(session.session_id) is False
    finally:
        await agent.close()
