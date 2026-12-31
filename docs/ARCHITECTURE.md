# Architecture

## Layers

```text
┌──────────────────────────────────────────────────────────────────────┐
│ kiro-gateway (FastAPI)                                               │
│  protocols/openai_chat  protocols/openai_responses                   │
│  protocols/openai_completions  protocols/anthropic  protocols/models │
│            │ Conversation (protocol-neutral)                         │
│  relay.TurnStream ── runs the turn apart from the HTTP response      │
│            ▼                                                         │
│  backend.KiroBackend ── session pool, prefix affinity, model         │
│            │             resolution, tool emulation, output events   │
├────────────┼─────────────────────────────────────────────────────────┤
│ kiro_acp.acp (library)                                               │
│  kiro.KiroAgent ── launches kiro-cli acp, hides v2/v3 differences    │
│  session.Session ── prompt turns → TurnEvent stream                  │
│  client.ACPClient ── JSON-RPC over stdio, dispatch, subscriptions    │
│  handlers ── PermissionPolicy, LocalFileSystem, LocalTerminals       │
├──────────────────────────────────────────────────────────────────────┤
│ kiro-acp (CLI) ── thin wrapper over KiroAgent/Session with renderers │
└──────────────────────────────────────────────────────────────────────┘
```

## ACP client

`ACPClient` owns one agent subprocess. A reader task parses newline-delimited JSON-RPC
from stdout and routes each message:

- **Responses** resolve the future registered by `request()`. Request ids are integers
  issued by the client; agent-issued request ids live in a separate space, so collisions
  are impossible.
- **Agent requests** (`session/request_permission`, `fs/*`, `terminal/*`,
  `_kiro/terminal/shell_type`, anything registered with `register_request_handler`) are
  dispatched on their own tasks so the agent can have several in flight while a prompt is
  running. Unknown methods get JSON-RPC `-32601`.
- **Notifications** are broadcast to per-session subscriber queues (matched on
  `params.sessionId`) and to global listeners. `tool_call`/`tool_call_update` payloads are
  merged into per-session `ToolCall` state so permission requests can be enriched.

Process exit fails all pending requests with `ACPProcessError` (including the stderr tail)
and pushes an `_client/agent_exited` notification so running turns end cleanly. Whatever is
left of its process group is then terminated. Writes to the agent and every step of closing it
have time limits, so an agent that stops reading cannot block the gateway.

`Session` holds a persistent subscription from creation, so notifications sent between
turns (the v3 engine's late `config_option_update`) are not lost. `Session.prompt()`
issues `session/prompt` without a request timeout, then multiplexes the response future
with the notification queue, translating updates into `TurnEvent`s. A turn timeout sends
`session/cancel` and waits for the agent's `cancelled` stop reason.

## Kiro engines

`KiroLaunchOptions.command()` builds the `kiro-cli acp` argv. The v3 engine rejects
`--model`, `--effort`, `--agent`, and `--trust-all-tools`; `KiroAgent.new_session` applies
those through ACP instead (`set_config_option` for model and autopilot, `set_mode` for the
agent). `SessionInfo.from_result` normalizes both engines' ways of advertising models and
modes. The v3 engine can answer `session/new` with only the current model and send the
full list in a `config_option_update` a moment later, so a later list replaces an earlier
one and `set_model` waits briefly for it before calling a model unknown. Effort is set
through the `effortLevel` config option on v3 and a Kiro command on v2; a level the model
lacks becomes the nearest one it offers (`nearest_effort`). See `KIRO_ACP_NOTES.md` for the observed wire behaviour.

## Gateway data flow

1. A protocol adapter validates the HTTP body and builds a `Conversation`
   (system text, `Message`s with text/image/tool-call/tool-result parts, `ToolDef`s,
   tool choice, JSON-output request, effort). `system` / `developer` messages before the
   first assistant turn become the system text; later ones stay in sequence as messages
   (`add_instruction`), so the conversation prefix a client resends never changes.
2. `KiroBackend.resolve_model` maps the requested model to a Kiro model id: configured
   aliases, then the normalised name (`normalize_model_name` strips provider prefixes,
   dates and suffixes), then a model of the same family (`family_match`), then the default.
3. `KiroBackend.run` acquires a session:
   - **affinity**: hash the conversation prefix up to and including the last assistant
     message; if a pooled session finished its last turn with that fingerprint (and the
     same model, agent, permissions, effort), reuse it and send only the new messages.
   - otherwise spawn `kiro-cli acp`, create a session, and render the whole conversation
     as a transcript preceded by the system text (and the tool protocol when emulating).
4. Kiro's `TurnEvent`s become `OutputText`, `OutputThought`, `OutputToolCall`, and
   `OutputDone`. Text passes through `ToolCallParser`, which extracts
   `<tool_call>{...}</tool_call>` blocks when client tools are being emulated.
5. After a successful turn the session is returned to the pool keyed by the fingerprint
   the client will present next (`Conversation.fingerprint_after`). Fingerprints use a
   canonical, id-free form so a client echoing our reply hashes identically.
6. The adapter encodes output events as JSON or SSE in its protocol's shape.

### Ending a turn

A turn runs in a task of its own (`relay.TurnStream`); the HTTP response only reads its
events from a queue. Starlette cancels a disconnected response through an anyio scope that
raises again at every `await`, so cleanup inside the response is cut off at its first step
and leaks the `kiro-cli` process. Closing the stream cancels the turn's task once instead.
The rules that keep this sound:

- `_release` is synchronous and idempotent, and `_attempts` calls it in a `finally`, so a
  session always leaves `_active` whatever happened. Closing the process (`_dispose`) is a
  tracked background task; neither the turn slot nor the response waits for it.
- A non-streaming request polls for a disconnect and stops its turn too.
- A streaming response waits up to `stream_start_grace` seconds for the first event before
  sending headers, so early failures have a real status that SDKs retry.

A turn that fails before producing anything runs once more on a new session when the failure
could be the session's fault (`worth_retrying`): the request carries the whole conversation,
so replaying it is safe. A turn in which one of Kiro's own tools ran is never repeated.

Concurrency is bounded by a semaphore (`max_concurrency`); the pool is bounded by
`max_sessions` and an idle reaper. Eviction takes the least recently used finished
conversation first; one waiting for tool results goes last because losing it costs a full
replay, and it may idle for `tool_wait_ttl` rather than `session_idle_ttl`.

`Metrics` keeps two views of the same events: counters since startup, which Prometheus reads,
and `history.History`, one tally per minute for the last day, which the dashboard's charts read.
`run` reports the slots in use and the requests waiting whenever either changes, and minutes in
which nothing changed inherit the last value, so a long turn is visible for as long as it ran.

The model catalogue is served from memory once loaded. When `models_cache_ttl` has passed
it is refreshed in the background, and a failed refresh keeps the old one.

## Native tool bridging (default)

`toolbridge/server.py` is a stdio MCP server that Kiro spawns for each harness session
(passed in `session/new`'s `mcpServers`, with the client's tool schemas delivered by the
gateway). `toolbridge/broker.py` is the gateway-side Unix-socket server the bridge
connects to. A `tools/call` from Kiro becomes a `BridgeCall` on the turn's event queue;
`backend._run_mcp` batches calls for `mcp_batch_window` seconds, returns them to the HTTP
client, and leaves the Kiro turn open (`mcp_turn.PendingTurn` keeps pumping ACP events into
a queue). The next request finds the open turn by its tool call ids, which are unique, so
identical parallel conversations and clients that edit earlier history both continue it.
Calls that come back without a result are answered with an error, because Kiro waits for
every parallel call.

When the follow-up request arrives with tool results, they are delivered to the blocked MCP
calls (client ids map back to bridge ids), and the continuation streams from the same
queue. If they cannot be delivered (the process died), the whole conversation is replayed on
a new session. Silence longer than `stall_timeout` while Kiro is generating fails the turn.
Abandoned turns are cancelled by the idle reaper after `tool_wait_ttl` or on shutdown. Kiro's
permission prompts for `@harness/*` tools are auto-allowed because the harness executes
them.

## Tool emulation (`tool_mode=emulate`)

Kiro is an agent with its own tools; ACP has no way to inject a client's tool schemas. The
gateway therefore prepends a protocol description listing the client's tools and asks the
model to emit tool calls as tagged JSON blocks. The parser is incremental and tolerant:
partial tags at chunk boundaries are held back, fenced JSON is accepted, invalid JSON is
passed through as text. Prompting alone is not enough, for two reasons found in testing:

1. Kiro's stock agents have native tools and the models use them in preference to the
   emulated protocol. Harness-mode turns therefore run under a tool-less Kiro agent
   (`harness_agent.py` provisions `~/.kiro/agents/kiro-gateway-harness.json` with
   `"tools": []`), and remaining permission requests default to `deny`.
2. Newer models (Sonnet 5) treat a block that tells them to become "Claude Code" with a
   tagged tool protocol as prompt injection and refuse, even when it arrives via the agent
   prompt. The harness agent's own `prompt` therefore never asks the model to change
   identity: it explains that the gateway is real infrastructure, that the client's system
   prompt is context about the tool being served, and that the client's functions are the
   only way to act on the user's project. The gateway renders each request with explicit
   `<operator_instructions>`, `<tools>`, and `<conversation>` /
   `<message role=...>` / `<tool_result>` tags so the structure is unambiguous.
3. Even so, the v3 engine's identity prompt and built-in skill loader make models keep
   attempting native tool calls (which fail) and Sonnet 5 refused the framing in one of two
   trials; the v2 engine with the same agent produced zero native attempts. Harness turns
   therefore default to v2 (`harness_engine`), independent of the agent-mode engine.

## Testing

`tests/fake_agent/agent.py` is a scripted ACP agent (v2 or v3 flavour via
`FAKE_ACP_ENGINE`) that exercises every code path deterministically: streaming text,
thoughts, tool calls with permission requests, client fs/terminal calls, cancellation,
errors, crashes, session load/list. The gateway tests run the whole HTTP stack over it
with `httpx.ASGITransport`. `tests/test_reliability.py` runs a real uvicorn server instead,
because client disconnects, abandoned requests and the cancellation described under *Ending a
turn* do not behave the same way in-process. Integration tests against the real `kiro-cli` are opt-in
(`KIRO_INTEGRATION=1`).
