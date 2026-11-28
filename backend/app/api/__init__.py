"""HTTP routers for the PatchForge API (SPEC §8)."""

from fastapi import APIRouter

from app.api import (
    apps,
    builds,
    originals,
    patches,
    profiles,
    repo,
    scheduler,
    settings as settings_api,
    sources,
    static_repo,
)

api_router = APIRouter()
api_router.include_router(sources.router)
api_router.include_router(apps.router)
api_router.include_router(patches.router)
api_router.include_router(profiles.router)
api_router.include_router(builds.router)
api_router.include_router(originals.router)
api_router.include_router(repo.router)
api_router.include_router(scheduler.router)
api_router.include_router(settings_api.router)

# ``/repo/*`` is the unauthenticated F-Droid static tree (Caddy exposes it).
static_router = static_repo.router

routers = (api_router, static_router)

__all__ = ["api_router", "static_router", "routers"]
