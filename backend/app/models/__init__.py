"""Data model package: SQLModel tables + API schemas.

``from app.models import Setting`` is used by ``app.core.settings_store``; every
table class is re-exported here so a single import registers the whole
``SQLModel.metadata``.
"""

from app.models.schemas import *  # noqa: F401,F403
from app.models.tables import (  # noqa: F401
    ACTIVE_BUILD_STATUSES,
    BUILD_STATUSES,
    TERMINAL_BUILD_STATUSES,
    App,
    Artifact,
    Build,
    BuildLog,
    OriginalApk,
    PatchBundle,
    PatchCatalog,
    PatchSource,
    Profile,
    Setting,
    utcnow,
)

__all__ = [
    # tables
    "App",
    "Artifact",
    "Build",
    "BuildLog",
    "OriginalApk",
    "PatchBundle",
    "PatchCatalog",
    "PatchSource",
    "Profile",
    "Setting",
    "utcnow",
    "BUILD_STATUSES",
    "ACTIVE_BUILD_STATUSES",
    "TERMINAL_BUILD_STATUSES",
]
