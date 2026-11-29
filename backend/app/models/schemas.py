"""API schemas (Pydantic v2).

Table rows keep JSON blobs as TEXT (``*_json``); the ``from_row`` converters
parse them into real lists/dicts so the HTTP contract stays clean.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

HEX64 = re.compile(r"^[0-9a-f]{64}$")
PACKAGE_NAME = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.\-]{0,253}$")

SourceKind = Literal["github", "gitlab", "codeberg", "manifest"]
SourceChannel = Literal["stable", "dev"]
AcquisitionSource = Literal["justapk", "manual", "apkeep"]
InputType = Literal["apk", "apkm", "xapk", "apks"]
VersionPolicy = Literal["latest_supported", "force_latest"]
BuildTrigger = Literal["manual", "scheduled"]
BuildStatus = Literal[
    "queued", "running", "fetching", "patching", "publishing", "published", "failed", "canceled"
]


# ------------------------------------------------------------------- helpers
def loads(raw: Any, default: Any) -> Any:
    """Parse a TEXT JSON column defensively."""
    if raw is None:
        return default
    if isinstance(raw, (list, dict, int, float, bool)):
        return raw
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default


def loads_list(raw: Any) -> list:
    value = loads(raw, [])
    return value if isinstance(value, list) else []


def loads_dict(raw: Any) -> dict:
    value = loads(raw, {})
    return value if isinstance(value, dict) else {}


def versions_from(raw: Any) -> list[str]:
    """``compatible_versions`` may be a JSON array, CSV or newline list."""
    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        return [str(item) for item in raw]
    text = str(raw).strip()
    if not text:
        return []
    if text.startswith("["):
        parsed = loads_list(text)
        return [str(item) for item in parsed]
    parts = re.split(r"[,\n]", text)
    return [part.strip() for part in parts if part.strip()]


def dump_json(value: Any, default: str = "[]") -> str:
    """Serialize a Python value for a TEXT JSON column."""
    if value is None:
        return default
    return json.dumps(value, separators=(",", ":"), sort_keys=False)


def normalize_hex64(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip().lower().replace(":", "")
    if not cleaned:
        return None
    if not HEX64.match(cleaned):
        raise ValueError("expected a 64-hex SHA-256 digest")
    return cleaned


def dedupe(values: Iterable[int]) -> list[int]:
    seen: list[int] = []
    for value in values:
        if value not in seen:
            seen.append(value)
    return seen


class BaseSchema(BaseModel):
    model_config = ConfigDict(from_attributes=True, populate_by_name=True)


# ------------------------------------------------------------------- common
class MessageResponse(BaseSchema):
    ok: bool = True
    message: str | None = None


# ------------------------------------------------------------------ sources
class PatchSourceBase(BaseSchema):
    name: str = Field(min_length=1, max_length=200)
    kind: SourceKind = "github"
    repo_url: str | None = Field(default=None, max_length=500)
    manifest_url: str | None = Field(default=None, max_length=1000)
    channel: SourceChannel = "stable"
    enabled: bool = True
    check_interval_minutes: int = Field(default=360, ge=5, le=10080)


class PatchSourceCreate(PatchSourceBase):
    pinned_pubkey: str | None = Field(default=None, max_length=200)


class PatchSourceUpdate(BaseSchema):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    kind: SourceKind | None = None
    repo_url: str | None = Field(default=None, max_length=500)
    manifest_url: str | None = Field(default=None, max_length=1000)
    channel: SourceChannel | None = None
    enabled: bool | None = None
    check_interval_minutes: int | None = Field(default=None, ge=5, le=10080)
    pinned_pubkey: str | None = Field(default=None, max_length=200)


class PatchSourceRead(PatchSourceBase):
    id: int
    last_version: str | None = None
    last_checked_at: datetime | None = None
    pinned_pubkey: str | None = None

    @classmethod
    def from_row(cls, row: Any) -> "PatchSourceRead":
        return cls(
            id=row.id,
            name=row.name,
            kind=row.kind,
            repo_url=row.repo_url,
            manifest_url=row.manifest_url,
            channel=row.channel,
            enabled=bool(row.enabled),
            check_interval_minutes=row.check_interval_minutes,
            pinned_pubkey=row.pinned_pubkey,
            last_version=row.last_version,
            last_checked_at=row.last_checked_at,
        )


class PatchBundleRead(BaseSchema):
    id: int
    source_id: int
    version: str
    mpp_path: str | None = None
    sha256: str | None = None
    created_at: datetime | None = None

    @classmethod
    def from_row(cls, row: Any) -> "PatchBundleRead":
        return cls(
            id=row.id,
            source_id=row.source_id,
            version=row.version,
            mpp_path=row.mpp_path,
            sha256=row.sha256,
            created_at=row.created_at,
        )


class PatchRead(BaseSchema):
    """One catalogue patch, shaped for the source-grouped contract."""

    name: str
    description: str | None = None
    category: str | None = None
    default: bool = False
    package_name: str
    apk_file_type: str | None = None
    app_display_name: str | None = None
    options: list[dict] = Field(default_factory=list)
    compatible_versions: list[str] = Field(default_factory=list)
    targets: list[dict] = Field(default_factory=list)
    catalog_id: int | None = None
    bundle_id: int | None = None
    source_id: int | None = None

    @classmethod
    def from_row(cls, row: Any) -> "PatchRead":
        options = loads_list(row.options_json)
        versions = versions_from(row.compatible_versions)
        # Only the version list is persisted (SPEC §4); expose it as targets for
        # the UI without inventing per-version metadata we do not store.
        targets: list[dict] = [{"version": version} for version in versions]
        return cls(
            name=row.patch_name,
            description=row.description,
            default=bool(row.default_enabled),
            category=row.category,
            app_display_name=row.app_display_name,
            package_name=row.package_name,
            apk_file_type=row.apk_file_type,
            options=[opt for opt in options if isinstance(opt, dict)],
            compatible_versions=versions,
            targets=targets,
            catalog_id=row.id,
            bundle_id=row.bundle_id,
        )


class PatchSourceGroup(BaseSchema):
    source_id: int
    source_name: str
    bundle_id: int | None = None
    bundle_version: str | None = None
    patches: list[PatchRead] = Field(default_factory=list)


class PatchCatalogResponse(BaseSchema):
    sources: list[PatchSourceGroup] = Field(default_factory=list)


class SourceRefreshResult(BaseSchema):
    source_id: int
    status: str
    service_available: bool = False
    message: str | None = None
    checked_at: datetime | None = None
    version: str | None = None
    catalog_count: int | None = None
    detail: str | None = None


# --------------------------------------------------------------------- apps
class AppBase(BaseSchema):
    package_name: str = Field(min_length=3, max_length=255)
    display_name: str | None = Field(default=None, max_length=200)
    enabled: bool = True
    required_input_type: InputType = "apk"
    acquisition_source: AcquisitionSource = "justapk"
    supported_versions: list[str] = Field(default_factory=list)
    pinned_cert_sha256: str | None = None
    version_policy: VersionPolicy = "latest_supported"
    auto_patch: bool = True

    @field_validator("package_name")
    @classmethod
    def _package_name(cls, value: str) -> str:
        if not PACKAGE_NAME.match(value):
            raise ValueError("invalid Android package name")
        return value

    @field_validator("pinned_cert_sha256")
    @classmethod
    def _pin(cls, value: str | None) -> str | None:
        return normalize_hex64(value)

    @field_validator("required_input_type", mode="before")
    @classmethod
    def _input_type(cls, value: Any) -> Any:
        if isinstance(value, str):
            lowered = value.strip().lower()
            if lowered in {"apk", "apkm", "xapk", "apks"}:
                return lowered
        return value

    @field_validator("supported_versions", mode="before")
    @classmethod
    def _versions(cls, value: Any) -> list[str]:
        return versions_from(value)

    @model_validator(mode="before")
    @classmethod
    def _alias_versions_json(cls, data: Any) -> Any:
        if isinstance(data, dict):
            raw = data.get("supported_versions_json")
            payload = dict(data)
            payload.pop("supported_versions_json", None)
            if raw is not None and payload.get("supported_versions") in (None, []):
                payload["supported_versions"] = versions_from(raw)
            return payload
        return data



class AppCreate(AppBase):
    pass


class AppUpdate(BaseSchema):
    package_name: str | None = Field(default=None, min_length=3, max_length=255)
    display_name: str | None = Field(default=None, max_length=200)
    enabled: bool | None = None
    required_input_type: InputType | None = None
    acquisition_source: AcquisitionSource | None = None
    supported_versions: list[str] | None = None
    pinned_cert_sha256: str | None = None
    version_policy: VersionPolicy | None = None
    auto_patch: bool | None = None

    @field_validator("package_name")
    @classmethod
    def _package_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not PACKAGE_NAME.match(value):
            raise ValueError("invalid Android package name")
        return value

    @field_validator("pinned_cert_sha256")
    @classmethod
    def _pin(cls, value: str | None) -> str | None:
        return normalize_hex64(value)

    @field_validator("required_input_type", mode="before")
    @classmethod
    def _input_type(cls, value: Any) -> Any:
        if isinstance(value, str):
            lowered = value.strip().lower()
            if lowered in {"apk", "apkm", "xapk", "apks"}:
                return lowered
        return value

    @field_validator("supported_versions", mode="before")
    @classmethod
    def _versions(cls, value: Any) -> list[str] | None:
        if value is None:
            return None
        return versions_from(value)

    @model_validator(mode="before")
    @classmethod
    def _alias_versions_json(cls, data: Any) -> Any:
        if isinstance(data, dict):
            raw = data.get("supported_versions_json")
            payload = dict(data)
            payload.pop("supported_versions_json", None)
            if raw is not None and payload.get("supported_versions") in (None, []):
                payload["supported_versions"] = versions_from(raw)
            return payload
        return data


class ResolvedVersion(BaseSchema):
    version: str
    name: str | None = None
    version_code: int | None = None
    experimental: bool = False


class ResolveVersionsResponse(BaseSchema):
    app_id: int | None = None
    package_name: str | None = None
    service_available: bool = False
    versions: list[ResolvedVersion] = Field(default_factory=list)
    detail: str | None = None


class AppRead(BaseSchema):
    id: int
    package_name: str
    display_name: str | None = None
    enabled: bool
    required_input_type: str
    acquisition_source: str
    supported_versions: list[str] = Field(default_factory=list)
    supported_versions_json: list[str] = Field(default_factory=list)
    pinned_cert_sha256: str | None = None
    version_policy: str
    auto_patch: bool
    profile_count: int = 0
    default_profile_id: int | None = None

    @classmethod
    def from_row(
        cls,
        row: Any,
        profile_count: int = 0,
        default_profile_id: int | None = None,
    ) -> "AppRead":
        versions = [str(v) for v in loads_list(row.supported_versions_json)]
        return cls(
            id=row.id,
            package_name=row.package_name,
            display_name=row.display_name,
            enabled=bool(row.enabled),
            required_input_type=str(row.required_input_type).upper(),
            acquisition_source=row.acquisition_source,
            supported_versions=versions,
            supported_versions_json=versions,
            pinned_cert_sha256=row.pinned_cert_sha256,
            version_policy=row.version_policy,
            auto_patch=bool(row.auto_patch),
            profile_count=profile_count,
            default_profile_id=default_profile_id,
        )


class AppCatalogSourceEntry(BaseSchema):
    source_id: int
    source_name: str
    bundle_version: str
    patch_count: int


class AppCatalogEntry(BaseSchema):
    package_name: str
    display_name: str
    required_input_type: str  # "APK" | "APKM"
    patch_count: int
    sources: list[AppCatalogSourceEntry] = Field(default_factory=list)
    supported_versions: list[str] = Field(default_factory=list)
    registered: bool = False
    app_id: int | None = None


class AppCatalogResponse(BaseSchema):
    apps: list[AppCatalogEntry] = Field(default_factory=list)
    count: int = 0


class OriginalApkRead(BaseSchema):
    id: int
    app_id: int
    version_code: int | None = None
    version_name: str | None = None
    path: str
    ext: str
    source: str
    source_url: str | None = None
    sha256: str | None = None
    cert_sha256: str | None = None
    verified_at: datetime | None = None
    verified: bool = False
    package_name: str | None = None

    @classmethod
    def from_row(cls, row: Any, package_name: str | None = None) -> "OriginalApkRead":
        return cls(
            id=row.id,
            app_id=row.app_id,
            version_code=row.version_code,
            version_name=row.version_name,
            path=row.path,
            ext=row.ext,
            source=row.source,
            source_url=row.source_url,
            sha256=row.sha256,
            cert_sha256=row.cert_sha256,
            verified_at=row.verified_at,
            verified=row.verified_at is not None and row.version_code is not None,
            package_name=package_name,
        )


class OriginalUploadResponse(OriginalApkRead):
    """Flat upload response: the stored original plus verification hints."""

    ok: bool = True
    original: OriginalApkRead | None = None
    newly_created: bool = True
    supported: bool | None = None
    warnings: list[str] = Field(default_factory=list)


# ----------------------------------------------------------------- profiles
class ProfileBase(BaseSchema):
    name: str = Field(min_length=1, max_length=200)
    enabled_sources: list[int] = Field(default_factory=list)
    acknowledged_multi_source: bool = False
    force: bool = False
    output_package_id: str | None = Field(default=None, max_length=255)
    auto_apply: bool = False

    @field_validator("enabled_sources", mode="before")
    @classmethod
    def _sources(cls, value: Any) -> list[int]:
        if value is None:
            return []
        return dedupe(int(item) for item in value)

    @field_validator("output_package_id")
    @classmethod
    def _output_id(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        if not PACKAGE_NAME.match(value):
            raise ValueError("invalid output package id")
        return value


class ProfileCreate(ProfileBase):
    app_id: int


class ProfileUpdate(BaseSchema):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    enabled_sources: list[int] | None = None
    acknowledged_multi_source: bool | None = None
    force: bool | None = None
    output_package_id: str | None = Field(default=None, max_length=255)
    auto_apply: bool | None = None

    @field_validator("enabled_sources", mode="before")
    @classmethod
    def _sources(cls, value: Any) -> list[int] | None:
        if value is None:
            return None
        return dedupe(int(item) for item in value)

    @field_validator("output_package_id")
    @classmethod
    def _output_id(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        if not PACKAGE_NAME.match(value):
            raise ValueError("invalid output package id")
        return value


class ProfileRead(BaseSchema):
    id: int
    app_id: int
    name: str
    enabled_sources: list[int] = Field(default_factory=list)
    options_path: str | None = None
    options_initialized: bool = False
    acknowledged_multi_source: bool = False
    force: bool = False
    output_package_id: str | None = None
    auto_apply: bool = False
    multi_source: bool = False
    package_name: str | None = None
    app_package: str | None = None
    app_display_name: str | None = None
    enabled_sources_json: list[int] = Field(default_factory=list)

    @classmethod
    def from_row(
        cls,
        row: Any,
        package_name: str | None = None,
        display_name: str | None = None,
    ) -> "ProfileRead":
        sources = [int(item) for item in loads_list(row.enabled_sources_json)]
        options_initialized = bool(row.options_path and Path(row.options_path).is_file())
        return cls(
            id=row.id,
            app_id=row.app_id,
            name=row.name,
            enabled_sources=sources,
            options_path=row.options_path,
            options_initialized=options_initialized,
            acknowledged_multi_source=bool(row.acknowledged_multi_source),
            force=bool(row.force),
            output_package_id=row.output_package_id,
            auto_apply=bool(row.auto_apply),
            multi_source=len(sources) > 1,
            package_name=package_name,
            app_package=package_name,
            app_display_name=display_name,
            enabled_sources_json=sources,
        )


class BuildCreate(BaseSchema):
    profile_id: int
    trigger: BuildTrigger = "manual"
    force: bool | None = None


class BuildAccepted(BaseSchema):
    ok: bool = True
    build_id: int
    profile_id: int
    status: str = "queued"
    trigger: str = "manual"
    queued: bool = True


class BuildRead(BaseSchema):
    id: int
    profile_id: int
    trigger: str
    status: str
    upstream_version_code: int | None = None
    bundle_versions: dict[str, str] = Field(default_factory=dict)
    input_sha256: str | None = None
    output_sha256: str | None = None
    pid: int | None = None
    exit_code: int | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    error: str | None = None
    app_id: int | None = None
    package_name: str | None = None
    app_package: str | None = None
    profile_name: str | None = None
    upstream_version_name: str | None = None
    bundle_versions_json: dict[str, str] = Field(default_factory=dict)
    step: str | None = None
    progress: int | None = None
    artifact_count: int = 0

    @classmethod
    def from_row(cls, row: Any, **extra: Any) -> "BuildRead":
        data = dict(
            id=row.id,
            profile_id=row.profile_id,
            trigger=row.trigger,
            status=row.status,
            upstream_version_code=row.upstream_version_code,
            bundle_versions={str(k): str(v) for k, v in loads_dict(row.bundle_versions_json).items()},
            input_sha256=row.input_sha256,
            output_sha256=row.output_sha256,
            pid=row.pid,
            exit_code=row.exit_code,
            started_at=row.started_at,
            finished_at=row.finished_at,
            error=row.error,
        )
        data.update(extra)
        data.setdefault("app_package", data.get("package_name"))
        data["bundle_versions_json"] = data["bundle_versions"]
        return cls(**data)


class ArtifactRead(BaseSchema):
    id: int
    build_id: int
    apk_path: str
    file_name: str | None = None
    version_name: str | None = None
    version_code: int | None = None
    signer_sha256: str | None = None
    size: int | None = None
    published: bool = False
    download_url: str | None = None

    @classmethod
    def from_row(cls, row: Any) -> "ArtifactRead":
        return cls(
            id=row.id,
            build_id=row.build_id,
            apk_path=row.apk_path,
            file_name=Path(row.apk_path).name,
            version_name=row.version_name,
            version_code=row.version_code,
            signer_sha256=row.signer_sha256,
            size=row.size,
            published=bool(row.published),
            download_url=f"/api/builds/{row.build_id}/artifact",
        )


class BuildLogLine(BaseSchema):
    id: int | None = None
    build_id: int | None = None
    step: str = "build"
    level: str = "info"
    message: str = ""
    created_at: datetime | None = None


class BuildLogsResponse(BaseSchema):
    build_id: int
    offset: int = 0
    limit: int = 500
    total: int = 0
    next_offset: int = 0
    eof: bool = False
    lines: list[BuildLogLine] = Field(default_factory=list)


class BuildCancelled(BuildRead):
    ok: bool = True


class BuildDetail(BuildRead):
    logs: list[BuildLogLine] = Field(default_factory=list)
    log_count: int = 0
    artifacts: list[ArtifactRead] = Field(default_factory=list)


# -------------------------------------------------------------------- repo
class RepoStatus(BaseSchema):
    initialized: bool = False
    repo_url: str | None = None
    fingerprint: str | None = None
    index_present: bool = False
    index_v1_present: bool = False
    index_v2_present: bool = False
    apk_count: int = 0
    total_size: int = 0
    last_update: datetime | None = None
    config_present: bool = False
    config_private: bool = False
    keystore_present: bool = False
    repo_dir: str | None = None
    repo_path: str | None = None
    repo_name: str | None = None
    repo_description: str | None = None
    signing_key_present: bool = False
    signing_key_fingerprint: str | None = None
    update_running: bool = False
    last_error: str | None = None
    service_available: bool = False
    detail: str | None = None


class RepoUpdateAccepted(BaseSchema):
    ok: bool = True
    accepted: bool = True
    service_available: bool = False
    status: str = "deferred"
    message: str | None = None
    detail: str | None = None


# ----------------------------------------------------------------- scheduler
class SchedulerStatus(BaseSchema):
    interval_minutes: int = 360
    next_run_at: datetime | None = None
    last_run_at: datetime | None = None
    monitored_apps: int = 0
    auto_patch_apps: int = 0
    enabled_sources: int = 0
    auto_apply_profiles: int = 0
    last_result: Any = None
    service_available: bool = False
    checked_at: datetime | None = None


class SchedulerRunAccepted(BaseSchema):
    ok: bool = True
    accepted: bool = True
    service_available: bool = False
    status: str = "deferred"
    started_at: datetime | None = None
    message: str | None = None
    detail: str | None = None


# ------------------------------------------------------------------ settings
class SettingsRead(BaseSchema):
    # flat keys consumed directly by the UI
    default_check_interval_minutes: int | None = None
    scheduler_interval_minutes: int | None = None
    check_interval_minutes: int | None = None
    disk_used_bytes: int | None = None
    disk_total_bytes: int | None = None
    disk_free_bytes: int | None = None
    data_dir: str | None = None
    db_path: str | None = None
    repo_dir: str | None = None
    repo_name: str | None = None
    repo_description: str | None = None
    repo_url: str | None = None
    repo_fingerprint: str | None = None
    justapk_available: bool | None = None
    justapk_version: str | None = None
    settings: dict[str, Any] = Field(default_factory=dict)
    editable: dict[str, Any] = Field(default_factory=dict)
    access: dict[str, Any] = Field(default_factory=dict)
    paths: dict[str, Any] = Field(default_factory=dict)
    services: dict[str, bool] = Field(default_factory=dict)


class SettingsUpdate(BaseSchema):
    model_config = ConfigDict(extra="allow")

    settings: dict[str, Any] | None = None

    @field_validator("settings")
    @classmethod
    def _dict(cls, value: Any) -> dict[str, Any] | None:
        if value is None:
            return None
        if not isinstance(value, dict):
            raise ValueError("settings must be an object")
        return value


# -------------------------------------------------------------------- health
class HealthResponse(BaseSchema):
    status: str = "ok"
    app: str = "PatchForge"
    version: str = "0.1.0"
    database: str = "ok"
    time: datetime | None = None

__all__ = [
    "loads",
    "loads_list",
    "loads_dict",
    "versions_from",
    "dump_json",
    "normalize_hex64",
    "dedupe",
    "HEX64",
    "PACKAGE_NAME",
    "BaseSchema",
    "MessageResponse",
    "PatchSourceBase",
    "PatchSourceCreate",
    "PatchSourceUpdate",
    "PatchSourceRead",
    "PatchBundleRead",
    "PatchRead",
    "PatchSourceGroup",
    "PatchCatalogResponse",
    "SourceRefreshResult",
    "AppBase",
    "AppCreate",
    "AppUpdate",
    "ResolvedVersion",
    "ResolveVersionsResponse",
    "AppRead",
    "AppCatalogSourceEntry",
    "AppCatalogEntry",
    "AppCatalogResponse",
    "OriginalApkRead",
    "OriginalUploadResponse",
    "ProfileBase",
    "ProfileCreate",
    "ProfileUpdate",
    "ProfileRead",
    "BuildCreate",
    "BuildAccepted",
    "BuildRead",
    "ArtifactRead",
    "BuildLogLine",
    "BuildLogsResponse",
    "BuildDetail",
    "RepoStatus",
    "RepoUpdateAccepted",
    "SchedulerStatus",
    "SchedulerRunAccepted",
    "SettingsRead",
    "SettingsUpdate",
    "HealthResponse",
]
