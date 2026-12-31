"""FastAPI application factory."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse

from kiro_acp import __version__
from kiro_acp.acp.errors import ACPError
from kiro_acp.gateway.backend import GatewayError, KiroBackend
from kiro_acp.gateway.config import Settings
from kiro_acp.gateway.history import DEFAULT_WINDOW
from kiro_acp.gateway.protocols import (
    anthropic,
    models,
    openai_chat,
    openai_completions,
    openai_responses,
)
from kiro_acp.gateway.ratelimit import RateLimiter
from kiro_acp.gateway.relay import ClientGone

LOG = logging.getLogger("kiro_acp.gateway")


def create_app(settings: Settings | None = None, *, backend: KiroBackend | None = None) -> FastAPI:
    settings = settings or Settings()
    backend = backend or KiroBackend(settings)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        import os

        if not os.path.isdir(settings.workspace):
            raise RuntimeError(f"KIRO_GATEWAY_WORKSPACE is not a directory: {settings.workspace}")
        LOG.info(
            "kiro-gateway %s: engine=%s workspace=%s permissions=%s session_mode=%s tool_mode=%s",
            __version__,
            settings.engine,
            settings.workspace,
            settings.permissions,
            settings.session_mode,
            settings.tool_mode,
        )
        if not settings.accepted_keys():
            LOG.warning(
                "No KIRO_GATEWAY_API_KEY configured; the API is unauthenticated (bind to localhost only)"
            )
        await backend.start()
        try:
            yield
        finally:
            await backend.stop()

    app = FastAPI(
        title="Kiro ACP Gateway",
        version=__version__,
        lifespan=lifespan,
        docs_url="/docs",
        redoc_url=None,
    )
    app.state.settings = settings
    app.state.backend = backend
    if settings.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=settings.cors_origins,
            allow_methods=["*"],
            allow_headers=["*"],
        )

    def get_backend() -> KiroBackend:
        return backend

    limiter = RateLimiter(settings.rate_limit_rpm)

    def throttle(request: Request, key: str | None) -> None:
        if not limiter.enabled:
            return
        client = request.client.host if request.client else "unknown"
        wait = limiter.acquire(key or client)
        if wait > 0:
            raise GatewayError(
                "Rate limit exceeded for this API key",
                status=429,
                error_type="rate_limit_error",
                code="rate_limited",
                retry_after=max(1, int(wait + 0.999)),
            )

    async def authorize(request: Request) -> None:
        keys = settings.accepted_keys()
        if not keys:
            throttle(request, None)
            return
        supplied = None
        auth = request.headers.get("authorization", "")
        if auth.lower().startswith("bearer "):
            supplied = auth[7:].strip()
        supplied = supplied or request.headers.get("x-api-key")
        if supplied not in keys:
            if supplied and supplied.startswith("sk-ant-oat"):
                LOG.warning(
                    "401 on %s: the client sent a Claude account OAuth token instead of the gateway key. "
                    "Claude Code prefers its login over ANTHROPIC_API_KEY; set "
                    "ANTHROPIC_AUTH_TOKEN=<gateway key> or run `claude /logout` (see README, Troubleshooting).",
                    request.url.path,
                )
            elif supplied:
                LOG.warning(
                    "401 on %s: credential does not match KIRO_GATEWAY_API_KEY", request.url.path
                )
            else:
                LOG.warning("401 on %s: no Authorization or x-api-key header", request.url.path)
            anthropic_client = (
                "anthropic-version" in request.headers or "x-api-key" in request.headers
            )
            raise (
                GatewayError(
                    "Invalid API key",
                    status=401,
                    error_type="authentication_error",
                    code="invalid_api_key",
                )
                if not anthropic_client
                else GatewayError(
                    "invalid x-api-key", status=401, error_type="authentication_error"
                )
            )
        throttle(request, supplied)

    openai_routers = [
        openai_chat.make_router(get_backend, authorize),
        openai_completions.make_router(get_backend, authorize),
        openai_responses.make_router(get_backend, authorize),
    ]
    anthropic_router = anthropic.make_router(get_backend, authorize)
    for prefix in ("/v1", "/openai/v1"):
        for router in openai_routers:
            app.include_router(router, prefix=prefix)
    for prefix in ("/v1", "/anthropic/v1"):
        app.include_router(anthropic_router, prefix=prefix)
    app.include_router(models.make_router(get_backend, authorize), prefix="/v1")
    app.include_router(
        models.make_router(get_backend, authorize, style="openai"), prefix="/openai/v1"
    )
    app.include_router(
        models.make_router(get_backend, authorize, style="anthropic"), prefix="/anthropic/v1"
    )

    @app.get("/health")
    async def health():
        return backend.health()

    if settings.audit_records > 0:

        @app.get("/v1/kiro/sessions", dependencies=[Depends(authorize)])
        async def audit_sessions():
            return {"object": "list", "data": backend.audit.sessions()}

        @app.get("/v1/kiro/sessions/{session_id}/audit", dependencies=[Depends(authorize)])
        async def audit_session(session_id: str):
            data = backend.audit.session(session_id)
            if data is None:
                raise GatewayError(
                    "No audit records for that session",
                    status=404,
                    error_type="not_found_error",
                    code="session_not_found",
                )
            return data

    if settings.dashboard:
        page = (Path(__file__).parent / "static" / "dashboard.html").read_text(encoding="utf-8")

        @app.get("/dashboard", include_in_schema=False)
        async def dashboard():
            return HTMLResponse(page)

    @app.get("/v1/kiro/stats", dependencies=[Depends(authorize)])
    async def stats(window: int = DEFAULT_WINDOW):
        return backend.stats(window)

    if settings.metrics:

        @app.get("/metrics", dependencies=[Depends(authorize)])
        async def metrics():
            return PlainTextResponse(
                backend.render_metrics(), media_type="text/plain; version=0.0.4; charset=utf-8"
            )

    @app.api_route("/api/hello", methods=["GET", "HEAD"])
    async def api_hello():
        # Claude Code probes this path to check connectivity.
        return {"ok": True}

    for unsupported in (
        "/v1/embeddings",
        "/v1/audio/{rest:path}",
        "/v1/images/{rest:path}",
        "/v1/files",
        "/v1/files/{rest:path}",
        "/v1/batches",
        "/v1/batches/{rest:path}",
        "/v1/fine_tuning/{rest:path}",
        "/v1/moderations",
    ):

        async def not_implemented(request: Request, rest: str = ""):
            raise GatewayError(
                f"{request.url.path} is not supported: this gateway only relays chat, responses, completions, and messages to Kiro",
                status=501,
                error_type="not_supported_error",
                code="not_implemented",
            )

        app.add_api_route(unsupported, not_implemented, methods=["GET", "POST", "DELETE"])

    @app.get("/")
    async def index():
        return {
            "name": "kiro-acp-gateway",
            "version": __version__,
            "endpoints": [
                "/v1/chat/completions",
                "/v1/completions",
                "/v1/responses",
                "/v1/messages",
                "/v1/messages/count_tokens",
                "/v1/models",
                "/v1/kiro/stats",
                "/dashboard",
                "/health",
            ],
        }

    def wants_anthropic(request: Request) -> bool:
        return (
            request.url.path.startswith("/anthropic")
            or "/messages" in request.url.path
            or "anthropic-version" in request.headers
        )

    def error_body(request: Request, message: str, error_type: str, code: str | None) -> dict:
        if wants_anthropic(request):
            return {"type": "error", "error": {"type": error_type, "message": message}}
        return {"error": {"message": message, "type": error_type, "param": None, "code": code}}

    @app.exception_handler(GatewayError)
    async def gateway_error(request: Request, error: GatewayError):
        backend.record_failure(error, where=request.url.path)
        if error.status >= 500:
            LOG.error(
                "%s %s -> %s: %s", request.method, request.url.path, error.status, error.message
            )
        headers: dict[str, str] = {}
        if error.status == 401:
            headers["WWW-Authenticate"] = "Bearer"
        if error.retry_after:
            headers["Retry-After"] = str(error.retry_after)
        return JSONResponse(
            error_body(request, error.message, error.error_type, error.code),
            status_code=error.status,
            headers=headers or None,
        )

    @app.exception_handler(ClientGone)
    async def client_gone(request: Request, error: ClientGone):
        LOG.info("%s %s: client disconnected; turn stopped", request.method, request.url.path)
        return PlainTextResponse("client disconnected", status_code=499)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, error: RequestValidationError):
        return JSONResponse(
            error_body(request, str(error), "invalid_request_error", "validation_error"),
            status_code=422,
        )

    @app.exception_handler(ACPError)
    async def acp_error(request: Request, error: ACPError):
        # Kiro could not be started or answered with an error outside a turn (for example
        # the model catalogue probe on a machine where kiro-cli is not logged in).
        return await gateway_error(request, GatewayError.from_kiro(str(error)))

    @app.exception_handler(Exception)
    async def unhandled(request: Request, error: Exception):
        LOG.exception("Unhandled error on %s %s", request.method, request.url.path)
        return JSONResponse(
            error_body(request, f"Internal error: {error}", "api_error", "internal_error"),
            status_code=500,
        )

    return app
