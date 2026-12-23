"""Gateway configuration (environment variables prefixed ``KIRO_GATEWAY_``).

The prefix deliberately differs from ``KIRO_*``: variables such as ``KIRO_API_KEY``
are read by ``kiro-cli`` itself and must not be shadowed by gateway settings.
"""

from __future__ import annotations

import fnmatch
import json
import os
import textwrap
from typing import Annotated, Any, Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from kiro_acp.acp.handlers import POLICY_NAMES
from kiro_acp.acp.kiro import DEFAULT_ENGINE

PermissionMode = Literal["deny", "allow-once", "allow-always", "allow-all"]


class Settings(BaseSettings):
    """All gateway knobs. Every field maps to ``KIRO_GATEWAY_<UPPER_NAME>``."""

    model_config = SettingsConfigDict(env_prefix="KIRO_GATEWAY_", env_file=".env", extra="ignore")

    # --- Kiro process -------------------------------------------------------
    cli: str = Field(default="kiro-cli", description="kiro-cli executable")
    engine: str = Field(default=DEFAULT_ENGINE, description="Kiro agent engine: v3 or v2")
    workspace: str = Field(default_factory=os.getcwd, description="Directory Kiro operates in")
    allowed_workspaces: Annotated[list[str], NoDecode] = Field(
        default_factory=list,
        description="Glob patterns of directories a request may select with X-Kiro-Workspace (empty disables per-request workspaces)",
    )
    agent: str | None = Field(default=None, description="Default Kiro agent (ACP mode) id")
    effort: str | None = Field(default=None, description="Default reasoning effort")
    default_model: str | None = Field(
        default=None, description="Model when the request omits or mis-names one"
    )
    model_fallback: bool = Field(
        default=True, description="Map unknown model names to the default model instead of erroring"
    )
    model_aliases: Annotated[dict[str, str], NoDecode] = Field(
        default_factory=dict,
        description="Extra alias -> Kiro model mappings; keys may be shell globs (e.g. 'gpt-4*': 'gpt-5.6-terra')",
    )
    models_cache_ttl: float = Field(default=600.0, description="Seconds to cache the model list")
    model_alias_style: Literal["both", "native"] = Field(
        default="both",
        description="'both' also lists hyphenated ids (claude-sonnet-4-6) and claude-auto/auto for Claude Code; 'native' lists Kiro ids only",
    )

    # --- permissions ---------------------------------------------------------
    permissions: PermissionMode = Field(
        default="deny", description="Policy for Kiro's own tool permission requests"
    )
    permission_rules: Annotated[list[str], NoDecode] = Field(
        default_factory=list, description="Ordered rules like 'allow:kind=read,search'"
    )
    harness_permissions: PermissionMode = Field(
        default="deny", description="Policy while emulating client-defined tools (harness mode)"
    )
    harness_engine: str | None = Field(
        default="v2",
        description="Kiro engine for harness-mode turns (client-defined tools); empty = same as engine. "
        "v2 follows the emulated tool protocol far more reliably than v3.",
    )
    harness_workspace: str = Field(
        default="",
        description="Directory Kiro runs in for harness turns (client-defined tools). Empty = a fresh empty scratch "
        "directory, so Kiro does not load the gateway workspace's README/AGENTS/steering files into harness prompts",
    )
    harness_agent: str | None = Field(
        default="kiro-gateway-harness",
        description="Tool-less Kiro agent selected while emulating client tools (empty = keep the default agent)",
    )
    provision_harness_agent: bool = Field(
        default=True,
        description="Create ~/.kiro/agents/<harness_agent>.json at startup when missing",
    )
    allow_permission_override: bool = Field(
        default=False, description="Honour the X-Kiro-Permissions request header"
    )
    serve_fs: bool = Field(
        default=False, description="Advertise fs/read_text_file + fs/write_text_file"
    )
    serve_terminal: bool = Field(default=False, description="Advertise terminal/* to the agent")

    # --- MCP servers and inline agents (agent mode) -------------------------
    mcp_servers: str = Field(
        default="",
        description="MCP servers agent-mode requests may attach by name: JSON in the Claude Code / Cursor "
        "mcpServers shape ({name: {command,args,env} | {type: http|sse, url, headers}}) or the path of such a file",
    )
    mcp_servers_default: Annotated[list[str], NoDecode] = Field(
        default_factory=list,
        description="Names from the MCP catalogue attached to every agent-mode turn",
    )
    mcp_discovery: bool = Field(
        default=False,
        description="Discover MCP servers from the workspace's .mcp.json (Claude Code), .cursor/mcp.json, "
        ".vscode/mcp.json and opencode.json(c); discovered servers join the catalogue and are attached by default",
    )
    allow_request_mcp_servers: bool = Field(
        default=False,
        description="Accept full MCP server definitions (commands, URLs) inline in requests, not only catalogue names. "
        "A stdio definition runs a command on the gateway host, so leave this off for untrusted clients",
    )
    allow_request_agents: bool = Field(
        default=True,
        description="Accept inline agent definitions (prompt, tools, MCP servers) in requests; v3 engine only",
    )

    codex_catalog: bool = Field(
        default=True,
        description="Answer Codex's GET /v1/models?client_version=... with a Codex model catalogue "
        "(metadata for every Kiro model, no client configuration needed)",
    )
    codex_tool_mode: Literal["direct", "code"] = Field(
        default="direct",
        description="Tool style the served Codex catalogue selects: direct function tools or Codex's code mode",
    )
    metrics: bool = Field(
        default=True, description="Serve Prometheus metrics at /metrics (same auth as /v1)"
    )
    dashboard: bool = Field(
        default=True,
        description="Serve the live dashboard page at /dashboard (its data comes from /v1/kiro/stats, which needs the API key)",
    )

    # --- HTTP ----------------------------------------------------------------
    host: str = Field(
        default="127.0.0.1",
        description="Bind address; 127.0.0.1 keeps the gateway local, 0.0.0.0 exposes it to the network",
    )
    port: int = Field(default=8000, description="Port to listen on")
    api_key: str = Field(
        default="", description="Bearer / x-api-key required by API routes when set"
    )
    api_keys: Annotated[list[str], NoDecode] = Field(
        default_factory=list, description="Additional accepted API keys"
    )
    cors_origins: Annotated[list[str], NoDecode] = Field(
        default_factory=list,
        description="Origins allowed to call the gateway from a browser (CORS); empty disables CORS",
    )
    log_level: str = Field(
        default="info", description="Log level: debug, info, warning, error or critical"
    )
    debug_acp: bool = Field(default=False, description="Log raw ACP traffic")

    # --- streaming -----------------------------------------------------------
    sse_keepalive: float = Field(
        default=15.0,
        description="Seconds of silence before an SSE keepalive (Anthropic ping / OpenAI comment) is sent; 0 disables",
    )
    stream_start_grace: float = Field(
        default=10.0,
        description="Seconds a streaming response waits for the first output before its headers are sent, so "
        "an early failure is a real 429/503 that clients retry; 0 sends headers at once",
    )
    warmup: bool = Field(
        default=True, description="Load the model catalogue in the background at startup"
    )
    enforce_max_tokens: bool = Field(
        default=False,
        description="Cut off output at the request's max_tokens using the token estimator (Kiro itself ignores it)",
    )

    # --- execution -----------------------------------------------------------
    max_concurrency: int = Field(
        default=8,
        ge=1,
        description="Max simultaneous Kiro turns. A harness uses one per agent or subagent that is "
        "generating; one waiting for its tools uses none",
    )
    timeout: float = Field(default=900.0, description="Max seconds for one turn")
    queue_timeout: float = Field(
        default=300.0,
        description="Seconds a request waits for a free turn slot before 503 (0 = wait forever)",
    )
    rate_limit_rpm: int = Field(
        default=0,
        ge=0,
        description="Requests per minute per API key (or client address); 0 disables",
    )
    stall_timeout: float = Field(
        default=600.0,
        description="Seconds without any event from Kiro before a turn is considered stalled: an agent-mode "
        "turn is cancelled and, if recoveries remain, nudged to continue; a harness turn fails so the "
        "client can retry. 0 disables",
    )
    stall_recoveries: int = Field(
        default=1,
        ge=0,
        description="How many times a stalled turn is nudged to continue before it fails",
    )
    audit_records: int = Field(
        default=500,
        ge=0,
        description="Audit ledger records kept per session (permissions, tool calls, turns); 0 disables the ledger",
    )
    record_frames: str = Field(
        default="",
        description="Directory to record every ACP frame to (JSONL, one file per Kiro process)",
    )
    shutdown_grace: float = Field(
        default=10.0, description="Seconds to wait for in-flight turns to cancel during shutdown"
    )
    session_mode: Literal["affinity", "stateless"] = Field(
        default="affinity",
        description="affinity: reuse a Kiro session when the conversation prefix matches; stateless: fresh session per request",
    )
    session_idle_ttl: float = Field(
        default=600.0, description="Seconds an idle affinity session is kept"
    )
    tool_wait_ttl: float = Field(
        default=3600.0,
        description="Seconds a harness turn is kept while the client runs its tools (a long build, an "
        "approval prompt nobody has answered yet)",
    )
    max_sessions: int = Field(
        default=8, ge=1, description="Max live Kiro processes kept for affinity"
    )
    delete_sessions: bool = Field(
        default=True,
        description="Delete Kiro's stored copy of gateway sessions when they are closed (v3 engine)",
    )

    # --- translation ---------------------------------------------------------
    tool_mode: Literal["mcp", "emulate", "reject", "ignore"] = Field(
        default="mcp",
        description="How client-defined tools are handled: mcp (native calls via a bridged MCP server), "
        "emulate (tagged-block prompting), reject with 400, or ignore",
    )
    harness_agent_mcp: str | None = Field(
        default="kiro-gateway-harness-mcp",
        description="Kiro agent used in mcp tool mode (tools: ['@harness']); provisioned alongside the tool-less agent",
    )
    mcp_batch_window: float = Field(
        default=0.5,
        description="Seconds to wait for additional parallel tool calls before answering the client",
    )
    tool_activity: Literal["none", "text", "thought"] = Field(
        default="thought",
        description="How Kiro's own tool activity is surfaced: hidden, inline text, or as reasoning/thinking",
    )
    tool_activity_detail: Literal["brief", "full"] = Field(
        default="full",
        description="brief: one line per tool call; full: arguments, diffs, and output excerpts",
    )
    expose_thoughts: bool = Field(
        default=True, description="Forward agent thought chunks as reasoning/thinking"
    )
    sanitize_system: bool = Field(
        default=False,
        description="Strip identity/concealment lines from client system prompts before rendering (defensive; off by default)",
    )
    usage_estimates: bool = Field(
        default=True, description="Report estimated token usage (Kiro reports credits, not tokens)"
    )
    max_prompt_chars: int = Field(
        default=2_000_000, description="Reject prompts larger than this many characters"
    )
    max_image_bytes: int = Field(
        default=5 * 1024 * 1024,
        ge=0,
        description="Reject image inputs larger than this many decoded bytes (an oversized image can wedge a Kiro session); 0 disables",
    )
    validate_json_output: bool = Field(
        default=True,
        description="Validate structured-output replies against the requested JSON schema and retry once (non-streaming)",
    )

    @field_validator("permissions", "harness_permissions", mode="before")
    @classmethod
    def _normalize_policy(cls, value: str) -> str:
        value = str(value).strip().lower().replace("_", "-")
        if value not in POLICY_NAMES or value == "ask":
            raise ValueError(
                f"permission policy must be one of deny, allow-once, allow-always, allow-all (got {value!r})"
            )
        return value

    @field_validator("engine", "harness_engine", mode="before")
    @classmethod
    def _normalize_engine(cls, value: str | None) -> str | None:
        if value is None or str(value).strip() == "":
            return None
        value = str(value).strip().lower()
        if value not in ("v1", "v2", "v3"):
            raise ValueError("engine must be v3, v2, or v1")
        return value

    @field_validator("agent", "effort", "default_model", mode="before")
    @classmethod
    def _blank_is_unset(cls, value: object) -> object:
        return None if isinstance(value, str) and not value.strip() else value

    @field_validator("workspace")
    @classmethod
    def _abs_workspace(cls, value: str) -> str:
        return os.path.realpath(os.path.expanduser(value))

    @field_validator("model_aliases", mode="before")
    @classmethod
    def _parse_aliases(cls, value: object) -> object:
        if isinstance(value, str):
            text = value.strip()
            if text.startswith("{"):
                return json.loads(text)
            pairs = {}
            for item in text.split(","):
                if "=" in item:
                    key, _, target = item.partition("=")
                    pairs[key.strip()] = target.strip()
            return pairs
        return value

    @field_validator(
        "permission_rules",
        "api_keys",
        "cors_origins",
        "allowed_workspaces",
        "mcp_servers_default",
        mode="before",
    )
    @classmethod
    def _parse_list(cls, value: object) -> object:
        if isinstance(value, str):
            text = value.strip()
            if text.startswith("["):
                return json.loads(text)
            return [
                item.strip() for item in text.split(";" if ";" in text else ",") if item.strip()
            ]
        return value

    def accepted_keys(self) -> set[str]:
        keys = set(self.api_keys)
        if self.api_key:
            keys.add(self.api_key)
        return keys

    def workspace_allowed(self, path: str) -> bool:
        real = os.path.realpath(os.path.expanduser(path))
        if real == self.workspace:
            return True
        for pattern in self.allowed_workspaces:
            expanded = os.path.expanduser(pattern)
            if fnmatch.fnmatchcase(real, expanded) or fnmatch.fnmatchcase(real + "/", expanded):
                return True
            if expanded.endswith("/**") and (real + "/").startswith(expanded[:-2]):
                return True
        return False

    def alias_for(self, model: str) -> str | None:
        for pattern, target in self.model_aliases.items():
            if fnmatch.fnmatchcase(model, pattern) or fnmatch.fnmatchcase(
                model.lower(), pattern.lower()
            ):
                return target
        return None


# --- starter env file ---------------------------------------------------------

ENV_SECTIONS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("HTTP", ("host", "port", "api_key", "api_keys", "cors_origins", "rate_limit_rpm")),
    (
        "Kiro process",
        ("cli", "engine", "workspace", "allowed_workspaces", "agent", "effort"),
    ),
    (
        "Models",
        (
            "default_model",
            "model_fallback",
            "model_aliases",
            "model_alias_style",
            "models_cache_ttl",
        ),
    ),
    (
        "Permissions (agent mode: scripts and curl calls without client tools)",
        (
            "permissions",
            "permission_rules",
            "allow_permission_override",
            "serve_fs",
            "serve_terminal",
        ),
    ),
    (
        "Client-defined tools (coding harnesses such as Claude Code, Codex, OpenCode)",
        (
            "tool_mode",
            "mcp_batch_window",
            "harness_permissions",
            "harness_engine",
            "harness_workspace",
            "harness_agent",
            "harness_agent_mcp",
            "provision_harness_agent",
        ),
    ),
    (
        "MCP servers and inline agents (agent mode)",
        (
            "mcp_servers",
            "mcp_servers_default",
            "mcp_discovery",
            "allow_request_mcp_servers",
            "allow_request_agents",
        ),
    ),
    (
        "Sessions and execution",
        (
            "session_mode",
            "session_idle_ttl",
            "tool_wait_ttl",
            "max_sessions",
            "delete_sessions",
            "max_concurrency",
            "timeout",
            "queue_timeout",
            "stall_timeout",
            "stall_recoveries",
            "shutdown_grace",
        ),
    ),
    (
        "Output and translation",
        (
            "tool_activity",
            "tool_activity_detail",
            "expose_thoughts",
            "usage_estimates",
            "enforce_max_tokens",
            "validate_json_output",
            "sanitize_system",
            "max_prompt_chars",
            "max_image_bytes",
            "sse_keepalive",
            "stream_start_grace",
        ),
    ),
    ("Codex", ("codex_catalog", "codex_tool_mode")),
    (
        "Observability and debugging",
        (
            "metrics",
            "dashboard",
            "audit_records",
            "warmup",
            "log_level",
            "debug_acp",
            "record_frames",
        ),
    ),
)

# Settings written uncommented, because a new install has to look at them.
ENV_ACTIVE = ("host", "port", "api_key")

# Shown instead of an empty or machine-specific default, as something to edit.
ENV_EXAMPLES = {
    "workspace": "~/code/scratch",
    "allowed_workspaces": "~/code/*",
    "api_keys": "second-key,third-key",
    "cors_origins": "http://localhost:3000",
    "model_aliases": "gpt-4*=gpt-5.6-terra",
    "permission_rules": "allow:kind=read,search,fetch",
    "mcp_servers": "~/.config/kiro-gateway/mcp.json",
    "mcp_servers_default": "github,filesystem",
    "record_frames": "~/.cache/kiro-gateway/frames",
}

ENV_NOTES = {
    "workspace": "Default: the directory the gateway is started in.",
    "default_model": "Default: Kiro's own default model. `kiro-acp models` lists the ids.",
    "effort": "Default: each model's own default. Levels: none, low, medium, high, xhigh, max.",
    "agent": "Default: Kiro's default agent.",
}


def env_value(value: Any) -> str:
    """A setting's value as it is written in an env file."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, dict):
        return ",".join(f"{key}={target}" for key, target in value.items())
    if isinstance(value, (list, tuple, set)):
        return ",".join(str(item) for item in value)
    return str(value)


def starter_env(*, api_key: str = "") -> str:
    """A commented env file listing every setting with its default.

    Only ``ENV_ACTIVE`` settings are uncommented, so loading the file unchanged gives the
    defaults plus ``api_key``.
    """
    prefix = Settings.model_config["env_prefix"]
    lines = [
        "# kiro-gateway configuration.",
        "#",
        "# The gateway reads .env in the directory it is started in, else",
        "# ~/.config/kiro-gateway/.env, else the file named with --env-file.",
        "# Commented lines show the default (or an example): uncomment a line to change it.",
        "# `kiro-gateway --print-config` shows what is in effect.",
        "#",
        "# Never name a variable KIRO_<X> without the GATEWAY_ part: kiro-cli reads those",
        "# itself, and KIRO_API_KEY in particular breaks Kiro's own sign-in.",
    ]
    listed = [name for _, names in ENV_SECTIONS for name in names]
    sections = list(ENV_SECTIONS)
    unlisted = tuple(name for name in Settings.model_fields if name not in listed)
    if unlisted:
        sections.append(("Other", unlisted))
    for title, names in sections:
        lines += ["", "", f"# --- {title} " + "-" * max(3, 78 - len(title))]
        for name in names:
            field = Settings.model_fields[name]
            default = field.get_default(call_default_factory=name != "workspace")
            default_text = "" if name == "workspace" else env_value(default)
            comment = field.description or name.replace("_", " ").capitalize()
            lines.append("")
            lines += textwrap.wrap(comment, 86, initial_indent="# ", subsequent_indent="# ")
            if name in ENV_NOTES:
                lines.append(f"# {ENV_NOTES[name]}")
            elif name in ENV_EXAMPLES:
                lines.append(
                    f"# Default: {default_text or 'empty'}. The value below is an example."
                )
            value = api_key if name == "api_key" else ENV_EXAMPLES.get(name, default_text)
            marker = "" if name in ENV_ACTIVE else "#"
            lines.append(f"{marker}{prefix}{name.upper()}={value}")
    return "\n".join(lines) + "\n"
