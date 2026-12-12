"""Application factory."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from claude_relay import __version__
from claude_relay.auth import require_owner, require_principal
from claude_relay.config import NON_OWNER_DEFAULT_WARNING, Settings
from claude_relay.errors import RelayError
from claude_relay.routes import agents, health, mcp, messages, records, spawn, sync, transcript
from claude_relay.services import build_services
from claude_relay.spawn import SKIP_PERMISSIONS
from claude_relay.storage.fsio import ensure_dir
from claude_relay.timeutil import Clock, utc_now

logger = logging.getLogger(__name__)

_BODY_METHODS = frozenset({"POST", "PUT", "PATCH"})

# Routers by the dependency that guards them. `create_app` checks this table
# against each router, so a route cannot be added without a declared scope.
PROTECTED_ROUTERS = (
    (messages.router, require_principal),
    (mcp.router, require_principal),
    (agents.router, require_principal),
    (transcript.router, require_owner),
    (records.router, require_owner),
    (spawn.router, require_owner),
    (sync.router, require_owner),
)


class BodyLimitMiddleware:
    """Reject request bodies that are too large before reading them.

    A body-carrying request must declare ``Content-Length`` (411 otherwise)
    and the declared length must not exceed the limit (413). The HTTP server
    enforces that the body matches the declared length.
    """

    def __init__(self, app: ASGIApp, max_bytes: int) -> None:
        self._app = app
        self._max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["method"] in _BODY_METHODS:
            declared = dict(scope["headers"]).get(b"content-length")
            if declared is None or not declared.isdigit():
                response = JSONResponse({"detail": "Content-Length is required"}, status_code=411)
                await response(scope, receive, send)
                return
            if int(declared) > self._max_bytes:
                response = JSONResponse(
                    {"detail": f"request body exceeds {self._max_bytes} bytes"}, status_code=413
                )
                await response(scope, receive, send)
                return
        await self._app(scope, receive, send)


def create_app(
    settings: Settings,
    *,
    clock: Clock = utc_now,
    spawn_env: Mapping[str, str] | None = None,
    memory_transport: httpx.AsyncBaseTransport | None = None,
) -> FastAPI:
    """Build the ASGI application for ``settings``."""
    services = build_services(
        settings, clock=clock, spawn_env=spawn_env, memory_transport=memory_transport
    )
    ensure_dir(settings.data_dir)
    if not settings.compartments.default_is_owner:
        logger.warning(NON_OWNER_DEFAULT_WARNING, settings.compartments.default)
    if services.spawns.enabled and services.spawns.permission_mode == SKIP_PERMISSIONS:
        logger.warning(
            "RELAY_SPAWN_SKIP_PERMISSIONS is set: spawned agents run with "
            "--dangerously-skip-permissions and can do anything this account can"
        )

    if services.sync is not None:
        # Opens (or creates) the clone and tries one sync. An unreachable
        # remote is not an error here; a clone of some other remote is.
        services.sync.start()

    async def sync_forever(interval: int) -> None:
        while services.sync is not None:
            await asyncio.sleep(interval)
            await asyncio.to_thread(services.sync.sync)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        timer = (
            asyncio.create_task(sync_forever(settings.sync.interval_seconds))
            if settings.sync is not None
            else None
        )
        yield
        if timer is not None:
            timer.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await timer
        await services.spawns.shutdown()

    # The interactive docs and the OpenAPI document are routes too, and they
    # would be reachable without a token; they are switched off.
    app = FastAPI(
        title="claude-relay",
        version=__version__,
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.services = services
    app.add_middleware(BodyLimitMiddleware, max_bytes=settings.max_body_bytes)

    @app.exception_handler(RelayError)
    async def relay_error_handler(_: Request, exc: RelayError) -> JSONResponse:
        return JSONResponse({"detail": exc.message}, status_code=exc.status_code)

    app.include_router(health.router)
    for router, guard in PROTECTED_ROUTERS:
        if not any(dependency.dependency is guard for dependency in router.dependencies):
            raise RuntimeError(f"router {router.tags} is not guarded by {guard.__name__}")
        app.include_router(router)
    return app
