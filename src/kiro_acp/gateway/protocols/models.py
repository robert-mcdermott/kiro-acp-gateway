"""Model listing in OpenAI and Anthropic formats."""

from __future__ import annotations

import re

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from kiro_acp.gateway.backend import GatewayError, KiroBackend
from kiro_acp.gateway.codex import codex_models
from kiro_acp.gateway.protocols.common import now

_WINDOW_RE = re.compile(r"(\d+(?:\.\d+)?)\s*([km])\b[^.]*context", re.I)
DEFAULT_CONTEXT = 200_000
DEFAULT_MAX_OUTPUT = 32_000


def context_window(description: str | None) -> int:
    """Parse "1M context window" / "200K context" from Kiro's model description."""
    match = _WINDOW_RE.search(description or "")
    if not match:
        return DEFAULT_CONTEXT
    value = float(match.group(1))
    return int(value * (1_000_000 if match.group(2).lower() == "m" else 1_000))


def hyphenated(model_id: str) -> str | None:
    """``claude-sonnet-4.6`` -> ``claude-sonnet-4-6`` (None when nothing changes)."""
    alias = re.sub(r"(?<=\d)\.(?=\d)", "-", model_id)
    return alias if alias != model_id else None


def catalogue(backend: KiroBackend, models) -> list[tuple[str, str | None, str | None, object]]:
    """(id, display name, description, source model) rows, including Claude Code friendly aliases."""
    rows = [(m.model_id, m.name, m.description, m) for m in models]
    default = backend.settings.default_model or backend._default_model
    default_model = next((m for m in models if m.model_id == default), None)
    default_desc = default_model.description if default_model else None
    if backend.settings.model_alias_style == "both":
        seen = {m.model_id for m in models}
        for m in models:
            alias = hyphenated(m.model_id)
            if alias and alias not in seen:
                rows.append((alias, m.name, f"Alias of {m.model_id}", m))
                seen.add(alias)
        for alias in ("claude-auto", "auto"):
            if alias not in seen:
                rows.append(
                    (
                        alias,
                        "Kiro default model",
                        f"Alias of the gateway default model ({default}). {default_desc or ''}".strip(),
                        default_model,
                    )
                )
    return rows


def kiro_details(model) -> dict | None:
    """What Kiro advertises about a model beyond its description (v3 engine, kiro-cli 3.x)."""
    if model is None:
        return None
    details: dict = {}
    if model.rate_multiplier is not None:
        details["rate_multiplier"] = model.rate_multiplier
    if model.kiro.get("hasEffort") is not None:
        details["effort_levels"] = model.effort_levels
    if model.default_effort:
        details["default_effort"] = model.default_effort
    if model.is_default:
        details["kiro_default"] = True
    return details or None


def openai_model(model_id: str, description: str | None, created: int, model=None) -> dict:
    # An alias row describes itself ("Alias of X"); its window is the source model's.
    window = context_window(model.description if model is not None else description)
    entry = {
        "id": model_id,
        "object": "model",
        "created": created,
        "owned_by": "kiro",
        "description": description,
        "context_length": window,
        "max_context_length": window,
        "max_completion_tokens": DEFAULT_MAX_OUTPUT,
        "top_provider": {"context_length": window, "max_completion_tokens": DEFAULT_MAX_OUTPUT},
    }
    details = kiro_details(model)
    if details:
        entry["kiro"] = details
    return entry


def anthropic_model(model_id: str, name: str | None, description: str | None, model=None) -> dict:
    return {
        "type": "model",
        "id": model_id,
        "display_name": name or model_id,
        "created_at": "2025-01-01T00:00:00Z",
        "max_input_tokens": context_window(model.description if model is not None else description),
        "max_tokens": DEFAULT_MAX_OUTPUT,
    }


def make_router(backend_dep, auth_dep, *, style: str = "auto") -> APIRouter:
    router = APIRouter(dependencies=[Depends(auth_dep)])

    def anthropic_style(request: Request) -> bool:
        if style == "anthropic":
            return True
        if style == "openai":
            return False
        return "anthropic-version" in request.headers or "x-api-key" in request.headers

    @router.get("/models")
    async def list_models(request: Request, backend: KiroBackend = Depends(backend_dep)):
        models = await backend.models()
        created = now()
        client_version = request.query_params.get("client_version")
        if client_version is not None and backend.settings.codex_catalog and style != "anthropic":
            # Codex CLI asking for its catalogue format (see gateway/codex.py).
            reference = await backend.codex_catalog.reference(client_version or None)
            if reference is not None:
                entries = [
                    {
                        "id": m.model_id,
                        "description": m.description,
                        "context_length": context_window(m.description),
                    }
                    for m in models
                ]
                return JSONResponse(
                    codex_models(entries, reference, tool_mode=backend.settings.codex_tool_mode)
                )
        rows = catalogue(backend, models)
        if anthropic_style(request):
            data = [
                anthropic_model(model_id, name, description, model)
                for model_id, name, description, model in rows
            ]
            return JSONResponse(
                {
                    "data": data,
                    "has_more": False,
                    "first_id": data[0]["id"] if data else None,
                    "last_id": data[-1]["id"] if data else None,
                }
            )
        return JSONResponse(
            {
                "object": "list",
                "data": [
                    openai_model(model_id, description, created, model)
                    for model_id, _, description, model in rows
                ],
            }
        )

    @router.get("/models/{model_id:path}")
    async def get_model(
        model_id: str, request: Request, backend: KiroBackend = Depends(backend_dep)
    ):
        models = {m.model_id: m for m in await backend.models()}
        resolved = await backend.resolve_model(model_id)
        model = models.get(resolved or "")
        if model is None:
            raise GatewayError(
                f"Model {model_id!r} not found",
                status=404,
                error_type="not_found_error",
                code="model_not_found",
            )
        if anthropic_style(request):
            return JSONResponse(
                anthropic_model(model.model_id, model.name, model.description, model)
            )
        return JSONResponse(openai_model(model.model_id, model.description, now(), model))

    return router
