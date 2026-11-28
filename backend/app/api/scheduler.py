"""Scheduler status / manual trigger (SPEC §5, §8, §7 Dashboard).

Only apps with ``enabled=true`` are monitored; a build is queued automatically
only when the app has ``auto_patch`` and the profile has ``auto_apply``.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from sqlmodel import Session, func, select

from app.api.deps import SessionDep, SettingsDep
from app.core.bridge import as_dict, available, call, service_paths
from app.core.setting_keys import (
    DEFAULT_CHECK_INTERVAL_MINUTES,
    SCHEDULER_INTERVAL_MINUTES,
    SCHEDULER_LAST_RESULT,
    SCHEDULER_LAST_RUN_AT,
)
from app.core.settings_store import get_setting, set_setting
from app.models.schemas import SchedulerRunAccepted, SchedulerStatus
from app.models.tables import App, PatchSource, Profile

router = APIRouter(prefix="/api/scheduler", tags=["scheduler"])


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_dt(value) -> datetime | None:  # noqa: ANN001
    if isinstance(value, datetime):
        return value
    if not isinstance(value, str):
        return None
    text = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def interval_minutes(session: Session, settings) -> int:  # noqa: ANN001
    stored = get_setting(session, SCHEDULER_INTERVAL_MINUTES)
    if isinstance(stored, int) and stored >= 1:
        return stored
    stored_default = get_setting(session, DEFAULT_CHECK_INTERVAL_MINUTES)
    if isinstance(stored_default, int) and stored_default >= 1:
        return stored_default
    return settings.default_check_interval_minutes


@router.get("/status", response_model=SchedulerStatus)
def scheduler_status(session: SessionDep, settings: SettingsDep) -> SchedulerStatus:
    minutes = interval_minutes(session, settings)
    last_run = _parse_dt(get_setting(session, SCHEDULER_LAST_RUN_AT))
    now = _now()
    if last_run is None:
        next_run = now + timedelta(minutes=minutes)
    else:
        next_run = last_run + timedelta(minutes=minutes)

    monitored = int(
        session.exec(select(func.count(App.id)).where(App.enabled == True)).one()  # noqa: E712
    )
    auto_patch_apps = int(
        session.exec(
            select(func.count(App.id))
            .where(App.enabled == True)  # noqa: E712
            .where(App.auto_patch == True)  # noqa: E712
        ).one()
    )
    enabled_sources = int(
        session.exec(select(func.count(PatchSource.id)).where(PatchSource.enabled == True)).one()  # noqa: E712
    )
    auto_apply_profiles = int(
        session.exec(select(func.count(Profile.id)).where(Profile.auto_apply == True)).one()  # noqa: E712
    )

    service = call(["app.services.scheduler.scheduler_status"], session)
    payload = as_dict(service.value)
    if payload:
        minutes = int(payload.get("interval_minutes") or minutes)
        next_run = _parse_dt(payload.get("next_check_at")) or next_run
        last_run = _parse_dt(payload.get("last_run_at")) or last_run
        monitored = int(payload.get("monitored_apps") or monitored)
        auto_apply_profiles = int(payload.get("auto_apply_profiles") or auto_apply_profiles)
    last_result = payload.get("last_scan") if payload else None
    if last_result is None:
        last_result = get_setting(session, SCHEDULER_LAST_RESULT)

    return SchedulerStatus(
        interval_minutes=minutes,
        next_run_at=next_run,
        last_run_at=last_run,
        monitored_apps=monitored,
        auto_patch_apps=auto_patch_apps,
        enabled_sources=enabled_sources,
        auto_apply_profiles=auto_apply_profiles,
        last_result=last_result,
        service_available=available(
            [
                "app.services.scheduler.run_all",
                "app.services.scheduler.run_once",
                "app.services.scheduler.scan_once",
            ]
        ),
        checked_at=now,
    )


@router.post("/run", response_model=SchedulerRunAccepted, status_code=202)
def run_scheduler(session: SessionDep, settings: SettingsDep):
    started_at = _now()
    paths = service_paths(settings)
    result = call(
        ["app.services.scheduler.run_all", "app.services.scheduler.run_once"],
        session,
        paths=paths,
    )
    if not result.available:
        # ``scan_once`` is the lower-level scanner; it still refreshes sources.
        result = call(["app.services.scheduler.scan_once"], session, paths=paths)
    set_setting(session, SCHEDULER_LAST_RUN_AT, started_at.isoformat())
    if not result.ok:
        set_setting(
            session,
            SCHEDULER_LAST_RESULT,
            {
                "status": "unavailable" if not result.available else "error",
                "at": started_at.isoformat(),
                "detail": result.error,
            },
        )
        session.commit()
        return JSONResponse(
            status_code=202,
            content=SchedulerRunAccepted(
                accepted=True,
                service_available=result.available,
                status="deferred" if not result.available else "error",
                started_at=started_at,
                message="scheduler service is not implemented yet"
                if not result.available
                else "scheduler run failed",
                detail=result.error,
            ).model_dump(mode="json"),
        )

    payload = as_dict(result.value) or {"status": "ok"}
    payload.setdefault("at", started_at.isoformat())
    set_setting(session, SCHEDULER_LAST_RESULT, payload)
    session.commit()
    return JSONResponse(
        status_code=202,
        content=SchedulerRunAccepted(
            accepted=True,
            service_available=True,
            status="running",
            started_at=started_at,
            message=payload.get("message"),
        ).model_dump(mode="json"),
    )


@router.get("/heartbeat", response_model=dict)
def worker_heartbeat(settings: SettingsDep) -> dict:
    """Worker liveness from the heartbeat file written by the worker loop."""
    path = settings.data_dir / "worker-heartbeat.json"
    if not path.is_file():
        return {"alive": False, "path": str(path), "heartbeat": None}
    try:
        import json

        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"alive": False, "path": str(path), "heartbeat": None}
    at = _parse_dt(
        (payload.get("at") or payload.get("updated_at")) if isinstance(payload, dict) else None
    )
    status = payload.get("status") if isinstance(payload, dict) else None
    fresh = bool(at and abs((_now() - at).total_seconds()) <= 300)
    alive = fresh and status not in {"stopped", "error"}
    return {
        "alive": alive,
        "fresh": fresh,
        "status": status,
        "pid": payload.get("pid") if isinstance(payload, dict) else None,
        "current_build_id": payload.get("current_build_id") if isinstance(payload, dict) else None,
        "updated_at": at,
        "path": str(path),
        "heartbeat": payload,
    }
