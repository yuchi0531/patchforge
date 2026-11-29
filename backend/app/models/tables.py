"""SQLModel tables (SPEC §4).

Ten tables with the exact column names from the SPEC::

    patch_source, patch_bundle, patch_catalog, app, original_apk,
    profile, build, build_log, artifact, setting

JSON-ish values (``*_json``) are stored as TEXT so the schema stays portable.
SQLite has no native JSON type and the API layer parses/dumps them at the
boundary.  Timestamps are timezone-aware UTC (SQLModel 0.0.50 stores them as
``UTCDateTime``) and always generated server-side.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import UniqueConstraint
from sqlmodel import Field, SQLModel


def utcnow() -> datetime:
    """Timezone-aware UTC timestamp (SQLModel 0.0.50 ``UTCDateTime`` requires it)."""
    return datetime.now(timezone.utc)


# --------------------------------------------------------------------- sources
class PatchSource(SQLModel, table=True):
    """A remote patch bundle source (GitHub/GitLab/Codeberg/manifest URL)."""

    __tablename__ = "patch_source"

    id: Optional[int] = Field(default=None, primary_key=True)
    name: str = Field(index=True, max_length=200)
    kind: str = Field(default="github", max_length=32)  # github|gitlab|codeberg|manifest
    repo_url: Optional[str] = Field(default=None, max_length=500)
    manifest_url: Optional[str] = Field(default=None, max_length=1000)
    channel: str = Field(default="stable", max_length=16)  # stable|dev
    enabled: bool = Field(default=True)
    last_version: Optional[str] = Field(default=None, max_length=64)
    last_checked_at: Optional[datetime] = Field(default=None)
    pinned_pubkey: Optional[str] = Field(default=None, max_length=200)
    check_interval_minutes: int = Field(default=360)


class PatchBundle(SQLModel, table=True):
    """A cached ``.mpp`` bundle downloaded from a source manifest."""

    __tablename__ = "patch_bundle"

    id: Optional[int] = Field(default=None, primary_key=True)
    source_id: int = Field(foreign_key="patch_source.id", index=True)
    version: str = Field(max_length=64)
    mpp_path: Optional[str] = Field(default=None, max_length=1000)
    sha256: Optional[str] = Field(default=None, max_length=64)
    created_at: datetime = Field(default_factory=utcnow)


class PatchCatalog(SQLModel, table=True):
    """One patch entry imported from ``patches-list.json``."""

    __tablename__ = "patch_catalog"

    id: Optional[int] = Field(default=None, primary_key=True)
    bundle_id: int = Field(foreign_key="patch_bundle.id", index=True)
    package_name: str = Field(index=True, max_length=255)
    patch_name: str = Field(max_length=300)
    description: Optional[str] = Field(default=None)
    app_display_name: Optional[str] = Field(default=None, max_length=128)
    category: Optional[str] = Field(default=None, max_length=100)
    default_enabled: bool = Field(default=False)
    options_json: str = Field(default="[]")  # options[] schema from patches-list.json
    compatible_versions: Optional[str] = Field(default=None)  # TEXT: newline/CSV list
    apk_file_type: Optional[str] = Field(default=None, max_length=32)  # APK_REQUIRED|APKM


# ------------------------------------------------------------------------ apps
class App(SQLModel, table=True):
    """An app the user wants to keep patched (monitoring target)."""

    __tablename__ = "app"

    id: Optional[int] = Field(default=None, primary_key=True)
    package_name: str = Field(index=True, unique=True, max_length=255)
    display_name: Optional[str] = Field(default=None, max_length=200)
    enabled: bool = Field(default=True)
    required_input_type: str = Field(default="apk", max_length=16)  # apk|apkm|xapk|apks
    acquisition_source: str = Field(default="justapk", max_length=16)  # justapk|manual|apkeep
    supported_versions_json: str = Field(default="[]")
    pinned_cert_sha256: Optional[str] = Field(default=None, max_length=64)
    version_policy: str = Field(default="latest_supported", max_length=32)  # latest_supported|force_latest
    auto_patch: bool = Field(default=True)


class OriginalApk(SQLModel, table=True):
    """A verified upstream APK/APKM (truth comes from the base APK manifest)."""

    __tablename__ = "original_apk"
    __table_args__ = (UniqueConstraint("app_id", "version_code", name="uq_original_app_version"),)

    id: Optional[int] = Field(default=None, primary_key=True)
    app_id: int = Field(foreign_key="app.id", index=True)
    version_code: Optional[int] = Field(default=None, index=True)
    version_name: Optional[str] = Field(default=None, max_length=100)
    path: str = Field(max_length=1000)
    ext: str = Field(default="apk", max_length=16)
    source: str = Field(default="justapk", max_length=32)
    source_url: Optional[str] = Field(default=None, max_length=1000)
    sha256: Optional[str] = Field(default=None, max_length=64)
    cert_sha256: Optional[str] = Field(default=None, max_length=64)
    verified_at: Optional[datetime] = Field(default=None)


# -------------------------------------------------------------------- profiles
class Profile(SQLModel, table=True):
    """Patch selection profile: sources + ``options.json`` + publish policy."""

    __tablename__ = "profile"

    id: Optional[int] = Field(default=None, primary_key=True)
    app_id: int = Field(foreign_key="app.id", index=True)
    name: str = Field(max_length=200)
    enabled_sources_json: str = Field(default="[]")  # JSON array of patch_source ids
    options_path: Optional[str] = Field(default=None, max_length=1000)
    acknowledged_multi_source: bool = Field(default=False)
    force: bool = Field(default=False)
    output_package_id: Optional[str] = Field(default=None, max_length=255)
    auto_apply: bool = Field(default=False)


# ---------------------------------------------------------------------- builds
class Build(SQLModel, table=True):
    """One build attempt; the DB row is the queue entry (single worker)."""

    __tablename__ = "build"

    id: Optional[int] = Field(default=None, primary_key=True)
    profile_id: int = Field(foreign_key="profile.id", index=True)
    trigger: str = Field(default="manual", max_length=16)  # manual|scheduled
    status: str = Field(default="queued", index=True, max_length=16)
    upstream_version_code: Optional[int] = Field(default=None)
    bundle_versions_json: str = Field(default="{}")
    input_sha256: Optional[str] = Field(default=None, max_length=64)
    output_sha256: Optional[str] = Field(default=None, max_length=64)
    pid: Optional[int] = Field(default=None)
    exit_code: Optional[int] = Field(default=None)
    started_at: Optional[datetime] = Field(default=None)
    finished_at: Optional[datetime] = Field(default=None)
    error: Optional[str] = Field(default=None)


class BuildLog(SQLModel, table=True):
    """Summarised log lines in the DB; the full text lives in data/builds/<id>/."""

    __tablename__ = "build_log"

    id: Optional[int] = Field(default=None, primary_key=True)
    build_id: int = Field(foreign_key="build.id", index=True)
    step: str = Field(default="build", max_length=64)
    level: str = Field(default="info", max_length=16)  # info|warn|error
    message: str = Field(default="")
    created_at: datetime = Field(default_factory=utcnow)


class Artifact(SQLModel, table=True):
    """A patched, signed APK that has been published to the F-Droid repo."""

    __tablename__ = "artifact"

    id: Optional[int] = Field(default=None, primary_key=True)
    build_id: int = Field(foreign_key="build.id", index=True)
    apk_path: str = Field(max_length=1000)
    version_name: Optional[str] = Field(default=None, max_length=100)
    version_code: Optional[int] = Field(default=None)
    signer_sha256: Optional[str] = Field(default=None, max_length=64)
    size: Optional[int] = Field(default=None)
    published: bool = Field(default=False)


# --------------------------------------------------------------------- setting
class Setting(SQLModel, table=True):
    """Key/value runtime overrides (repo identity, scheduler state, intervals)."""

    __tablename__ = "setting"

    key: str = Field(primary_key=True, max_length=200)
    value_json: str = Field(default="null")


BUILD_STATUSES = frozenset(
    {
        "queued",
        "running",
        "fetching",
        "patching",
        "publishing",
        "published",
        "failed",
        "canceled",
    }
)
"""Valid ``build.status`` values (SPEC §4)."""

ACTIVE_BUILD_STATUSES = frozenset({"queued", "running", "fetching", "patching", "publishing"})
"""Statuses a build can be cancelled from."""

TERMINAL_BUILD_STATUSES = frozenset({"published", "failed", "canceled"})
"""Statuses that end the build lifecycle."""
