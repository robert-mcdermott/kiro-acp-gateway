"""Scripted ACP agent speaking newline-delimited JSON-RPC over stdio.

Behaviour is driven by the *prompt text* so tests can request scenarios:

* ``"echo: <text>"``          – streams ``<text>`` back in chunks.
* ``"tool"``                  – announces a tool call, requests permission, completes it, then says ``done``.
* ``"thought"``               – emits a thought chunk then text.
* ``"slow"``                  – streams words slowly (for cancellation tests).
* ``"error"``                 – answers ``session/prompt`` with a JSON-RPC error.
* ``"fs"``                    – calls ``fs/read_text_file`` on the client for ``notes.txt`` and echoes it.
* ``"terminal"``              – runs ``echo hi`` through the client's terminal methods.
* ``"crash"``                 – exits the process mid-turn.
* ``"/effort <level>"``       – replies ``Effort set to <level>`` (v2 style).
* ``"refuse"``                – answers, then sends ``_kiro.dev/metadata`` with ``CONTENT_FILTERED``.
* ``"mcp?"``                  – lists the names of the session's ``mcpServers``.
* ``"tools?"``                – connects to the first MCP server and lists the tools it advertises.
* ``"thought:<text>"``        – emits a thought chunk, then streams ``<text>``.
* ``"stall"``                 – opens a tool call and goes silent until cancelled (then ``cancelled``).
* ``"noack"``                 – ignores ``session/cancel`` for 3 s (a wedged agent).
* ``"maxtokens"``             – ends the turn with ``max_tokens``.
* ``"agent?"``                – reports the current mode and, for a wire-injected custom agent, its prompt/tools.
* ``_kiro.dev/commands/execute`` (v2) – object-form ``effort`` command answered in the response.
* anything else              – replies with a fixed sentence.

Set ``FAKE_ACP_ENGINE=v3`` to advertise ``configOptions`` instead of Kiro's
``models`` extension and to reject ``session/set_model``.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from typing import Any

JSON = dict[str, Any]
ENGINE = os.environ.get("FAKE_ACP_ENGINE", "v2")
MODELS = ["claude-opus-4.8", "claude-sonnet-4.6", "gpt-5.6-terra"]
# kiro-cli 3.x (v3): per-model metadata on the model option, and an ``effortLevel`` option
# whose values depend on the selected model. ``FAKE_ACP_EFFORT_OPTION=0`` models a 2.x KAS.
EFFORT_OPTION = os.environ.get("FAKE_ACP_EFFORT_OPTION", "1") != "0"
MODEL_META = {
    "claude-opus-4.8": {
        "rateMultiplier": 2,
        "hasEffort": True,
        "effortLevels": ["low", "medium", "high", "xhigh", "max"],
        "defaultEffortLevel": "medium",
    },
    "claude-sonnet-4.6": {
        "rateMultiplier": 1.3,
        "hasEffort": True,
        "effortLevels": ["low", "medium", "high", "xhigh", "max"],
        "defaultEffortLevel": "high",
        "isDefaultModel": True,
    },
    "gpt-5.6-terra": {"rateMultiplier": 1, "hasEffort": False},
}
V2_EFFORTS = ("low", "medium", "high", "xhigh", "max")
# kiro-cli 3.8 (v3) sometimes answers ``session/new`` with only the current model and
# sends the full catalogue in a ``config_option_update`` right after the result.
PARTIAL_CATALOGUE = os.environ.get("FAKE_ACP_PARTIAL_CATALOGUE") == "1"
DESCRIPTIONS = {
    "claude-opus-4.8": "Claude Opus 4.8 model with 1M context window",
    "claude-sonnet-4.6": "Claude Sonnet 4.6 model with 1M context window",
    "gpt-5.6-terra": "OpenAI GPT 5.6 Terra",
}
MODES = ["kiro_default", "kiro_planner"]


class Agent:
    def __init__(self) -> None:
        self.writer: asyncio.StreamWriter | None = None
        self.next_id = 1
        self.pending: dict[Any, asyncio.Future[Any]] = {}
        self.sessions: dict[str, JSON] = {}
        self.cancelled: set[str] = set()
        self.commands: list[tuple[str, str]] = []
        self.session_counter = 0

    async def send(self, message: JSON) -> None:
        assert self.writer is not None
        self.writer.write(json.dumps(message).encode() + b"\n")
        await self.writer.drain()

    async def request(self, method: str, params: JSON) -> Any:
        request_id = self.next_id
        self.next_id += 1
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self.pending[request_id] = future
        await self.send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        return await future

    async def notify(self, method: str, params: JSON) -> None:
        await self.send({"jsonrpc": "2.0", "method": method, "params": params})

    async def update(self, session_id: str, update: JSON) -> None:
        await self.notify("session/update", {"sessionId": session_id, "update": update})

    async def handle(self, message: JSON) -> None:
        if "method" not in message:
            future = self.pending.pop(message.get("id"), None)
            if future is not None and not future.done():
                if "error" in message:
                    future.set_exception(RuntimeError(json.dumps(message["error"])))
                else:
                    future.set_result(message.get("result"))
            return
        method = message["method"]
        params = message.get("params") or {}
        request_id = message.get("id")
        if request_id is None:
            if method == "session/cancel":
                self.cancelled.add(params.get("sessionId", ""))
            return
        try:
            result = await self.dispatch(method, params)
        except RpcError as error:
            await self.send(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "error": {"code": error.code, "message": error.message, "data": error.data},
                }
            )
            return
        await self.send({"jsonrpc": "2.0", "id": request_id, "result": result})
        if method == "session/new" and PARTIAL_CATALOGUE and ENGINE == "v3":
            session_id = result["sessionId"]
            await asyncio.sleep(0.2)
            await self.update(
                session_id,
                {
                    "sessionUpdate": "config_option_update",
                    "configOptions": self.config_options(self.sessions[session_id]),
                },
            )

    async def dispatch(self, method: str, params: JSON) -> Any:
        if method == "initialize":
            caps: JSON = {
                "loadSession": True,
                "promptCapabilities": {
                    "image": True,
                    "audio": False,
                    "embeddedContext": ENGINE == "v3",
                },
                "mcpCapabilities": {"http": True, "sse": False},
                "sessionCapabilities": {"list": {}} if ENGINE == "v3" else {},
            }
            return {
                "protocolVersion": 1,
                "agentCapabilities": caps,
                "agentInfo": {"name": "Fake ACP Agent", "version": ENGINE},
                "authMethods": [],
            }
        if method == "session/new":
            self.session_counter += 1
            session_id = f"fake-{self.session_counter}"
            custom = ((params.get("_meta") or {}).get("kiro") or {}).get("customAgents") or []
            if custom and ENGINE != "v3":
                raise RpcError(-32602, "Invalid params", "customAgents need the v3 engine")
            self.sessions[session_id] = {
                "cwd": params.get("cwd"),
                "model": MODELS[0],
                "mode": MODES[0],
                "autopilot": "on",
                "mcp": params.get("mcpServers") or [],
                "custom_agents": {
                    a["id"]: a for a in custom if isinstance(a, dict) and a.get("id")
                },
            }
            result = self.session_result(session_id)
            if PARTIAL_CATALOGUE and ENGINE == "v3":
                for option in result["configOptions"]:
                    if option["id"] == "model":
                        option["options"] = [
                            o for o in option["options"] if o["value"] == option["currentValue"]
                        ]
            return result
        if method == "session/load":
            session_id = params["sessionId"]
            self.sessions.setdefault(
                session_id,
                {"cwd": params.get("cwd"), "model": MODELS[0], "mode": MODES[0], "autopilot": "on"},
            )
            await self.update(
                session_id,
                {
                    "sessionUpdate": "user_message_chunk",
                    "content": {"type": "text", "text": "earlier prompt"},
                },
            )
            await self.update(
                session_id,
                {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "earlier answer"},
                },
            )
            result = self.session_result(session_id)
            result.pop("sessionId", None)
            return result
        if method == "session/list":
            if ENGINE != "v3":
                raise RpcError(-32601, "Method not found", "session/list")
            return {
                "sessions": [
                    {"sessionId": sid, "cwd": s["cwd"]} for sid, s in self.sessions.items()
                ]
            }
        if method == "_kiro.dev/commands/execute":
            if ENGINE == "v3":
                raise RpcError(-32601, "Method not found", method)
            command = params.get("command")
            if not isinstance(command, dict):
                # kiro-cli 2.14 never answers the string form; emulate by refusing loudly.
                raise RpcError(-32602, "Invalid params", "command must be an object")
            if command.get("command") == "effort":
                level = str((command.get("args") or {}).get("value", ""))
                self.commands.append(("effort", level))
                if level in V2_EFFORTS:
                    return {"success": True, "message": f"Effort set to {level}"}
                return {
                    "success": False,
                    "message": f"invalid effort level '{level}'; must be one of: "
                    + ", ".join(V2_EFFORTS),
                }
            return {"text": f"unknown command {command.get('command')!r}"}
        if method == "_kiro/session/delete":
            if ENGINE != "v3":
                raise RpcError(-32601, "Method not found", method)
            self.sessions.pop(params.get("sessionId", ""), None)
            return {"success": True}
        if method == "session/set_model":
            if ENGINE == "v3":
                raise RpcError(
                    -32603, "Internal error", {"details": "no persistence classification"}
                )
            session = self.session(params)
            if params.get("modelId") not in MODELS:
                raise RpcError(
                    -32603, "Internal error", f"Model '{params.get('modelId')}' not found"
                )
            session["model"] = params["modelId"]
            return {}
        if method == "session/set_mode":
            session = self.session(params)
            if params.get("modeId") not in self.modes(session):
                raise RpcError(-32603, "Internal error", f"Mode '{params.get('modeId')}' not found")
            session["mode"] = params["modeId"]
            return {}
        if method == "session/set_config_option":
            if ENGINE != "v3":
                raise RpcError(-32601, "Method not found", "session/set_config_option")
            session = self.session(params)
            config_id, value = params.get("configId"), params.get("value")
            if config_id == "model" and value in MODELS:
                session["model"] = value
                session.pop("effort", None)  # the effort option follows the model
            elif config_id == "effortLevel" and EFFORT_OPTION:
                # Like KAS: a level the model lacks is ignored, not rejected.
                if value in MODEL_META.get(session["model"], {}).get("effortLevels", []):
                    session["effort"] = value
            elif config_id == "mode" and value in self.modes(session):
                session["mode"] = value
            elif config_id == "autopilot" and value in ("on", "off"):
                session["autopilot"] = value
            else:
                raise RpcError(-32602, "Invalid params", f"bad option {config_id}={value}")
            return {"configOptions": self.config_options(session)}
        if method == "session/prompt":
            return await self.prompt(params)
        raise RpcError(-32601, "Method not found", method)

    def session(self, params: JSON) -> JSON:
        session = self.sessions.get(params.get("sessionId", ""))
        if session is None:
            raise RpcError(-32602, "Invalid params", "unknown session")
        return session

    def modes(self, session: JSON) -> list[str]:
        return [*MODES, *session.get("custom_agents", {})]

    def config_options(self, session: JSON) -> list[JSON]:
        options = self.base_config_options(session)
        levels = MODEL_META.get(session["model"], {}).get("effortLevels")
        if EFFORT_OPTION and levels:
            options.insert(
                2,
                {
                    "type": "select",
                    "id": "effortLevel",
                    "name": "Effort",
                    "category": "thought_level",
                    "currentValue": session.get("effort")
                    or MODEL_META[session["model"]]["defaultEffortLevel"],
                    "options": [{"value": level, "name": level} for level in levels],
                },
            )
        return options

    def base_config_options(self, session: JSON) -> list[JSON]:
        return [
            {
                "type": "select",
                "id": "mode",
                "name": "Mode",
                "category": "mode",
                "currentValue": session["mode"],
                "options": [{"value": m, "name": m} for m in self.modes(session)],
            },
            {
                "type": "select",
                "id": "model",
                "name": "Model",
                "category": "model",
                "currentValue": session["model"],
                "options": [
                    {
                        "value": m,
                        "name": m,
                        "description": DESCRIPTIONS[m],
                        "_meta": {"kiro": MODEL_META[m]},
                    }
                    for m in MODELS
                ],
            },
            {
                "type": "select",
                "id": "autopilot",
                "name": "Autopilot",
                "currentValue": session["autopilot"],
                "options": [{"value": "on"}, {"value": "off"}],
            },
        ]

    def session_result(self, session_id: str) -> JSON:
        session = self.sessions[session_id]
        result: JSON = {"sessionId": session_id}
        if ENGINE == "v3":
            result["configOptions"] = self.config_options(session)
            result["modes"] = {
                "currentModeId": session["mode"],
                "availableModes": [{"id": m, "name": m} for m in self.modes(session)],
            }
        else:
            result["modes"] = {
                "currentModeId": session["mode"],
                "availableModes": [{"id": m, "name": m} for m in self.modes(session)],
            }
            result["models"] = {
                "currentModelId": session["model"],
                "availableModels": [
                    {"modelId": m, "name": m, "description": DESCRIPTIONS[m]} for m in MODELS
                ],
            }
        return result

    async def prompt(self, params: JSON) -> JSON:
        session_id = params["sessionId"]
        session = self.session(params)
        self.cancelled.discard(session_id)
        blocks = params.get("prompt") or []
        text = "".join(str(b.get("text", "")) for b in blocks if b.get("type") == "text")
        images = [b for b in blocks if b.get("type") == "image"]
        session.setdefault("history", []).append(text)
        # The gateway renders a transcript; the scenario is whatever the last user turn says.
        if '<message role="user">' in text:
            text = text.rsplit('<message role="user">', 1)[1].split("</message>", 1)[0].strip()
        if "\n\n(Reminder: your tools are" in text:
            text = text.split("\n\n(Reminder: your tools are", 1)[0].strip()

        async def say(chunk: str) -> None:
            await self.update(
                session_id,
                {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": chunk},
                },
            )

        if text.startswith("/effort "):
            level = text.split(" ", 1)[1].strip()
            if level in V2_EFFORTS:
                await say(f"Effort set to {level}\n")
            else:
                await say(f"invalid value '{level}' for 'output_config.effort'\n")
            return {"stopReason": "end_turn"}
        if text.startswith("thought:"):
            await self.update(
                session_id,
                {
                    "sessionUpdate": "agent_thought_chunk",
                    "content": {"type": "text", "text": "considering the tools"},
                },
            )
            payload = text[len("thought:") :]
            for i in range(0, len(payload), 7):
                await say(payload[i : i + 7])
            await self.notify("_kiro.dev/metadata", {"sessionId": session_id, "turnDurationMs": 2})
            return {"stopReason": "end_turn"}
        if text == "tools?":
            mcp_config = session.get("mcp") or []
            if not mcp_config:
                await say("tools: none")
                return {"stopReason": "end_turn"}
            client = session.get("mcp_client")
            if client is None:
                client = McpClient(mcp_config[0])
                await client.start()
                session["mcp_client"] = client
            await say("tools: " + ", ".join(t["name"] for t in client.tools))
            return {"stopReason": "end_turn"}
        if text.startswith("mcp:") or text == "mcp2":
            mcp_config = session.get("mcp") or []
            if not mcp_config:
                await say("no mcp servers configured")
                return {"stopReason": "end_turn"}
            client = session.get("mcp_client")
            if client is None:
                client = McpClient(mcp_config[0])
                await client.start()
                session["mcp_client"] = client
            await say("Calling the tool. ")
            if text == "mcp2":
                names = [t["name"] for t in client.tools][:2]
                await self.update(
                    session_id,
                    {
                        "sessionUpdate": "tool_call",
                        "toolCallId": "h1",
                        "title": f"Running: @harness/{names[0]}",
                        "kind": "other",
                    },
                )
                results = await asyncio.gather(
                    client.call(names[0], {"n": 1}), client.call(names[1], {"n": 2})
                )
                await say("results: " + " | ".join(results))
            else:
                _, name, raw_args = text.split(":", 2)
                await self.update(
                    session_id,
                    {
                        "sessionUpdate": "tool_call",
                        "toolCallId": "h1",
                        "title": f"Running: @harness/{name}",
                        "kind": "other",
                    },
                )
                result = await client.call(name, json.loads(raw_args))
                await say("result: " + result)
            await self.notify("_kiro.dev/metadata", {"sessionId": session_id, "turnDurationMs": 5})
            return {"stopReason": "end_turn"}
        if text == "stall":
            await say("starting a long command ")
            await self.update(
                session_id,
                {
                    "sessionUpdate": "tool_call",
                    "toolCallId": "stall-1",
                    "title": "Running: sleep 999",
                    "kind": "execute",
                    "status": "in_progress",
                    "rawInput": {"command": "sleep 999"},
                },
            )
            for _ in range(400):  # up to 20 s: wait for the client's cancel
                if session_id in self.cancelled:
                    self.cancelled.discard(session_id)
                    await self.update(
                        session_id,
                        {
                            "sessionUpdate": "tool_call_update",
                            "toolCallId": "stall-1",
                            "status": "failed",
                        },
                    )
                    return {"stopReason": "cancelled"}
                await asyncio.sleep(0.05)
            return {"stopReason": "end_turn"}
        if text == "noack":
            # Ignores session/cancel entirely (a wedged agent).
            await say("wedged ")
            await asyncio.sleep(3)
            return {"stopReason": "end_turn"}
        if text.startswith("Your previous step"):
            await say("resumed after stall")
            await self.notify("_kiro.dev/metadata", {"sessionId": session_id, "turnDurationMs": 1})
            return {"stopReason": "end_turn"}
        if text == "maxtokens":
            await say("truncated output")
            return {"stopReason": "max_tokens"}
        if text == "mcp?":
            names = [s.get("name") for s in session.get("mcp") or []]
            await say("mcp servers: " + (", ".join(names) or "none"))
            return {"stopReason": "end_turn"}
        if text == "agent?":
            mode = session["mode"]
            custom = session.get("custom_agents", {}).get(mode)
            if custom:
                await say(
                    f"mode {mode}; prompt: {custom.get('prompt')}; tools: {','.join(custom.get('tools', []))}"
                )
            else:
                await say(f"mode {mode}; builtin")
            return {"stopReason": "end_turn"}
        if text == "refuse":
            await say("I can't help with that request.")
            await self.notify(
                "_kiro.dev/metadata",
                {
                    "sessionId": session_id,
                    "stopReason": "CONTENT_FILTERED",
                    "refusal": {
                        "category": "content_filter",
                        "explanation": "The request was declined by the model.",
                        "recommendedModel": "claude-opus-4.8",
                    },
                    "turnDurationMs": 3,
                },
            )
            return {"stopReason": "end_turn"}
        if text == "badjson":
            await say("not json at all")
            await self.notify("_kiro.dev/metadata", {"sessionId": session_id, "turnDurationMs": 1})
            return {"stopReason": "end_turn"}
        if text.startswith("Your previous reply did not satisfy the required output format"):
            await say('{"ok": true}')
            await self.notify("_kiro.dev/metadata", {"sessionId": session_id, "turnDurationMs": 1})
            return {"stopReason": "end_turn"}
        if text == "error":
            raise RpcError(-32603, "Internal error", "Encountered an error in the response stream")
        if text.startswith("error:"):
            raise RpcError(-32603, "Internal error", text[len("error:") :])
        if text.startswith("sleep:"):
            await say("before ")
            await asyncio.sleep(float(text[len("sleep:") :]))
            await say("after")
            await self.notify("_kiro.dev/metadata", {"sessionId": session_id, "turnDurationMs": 1})
            return {"stopReason": "end_turn"}
        if text == "crash":
            await say("about to")
            os._exit(3)
        if text == "thought":
            await self.update(
                session_id,
                {
                    "sessionUpdate": "agent_thought_chunk",
                    "content": {"type": "text", "text": "thinking hard"},
                },
            )
            await say("after thinking")
        elif text == "tool":
            await self.notify(
                "_kiro.dev/session/update",
                {
                    "sessionId": session_id,
                    "update": {
                        "sessionUpdate": "tool_call_chunk",
                        "toolCallId": "call-1",
                        "title": "shell",
                        "kind": "execute",
                    },
                },
            )
            await self.update(
                session_id,
                {
                    "sessionUpdate": "tool_call",
                    "toolCallId": "call-1",
                    "title": "Running: ls",
                    "kind": "execute",
                    "rawInput": {"command": "ls"},
                    "_meta": {"kiro": {"toolName": "shell"}},
                },
            )
            decision = await self.request(
                "session/request_permission",
                {
                    "sessionId": session_id,
                    "toolCall": {
                        "toolCallId": "call-1",
                        "title": "Running: ls",
                        "rawInput": {"command": "ls"},
                    },
                    "options": [
                        {"optionId": "allow_once", "name": "Yes", "kind": "allow_once"},
                        {"optionId": "allow_always", "name": "Always", "kind": "allow_always"},
                        {"optionId": "reject_once", "name": "No", "kind": "reject_once"},
                    ],
                },
            )
            outcome = (decision or {}).get("outcome", {})
            if outcome.get("outcome") == "selected" and str(outcome.get("optionId", "")).startswith(
                "allow"
            ):
                await self.update(
                    session_id,
                    {
                        "sessionUpdate": "tool_call_update",
                        "toolCallId": "call-1",
                        "status": "completed",
                        "content": [
                            {
                                "type": "content",
                                "content": {"type": "text", "text": "a.txt\nb.txt\n"},
                            }
                        ],
                        "rawOutput": {
                            "items": [
                                {
                                    "Json": {
                                        "exit_status": "exit status: 0",
                                        "stdout": "a.txt\nb.txt\n",
                                        "stderr": "",
                                    }
                                }
                            ]
                        },
                    },
                )
                await say("done")
            else:
                await self.update(
                    session_id,
                    {
                        "sessionUpdate": "tool_call_update",
                        "toolCallId": "call-1",
                        "status": "failed",
                    },
                )
                await say("permission denied")
        elif text == "fs":
            content = await self.request(
                "fs/read_text_file",
                {"sessionId": session_id, "path": os.path.join(session["cwd"], "notes.txt")},
            )
            await say("file says: " + str((content or {}).get("content", "")))
        elif text == "terminal":
            created = await self.request(
                "terminal/create", {"sessionId": session_id, "command": "echo", "args": ["hi"]}
            )
            terminal_id = created["terminalId"]
            await self.request(
                "terminal/wait_for_exit", {"sessionId": session_id, "terminalId": terminal_id}
            )
            output = await self.request(
                "terminal/output", {"sessionId": session_id, "terminalId": terminal_id}
            )
            await self.request(
                "terminal/release", {"sessionId": session_id, "terminalId": terminal_id}
            )
            await say("terminal says: " + str(output.get("output", "")).strip())
        elif text == "slow":
            for word in ["one ", "two ", "three ", "four ", "five ", "six "]:
                if session_id in self.cancelled:
                    await self.notify(
                        "_kiro.dev/metadata", {"sessionId": session_id, "turnDurationMs": 1}
                    )
                    return {"stopReason": "cancelled"}
                await say(word)
                await asyncio.sleep(0.3)
        elif text.startswith("echo: "):
            payload = text[len("echo: ") :]
            for i in range(0, len(payload), 7):
                await say(payload[i : i + 7])
        elif text == "plan":
            await self.update(
                session_id,
                {
                    "sessionUpdate": "plan",
                    "entries": [{"content": "step 1", "priority": "high", "status": "in_progress"}],
                },
            )
            await say("planned")
        elif text == "long":
            await say("x" * 5000)
            return {"stopReason": "max_tokens"}
        elif images:
            await say(f"saw {len(images)} image(s): {images[0].get('mimeType')}")
        elif text.startswith("history?"):
            await say(json.dumps(session["history"][:-1]))
        else:
            await say(f"[{session['model']}] The fake agent replies.")
        await self.notify(
            "_kiro.dev/metadata",
            {
                "sessionId": session_id,
                "contextUsagePercentage": 1.5,
                "meteringUsage": [{"value": 0.01, "unit": "credit", "unitPlural": "credits"}],
                "turnDurationMs": 5,
            },
        )
        return {"stopReason": "end_turn"}


class McpClient:
    """Minimal MCP stdio client so the fake agent can exercise the gateway's tool bridge."""

    def __init__(self, config: JSON) -> None:
        self.config = config
        self.process: asyncio.subprocess.Process | None = None
        self.next_id = 0
        self.pending: dict[int, asyncio.Future[JSON]] = {}
        self.tools: list[JSON] = []

    async def start(self) -> None:
        env = dict(os.environ)
        for item in self.config.get("env") or []:
            env[item["name"]] = item["value"]
        self.process = await asyncio.create_subprocess_exec(
            self.config["command"],
            *self.config.get("args", []),
            env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            limit=64 * 1024 * 1024,
        )
        asyncio.create_task(self._reader())
        await self.request(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "fake", "version": "0"},
            },
        )
        result = await self.request("tools/list", {})
        self.tools = result.get("tools", [])

    async def _reader(self) -> None:
        assert self.process and self.process.stdout
        while line := await self.process.stdout.readline():
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                continue
            future = self.pending.pop(message.get("id"), None)
            if future is not None and not future.done():
                future.set_result(message.get("result") or {"error": message.get("error")})

    async def request(self, method: str, params: JSON) -> JSON:
        assert self.process and self.process.stdin
        self.next_id += 1
        future: asyncio.Future[JSON] = asyncio.get_running_loop().create_future()
        self.pending[self.next_id] = future
        self.process.stdin.write(
            json.dumps(
                {"jsonrpc": "2.0", "id": self.next_id, "method": method, "params": params}
            ).encode()
            + b"\n"
        )
        await self.process.stdin.drain()
        return await future

    async def call(self, name: str, arguments: JSON) -> str:
        result = await self.request("tools/call", {"name": name, "arguments": arguments})
        out = []
        for block in result.get("content", []):
            if not isinstance(block, dict):
                continue
            if block.get("type") == "image":
                out.append(f"[image {block.get('mimeType')} {len(block.get('data', ''))}b]")
            else:
                out.append(block.get("text", ""))
        return "".join(out)

    async def close(self) -> None:
        if self.process and self.process.returncode is None:
            self.process.kill()
            await self.process.wait()


class RpcError(Exception):
    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(message)
        self.code, self.message, self.data = code, message, data


async def main() -> None:
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader()
    await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
    transport, protocol = await loop.connect_write_pipe(
        asyncio.streams.FlowControlMixin, sys.stdout
    )
    agent = Agent()
    agent.writer = asyncio.StreamWriter(transport, protocol, None, loop)
    print("fake agent started", file=sys.stderr, flush=True)
    tasks: set[asyncio.Task[None]] = set()
    while line := await reader.readline():
        message = json.loads(line)
        task = asyncio.create_task(agent.handle(message))
        tasks.add(task)
        task.add_done_callback(tasks.discard)
    for task in tasks:
        task.cancel()


if __name__ == "__main__":
    asyncio.run(main())
