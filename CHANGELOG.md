# Changelog

All notable changes to this project are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions follow
[Semantic Versioning](https://semver.org/).

## [0.4.0] - 2026-12-31

### Added

- Dashboard: activity over the last 15 minutes to 24 hours, with charts of requests and
  failures, response time, turn slots against the limit, and credits by model, plus response
  time and credits per request for each model. `/v1/kiro/stats` takes `?window=<seconds>` and
  returns the same numbers under `history`.

### Changed

- Dashboard: redesigned page. Repeated failures are grouped and come with a hint where there is
  a usual fix, every chart has a table view and works from the keyboard, the layout fits narrow
  screens, and nothing is fetched while the tab is hidden. When the gateway cannot be reached
  the page says so and dims the old numbers.

## [0.3.1] - 2026-12-31

### Fixed

- The dashboard and `/v1/kiro/stats` showed Kiro's own default model even when
  `KIRO_GATEWAY_DEFAULT_MODEL` was set. Requests already used the configured one.

## [0.3.0] - 2026-12-22

Reliability under heavy use by coding harnesses. The main fixes have regression tests that
run against a real HTTP server (`tests/test_reliability.py`). Checked with kiro-cli 3.14.0,
Claude Code 2.1.357 and Codex 0.180.

If your env file sets `KIRO_GATEWAY_MAX_CONCURRENCY=4` (the old default), raise or remove it.

### Fixed

- A client that disconnected (Esc in Claude Code, a timeout, a retry) left its `kiro-cli`
  process running for as long as the gateway did, during a cold start or while streaming.
- A client that gave up on a non-streaming request kept its turn slot until Kiro finished,
  so a few of them blocked every other request.
- Harness mode: when a client returned results for only some parallel tool calls (one was
  rejected or interrupted), Kiro waited for the rest and the turn hung for 15 minutes.
- Harness mode had no stall detection; `KIRO_GATEWAY_STALL_TIMEOUT` now applies.
- Every `KIRO_GATEWAY_MODELS_CACHE_TTL` seconds one request waited for a new model catalogue,
  and failed if Kiro could not supply it. It is now refreshed in the background.
- Identical parallel conversations waiting for tools closed each other's sessions.
- A client that edited earlier messages during a tool call lost its open Kiro turn.
- A failure before any output in a stream was sent as `200` with an error event, which SDKs
  do not retry. It now has its real status and `Retry-After`.
- Anthropic streams reported every Kiro failure as `api_error`; overload and rate limits now
  have their own types. Unexpected exceptions no longer cut a stream off without an error.
- Harness mode reports the stop sequence that ended a reply, and a session is no longer
  reused after a stop sequence or token limit cut its reply short.
- An agent that stopped reading its input could block the gateway; writes and shutdown are
  bounded. Processes left behind when `kiro-cli` crashes are terminated.
- `kiro-acp chat`: Ctrl-C cancels the current turn instead of ending the chat.
- The dashboard works when the gateway has no API key.

### Added

- A turn that fails before producing anything is run once more on a new Kiro session when the
  old one was at fault (process died, login expired) or the failure was transient.
- Dashboard: recent failures with their text, requests waiting for a slot, recovered turns.
  Metrics: `kiro_gateway_turn_retries_total`, `kiro_gateway_waiting_turns`; errors sent inside
  a stream are now counted.
- `KIRO_GATEWAY_TOOL_WAIT_TTL` and `KIRO_GATEWAY_STREAM_START_GRACE`.

### Changed

- `KIRO_GATEWAY_MAX_CONCURRENCY` defaults to 8 (was 4) and `KIRO_GATEWAY_QUEUE_TIMEOUT` to
  300 seconds (was 60).
- When the session pool is full, finished conversations are closed before ones waiting for
  tool results.

## [0.2.0] - 2026-12-03

First release since 0.1.2. Version 0.1.3 was set in the source for the compatibility pass
below but never tagged; this release contains it.

Compatibility pass against kiro-cli 3.8.1 and Codex CLI 0.172 (the project was last
verified with kiro-cli 2.22 and Codex 0.154). Details of what Kiro changed are in
`docs/KIRO_ACP_NOTES.md`.

### Fixed

- v3 engine: about one cold start in four answers `session/new` with only the current
  model and sends the full catalogue in an update a moment later. The client ignored that
  update, so the gateway could cache a one-model catalogue for ten minutes and reject
  every other model as unknown. A later list now replaces an earlier one, model selection
  waits for a late catalogue, and discovery waits out a one-model answer.
- Mid-conversation `system` / `developer` messages (Codex 0.17x appends one after tool
  output) were folded into the system prompt, which changed the conversation's prefix: the
  live Kiro session was never matched again and each tool round trip started a new Kiro
  process and replayed the transcript. They now stay in sequence on all three APIs and are
  delivered with the tool results.
- Model names: `claude-opus-5-5[1m]`, `anthropic/claude-sonnet-5.5`,
  `us.anthropic.claude-opus-5-5-v1:0`, and `-thinking` suffixes resolved to the default
  model instead of the model they name.
- `/v1/models`: alias entries (`claude-opus-5-5`, `auto`) reported a 200K context window
  whatever the real model's window was.
- `KiroLaunchOptions.trust_tools` on the v3 engine made kiro-cli exit at launch.
- `KIRO_GATEWAY_CODEX_TOOL_MODE=code` wrote a `tool_mode` value Codex does not know
  (`code`); it is now `code_mode_only`.
- `KiroAgent` / `ACPClient` used as a library sent a stale literal as `clientInfo.version`
  unless one was passed; the default is now the package version.

### Added

- Same-family fallback: an unavailable `claude-opus-4-1`, `claude-3-5-sonnet-...`, or a
  bare `opus` resolves to the first advertised model of that family before the default
  model is used. Off with `KIRO_GATEWAY_MODEL_FALLBACK=false`.
- Effort levels `xhigh` and `none` are passed through instead of being collapsed to `max`
  and `low`; a level the selected model lacks becomes the nearest one it offers, and
  `kiro.effort` reports what was applied. Effort now works on the v3 engine (kiro-cli 3.x).
- `/v1/models` entries carry `kiro.rate_multiplier`, `kiro.effort_levels`, and
  `kiro.default_effort` (v3 engine); `kiro-acp models` prints the same.
- `kiro-gateway --init-env [PATH]` writes a starter env file: every setting with its
  description and default (commented out) and a generated API key. It defaults to
  `~/.config/kiro-gateway/.env`, prints with `-`, creates the file with mode 0600 and
  never overwrites an existing one.

### Changed

- An empty `KIRO_GATEWAY_AGENT`, `KIRO_GATEWAY_EFFORT` or `KIRO_GATEWAY_DEFAULT_MODEL`
  now means "not set" instead of an empty name.
- The Codex catalogue template is chosen by its fields instead of a list of Codex model
  names, and the copies no longer inherit the template's upgrade notice or experimental
  tools.

## [0.1.2] - 2026-09-18

Fixes for the six findings of the 2026-09-18 compatibility review
(`docs/COMPATIBILITY_REVIEW_2026-09-18.md`), each with a regression test:

### Fixed

- Session pool: a session displaced by another conversation with the same prefix is now
  closed instead of orphaned, and a session blocked on tool calls is only reused by a
  request carrying its own call ids (finding 1).
- Responses streaming: reasoning, message, and tool-call items keep distinct, stable
  `output_index` values with paired lifecycle events; verified with the OpenAI SDK's
  stream assembler (finding 2).
- MCP tool mode now enforces stop sequences and `max_tokens`, and validates structured
  output (reported, not re-prompted) like the emulated mode (finding 3).
- `tool_choice` is enforced: named and `allowed_tools` restrict the tools Kiro sees,
  `required` / `any` fail with `502 tool_choice_unsatisfied` when the model answers in
  text; both tool modes and all three APIs (finding 4).
- SSE keepalive wrapper awaits its cancelled iterator task before closing the source,
  removing an "asynchronous generator is already running" error on disconnect (finding 5).
- Images in Anthropic `tool_result` blocks are delivered to Kiro as MCP image content, and
  text sent beside tool results is forwarded (finding 6).

### Added

- SDK contract tests: the OpenAI and Anthropic Python SDKs' stream assemblers run against
  the fake agent, and the tool tests cover both tool modes.

## [0.1.1] - 2026-09-18

### Fixed

- Dashboard: clicking a session in "Recent sessions" opened the audit endpoint as a plain
  navigation, which cannot carry the API key and answered `401`. Records now open in a
  side panel inside the dashboard, fetched with the stored key, with a summary and the
  redacted details of every turn, tool call, permission decision, and stall.

### Added

- `kiro-gateway --env-file PATH`, and automatic loading of `~/.config/kiro-gateway/.env`
  when the current directory has no `.env`, so a globally installed gateway can be started
  from any directory with one configuration file.
- README: a numbered global-install procedure (`uv tool install .`, PATH check, config
  file, verification, update, uninstall), a "Permissions in agent mode" section with
  ready-to-copy `.env` configurations and the rule syntax, and an explanation of how the
  gateway's policy layers on Kiro's own `permissions.yaml` in agent and harness mode.

### Changed

- Agent-mode callers (scripts, curl, the SDKs) are now shown naming their own project
  with `X-Kiro-Workspace`, and the gateway examples start with
  `KIRO_GATEWAY_ALLOWED_WORKSPACES` plus a scratch fallback workspace instead of the
  gateway's checkout. All client examples send the header; the CLI's `--cwd` is
  documented. Harness clients are unaffected.
- The README start example and `.env.example` use `KIRO_GATEWAY_PERMISSIONS=allow-always`
  and explain what `deny` actually does.
- The `legacy/` proof-of-concept scripts were removed; they remain in the git history.

## [0.1.0] - 2026-09-17

First release. Verified against Kiro CLI 2.22 on macOS with Claude Code, Codex CLI,
OpenCode, Collomia, the OpenAI and Anthropic Python SDKs, curl, and plain `requests`.

### Library (`kiro_acp.acp`)

- ACP client for `kiro-cli acp`: JSON-RPC over stdio, both Kiro engines (v2 Rust CLI and
  v3 Kiro Agent Server), sessions as event streams, permission policies and rules, client
  file-system and terminal capabilities, session listing and deletion.
- Engine-aware model, mode and effort control (v3 config options; v2 `session/set_model`
  and effort through `_kiro.dev/commands/execute`), cold-start catalogue retry, per-session
  process groups, and an ACP frame recorder with a replay agent for tests.

### CLI (`kiro-acp`)

- `prompt`, `chat`, `models`, `agents`, `sessions` (list, delete, prune), `info`,
  `doctor` (engine checks, orphan detection) and `codex-catalog`.

### Gateway (`kiro-gateway`)

- OpenAI Chat Completions, OpenAI Responses (including freeform `custom` tools), legacy
  Completions and Anthropic Messages APIs, streaming and non-streaming, with images,
  effort, stop sequences, `max_tokens`, structured output with schema validation, model
  aliases and a model catalogue with context windows.
- Two modes chosen per request: harness mode bridges the client's tools to Kiro as native
  MCP tool calls (or an emulated text protocol) and runs Kiro in an empty scratch
  directory; agent mode lets Kiro use its own tools inside the configured workspace.
- Harness support verified for Claude Code (OAuth-token pitfall documented), Codex CLI
  (direct tools and code mode; the Codex model catalogue is served from the gateway),
  OpenCode and any OpenAI-compatible client.
- Session affinity with a bounded pool, per-request workspaces (allow-listed), per-request
  MCP servers from a catalogue or discovered client config files, inline agent
  definitions on the v3 engine, and a `kiro` body extension for all per-request options.
- Reliability: SSE keepalives, queue and rate limits, graceful shutdown, classified Kiro
  errors with `Retry-After`, refusal surfacing, image size guard, stall detection with a
  continue-nudge, and never regressing the model catalogue on an empty answer.
- Operations: Prometheus `/metrics`, a self-contained live dashboard with light and dark
  themes, an audit ledger with secret redaction, health endpoint, Docker/Podman image,
  launchd and systemd installers, GitHub Actions CI, and ready-to-use client examples.

[0.4.0]: https://github.com/robert-mcdermott/kiro-acp-gateway/compare/v0.3.1...v0.4.0
[0.3.1]: https://github.com/robert-mcdermott/kiro-acp-gateway/compare/v0.3.0...v0.3.1
[0.3.0]: https://github.com/robert-mcdermott/kiro-acp-gateway/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/robert-mcdermott/kiro-acp-gateway/compare/v0.1.2...v0.2.0
[0.1.2]: https://github.com/robert-mcdermott/kiro-acp-gateway/compare/v0.1.1...v0.1.2
[0.1.1]: https://github.com/robert-mcdermott/kiro-acp-gateway/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/robert-mcdermott/kiro-acp-gateway/releases/tag/v0.1.0
