"""Single-process build worker (SPEC §3, §5).

The worker consumes the ``build`` queue one row at a time (``concurrency=1``)
because the Morphe CLI is a memory-hungry JVM.  It also hosts the periodic
scheduler loop and writes a heartbeat file that ``worker/healthcheck.py``
(and the Docker healthcheck) can poll.

Pipeline (SPEC §5):

1. resolve bundles  -> refresh enabled sources, download/verify ``.mpp``
2. merge options    -> ``options-create`` (keeps user opt-outs, adds new patches)
3. resolve versions -> ``list-versions --patches=<mpp> -f <pkg> -x``
4. dedupe           -> identical published build is skipped
5. acquire          -> justapk ``--no-convert`` (or manual upload) + verification
6. patch            -> fixed keystore, ``--options-file`` only
7. verify           -> ``result.json`` + ``apksigner verify --print-certs``
8. publish          -> APK then index, ``fdroid update`` (never ``fdroid publish``)
9. record           -> ``artifact`` row + ``published`` build
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import signal
import sys
import time
import traceback
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

import httpx
from sqlalchemy import create_engine, event
from sqlmodel import Session, SQLModel, select

from app.models.tables import (
    App,
    Artifact,
    Build,
    BuildLog,
    OriginalApk,
    PatchSource,
    Profile,
    Setting,
)

from app.services import acquisition, patcher, publisher, scheduler, sources
from app.services.paths import Paths, default_paths, paths_from_settings, resolve_cli_jar

logger = logging.getLogger("patchforge.worker")

ACTIVE_STATUSES = ("running", "fetching", "patching", "publishing")
QUEUED_STATUS = "queued"
INTERRUPTED_REASON = "interrupted by restart"


# ---------------------------------------------------------------------------
# Engine / session helpers
# ---------------------------------------------------------------------------
def _apply_sqlite_pragmas(connection, _record=None) -> None:
    cursor = connection.cursor()
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA synchronous=NORMAL")
    cursor.execute("PRAGMA busy_timeout=5000")
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()


def create_engine_for(url: str | None = None, *, data_dir: Path | None = None):
    resolved_url = url or os.environ.get("DATABASE_URL")
    if not resolved_url:
        base = data_dir or default_paths().data
        base.mkdir(parents=True, exist_ok=True)
        resolved_url = f"sqlite:///{base / 'app.db'}"
    kwargs: dict[str, Any] = {"future": True}
    if resolved_url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False}
    engine = create_engine(resolved_url, **kwargs)
    if resolved_url.startswith("sqlite"):
        event.listen(engine, "connect", _apply_sqlite_pragmas)
    return engine


def try_import_core_engine():  # pragma: no cover - integration convenience
    """Prefer the API's engine when ``app.core.db`` exposes one."""
    try:
        from app.core import db as core_db  # type: ignore
    except Exception:
        return None
    for attribute in ("engine", "ENGINE", "get_engine"):
        value = getattr(core_db, attribute, None)
        if value is None:
            continue
        try:
            return value() if callable(value) else value
        except Exception:
            continue
    return None


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------
def _env_first(*names: str, default: str | None = None) -> str | None:
    for name in names:
        value = os.environ.get(name)
        if value:
            return value
    return default


@dataclass
class WorkerSettings:
    poll_interval: float = 5.0
    heartbeat_interval: float = 15.0
    scheduler_enabled: bool = True
    scheduler_poll_interval: float = 300.0
    patch_timeout: float = 1800.0
    options_timeout: float = 300.0
    fdroid_timeout: float = 900.0
    justapk_timeout: float = 3600.0
    once: bool = False

    @classmethod
    def from_env(cls, **overrides: Any) -> "WorkerSettings":
        settings = cls(
            poll_interval=float(
                _env_first(
                    "PATCHBAY_WORKER_POLL_INTERVAL", "PATCHFORGE_WORKER_POLL_INTERVAL",
                    default="5.0",
                )
            ),
            heartbeat_interval=float(
                _env_first(
                    "PATCHBAY_WORKER_HEARTBEAT_INTERVAL",
                    "PATCHFORGE_WORKER_HEARTBEAT_INTERVAL",
                    default="15.0",
                )
            ),
            scheduler_enabled=(
                _env_first(
                    "PATCHBAY_WORKER_SCHEDULER", "PATCHFORGE_WORKER_SCHEDULER", default="1"
                )
                not in {"0", "false", "no"}
            ),
            scheduler_poll_interval=float(
                _env_first(
                    "PATCHBAY_WORKER_SCHEDULER_POLL_INTERVAL",
                    "PATCHFORGE_WORKER_SCHEDULER_POLL_INTERVAL",
                    default="300.0",
                )
            ),
            patch_timeout=float(
                _env_first("PATCHBAY_PATCH_TIMEOUT", "PATCHFORGE_PATCH_TIMEOUT", default="1800.0")
            ),
            options_timeout=float(
                _env_first("PATCHBAY_OPTIONS_TIMEOUT", "PATCHFORGE_OPTIONS_TIMEOUT", default="300.0")
            ),
            fdroid_timeout=float(
                _env_first("PATCHBAY_FDROID_TIMEOUT", "PATCHFORGE_FDROID_TIMEOUT", default="900.0")
            ),
            justapk_timeout=float(
                _env_first(
                    "PATCHBAY_JUSTAPK_TIMEOUT", "PATCHFORGE_JUSTAPK_TIMEOUT", default="3600.0"
                )
            ),
        )
        for key, value in overrides.items():
            if value is not None:
                setattr(settings, key, value)
        return settings


# ---------------------------------------------------------------------------
# Build bookkeeping
# ---------------------------------------------------------------------------
class _BuildCanceled(RuntimeError):
    """Internal control-flow: the API marked the build canceled mid-pipeline."""


class BuildFailure(RuntimeError):
    def __init__(self, step: str, message: str, *, exit_code: int | None = None) -> None:
        super().__init__(message)
        self.step = step
        self.message = message
        self.exit_code = exit_code


def _now() -> datetime:
    return datetime.now(timezone.utc)


def append_build_log(
    session: Session,
    build: Build,
    *,
    step: str,
    message: str,
    level: str = "info",
    commit: bool = True,
) -> None:
    row = BuildLog(
        build_id=int(build.id or 0),
        step=step,
        level=level,
        message=message,
        created_at=_now(),
    )
    session.add(row)
    if commit:
        session.commit()


def set_build_status(
    session: Session,
    build: Build,
    status: str,
    *,
    step: str | None = None,
    message: str | None = None,
    commit: bool = True,
) -> None:
    # The API can set ``canceled`` from its own session/connection; re-read the
    # row before overwriting the status so a cancel is never lost.
    try:
        session.refresh(build)
    except Exception:  # pragma: no cover - row deleted mid-build
        pass
    if build.status == "canceled" and status not in {"canceled", "failed"}:
        raise _BuildCanceled(f"build {build.id} was canceled")
    build.status = status
    session.add(build)
    if message:
        append_build_log(
            session,
            build,
            step=step or "status",
            level="info",
            message=message,
            commit=False,
        )
    if commit:
        session.commit()


def recover_stale_builds(
    session: Session,
    *,
    reason: str = INTERRUPTED_REASON,
    now: datetime | None = None,
) -> list[int]:
    """Mark builds left mid-flight by a previous process as failed (SPEC §2.5)."""
    recovered: list[int] = []
    rows = session.exec(select(Build).where(Build.status.in_(ACTIVE_STATUSES))).all()  # type: ignore[attr-defined]
    timestamp = now or _now()
    for build in rows:
        build.status = "failed"
        build.error = reason
        build.finished_at = timestamp
        build.exit_code = None
        build.pid = None
        session.add(build)
        session.add(
            BuildLog(
                build_id=int(build.id or 0),
                step="recover",
                level="error",
                message=reason,
                created_at=timestamp,
            )
        )
        recovered.append(int(build.id or 0))
    if recovered:
        session.commit()
        logger.warning("recovered %d interrupted build(s): %s", len(recovered), recovered)
    return recovered


def claim_next_build(session: Session) -> Build | None:
    """Atomically claim the oldest queued build (single worker, so no races)."""
    build = session.exec(select(Build).where(Build.status == QUEUED_STATUS).order_by(Build.id)).first()
    if build is None:
        return None
    build.status = "running"
    build.started_at = _now()
    session.add(build)
    session.commit()
    return build


# ---------------------------------------------------------------------------
# Executor
# ---------------------------------------------------------------------------
def force_patch_allowed(app: App) -> bool:
    """SPEC §6: ``--force`` only for ``version_policy=force_latest``."""
    return (getattr(app, "version_policy", "latest_supported") or "").strip() == "force_latest"


def _keystore_key(payload: Mapping[str, Any]) -> tuple:
    keystore = payload.get("keystore") if isinstance(payload, Mapping) else None
    if not isinstance(keystore, Mapping):
        return ()
    return (str(keystore.get("sha256") or ""), str(keystore.get("alias") or ""))


def _bundle_key(payload: Mapping[str, Any]) -> tuple:
    """Bundle identity used by dedupe (source + version + sha256)."""
    entries = payload.get("bundles") if isinstance(payload, Mapping) else None
    if not isinstance(entries, list):
        return ()
    return tuple(
        sorted(
            (
                int(entry.get("source_id") or 0),
                str(entry.get("version") or ""),
                str(entry.get("sha256") or ""),
            )
            for entry in entries
            if isinstance(entry, dict)
        )
    )


def _json_dump(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=False)


def _setting(session: Session, key: str, default: Any = None) -> Any:
    row = session.exec(select(Setting).where(Setting.key == key)).first()
    if row is None:
        return default
    try:
        return json.loads(row.value_json)
    except (TypeError, ValueError):
        return row.value_json


def _timeout_from_settings(settings: Any | None, attribute: str, default: float) -> float:
    value = getattr(settings, attribute, None) if settings is not None else None
    try:
        return float(value) if value is not None else default
    except (TypeError, ValueError):
        return default


def _link_or_copy(source: Path, destination: Path) -> Path:
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        if destination.exists():
            destination.unlink()
        os.link(source, destination)
    except OSError:
        import shutil

        shutil.copy2(source, destination)
    return destination


def app_keystore_target(paths: Paths, settings_obj: Any | None = None):
    """Settings object when its data dir matches, otherwise an explicit path."""
    explicit = os.environ.get("PATCHBAY_KEYSTORE_PATH") or os.environ.get(
        "PATCHFORGE_KEYSTORE_PATH"
    )
    if explicit:
        return Path(explicit).expanduser()
    if settings_obj is not None:
        try:
            configured_data = Path(getattr(settings_obj, "data_dir", paths.data)).resolve()
            if configured_data == paths.data.resolve():
                return settings_obj
        except Exception:  # noqa: BLE001 - fall back to the explicit path
            pass
    return paths.keys / "app.keystore"


class BuildExecutor:
    """Runs one build through the SPEC §5 pipeline."""

    def __init__(
        self,
        *,
        paths: Paths,
        session_factory,
        worker_settings: WorkerSettings | None = None,
        cli_jar: str | Path | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.paths = paths
        self.session_factory = session_factory
        self.settings = worker_settings or WorkerSettings()
        self._cli_jar = Path(cli_jar) if cli_jar else None
        self._client = client
        self._owns_client = False
        self._runner: patcher.PatchRunner | None = None
        self.current_build_id: int | None = None
        self._settings_obj: Any | None = None
        self._settings_loaded = False
        self._keystore_config: patcher.KeystoreConfig | None = None

    # -- helpers ---------------------------------------------------------
    @property
    def cli_jar(self) -> Path:
        if self._cli_jar is None:
            self._cli_jar = resolve_cli_jar()
        return self._cli_jar

    @property
    def app_settings(self) -> Any | None:
        """``app.core.config.Settings`` when the API package is importable."""
        if not self._settings_loaded:
            self._settings_loaded = True
            try:
                from app.core.config import get_settings

                self._settings_obj = get_settings()
            except Exception:  # pragma: no cover - standalone worker mode
                self._settings_obj = None
        return self._settings_obj

    def app_keystore(self) -> patcher.KeystoreConfig:
        """One KeystoreConfig per build, shared by patch and resign."""
        if self._keystore_config is None:
            self._keystore_config = patcher.ensure_app_keystore(
                app_keystore_target(self.paths, self.app_settings)
            )
        return self._keystore_config

    async def client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                follow_redirects=True, timeout=60.0, headers={"User-Agent": "patchforge-worker/0.1"}
            )
            self._owns_client = True
        return self._client

    def close(self) -> None:
        if self._owns_client and self._client is not None:
            self._client.close()
        self._client = None
        self._owns_client = False

    def cancel_current(self) -> bool:
        """Cancel the running patch process group (``POST /api/builds/{id}/cancel``)."""
        if self._runner is None:
            return False
        return self._runner.cancel()

    async def _heartbeat_loop(self, build_id: int) -> None:
        interval = max(5.0, float(self.settings.heartbeat_interval))
        try:
            while True:
                write_heartbeat(
                    self.paths.heartbeat_path,
                    status="working",
                    current_build_id=build_id,
                )
                await asyncio.sleep(interval)
        except asyncio.CancelledError:
            raise

    def _morphe_env(self) -> dict[str, str]:
        env = {
            "MORPHE_DATA_DIR": str(self.paths.morphe_data_dir),
            "HOME": os.environ.get("HOME", str(self.paths.data)),
        }
        settings_obj = self.app_settings
        if settings_obj is not None:
            for attribute, variable in (
                ("java_bin", "PATCHBAY_JAVA"),
                ("justapk_bin", "PATCHBAY_JUSTAPK_BIN"),
                ("fdroid_bin", "PATCHBAY_FDROID_BIN"),
                ("apksigner_bin", "PATCHBAY_APKSIGNER"),
                ("gpg_bin", "PATCHBAY_GPG"),
            ):
                value = getattr(settings_obj, attribute, None)
                if value:
                    env[variable] = str(value)
        return env

    # -- entry point -----------------------------------------------------
    async def execute(self, build_id: int) -> bool:
        session = self.session_factory()
        self.current_build_id = build_id
        heartbeat_task: asyncio.Task | None = None
        try:
            build = session.get(Build, build_id)
            if build is None:
                logger.error("build %s disappeared from the queue", build_id)
                return False
            if build.status not in {"queued", "running"}:
                logger.info("build %s is %s; skipping", build_id, build.status)
                return False
            if build.status == QUEUED_STATUS:
                build.status = "running"
                build.started_at = _now()
                session.add(build)
                session.commit()
            build_dir = self.paths.build_dir(build_id)
            build_dir.mkdir(parents=True, exist_ok=True)
            log_path = build_dir / "log.txt"
            # Long Java runs must not make the worker look dead to healthcheck.
            heartbeat_task = asyncio.create_task(self._heartbeat_loop(build_id))

            try:
                profile = session.get(Profile, build.profile_id)
                if profile is None:
                    raise BuildFailure("load-profile", f"profile {build.profile_id} not found")
                app = session.get(App, profile.app_id)
                if app is None:
                    raise BuildFailure(
                        "load-app", f"app {profile.app_id} not found for profile {profile.id}"
                    )
                await self._pipeline(session, build, app, profile, build_dir, log_path)
                return True
            except _BuildCanceled:
                session.refresh(build)
                build.finished_at = build.finished_at or _now()
                session.add(build)
                session.commit()
                append_build_log(
                    session, build, step="cancel", level="warn", message="build canceled"
                )
                return False
            except BuildFailure as failure:
                self._fail(session, build, failure)
                return False
            except _DedupeSkip:
                return True
            except asyncio.CancelledError:
                self._fail(
                    session,
                    build,
                    BuildFailure("canceled", "build canceled"),
                    status="canceled",
                )
                raise
            except Exception as exc:  # noqa: BLE001 - the worker must survive
                logger.exception("build %s crashed", build_id)
                self._fail(
                    session,
                    build,
                    BuildFailure("unknown", f"{type(exc).__name__}: {exc}"),
                    log_detail=traceback.format_exc(),
                )
                return False
        finally:
            self._keystore_config = None
            if heartbeat_task is not None:
                heartbeat_task.cancel()
                await asyncio.gather(heartbeat_task, return_exceptions=True)
            self._runner = None
            self.current_build_id = None
            session.close()

    def _fail(
        self,
        session: Session,
        build: Build,
        failure: BuildFailure,
        *,
        status: str = "failed",
        log_detail: str | None = None,
    ) -> None:
        try:
            session.refresh(build)
        except Exception:  # pragma: no cover
            pass
        if build.status == "canceled" and status != "canceled":
            # The API canceled the build while a step was running; keep the
            # terminal state and only record why the step stopped.
            build.finished_at = _now()
            build.pid = None
            session.add(build)
            session.add(
                BuildLog(
                    build_id=int(build.id or 0),
                    step=failure.step,
                    level="warn",
                    message=f"step stopped after cancel: {failure.message}"[:4000],
                    created_at=_now(),
                )
            )
            session.commit()
            return
        build.status = status
        build.error = f"{failure.step}: {failure.message}"[:2000]
        build.finished_at = _now()
        if failure.exit_code is not None:
            build.exit_code = failure.exit_code
        build.pid = None
        session.add(build)
        session.add(
            BuildLog(
                build_id=int(build.id or 0),
                step=failure.step,
                level="error",
                message=failure.message[:4000],
                created_at=_now(),
            )
        )
        if log_detail:
            session.add(
                BuildLog(
                    build_id=int(build.id or 0),
                    step=failure.step,
                    level="error",
                    message=log_detail[-4000:],
                    created_at=_now(),
                )
            )
        session.commit()
        logger.warning("build %s failed at %s: %s", build.id, failure.step, failure.message)

    def _on_pid(self, session: Session, build: Build, pid: int) -> None:
        build.pid = int(pid)
        session.add(build)
        session.commit()

    # -- pipeline --------------------------------------------------------
    async def _pipeline(
        self,
        session: Session,
        build: Build,
        app: App,
        profile: Profile,
        build_dir: Path,
        log_path: Path,
    ) -> None:
        context = await self._resolve_bundles(session, build, app, profile, log_path)
        options_path = await self._merge_options(session, build, app, profile, context["mpp_paths"], build_dir)
        versions = await self._resolve_versions(session, build, app, profile, context["bundles"], context["mpp_paths"], log_path)
        profile_hash = scheduler.compute_profile_hash(profile, paths=self.paths)
        fingerprint = scheduler.bundle_versions_payload(
            context["bundles"],
            supported_versions=[version.version_name for version in versions],
            profile_hash=profile_hash,
            keystore=scheduler.keystore_descriptor(self.paths),
        )
        build.bundle_versions_json = _json_dump(fingerprint)
        session.add(build)
        session.commit()

        acquired = await self._acquire(session, build, app, build_dir, log_path)
        input_path = _link_or_copy(acquired.path, build_dir / f"input{acquired.path.suffix.lower()}")

        await self._dedupe(session, build, profile, input_path)

        outcome = await self._patch(
            session,
            build,
            app,
            profile,
            context["mpp_paths"],
            options_path,
            input_path,
            build_dir,
            log_path,
        )
        outcome = await self._resign(session, build, outcome, build_dir, log_path)
        signer, output_identity = await self._verify(session, build, outcome, build_dir, log_path)
        publish_result = await self._publish(
            session, build, app, profile, output=outcome.output_path, signer=signer, identity=output_identity, build_dir=build_dir
        )
        self._record(session, build, app, profile, outcome, signer, output_identity, publish_result, build_dir)

    # .. step 1 ---------------------------------------------------------
    async def _resolve_bundles(
        self,
        session: Session,
        build: Build,
        app: App,
        profile: Profile,
        log_path: Path,
    ) -> dict:
        set_build_status(session, build, "fetching", step="resolve-bundles", message="resolving bundles")
        ids = scheduler.enabled_source_ids(profile)
        if not ids:
            ids = [
                int(row.id or 0)
                for row in session.exec(select(PatchSource).where(PatchSource.enabled == True)).all()  # noqa: E712
            ]
        if not ids:
            raise BuildFailure("resolve-bundles", "no enabled patch source for this profile")

        client = await self.client()
        try:
            refresh_jar: Path | None = self.cli_jar
        except Exception:  # noqa: BLE001 - catalogue CLI is optional here
            refresh_jar = None
        failures: list[str] = []
        for source_id in ids:
            source = session.get(PatchSource, source_id)
            if source is None:
                failures.append(f"source {source_id} missing")
                continue
            if not getattr(source, "enabled", True):
                append_build_log(
                    session,
                    build,
                    step="resolve-bundles",
                    level="warn",
                    message=f"source {source_id} is disabled; skipped",
                )
                continue
            try:
                result = await sources.refresh_source(
                    session,
                    source,
                    paths=self.paths,
                    client=client,
                    cli_jar=refresh_jar,
                )
                signature = (result.get("signature") or {}).get("detail", "n/a")
                append_build_log(
                    session,
                    build,
                    step="resolve-bundles",
                    message=(
                        f"source={getattr(source, 'name', source_id)} "
                        f"version={result.get('version')} sha256={result.get('sha256')} "
                        f"new={result.get('new_bundle')} signature={signature}"
                    ),
                )
            except Exception as exc:  # noqa: BLE001 - fall back to the cached bundle
                message = f"source {getattr(source, 'name', source_id)} refresh failed: {exc}"
                append_build_log(session, build, step="resolve-bundles", level="warn", message=message)
                failures.append(message)

        bundles = sources.enabled_bundles_for(session, ids)
        if not bundles:
            raise BuildFailure(
                "resolve-bundles",
                "no downloaded bundle for the enabled sources: " + "; ".join(failures or ["missing .mpp"]),
            )
        mpp_paths = [bundle.mpp_path for bundle in bundles]
        return {"bundles": bundles, "mpp_paths": mpp_paths}

    # .. step 2 ---------------------------------------------------------
    async def _merge_options(
        self,
        session: Session,
        build: Build,
        app: App,
        profile: Profile,
        mpp_paths: Sequence[Path],
        build_dir: Path,
    ) -> Path:
        set_build_status(session, build, "running", step="merge-options", message="merging options")
        options_path = scheduler.resolve_options_path(profile, self.paths)
        if options_path is None:
            options_path = self.paths.profiles / str(int(profile.id or 0)) / "options.json"
            profile.options_path = str(options_path)
            session.add(profile)
            session.commit()
        options_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            result = await patcher.merge_options(
                cli_jar=self.cli_jar,
                mpp_paths=mpp_paths,
                options_path=options_path,
                package_name=app.package_name,
                timeout=self.settings.options_timeout,
                env=self._morphe_env(),
                log_path=build_dir / "options.log",
                morphe_data_dir=self.paths.morphe_data_dir,
            )
        except Exception as exc:  # noqa: BLE001
            raise BuildFailure("merge-options", str(exc)) from exc
        append_build_log(
            session,
            build,
            step="merge-options",
            message=(
                f"options={options_path} bundles={len(result.sources)} patches={result.patch_count} "
                f"changed={result.changed} created={result.created}"
            ),
        )
        return options_path

    # .. step 3 ---------------------------------------------------------
    async def _resolve_versions(
        self,
        session: Session,
        build: Build,
        app: App,
        profile: Profile,
        bundles: Sequence[sources.EnabledBundles],
        mpp_paths: Sequence[Path],
        log_path: Path,
    ) -> list[sources.SupportedVersion]:
        set_build_status(session, build, "running", step="resolve-versions", message="resolving supported versions")
        try:
            versions = await sources.resolve_app_supported_versions(
                session,
                app,
                bundles,
                cli_jar=self.cli_jar,
                env=self._morphe_env(),
                log_path=log_path,
            )
        except Exception as exc:  # noqa: BLE001
            raise BuildFailure("resolve-versions", str(exc)) from exc
        append_build_log(
            session,
            build,
            step="resolve-versions",
            message="supported=" + ", ".join(version.version_name for version in versions[:25]),
        )
        return versions

    # .. step 5 ---------------------------------------------------------
    async def _acquire(
        self,
        session: Session,
        build: Build,
        app: App,
        build_dir: Path,
        log_path: Path,
    ) -> acquisition.AcquisitionResult:
        set_build_status(session, build, "fetching", step="acquire", message="acquiring original APK")
        supported = sources.supported_version_names(app)
        force_latest = force_patch_allowed(app)
        if not force_latest and not supported:
            raise BuildFailure(
                "acquire",
                "supported version list is empty; run list-versions before acquiring "
                "(or set version_policy=force_latest)",
            )
        manual_path = None
        if (getattr(app, "acquisition_source", "justapk") or "justapk").lower() in {"manual", "upload"}:
            original = session.exec(
                select(OriginalApk)
                .where(OriginalApk.app_id == app.id)
                .order_by(OriginalApk.id.desc())  # type: ignore[arg-type]
            ).first()
            manual_path = Path(original.path) if original is not None and original.path else None
            if manual_path is None:
                raise BuildFailure(
                    "acquire",
                    f"manual acquisition is configured but no uploaded APK exists for {app.package_name}",
                )
        request = acquisition.AcquisitionRequest(
            package_name=app.package_name,
            output_dir=self.paths.originals / app.package_name,
            input_path=manual_path,
            expected_cert_sha256=getattr(app, "pinned_cert_sha256", None),
            supported_versions=supported,
            force_latest=force_latest,
            require_supported=not force_latest,
            required_input_type=getattr(app, "required_input_type", None),
            env=self._morphe_env(),
            timeout=self.settings.justapk_timeout,
            log_path=build_dir / "acquire.log",
        )
        result = None
        try:
            adapter = acquisition.adapter_for(
                getattr(app, "acquisition_source", "justapk"), manual_path=manual_path
            )
            result = await adapter.acquire(request)
        except Exception as exc:  # noqa: BLE001
            # Automatic acquisition failed (all sources exhausted, unsupported
            # latest version, split-bundle mismatch, ...).  If a verified original
            # for a supported version is already cached, build from it instead
            # (SPEC §2.2: manual upload is the safety net).
            result = await self._fallback_acquire(
                session,
                build,
                app,
                request,
                supported,
                reason=f"automatic acquisition failed ({type(exc).__name__}: {exc})",
            )
            if result is None:
                raise BuildFailure("acquire", str(exc)) from exc

        required_input = (getattr(app, "required_input_type", None) or "").strip().lower()
        if (
            required_input in acquisition.SPLIT_BUNDLE_CONTAINERS
            and not acquisition.is_split_bundle_container(result.container)
        ):
            # The app requires a split bundle but justapk only returned a single
            # .apk.  Prefer a cached split original for the same supported version.
            split_original = self._verified_original(
                session, app, supported, require_split=True
            )
            if split_original is not None:
                switched = await self._fallback_acquire(
                    session,
                    build,
                    app,
                    request,
                    supported,
                    reason=(
                        f"required_input_type={required_input} but the downloaded artifact is "
                        f"a single .{result.container}"
                    ),
                    row=split_original,
                )
                if switched is not None:
                    result = switched

        identity = result.identity
        build.upstream_version_code = identity.version_code
        build.input_sha256 = result.sha256
        session.add(build)
        session.commit()

        original = session.exec(
            select(OriginalApk)
            .where(OriginalApk.app_id == app.id)
            .where(OriginalApk.version_code == (identity.version_code or 0))
        ).first()
        if original is None:
            original = OriginalApk(
                app_id=app.id,
                version_code=int(identity.version_code or 0),
                version_name=identity.version_name or "",
                path=str(result.path),
                ext=result.container,
                source=result.source,
                source_url=None,
                sha256=result.sha256,
                cert_sha256=identity.cert_sha256,
                verified_at=_now(),
            )
        else:
            original.path = str(result.path)
            original.sha256 = result.sha256
            original.cert_sha256 = identity.cert_sha256 or original.cert_sha256
            original.verified_at = _now()
        session.add(original)
        session.commit()

        for warning in result.verification.warnings:
            append_build_log(session, build, step="acquire", level="warn", message=warning)
        append_build_log(
            session,
            build,
            step="acquire",
            message=(
                f"artifact={result.path} container={result.container} "
                f"package={identity.package_name} version={identity.version_name} "
                f"versionCode={identity.version_code} cert={identity.cert_sha256} "
                f"source={result.source}"
            ),
        )
        return result

    def _verified_original(
        self,
        session: Session,
        app: App,
        supported_versions: Sequence[str] | None,
        *,
        require_split: bool = False,
    ) -> OriginalApk | None:
        """Newest cached original that is verified and in the supported list."""
        if not supported_versions:
            return None
        wanted = {str(version) for version in supported_versions}
        rows = session.exec(
            select(OriginalApk)
            .where(OriginalApk.app_id == app.id)
            .order_by(OriginalApk.id.desc())  # type: ignore[arg-type]
        ).all()
        for row in rows:
            if not row.path or not Path(row.path).is_file():
                continue
            if getattr(row, "verified_at", None) is None:
                continue
            if str(row.version_name or "") not in wanted:
                continue
            if require_split and not acquisition.is_split_bundle_container(
                str(row.ext or "").lstrip(".")
            ):
                continue
            return row
        return None

    async def _fallback_acquire(
        self,
        session: Session,
        build: Build,
        app: App,
        request: acquisition.AcquisitionRequest,
        supported_versions: Sequence[str] | None,
        *,
        reason: str,
        row: OriginalApk | None = None,
    ) -> acquisition.AcquisitionResult | None:
        """Re-verify a cached original; ``None`` when nothing usable exists."""
        candidate = row or self._verified_original(session, app, supported_versions)
        if candidate is None:
            return None
        append_build_log(
            session,
            build,
            step="acquire",
            level="warn",
            message=(
                f"{reason}; falling back to verified original "
                f"version={candidate.version_name} code={candidate.version_code} "
                f"path={candidate.path}"
            )[:800],
        )
        fallback_request = replace(request, input_path=Path(candidate.path), source=None)
        try:
            return await acquisition.ManualUploadAdapter(
                input_path=candidate.path
            ).acquire(fallback_request)
        except Exception as exc:  # noqa: BLE001 - the caller decides
            append_build_log(
                session,
                build,
                step="acquire",
                level="error",
                message=f"fallback original failed: {exc}"[:800],
            )
            return None

    # .. step 4 (final dedupe) -------------------------------------------
    async def _dedupe(self, session: Session, build: Build, profile: Profile, input_path: Path) -> None:
        payload = json.loads(build.bundle_versions_json or "{}")
        if not isinstance(payload, dict):
            payload = {}
        key = (
            _bundle_key(payload),
            payload.get("supported_fingerprint"),
            payload.get("profile_hash"),
            _keystore_key(payload),
            build.upstream_version_code,
        )
        published = session.exec(
            select(Build)
            .where(Build.profile_id == profile.id)
            .where(Build.status == "published")
            .order_by(Build.id.desc())  # type: ignore[arg-type]
        ).all()
        for previous in published:
            if int(previous.id or 0) == int(build.id or 0):
                continue
            previous_payload = {}
            try:
                previous_payload = json.loads(previous.bundle_versions_json or "{}")
            except (TypeError, ValueError):
                previous_payload = {}
            if not isinstance(previous_payload, dict):
                previous_payload = {}
            if (
                _bundle_key(previous_payload) == key[0]
                and previous_payload.get("supported_fingerprint") == key[1]
                and previous_payload.get("profile_hash") == key[2]
                and _keystore_key(previous_payload) == key[3]
                and previous.upstream_version_code == key[4]
            ):
                message = f"dedupe: identical to published build {previous.id} (no re-publish)"
                append_build_log(session, build, step="dedupe", message=message)
                build.status = "canceled"
                build.error = message
                build.finished_at = _now()
                session.add(build)
                session.commit()
                raise _DedupeSkip(build_id=int(build.id or 0), previous=int(previous.id or 0))

    # .. step 6 ---------------------------------------------------------
    async def _patch(
        self,
        session: Session,
        build: Build,
        app: App,
        profile: Profile,
        mpp_paths: Sequence[Path],
        options_path: Path,
        input_path: Path,
        build_dir: Path,
        log_path: Path,
    ) -> patcher.PatchOutcome:
        set_build_status(session, build, "patching", step="patch", message="patching")
        try:
            # Generate the fixed signing key on first use so a fresh install can
            # patch immediately (SPEC §2.1/§6).  Cached for the resign step.
            keystore = self.app_keystore()
        except patcher.PatchError as exc:
            raise BuildFailure("patch", str(exc)) from exc
        try:
            cli_jar = self.cli_jar
        except Exception as exc:  # noqa: BLE001 - missing jar is a build failure
            raise BuildFailure("patch", f"Morphe CLI jar is unavailable: {exc}") from exc
        request = patcher.PatchRequest(
            cli_jar=cli_jar,
            mpp_paths=list(mpp_paths),
            options_path=options_path,
            input_path=input_path,
            output_path=build_dir / "out.apk",
            result_path=build_dir / "result.json",
            keystore=keystore,
            scratch_dir=build_dir / "scratch",
            build_dir=build_dir,
            force=force_patch_allowed(app),
            timeout=self.settings.patch_timeout,
            morphe_data_dir=self.paths.morphe_data_dir,
            env=self._morphe_env(),
            log_path=log_path,
            on_pid=lambda pid: self._on_pid(session, build, pid),
        )
        self._runner = patcher.PatchRunner(request)
        try:
            outcome = await self._runner.run()
        finally:
            self._runner = None
            build.pid = None
            build.exit_code = outcome.process.returncode if "outcome" in locals() else None
            session.add(build)
            session.commit()
        append_build_log(
            session,
            build,
            step="patch",
            message=(
                f"exit={outcome.process.returncode} duration={outcome.process.duration_seconds:.1f}s "
                f"timed_out={outcome.process.timed_out}"
            ),
        )
        if outcome.process.cancelled:
            raise BuildFailure("patch", "patch process was canceled")
        if outcome.process.timed_out:
            raise BuildFailure("patch", f"patch timed out after {self.settings.patch_timeout:.0f}s", exit_code=outcome.process.returncode)
        if outcome.process.returncode != 0:
            raise BuildFailure(
                "patch",
                f"patch failed (exit={outcome.process.returncode}): {outcome.process.tail(2500)}",
                exit_code=outcome.process.returncode,
            )
        if outcome.result is None:
            raise BuildFailure("patch", "Morphe CLI did not write result.json")
        if not outcome.result.success or outcome.result.failure_count:
            raise BuildFailure(
                "patch",
                "patch reported failures: "
                + ", ".join(outcome.result.failed + outcome.result.errors)[:2000],
            )
        if not outcome.output_exists:
            raise BuildFailure("patch", f"output APK missing: {outcome.output_path}")
        append_build_log(
            session,
            build,
            step="patch",
            message=(
                f"applied={len(outcome.result.applied)} failed={len(outcome.result.failed)} "
                f"packageVersion={outcome.result.package_version}"
            ),
        )
        return outcome

    async def _resign(
        self,
        session: Session,
        build: Build,
        outcome: patcher.PatchOutcome,
        build_dir: Path,
        log_path: Path,
    ) -> patcher.PatchOutcome:
        """Enable v1+v2+v3 signatures on the patch output (CT122 / minSdk<24).

        The Morphe CLI emits v2-only APKs; ``apksigner verify`` then fails with
        ``Missing META-INF/MANIFEST.MF`` on old minSdk devices.  Signing again
        with the same fixed keystore restores v1/v2/v3 before verification.
        """
        set_build_status(
            session,
            build,
            "patching",
            step="resign",
            message="re-signing APK (v1+v2+v3)",
        )
        try:
            keystore = self.app_keystore()
            result = await patcher.resign_apk(
                apk_path=outcome.output_path,
                keystore=keystore,
                result_path=build_dir / "result.json",
                timeout=min(600.0, max(60.0, self.settings.patch_timeout)),
                env=self._morphe_env(),
                log_path=log_path,
            )
        except patcher.PatchError as exc:
            raise BuildFailure("resign", str(exc)) from exc
        append_build_log(
            session,
            build,
            step="resign",
            message=(
                f"v1+v2+v3 signed {outcome.output_path} "
                f"(exit={result.returncode}, {result.duration_seconds:.1f}s)"
            ),
        )
        return outcome

    # .. step 7 ---------------------------------------------------------
    async def _verify(
        self,
        session: Session,
        build: Build,
        outcome: patcher.PatchOutcome,
        build_dir: Path,
        log_path: Path,
    ) -> tuple[acquisition.SignerInfo, acquisition.ApkIdentity]:
        set_build_status(session, build, "patching", step="verify", message="verifying output APK")
        try:
            signer = acquisition.verify_signer(outcome.output_path)
        except acquisition.VerificationError as exc:
            raise BuildFailure("verify", str(exc)) from exc
        if not signer.verified:
            raise BuildFailure(
                "verify",
                "apksigner verify failed: " + (signer.detail or "unknown error")[:2000],
            )
        if not signer.cert_sha256:
            raise BuildFailure(
                "verify",
                "apksigner did not report the signer certificate SHA-256; "
                "AllowedAPKSigningKeys cannot be generated",
            )
        try:
            identity = acquisition.read_identity(outcome.output_path)
        except acquisition.AcquisitionError as exc:
            raise BuildFailure("verify", f"cannot read output manifest: {exc}") from exc
        if outcome.result and outcome.result.package_version and identity.version_name:
            if outcome.result.package_version != identity.version_name:
                append_build_log(
                    session,
                    build,
                    step="verify",
                    level="warn",
                    message=(
                        "result.json packageVersion "
                        f"({outcome.result.package_version}) != output versionName ({identity.version_name})"
                    ),
                )
        append_build_log(
            session,
            build,
            step="verify",
            message=(
                f"package={identity.package_name} version={identity.version_name} "
                f"versionCode={identity.version_code} signer={signer.cert_sha256}"
            ),
        )
        return signer, identity

    # .. step 8 ---------------------------------------------------------
    async def _publish(
        self,
        session: Session,
        build: Build,
        app: App,
        profile: Profile,
        *,
        output: Path,
        signer: acquisition.SignerInfo,
        identity: acquisition.ApkIdentity,
        build_dir: Path,
    ) -> publisher.PublishResult:
        set_build_status(session, build, "publishing", step="publish", message="publishing to repo")
        configured_package = getattr(profile, "output_package_id", None)
        # The patched APK's manifest is the truth: a "Change package name" patch
        # may rename the applicationId, and metadata/repo names must match it.
        output_package = (
            identity.package_name
            or configured_package
            or getattr(app, "package_name", None)
        )
        if not output_package:
            raise BuildFailure("publish", "output_package_id is empty")
        if configured_package and identity.package_name and configured_package != identity.package_name:
            append_build_log(
                session,
                build,
                step="publish",
                level="warn",
                message=(
                    f"profile.output_package_id={configured_package} but the patched APK "
                    f"ships {identity.package_name}; using the APK package id for the repo"
                ),
            )
        version_code = identity.version_code or (build.upstream_version_code or 0)
        if not version_code:
            raise BuildFailure("publish", "could not determine output versionCode")
        app_settings = self.app_settings
        summary = _setting(session, "repo_summary_template", None)
        if not isinstance(summary, str) or not summary:
            display = getattr(app, "display_name", None) or app.package_name
            summary = f"{display} (patched build)"
        self._ensure_fdroid_config(session)
        request = publisher.PublishRequest(
            app_name=getattr(app, "display_name", None) or app.package_name,
            output_package_name=str(output_package),
            output_version_code=int(version_code),
            output_version_name=identity.version_name or "",
            signed_apk=output,
            signer_sha256=signer.cert_sha256,
            categories=_setting(session, "repo_categories", ["Internet"]) or ["Internet"],
            license=_setting(session, "repo_license", "Unknown") or "Unknown",
            summary=summary,
            description=_setting(
                session,
                "repo_description_template",
                getattr(app_settings, "repo_description", "") if app_settings else "",
            )
            or "",
            website=_setting(session, "repo_website", "") or "",
            source_code=_setting(session, "repo_source_code", "") or "",
            fdroid_dir=self.paths.fdroid,
            log_path=build_dir / "fdroid.log",
            timeout=_timeout_from_settings(app_settings, "repo_update_timeout_seconds", self.settings.fdroid_timeout),
            env=self._morphe_env(),
        )
        try:
            result = await publisher.publish_apk(request, paths=self.paths)
        except publisher.PublisherError as exc:
            raise BuildFailure("publish", str(exc)) from exc
        append_build_log(
            session,
            build,
            step="publish",
            message=(
                f"apk={result.apk_path} metadata={result.metadata_path} "
                f"index={result.index_generated} fingerprint={result.fingerprint}"
            ),
        )
        return result

    def _ensure_fdroid_config(self, session: Session) -> None:
        """Create ``data/fdroid/config.yml`` (0600) before the first update."""
        config_path = self.paths.fdroid / "config.yml"
        if config_path.is_file():
            return
        settings_obj = self.app_settings
        repo_url = _setting(session, "repo_url", None) or (
            getattr(settings_obj, "repo_url", None) if settings_obj else None
        ) or "https://patchforge.lan/repo"
        repo_name = _setting(session, "repo_name", None) or (
            getattr(settings_obj, "repo_name", None) if settings_obj else None
        ) or "PatchForge"
        keystore_path = (
            getattr(settings_obj, "repo_keystore_path", None)
            if settings_obj
            else self.paths.keys / "repo.keystore"
        )
        alias = (
            getattr(settings_obj, "repo_key_alias", None) if settings_obj else None
        ) or "repo"
        dname = (
            getattr(settings_obj, "repo_key_dname", None) if settings_obj else None
        ) or "CN=PatchForge Repository,O=PatchForge,C=JP"
        try:
            publisher.ensure_repo_keystore(
                keystore_path=Path(keystore_path),
                alias=str(alias),
                dname=str(dname),
            )
        except publisher.PublisherError as exc:
            raise BuildFailure("publish", f"cannot create the repo keystore: {exc}") from exc
        try:
            publisher.write_config_yml(
                config_path,
                repo_url=str(repo_url),
                repo_name=str(repo_name),
                repo_description=str(
                    getattr(settings_obj, "repo_description", "") if settings_obj else ""
                ),
                keystore_path=Path(keystore_path),
                keyalias=str(alias),
                keydname=str(dname),
            )
        except publisher.PublisherError as exc:
            raise BuildFailure("publish", f"cannot write fdroid config.yml: {exc}") from exc
    # .. step 9 ---------------------------------------------------------
    def _record(
        self,
        session: Session,
        build: Build,
        app: App,
        profile: Profile,
        outcome: patcher.PatchOutcome,
        signer: acquisition.SignerInfo,
        identity: acquisition.ApkIdentity,
        publish_result: publisher.PublishResult,
        build_dir: Path,
    ) -> None:
        size = outcome.output_path.stat().st_size
        output_sha = acquisition.sha256_file(outcome.output_path)
        artifact = Artifact(
            build_id=int(build.id or 0),
            apk_path=str(publish_result.apk_path),
            version_name=identity.version_name or (outcome.result.package_version if outcome.result else ""),
            version_code=int(identity.version_code or build.upstream_version_code or 0),
            signer_sha256=signer.cert_sha256,
            size=size,
            published=True,
        )
        session.add(artifact)
        build.output_sha256 = output_sha
        build.status = "published"
        build.finished_at = _now()
        build.pid = None
        session.add(build)
        append_build_log(
            session,
            build,
            step="record",
            message=(
                f"published artifact version={artifact.version_name} code={artifact.version_code} "
                f"size={size} sha256={output_sha}"
            ),
        )
        session.commit()
        logger.info("build %s published as %s", build.id, publish_result.apk_path)


class _DedupeSkip(RuntimeError):
    """Internal control-flow signal: the build was canceled by dedupe."""

    def __init__(self, *, build_id: int, previous: int) -> None:
        super().__init__(f"build {build_id} deduped against {previous}")
        self.build_id = build_id
        self.previous = previous


# ---------------------------------------------------------------------------
# Heartbeat
# ---------------------------------------------------------------------------
def write_heartbeat(
    path: str | Path,
    *,
    status: str,
    current_build_id: int | None = None,
    extra: Mapping[str, Any] | None = None,
    now: datetime | None = None,
) -> dict:
    payload: dict[str, Any] = {
        "pid": os.getpid(),
        "status": status,
        "updated_at": (now or _now()).isoformat(),
        "current_build_id": current_build_id,
        "uptime_seconds": round(time.monotonic() - _STARTED_AT, 1),
    }
    if extra:
        payload.update(dict(extra))
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, target)
    return payload


_STARTED_AT = time.monotonic()
_NOTIFY_HOOK: Callable[[int], None] | None = None


def register_notify_hook(hook: Callable[[int], None] | None) -> None:
    """Register the in-process wakeup (``POST /api/builds`` bridge target)."""
    global _NOTIFY_HOOK
    _NOTIFY_HOOK = hook


def notify(build_id: int) -> dict:
    """Wake the worker when the API enqueues a build (same process only)."""
    try:
        numeric = int(build_id)
    except (TypeError, ValueError):
        numeric = 0
    hook = _NOTIFY_HOOK
    if hook is not None and numeric:
        try:
            hook(numeric)
        except Exception:  # pragma: no cover - wakeups are best effort
            logger.debug("notify hook failed", exc_info=True)
    return {"ok": True, "build_id": numeric, "notified": hook is not None}


# Alias so ``app.worker.main.enqueue`` resolves through the API bridge.
enqueue = notify


# ---------------------------------------------------------------------------
# Loops
# ---------------------------------------------------------------------------
async def worker_loop(
    *,
    executor: BuildExecutor,
    session_factory,
    settings: WorkerSettings,
    paths: Paths,
    stop_event: asyncio.Event,
    scheduler_runner=None,
    wake_event: asyncio.Event | None = None,
) -> None:
    """Poll the queue, run builds, service the scheduler and the heartbeat."""
    last_heartbeat = 0.0
    last_scheduler_poll = 0.0

    while not stop_event.is_set():
        if time.monotonic() - last_heartbeat >= settings.heartbeat_interval:
            write_heartbeat(
                paths.heartbeat_path,
                status="working" if executor.current_build_id else "idle",
                current_build_id=executor.current_build_id,
            )
            last_heartbeat = time.monotonic()

        if (
            scheduler_runner is not None
            and settings.scheduler_enabled
            and not settings.once
            and time.monotonic() - last_scheduler_poll >= settings.scheduler_poll_interval
        ):
            last_scheduler_poll = time.monotonic()
            try:
                # Honour ``scheduler_interval_minutes`` / ``next_check_at``: the
                # loop ticks every few minutes, the scan itself is 6h by default.
                if scheduler_due(session_factory, paths=paths):
                    await scheduler_runner()
            except Exception:  # noqa: BLE001 - scheduler faults must not stop the queue
                logger.exception("scheduler pass failed")

        session = session_factory()
        try:
            build = claim_next_build(session)
        finally:
            session.close()
        if build is None:
            if settings.once:
                break
            await _wait_for_work(stop_event, wake_event, settings.poll_interval)
            continue

        await executor.execute(int(build.id or 0))


    write_heartbeat(paths.heartbeat_path, status="stopped")


async def _sleep_or_stop(stop_event: asyncio.Event, seconds: float) -> None:
    try:
        await asyncio.wait_for(stop_event.wait(), timeout=seconds)
    except asyncio.TimeoutError:
        pass


async def _wait_for_work(
    stop_event: asyncio.Event,
    wake_event: asyncio.Event | None,
    seconds: float,
) -> None:
    """Sleep until the poll interval elapses, the worker stops, or a build lands."""
    if wake_event is None:
        await _sleep_or_stop(stop_event, seconds)
        return
    waiters = [asyncio.create_task(stop_event.wait()), asyncio.create_task(wake_event.wait())]
    try:
        await asyncio.wait(waiters, timeout=seconds, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in waiters:
            task.cancel()
        await asyncio.gather(*waiters, return_exceptions=True)
        wake_event.clear()


async def run_scheduler(session_factory, *, paths: Paths, cli_jar: str | Path | None = None) -> dict:
    """One scheduler pass using its own session (for the worker loop)."""
    session = session_factory()
    env = {"MORPHE_DATA_DIR": str(paths.morphe_data_dir)}
    try:
        report = await scheduler.scan_once(
            session, paths=paths, cli_jar=cli_jar, env=env, force_refresh=False
        )
        logger.info(
            "scheduler: apps=%s profiles=%s queued=%s skipped=%s errors=%s",
            report.apps_scanned,
            report.profiles_scanned,
            report.builds_queued,
            len(report.skipped),
            len(report.errors),
        )
        return report.to_dict()
    finally:
        session.close()


def scheduler_due(session_factory, *, paths: Paths | None = None) -> bool:
    session = session_factory()
    try:
        return scheduler.next_check_at(session) <= _now()
    finally:
        session.close()


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def _create_all(engine) -> None:
    try:
        SQLModel.metadata.create_all(engine)
    except Exception:  # pragma: no cover - migrations are authoritative in deployment
        logger.warning("could not create tables from SQLModel metadata", exc_info=True)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="PatchForge build worker")
    parser.add_argument("--data-dir", default=None, help="override PATCHBAY_DATA_DIR")
    parser.add_argument("--cli-jar", default=None, help="Morphe CLI jar path")
    parser.add_argument("--once", action="store_true", help="process queued builds then exit")
    parser.add_argument("--scan", action="store_true", help="also run one scheduler pass")
    parser.add_argument("--no-scheduler", action="store_true", help="disable the scheduler loop")
    parser.add_argument("--poll-interval", type=float, default=None)
    parser.add_argument("--scheduler-interval", type=float, default=None, help="seconds between scheduler polls")
    parser.add_argument("--log-level", default="INFO")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, str(args.log_level).upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    paths = (
        Paths(data=Path(args.data_dir).expanduser())
        if args.data_dir
        else paths_from_settings(None)
    )
    paths.ensure()

    # First start: create data/keys/app.keystore (+ .pass) so a build does not
    # fail with "signing keystore not found".  A missing keytool only warns.
    try:
        app_settings = None
        try:
            from app.core.config import get_settings

            app_settings = get_settings()
        except Exception:  # noqa: BLE001 - standalone worker mode
            app_settings = None
        keystore = patcher.ensure_app_keystore(app_keystore_target(paths, app_settings))
        logger.info("app signing keystore ready: %s", keystore.path)
    except Exception:  # noqa: BLE001 - never block startup on keystore bootstrap
        logger.warning(
            "automatic app keystore creation failed; the first patch will retry",
            exc_info=True,
        )

    engine = try_import_core_engine() or create_engine_for(data_dir=paths.data)
    _create_all(engine)

    def session_factory() -> Session:
        return Session(engine, expire_on_commit=False)

    with Session(engine) as session:
        recover_stale_builds(session)

    settings = WorkerSettings.from_env(once=bool(args.once))
    if args.poll_interval:
        settings.poll_interval = args.poll_interval
    if args.scheduler_interval:
        settings.scheduler_poll_interval = args.scheduler_interval
    if args.no_scheduler:
        settings.scheduler_enabled = False

    executor = BuildExecutor(
        paths=paths,
        session_factory=session_factory,
        worker_settings=settings,
        cli_jar=args.cli_jar,
    )

    async def scheduler_runner() -> None:
        await run_scheduler(session_factory, paths=paths, cli_jar=args.cli_jar)

    async def _run() -> int:
        stop_event = asyncio.Event()
        wake_event = asyncio.Event()
        register_notify_hook(lambda _build_id: wake_event.set())
        loop = asyncio.get_running_loop()
        def _request_stop() -> None:
            # Cancel the running patch process group before shutting down.
            executor.cancel_current()
            stop_event.set()

        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, _request_stop)
            except (NotImplementedError, RuntimeError):  # pragma: no cover - Windows
                pass
        if args.scan:
            try:
                await scheduler_runner()
            except Exception:  # noqa: BLE001
                logger.exception("initial scheduler pass failed")
        try:
            await worker_loop(
                executor=executor,
                session_factory=session_factory,
                settings=settings,
                paths=paths,
                stop_event=stop_event,
                scheduler_runner=scheduler_runner,
                wake_event=wake_event,
            )
        finally:
            register_notify_hook(None)
            executor.close()
        return 0

    try:
        return asyncio.run(_run())
    except KeyboardInterrupt:  # pragma: no cover
        return 130


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
