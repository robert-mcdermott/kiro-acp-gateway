"""Generate a Codex ``model_catalog_json`` file that lists Kiro's models in direct tool mode.

Codex CLI ships a bundled model catalogue. Names it recognizes (its own ``gpt-*``
models) are switched to its "Responses Lite" wire format and *code mode*, which
sends no ordinary function tools and therefore cannot work through the gateway's
tool emulation. A ``model_catalog_json`` file replaces the bundled catalogue, so
every Kiro model can be listed with ``tool_mode: "direct"`` and
``use_responses_lite: false`` while keeping Codex's own base instructions.

Kiro's models are discovered from Kiro; nothing in this module names one. What it
needs from Codex is a template: each entry is a copy of a reference entry in Codex's
published catalogue (fetched from GitHub for the installed Codex version), so Codex
keeps its real instructions and defaults; nothing here invents them.
"""

from __future__ import annotations

import copy
import json
import re
import shutil
import subprocess
import urllib.request
from typing import Any

CATALOG_URL = (
    "https://raw.githubusercontent.com/openai/codex/{ref}/codex-rs/models-manager/models.json"
)
TOOL_MODES = {"direct": "direct", "code": "code_mode_only"}
"""Gateway setting -> Codex ``tool_mode`` value (Codex ignores values it does not know)."""


def codex_version() -> str | None:
    exe = shutil.which("codex")
    if not exe:
        return None
    try:
        out = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=20).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    match = re.search(r"(\d+\.\d+\.\d+)", out)
    return match.group(1) if match else None


def fetch_reference_catalog(
    version: str | None, *, timeout: float = 20.0
) -> tuple[dict[str, Any], str]:
    refs = [f"rust-v{version}"] if version else []
    refs.append("main")
    last_error: Exception | None = None
    for ref in refs:
        url = CATALOG_URL.format(ref=ref)
        try:
            with urllib.request.urlopen(url, timeout=timeout) as response:  # noqa: S310 - fixed GitHub URL
                return json.loads(response.read().decode("utf-8")), ref
        except Exception as error:  # pragma: no cover - network
            last_error = error
    raise RuntimeError(f"Could not download Codex's model catalogue: {last_error}")


def _has_instructions(model: dict[str, Any]) -> bool:
    # Codex <= 0.15x carries the prompt in ``base_instructions``; later releases moved
    # it into ``model_messages``.
    return bool(model.get("base_instructions") or model.get("model_messages"))


def reference_entry(catalog: dict[str, Any]) -> dict[str, Any]:
    """Pick the entry to clone: the plainest model Codex lists for that release.

    Chosen by the entry's fields rather than by name, so a Codex release that renames
    its models needs no change here. Entries that carry Codex's instructions come
    first, then ones shown in its model picker and usable over the API, then the one
    that asks for the fewest experimental client tools (the gateway serves ordinary
    function tools), and among equals the longest-established (highest ``priority``
    number in Codex's own ordering).
    """
    models = [m for m in catalog.get("models") or [] if isinstance(m, dict) and m.get("slug")]
    if not models:
        raise RuntimeError("Codex catalogue has no usable reference entry")

    def rank(model: dict[str, Any]) -> tuple[bool, bool, bool, int, float]:
        priority = model.get("priority")
        return (
            not _has_instructions(model),
            model.get("visibility") not in (None, "list"),
            model.get("supported_in_api") is False,
            len(model.get("experimental_supported_tools") or []),
            -float(priority) if isinstance(priority, int | float) else 0.0,
        )

    return min(models, key=rank)


def build_catalog(
    kiro_models: list[dict[str, Any]],
    reference: dict[str, Any],
    *,
    context_window: int | None = None,
    tool_mode: str = "direct",
) -> dict[str, Any]:
    """Clone ``reference`` for each Kiro model with direct tools and the standard wire format.

    ``tool_mode="code"`` keeps Codex's code mode (one freeform ``exec`` tool), which the
    gateway also supports; ``direct`` (default) gives plain function tools.
    """
    entries = []
    for index, model in enumerate(kiro_models):
        entry = copy.deepcopy(reference)
        entry["slug"] = model["id"]
        entry["display_name"] = f"{model['id']} (Kiro)"
        entry["description"] = model.get("description") or "Served by kiro-gateway"
        entry["priority"] = index + 1
        entry["visibility"] = "list"
        entry["supported_in_api"] = True
        entry["tool_mode"] = TOOL_MODES.get(tool_mode, tool_mode)
        entry["use_responses_lite"] = False
        entry["prefer_websockets"] = False
        entry["supports_search_tool"] = False
        entry["minimal_client_version"] = None
        # The reference model's own upgrade notice and experimental tools are not Kiro's.
        if "upgrade" in entry:
            entry["upgrade"] = None
        if "experimental_supported_tools" in entry:
            entry["experimental_supported_tools"] = []
        window = context_window or model.get("context_length")
        if window:
            entry["context_window"] = window
            entry["max_context_window"] = window
        entries.append(entry)
    return {"models": entries}
