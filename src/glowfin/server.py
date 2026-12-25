"""FastAPI application factory.

:func:`create_app` assembles the single-process server described in the architecture: the API
routers under ``/api`` plus, when present, the built React frontend served as static files from
``src/glowfin/static/`` (populated by ``scripts/build.sh``). Heavy models live on a shared
:class:`~glowfin.api.engine.AppState` built once at startup, so requests reuse them.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from fastapi import FastAPI, HTTPException, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from glowfin import __version__
from glowfin.api import ask, code, conversations, drift, explore, repos, settings
from glowfin.api.engine import AppState, build_state
from glowfin.api.security import AccessGuard, is_loopback
from glowfin.config import Config, get_config, refused_token
from glowfin.storage.paths import data_fingerprint

if TYPE_CHECKING:
    from typing import Any

STATIC_DIR = Path(__file__).parent / "static"


def create_app(
    config: Config | None = None,
    state: AppState | None = None,
    bind_host: str | None = None,
) -> FastAPI:
    """Build the Glowfin FastAPI app, optionally with a pre-built :class:`AppState`.

    ``bind_host`` is the address ``glowfin serve`` listens on; a specific non-loopback address
    is accepted as a ``Host`` header in addition to ``localhost`` and ``[server] allowed_hosts``.
    """
    config = config or get_config()
    refused = refused_token(config)
    if refused is not None:
        raise RuntimeError(refused)
    state = state or build_state(config)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        yield
        # Closing: embedding runs in a worker thread that would otherwise keep the process
        # alive until it ends. Stopped runs resume on the next index.
        await state.stop_indexing(timeout=30)

    app = FastAPI(title="Glowfin", version=__version__, lifespan=lifespan)
    app.state.engine = state

    extra_hosts = set(config.server.allowed_hosts)
    if bind_host and not is_loopback(bind_host) and bind_host not in {"0.0.0.0", "::"}:  # noqa: S104
        extra_hosts.add(bind_host)
    # The bundled UI is same-origin and needs no CORS. Only origins the user configured get
    # CORS headers (never a wildcard), so other web pages cannot read API responses.
    if config.server.allowed_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=config.server.allowed_origins,
            allow_credentials=True,
            allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
            allow_headers=["Content-Type", "Authorization", "Accept"],
        )
    token = config.api_token.get_secret_value() if config.api_token else None
    app.add_middleware(
        AccessGuard,
        extra_hosts=frozenset(extra_hosts),
        extra_origins=frozenset(config.server.allowed_origins),
        token=token,
    )

    @app.get("/api/health", tags=["server"])
    async def health() -> dict[str, str]:
        """Who is answering: lets ``glowfin ask`` reuse this server's loaded models."""
        return {
            "name": "Glowfin",
            "version": __version__,
            "data": data_fingerprint(state.data_dir),
        }

    app.include_router(repos.router)
    app.include_router(ask.router)
    app.include_router(drift.router)
    app.include_router(conversations.router)
    app.include_router(code.router)
    app.include_router(explore.router)
    app.include_router(settings.router)

    _mount_frontend(app)
    return app


def _mount_frontend(app: FastAPI) -> None:
    """Serve the built SPA: hashed assets plus an index.html fallback for client-side routes."""
    if not STATIC_DIR.is_dir():

        @app.get("/")
        async def root() -> dict[str, Any]:
            return {"name": "Glowfin", "version": __version__, "ui": "not built"}

        return

    assets = STATIC_DIR / "assets"
    if assets.is_dir():
        app.mount("/assets", StaticFiles(directory=assets), name="assets")
    index_file = STATIC_DIR / "index.html"
    static_root = os.path.realpath(STATIC_DIR)

    @app.get("/{full_path:path}")
    async def spa(full_path: str) -> FileResponse:
        # API routes are registered first and win; everything else is the single-page app.
        if full_path.startswith("api/"):
            raise HTTPException(status.HTTP_404_NOT_FOUND)
        # A request path can hold "../" (sent percent-encoded), so serve only files that are
        # really inside the built app, symlinks resolved.
        candidate = os.path.realpath(os.path.join(static_root, full_path))
        if full_path and candidate.startswith(static_root + os.sep) and os.path.isfile(candidate):
            return FileResponse(candidate)
        return FileResponse(index_file)
