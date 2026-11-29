"""PatchForge API application (SPEC §3, §8, §9).

Mount order matters:

1. ``/api/*`` routers (open — the LAN-only deployment has **no authentication**),
2. ``/repo/*`` custom static handler (public, no SPA fallback, Range/HEAD/ETag),
3. the built frontend (``frontend/dist``) as low-priority routes when present,
   so a deep link such as ``/builds/12`` falls back to ``index.html`` while
   ``/repo/index-v1.json`` never does.
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from datetime import datetime, timezone

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app import __version__
from app.api import api_router, static_router
from app.core.config import Settings, get_settings
from app.core.db import init_db
from app.core.bridge import async_call
from app.core.security import SecurityHeadersMiddleware
from app.models.schemas import HealthResponse

logger = logging.getLogger("patchforge")


def configure_logging(level: str = "INFO") -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
    )


def mount_frontend(app: FastAPI, settings: Settings) -> bool:
    """Serve ``frontend/dist`` when it exists.

    ``app.frontend`` handles ``/`` and real files; the explicit catch-all below
    adds SPA deep links (``/builds/12`` -> ``index.html``).  ``/repo/*`` is
    registered earlier, so the F-Droid tree never falls back to HTML.
    """
    dist = settings.frontend_dist
    if not settings.frontend_enabled or not dist.is_dir():
        logger.info("frontend build not found at %s; API-only mode", dist)
        return False
    try:
        app.frontend("/", directory=str(dist), fallback="index.html", check_dir=False)
    except Exception:  # pragma: no cover - very old FastAPI or odd builds
        from starlette.staticfiles import StaticFiles

        app.mount("/", StaticFiles(directory=str(dist), html=True), name="frontend")
        logger.info("serving frontend from %s (StaticFiles fallback)", dist)
        return True

    root = dist.resolve()
    index_file = root / "index.html"

    @app.get("/{full_path:path}", include_in_schema=False)
    def spa_fallback(full_path: str):
        from fastapi import HTTPException
        from fastapi.responses import FileResponse

        if full_path in {"api", "repo"} or full_path.startswith(("api/", "repo/")):
            raise HTTPException(status_code=404, detail="Not Found")
        candidate = (root / full_path).resolve() if full_path else root
        if full_path and candidate.is_file() and candidate.is_relative_to(root):
            return FileResponse(candidate)
        if index_file.is_file():
            return FileResponse(
                index_file, headers={"Cache-Control": "no-cache, must-revalidate"}
            )
        raise HTTPException(status_code=404, detail="Not Found")

    logger.info("serving frontend from %s (SPA fallback on)", dist)
    return True


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging()
    settings.ensure_dirs()
    init_db()

    async def _ensure_app_keystore(_settings: Settings) -> None:
        """Best-effort first-run keystore generation (services layer owns the logic).

        Startup must never fail because ``keytool`` is missing or the services
        layer is not connected yet: log and continue.
        """
        result = await async_call(
            [
                "app.services.patcher.ensure_app_keystore",
                "app.services.patcher.ensure_keystore",
                "app.services.keystore.ensure_app_keystore",
            ],
            _settings,
        )
        if result.ok:
            logger.info("app signing keystore ensured (%s)", result.target)
        elif result.available:
            logger.warning("app keystore generation failed: %s", result.error)
        else:
            logger.info("app keystore helper unavailable; skipping startup generation")

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        settings.ensure_dirs()
        init_db()
        try:
            await _ensure_app_keystore(settings)
        except Exception:  # noqa: BLE001 - never block startup
            logger.warning("app keystore startup hook failed", exc_info=True)
        logger.info("%s %s ready (data=%s)", settings.app_name, settings.app_version, settings.data_dir)
        yield

    app = FastAPI(
        title=settings.api_title,
        version=settings.app_version,
        lifespan=lifespan,
        docs_url="/api/docs",
        redoc_url=None,
        openapi_url="/api/openapi.json",
        swagger_ui_parameters={"persistAuthorization": False},
    )

    # No authentication middleware: every /api route is open on the LAN.
    # Only baseline browser hardening headers are applied.
    app.add_middleware(SecurityHeadersMiddleware)
    if settings.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=settings.cors_origins,
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
        )

    app.include_router(api_router)
    app.include_router(static_router)

    @app.get("/api/health", response_model=HealthResponse, tags=["meta"])
    def health() -> HealthResponse:
        from sqlmodel import Session, text

        from app.core.db import get_engine

        try:
            with Session(get_engine()) as session:
                session.exec(text("SELECT 1"))  # type: ignore[call-overload]
            database = "ok"
        except Exception as exc:  # noqa: BLE001 - health must never raise
            database = f"error: {type(exc).__name__}"
        return HealthResponse(
            status="ok" if database == "ok" else "degraded",
            app=settings.app_name,
            version=settings.app_version,
            database=database,
            time=datetime.now(timezone.utc),
        )

    @app.api_route(
        "/api/{full_path:path}",
        methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"],
        include_in_schema=False,
    )
    def api_not_found(full_path: str):
        """Unknown ``/api`` paths always answer 404 JSON (never the SPA shell)."""
        from fastapi import HTTPException

        raise HTTPException(status_code=404, detail="Not Found")

    mount_frontend(app, settings)
    app.state.settings = settings
    return app


app = create_app()

__all__ = ["app", "create_app", "mount_frontend", "__version__"]
