"""Runtime settings (SPEC §8, §10).

``GET`` returns the effective values (defaults merged with ``setting`` rows),
secret *flags* only, and filesystem/disk diagnostics for the Settings screen.
``PATCH`` writes whitelisted keys.  There is no authentication (LAN-only
deployment), so no credential endpoints or password-rotation fields exist.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any

from fastapi import APIRouter
from sqlmodel import Session

from app.api.deps import SessionDep, SettingsDep, http_error
from app.core.bridge import inventory
from app.core.db import db_file_size
from app.core.setting_keys import (
    DEFAULT_CHECK_INTERVAL_MINUTES,
    JUSTAPK_VERSION,
    EDITABLE_KEYS,
    FLAT_ALIASES,
    REPO_DESCRIPTION,
    REPO_FINGERPRINT,
    REPO_NAME,
    REPO_URL,
    SCHEDULER_INTERVAL_MINUTES,
)
from app.core.settings_store import get_setting, set_setting
from app.models.schemas import SettingsRead, SettingsUpdate

router = APIRouter(prefix="/api/settings", tags=["settings"])

INT_KEYS = {SCHEDULER_INTERVAL_MINUTES, DEFAULT_CHECK_INTERVAL_MINUTES}

DEFAULTS: dict[str, Any] = {}


def _defaults(settings) -> dict[str, Any]:  # noqa: ANN001
    return {
        REPO_NAME: settings.repo_name,
        REPO_DESCRIPTION: settings.repo_description,
        REPO_URL: settings.repo_url,
        REPO_FINGERPRINT: None,
        SCHEDULER_INTERVAL_MINUTES: settings.scheduler_interval_minutes,
        DEFAULT_CHECK_INTERVAL_MINUTES: settings.default_check_interval_minutes,
    }


def _effective(session: Session, settings) -> dict[str, Any]:  # noqa: ANN001
    values = _defaults(settings)
    for key in EDITABLE_KEYS:
        stored = get_setting(session, key)
        if stored is not None:
            values[key] = stored
    return values


def _tree_size(path) -> int:  # noqa: ANN001
    total = 0
    try:
        for child in Path(path).rglob("*"):
            if child.is_file():
                try:
                    total += child.stat().st_size
                except OSError:
                    continue
    except OSError:
        return 0
    return total


def _payload(session: Session, settings) -> SettingsRead:  # noqa: ANN001
    values = _effective(session, settings)
    run = None
    try:
        usage = shutil.disk_usage(settings.data_dir)
        run = usage
    except OSError:
        run = None
    fingerprint = get_setting(session, REPO_FINGERPRINT)
    return SettingsRead(
        default_check_interval_minutes=values.get(DEFAULT_CHECK_INTERVAL_MINUTES),
        scheduler_interval_minutes=values.get(SCHEDULER_INTERVAL_MINUTES),
        check_interval_minutes=values.get(SCHEDULER_INTERVAL_MINUTES),
        disk_used_bytes=_tree_size(settings.data_dir),
        disk_total_bytes=run.total if run else None,
        disk_free_bytes=run.free if run else None,
        data_dir=str(settings.data_dir),
        db_path=str(settings.db_path),
        repo_dir=str(settings.repo_dir),
        repo_name=values.get(REPO_NAME),
        repo_description=values.get(REPO_DESCRIPTION),
        repo_url=values.get(REPO_URL),
        repo_fingerprint=str(fingerprint) if fingerprint else None,
        justapk_available=bool(shutil.which(settings.justapk_bin)),
        justapk_version=get_setting(session, JUSTAPK_VERSION),
        
        settings={**settings.public_dict(), **values},
        editable=values,
        access={
            "mode": "none",
            "reason": "LAN-only deployment without authentication",
        },
        paths={
            **settings.redacted_dump(),
            "frontend_dist": str(settings.frontend_dist),
            "db_size": db_file_size(settings),
            "disk_total": shutil.disk_usage(settings.data_dir).total
            if settings.data_dir.exists()
            else None,
            "disk_free": shutil.disk_usage(settings.data_dir).free
            if settings.data_dir.exists()
            else None,
        },
        services=inventory(),
    )


@router.get("", response_model=SettingsRead)
def get_settings_view(session: SessionDep, settings: SettingsDep) -> SettingsRead:
    return _payload(session, settings)


def _coerce_int(key: str, value: Any) -> int:
    try:
        coerced = int(value)
    except (TypeError, ValueError) as exc:
        raise http_error(422, f"{key} must be an integer") from exc
    if key in {SCHEDULER_INTERVAL_MINUTES, DEFAULT_CHECK_INTERVAL_MINUTES} and coerced < 1:
        raise http_error(422, f"{key} must be >= 1")
    return coerced


@router.patch("", response_model=SettingsRead)
def patch_settings(
    payload: SettingsUpdate,
    session: SessionDep,
    settings: SettingsDep,
) -> SettingsRead:
    updates: dict[str, Any] = {}

    for key, value in (payload.settings or {}).items():
        resolved = FLAT_ALIASES.get(key, key)
        if resolved not in EDITABLE_KEYS:
            raise http_error(422, f"{key!r} is not an editable setting")
        updates[resolved] = _coerce_int(resolved, value) if resolved in INT_KEYS else value

    for alias, key in FLAT_ALIASES.items():
        extra = getattr(payload, alias, None)
        if extra is not None:
            updates[key] = _coerce_int(key, extra) if key in INT_KEYS else extra

    # Reject unknown extra fields so typos are visible instead of silently dropped.
    for extra_key in (payload.model_extra or {}).keys():
        if extra_key not in FLAT_ALIASES:
            raise http_error(422, f"unknown settings field {extra_key!r}")

    if DEFAULT_CHECK_INTERVAL_MINUTES in updates:
        # The UI writes the "default check interval"; the scheduler reads
        # ``scheduler.interval_minutes`` first, so keep both in lockstep.
        updates[SCHEDULER_INTERVAL_MINUTES] = updates[DEFAULT_CHECK_INTERVAL_MINUTES]

    for key, value in updates.items():
        set_setting(session, key, value)

    session.commit()
    return _payload(session, settings)


@router.post("/justapk-test", response_model=dict)
def justapk_test(session: SessionDep, settings: SettingsDep) -> dict:
    """``justapk --version`` smoke test (Settings screen, SPEC §7)."""
    binary = shutil.which(settings.justapk_bin) or settings.justapk_bin
    try:
        completed = subprocess.run(
            [binary, "--version"],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "available": False, "version": None, "detail": f"{type(exc).__name__}: {exc}"}
    version = (completed.stdout or completed.stderr or "").strip().splitlines()
    version_text = version[0].strip() if version else None
    ok = completed.returncode == 0
    if version_text:
        set_setting(session, JUSTAPK_VERSION, version_text)
        session.commit()
    return {
        "ok": ok,
        "available": ok,
        "version": version_text,
        "returncode": completed.returncode,
        "detail": None if ok else (completed.stderr or "").strip()[:500] or None,
    }


router.add_api_route("/test-justapk", justapk_test, methods=["POST"], response_model=dict, include_in_schema=False)


@router.get("/schema", response_model=dict)
def settings_schema() -> dict:
    """Which keys are writable and what they mean (for the UI form)."""
    return {
        "editable": list(EDITABLE_KEYS),
        "integer_keys": sorted(INT_KEYS),
        "aliases": FLAT_ALIASES,
    }
