"""Periodic update detection (SPEC §5, §3).

Only ``App.enabled=True`` apps with a profile that has ``auto_apply=True`` are
polled.  A build is queued only when something actually changed:

* the bundle version of an enabled source changed,
* the supported version list changed,
* the profile (enabled sources / options file / output package id) changed.

The upstream ``versionCode`` is unknown until acquisition, so scheduling-time
dedupe uses ``(bundle versions, supported version list, profile hash)``.  The
worker performs the final ``(…, upstream versionCode)`` dedupe.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Mapping, Sequence

from sqlmodel import Session, create_engine, select

from app.models.tables import App, Build, PatchCatalog, PatchSource, Profile, Setting

from . import sources as sources_service
from .paths import Paths, core_settings, default_paths, env_from_settings, paths_from_settings
from .patcher import file_sha256

DEFAULT_INTERVAL_MINUTES = 360  # SPEC: 既定 6h
LAST_SCAN_SETTING = "scheduler_last_scan"
# Keys written by PATCH /api/settings (app/core/setting_keys.py).
SCHEDULER_INTERVAL_SETTING = "scheduler.interval_minutes"
DEFAULT_CHECK_INTERVAL_SETTING = "default_check_interval_minutes"
# Legacy/flat key kept for existing databases and older API payloads.
LEGACY_INTERVAL_SETTING = "scheduler_interval_minutes"
INTERVAL_SETTING = LEGACY_INTERVAL_SETTING
ACTIVE_STATUSES = ("queued", "running", "fetching", "patching", "publishing")
TERMINAL_STATUSES = ("published", "failed", "canceled")


class SchedulerError(RuntimeError):
    """Scheduling failure."""


# -----------------------------------------------------------------------------
# Settings helpers (``setting`` is a key/value_json table)
# -------------------------------------------------------------------------
def get_setting(session: Session, key: str, default: Any = None) -> Any:
    row = session.exec(select(Setting).where(Setting.key == key)).first()
    if row is None:
        return default
    try:
        return json.loads(row.value_json)
    except (TypeError, ValueError):
        return row.value_json


def set_setting(session: Session, key: str, value: Any, *, commit: bool = False) -> Setting:
    row = session.exec(select(Setting).where(Setting.key == key)).first()
    payload = json.dumps(value, ensure_ascii=False)
    if row is None:
        row = Setting(key=key, value_json=payload)
    else:
        row.value_json = payload
    session.add(row)
    if commit:
        session.commit()
    return row


def _interval_value(session: Session, keys: Sequence[str]) -> Any:
    for key in keys:
        value = get_setting(session, key, None)
        if value is not None:
            return value
    return None


def scheduler_interval_minutes(session: Session, default: int = DEFAULT_INTERVAL_MINUTES) -> int:
    """Scan cadence (``scheduler.interval_minutes`` first; SPEC default 6h)."""
    value = _interval_value(
        session, (SCHEDULER_INTERVAL_SETTING, LEGACY_INTERVAL_SETTING)
    )
    if value is None:
        configured = getattr(core_settings(), "scheduler_interval_minutes", None)
        value = configured if configured is not None else default
    try:
        return max(5, int(value))
    except (TypeError, ValueError):
        return default


def default_check_interval_minutes(session: Session, default: int = DEFAULT_INTERVAL_MINUTES) -> int:
    """Per-source update check interval (``default_check_interval_minutes``)."""
    value = _interval_value(session, (DEFAULT_CHECK_INTERVAL_SETTING,))
    if value is None:
        configured = getattr(core_settings(), "default_check_interval_minutes", None)
        value = configured if configured is not None else default
    try:
        return max(5, int(value))
    except (TypeError, ValueError):
        return default


# -------------------------------------------------------------------------
# Fingerprints
# -------------------------------------------------------------------------
def _json_list(value: Any) -> list:
    if value is None:
        return []
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except ValueError:
            return []
    elif isinstance(value, (list, tuple)):
        return list(value)
    else:
        return []
    return parsed if isinstance(parsed, list) else []


def enabled_source_ids(profile: Profile) -> list[int]:
    ids: list[int] = []
    for item in _json_list(getattr(profile, "enabled_sources_json", None)):
        try:
            ids.append(int(item))
        except (TypeError, ValueError):
            continue
    return ids


def resolve_options_path(profile: Profile, paths: Paths | None = None) -> Path | None:
    raw = getattr(profile, "options_path", None)
    if not raw:
        return None
    candidate = Path(raw)
    if candidate.is_absolute():
        return candidate
    base = paths or default_paths()
    if len(candidate.parts) > 1:
        return base.data / candidate
    return base.profiles / str(getattr(profile, "id", 0) or 0) / candidate.name


def keystore_descriptor(paths: Paths | None = None) -> dict:
    """Signing key identity for reproducibility/dedupe (SPEC §10).

    Returns ``{}`` when the keystore is not configured yet, so an unconfigured
    server does not build a fake fingerprint into every payload.
    """
    settings = core_settings()
    base = paths or default_paths()
    raw = (
        getattr(settings, "keystore_path", None) if settings is not None else None
    ) or (base.keys / "app.keystore")
    candidate = Path(raw)
    if not candidate.is_file():
        return {}
    try:
        digest = file_sha256(candidate)
    except OSError:
        return {}
    return {
        "path": str(candidate),
        "sha256": digest,
        "alias": str(getattr(settings, "key_alias", "patchforge") if settings else "patchforge"),
    }


def compute_profile_hash(
    profile: Profile,
    *,
    paths: Paths | None = None,
    options_sha256: str | None = None,
) -> str:
    """Hash everything that must not change silently (SPEC §5-5c)."""
    if options_sha256 is None:
        options_path = resolve_options_path(profile, paths)
        options_sha256 = file_sha256(options_path) if options_path else None
    payload = {
        "enabled_sources": sorted(enabled_source_ids(profile)),
        "options_sha256": options_sha256,
        "output_package_id": getattr(profile, "output_package_id", None),
        # ``force`` / ``acknowledged_multi_source`` do not influence the build
        # (SPEC §6: --force comes from the app's version_policy), so they are
        # deliberately excluded to avoid pointless rebuilds.
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def bundle_versions_payload(
    bundles: Sequence[sources_service.EnabledBundles],
    *,
    supported_versions: Sequence[str],
    profile_hash: str,
    keystore: Mapping[str, object] | None = None,
) -> dict:
    bundle_entries = [
        {
            "source_id": int(getattr(bundle.source, "id", 0) or 0),
            "source_name": getattr(bundle.source, "name", "") or "",
            "version": getattr(bundle.bundle, "version", "") or "",
            "sha256": getattr(bundle.bundle, "sha256", "") or "",
        }
        for bundle in bundles
    ]
    versions = sorted({str(version) for version in supported_versions})
    versions_fingerprint = hashlib.sha256(
        json.dumps(versions, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    payload = {
        "bundles": bundle_entries,
        "supported_versions": versions,
        "supported_fingerprint": versions_fingerprint,
        "profile_hash": profile_hash,
        "computed_at": datetime.now(timezone.utc).isoformat(),
    }
    if keystore:
        payload["keystore"] = dict(keystore)
    return payload


def _load_build_fingerprint(build: Build) -> dict:
    raw = getattr(build, "bundle_versions_json", None)
    if not raw:
        return {}
    if isinstance(raw, dict):
        return raw
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _fingerprint_key(payload: Mapping[str, Any]) -> tuple:
    bundles = tuple(
        sorted(
            (
                int(entry.get("source_id") or 0),
                str(entry.get("version") or ""),
                str(entry.get("sha256") or ""),
            )
            for entry in payload.get("bundles") or []
            if isinstance(entry, dict)
        )
    )
    keystore = payload.get("keystore") if isinstance(payload.get("keystore"), Mapping) else {}
    return (
        bundles,
        str(payload.get("supported_fingerprint") or ""),
        str(payload.get("profile_hash") or ""),
        str((keystore or {}).get("sha256") or ""),
        str((keystore or {}).get("alias") or ""),
    )


# -------------------------------------------------------------------------
# Source polling
# -------------------------------------------------------------------------
def is_source_due(
    source: PatchSource,
    *,
    now: datetime | None = None,
    default_interval_minutes: int = DEFAULT_INTERVAL_MINUTES,
) -> bool:
    current = now or datetime.now(timezone.utc)
    last = getattr(source, "last_checked_at", None)
    if last is None:
        return True
    if isinstance(last, str):
        try:
            last = datetime.fromisoformat(last)
        except ValueError:
            return True
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    minutes = getattr(source, "check_interval_minutes", None)
    try:
        source_minutes = int(minutes) if minutes else None
    except (TypeError, ValueError):
        source_minutes = None
    # The model defaults ``check_interval_minutes`` to 360, which is
    # indistinguishable from "no override".  Treat the default value as such so
    # that the global ``default_check_interval_minutes`` setting actually
    # applies; any other value is a per-source override.
    if source_minutes is None or source_minutes == DEFAULT_INTERVAL_MINUTES:
        interval = default_interval_minutes
    else:
        interval = source_minutes
    return current - last >= timedelta(minutes=max(5, interval))


@dataclass
class ScanReport:
    started_at: datetime
    finished_at: datetime | None = None
    apps_scanned: int = 0
    profiles_scanned: int = 0
    sources_refreshed: int = 0
    builds_queued: list[int] = field(default_factory=list)
    skipped: list[dict] = field(default_factory=list)
    errors: list[dict] = field(default_factory=list)
    warnings: list[dict] = field(default_factory=list)
    supported_versions_updated: list[int] = field(default_factory=list)

    def skip(self, *, app_id: int | None, profile_id: int | None, reason: str) -> None:
        self.skipped.append({"app_id": app_id, "profile_id": profile_id, "reason": reason})

    def error(self, *, app_id: int | None, profile_id: int | None, message: str) -> None:
        self.errors.append({"app_id": app_id, "profile_id": profile_id, "message": message})

    def warn(self, *, app_id: int | None, profile_id: int | None, message: str) -> None:
        self.warnings.append({"app_id": app_id, "profile_id": profile_id, "message": message})

    def to_dict(self) -> dict:
        return {
            "started_at": self.started_at.isoformat(),
            "finished_at": (self.finished_at or datetime.now(timezone.utc)).isoformat(),
            "apps_scanned": self.apps_scanned,
            "profiles_scanned": self.profiles_scanned,
            "sources_refreshed": self.sources_refreshed,
            "builds_queued": list(self.builds_queued),
            "skipped": list(self.skipped),
            "errors": list(self.errors),
            "warnings": list(self.warnings),
            "supported_versions_updated": list(self.supported_versions_updated),
        }


RefreshFn = Callable[..., Awaitable[Any]]
VersionLister = Callable[..., Sequence[sources_service.SupportedVersion]]


def _parse_version_list(raw: Any) -> list[str]:
    if raw is None:
        return []
    text = str(raw).strip()
    if not text:
        return []
    if text.startswith("["):
        try:
            parsed = json.loads(text)
        except ValueError:
            parsed = None
        if isinstance(parsed, list):
            return [str(item).strip() for item in parsed if str(item).strip()]
    return [part.strip() for part in re.split(r"[,\n]", text) if part.strip()]


def catalog_versions(
    session: Session,
    app: App,
    bundles: Sequence[sources_service.EnabledBundles],
) -> list[sources_service.SupportedVersion]:
    """Fallback supported-version resolution from the imported catalogue.

    Used when the CLI (``list-versions``) is unavailable or fails, so the
    scheduler never leaves ``app.supported_versions_json`` empty.
    """
    bundle_ids = [int(bundle.bundle.id or 0) for bundle in bundles if bundle.bundle.id]
    if not bundle_ids:
        return []
    rows = session.exec(
        select(PatchCatalog).where(PatchCatalog.bundle_id.in_(bundle_ids))  # type: ignore[attr-defined]
    ).all()
    versions: dict[str, sources_service.SupportedVersion] = {}
    for row in rows:
        package_name = str(getattr(row, "package_name", "") or "")
        if package_name not in {"", "*", app.package_name}:
            continue
        for version in _parse_version_list(getattr(row, "compatible_versions", None)):
            versions.setdefault(version, sources_service.SupportedVersion(version_name=version))
    return list(versions.values())


async def scan_once(
    session: Session,
    *,
    paths: Paths | None = None,
    now: datetime | None = None,
    client: Any = None,
    refresh_sources: bool = True,
    force_refresh: bool = True,
    refresh_fn: RefreshFn | None = None,
    version_lister: VersionLister | None = None,
    cli_jar: str | Path | None = None,
    default_interval_minutes: int | None = None,
    env: Mapping[str, str] | None = None,
) -> ScanReport:
    """One scheduler pass.  Returns a report and commits queued builds."""
    resolved_paths = paths or default_paths()
    started = now or datetime.now(timezone.utc)
    report = ScanReport(started_at=started)

    check_interval_minutes = default_interval_minutes or default_check_interval_minutes(session)
    apps = session.exec(select(App).where(App.enabled == True)).all()  # noqa: E712
    report.apps_scanned = len(apps)

    refreshed: set[int] = set()
    for app in apps:
        profiles = session.exec(
            select(Profile).where(Profile.app_id == app.id).where(Profile.auto_apply == True)  # noqa: E712
        ).all()
        if not profiles:
            report.skip(app_id=int(app.id or 0), profile_id=None, reason="no auto_apply profile")
            continue
        if getattr(app, "auto_patch", True) is False:
            report.skip(
                app_id=int(app.id or 0), profile_id=None, reason="app.auto_patch is disabled"
            )
            continue

        for profile in profiles:
            report.profiles_scanned += 1
            profile_id = int(profile.id or 0)
            app_id = int(app.id or 0)
            ids = enabled_source_ids(profile)
            if not ids:
                ids = [
                    int(row.id or 0)
                    for row in session.exec(
                        select(PatchSource).where(PatchSource.enabled == True)  # noqa: E712
                    ).all()
                ]
            if not ids:
                report.error(app_id=app_id, profile_id=profile_id, message="no enabled patch source")
                continue

            # 1. refresh due sources
            if refresh_sources:
                for source_id in ids:
                    if source_id in refreshed:
                        continue
                    source = session.get(PatchSource, source_id)
                    if source is None:
                        continue
                    if not getattr(source, "enabled", True):
                        continue
                    if not force_refresh and not is_source_due(
                        source, now=started, default_interval_minutes=check_interval_minutes
                    ):
                        continue
                    refreshed.add(source_id)
                    report.sources_refreshed += 1
                    try:
                        if refresh_fn is not None:
                            await refresh_fn(session, source)
                        else:
                            await sources_service.refresh_source(
                                session,
                                source,
                                paths=resolved_paths,
                                client=client,
                                cli_jar=cli_jar,
                                now=started,
                            )
                    except Exception as exc:  # noqa: BLE001 - one source must not kill the scan
                        report.error(
                            app_id=app_id,
                            profile_id=profile_id,
                            message=f"source {source_id} refresh failed: {exc}",
                        )

            bundles = sources_service.enabled_bundles_for(session, ids)
            if not bundles:
                report.error(
                    app_id=app_id,
                    profile_id=profile_id,
                    message="no downloaded bundles for the enabled sources",
                )
                continue

            # 2. supported versions (per app, cached on the app row)
            cached_names = sources_service.supported_version_names(app)
            versions: list[sources_service.SupportedVersion] = []
            resolution_error: Exception | None = None
            try:
                if version_lister is not None:
                    versions = list(version_lister(app, bundles))
                else:
                    versions = await sources_service.resolve_app_supported_versions(
                        session,
                        app,
                        bundles,
                        cli_jar=cli_jar,
                        env=env,
                        now=started,
                    )
                if not versions:
                    raise SchedulerError("list-versions returned no supported versions")
            except Exception as exc:  # noqa: BLE001 - fall back to the catalogue
                resolution_error = exc
                versions = catalog_versions(session, app, bundles)
                if comparisons := [version.version_name for version in versions]:
                    sources_service.store_supported_versions(app, versions, resolved_at=started)
                    session.add(app)
                    session.commit()
                    report.warn(
                        app_id=app_id,
                        profile_id=profile_id,
                        message=(
                            "supported versions resolved from patch_catalog after CLI failure: "
                            f"{exc}"
                        ),
                    )
                else:
                    report.error(
                        app_id=app_id,
                        profile_id=profile_id,
                        message=(
                            "supported versions could not be resolved from CLI or catalogue: "
                            f"{exc}"
                        ),
                    )
                    continue
            version_names = [version.version_name for version in versions]
            if version_names != cached_names:
                report.supported_versions_updated.append(app_id)

            # 3. diff + dedupe
            options_sha = file_sha256(resolve_options_path(profile, resolved_paths)) if resolve_options_path(profile, resolved_paths) else None
            profile_hash = compute_profile_hash(profile, options_sha256=options_sha)
            fingerprint = bundle_versions_payload(
                bundles,
                supported_versions=version_names,
                profile_hash=profile_hash,
                keystore=keystore_descriptor(resolved_paths),
            )
            key = _fingerprint_key(fingerprint)

            published = session.exec(
                select(Build)
                .where(Build.profile_id == profile_id)
                .where(Build.status == "published")
                .order_by(Build.id.desc())  # type: ignore[arg-type]
            ).first()
            pending = session.exec(
                select(Build)
                .where(Build.profile_id == profile_id)
                .where(Build.status.in_(ACTIVE_STATUSES))  # type: ignore[attr-defined]
                .order_by(Build.id.desc())  # type: ignore[arg-type]
            ).first()
            if pending is not None:
                report.skip(
                    app_id=app_id,
                    profile_id=profile_id,
                    reason=f"build {pending.id} already {pending.status}",
                )
                continue
            if published is not None and _fingerprint_key(_load_build_fingerprint(published)) == key:
                report.skip(app_id=app_id, profile_id=profile_id, reason="no diff (published)")
                continue

            build = Build(
                profile_id=profile_id,
                trigger="scheduled",
                status="queued",
                upstream_version_code=None,
                bundle_versions_json=json.dumps(fingerprint, ensure_ascii=False),
                error=None,
            )
            session.add(build)
            session.flush()
            report.builds_queued.append(int(build.id or 0))

    report.finished_at = datetime.now(timezone.utc)
    set_setting(session, LAST_SCAN_SETTING, report.to_dict(), commit=True)
    return report


def next_check_at(
    session: Session,
    *,
    now: datetime | None = None,
    default_interval_minutes: int | None = None,
) -> datetime:
    current = now or datetime.now(timezone.utc)
    interval = default_interval_minutes or scheduler_interval_minutes(session)
    last_raw = get_setting(session, LAST_SCAN_SETTING, None)
    last: datetime | None = None
    if isinstance(last_raw, dict):
        value = last_raw.get("finished_at") or last_raw.get("started_at")
        if value:
            try:
                last = datetime.fromisoformat(value)
            except ValueError:
                last = None
    if last is None:
        return current
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    return last + timedelta(minutes=interval)


def scheduler_status(session: Session, *, now: datetime | None = None) -> dict:
    """Payload for ``GET /api/scheduler/status`` (SPEC §8)."""
    current = now or datetime.now(timezone.utc)
    apps = session.exec(select(App).where(App.enabled == True)).all()  # noqa: E712
    profiles = session.exec(select(Profile).where(Profile.auto_apply == True)).all()  # noqa: E712
    last_scan = get_setting(session, LAST_SCAN_SETTING, None)
    last_run_at = None
    if isinstance(last_scan, dict):
        last_run_at = last_scan.get("finished_at") or last_scan.get("started_at")
    return {
        "interval_minutes": scheduler_interval_minutes(session),
        "default_check_interval_minutes": default_check_interval_minutes(session),
        "next_check_at": next_check_at(session, now=current).isoformat(),
        "last_run_at": last_run_at,
        "monitored_apps": len(apps),
        "auto_apply_profiles": len(profiles),
        "last_scan": last_scan,
        "now": current.isoformat(),
    }


def due_source_ids(
    session: Session,
    *,
    now: datetime | None = None,
    default_interval_minutes: int | None = None,
) -> list[int]:
    interval = default_interval_minutes or default_check_interval_minutes(session)
    rows = session.exec(select(PatchSource).where(PatchSource.enabled == True)).all()  # noqa: E712
    return [
        int(source.id or 0)
        for source in rows
        if is_source_due(source, now=now, default_interval_minutes=interval)
    ]



def _default_session(paths: Paths | None = None) -> Session:
    """Open a session from the API engine, or a local engine as a fallback."""
    try:
        from app.core.db import get_engine

        return Session(get_engine(), expire_on_commit=False)
    except Exception:  # pragma: no cover - standalone/worker mode
        resolved = paths or default_paths()
        engine = create_engine(
            f"sqlite:///{resolved.db_path}", connect_args={"check_same_thread": False}
        )
        return Session(engine, expire_on_commit=False)


async def run_all(
    session: Session | None = None,
    *,
    paths: Paths | None = None,
    cli_jar: str | Path | None = None,
    settings: object | None = None,
    env: Mapping[str, str] | None = None,
    force_refresh: bool = True,
) -> dict:
    """Manual ``POST /api/scheduler/run``: refresh every monitored source now."""
    resolved_paths = paths or paths_from_settings(settings)
    own_session = session is None
    active = session or _default_session(resolved_paths)
    if env is None:
        env = env_from_settings(settings)
        env.setdefault("MORPHE_DATA_DIR", str(resolved_paths.morphe_data_dir))
    try:
        report = await scan_once(
            active,
            paths=resolved_paths,
            cli_jar=cli_jar,
            env=env,
            force_refresh=force_refresh,
        )
        return report.to_dict()
    finally:
        if own_session:
            active.close()


# ``run_once`` is the same single pass; the API tries both names.
run_once = run_all
