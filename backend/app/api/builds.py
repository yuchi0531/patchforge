"""Build queue endpoints (SPEC §5, §8).

The build row *is* the queue entry: ``POST /api/builds`` writes ``queued`` and
returns ``202 {build_id}``; the single worker consumes it.  Logs are polled with
``GET /api/builds/{id}/logs?offset=`` (DB summary first, then
``data/builds/<id>/log.txt``), and cancel uses ``killpg`` on the stored pid.
"""

from __future__ import annotations

import logging
import os
import signal
from pathlib import Path

from fastapi import APIRouter, Query, Response
from fastapi.responses import FileResponse, JSONResponse
from sqlmodel import Session, func, select

from app.api.deps import SessionDep, SettingsDep, conflict, http_error, not_found
from app.api.profiles import ensure_options_file, validate_sources
from app.core.bridge import call
from app.models.schemas import (
    BuildAccepted,
    BuildCancelled,
    BuildCreate,
    BuildDetail,
    BuildLogLine,
    BuildLogsResponse,
    BuildRead,
    ArtifactRead,
    loads_list,
)
from app.models.tables import (
    ACTIVE_BUILD_STATUSES,
    TERMINAL_BUILD_STATUSES,
    App,
    Artifact,
    Build,
    BuildLog,
    Profile,
    utcnow,
)

router = APIRouter(prefix="/api/builds", tags=["builds"])
logger = logging.getLogger("patchforge.builds")

ARTIFACT_MEDIA_TYPE = "application/vnd.android.package-archive"
DEFAULT_LOG_LIMIT = 500
MAX_LOG_LIMIT = 2000


# ------------------------------------------------------------------ helpers
def _find_build(session: Session, build_id: int) -> Build:
    row = session.get(Build, build_id)
    if row is None:
        raise not_found("build", build_id)
    return row


def _find_profile(session: Session, profile_id: int) -> Profile:
    row = session.get(Profile, profile_id)
    if row is None:
        raise not_found("profile", profile_id)
    return row


PROGRESS_BY_STATUS = {
    "queued": 5,
    "running": 40,
    "fetching": 25,
    "patching": 65,
    "publishing": 85,
    "published": 100,
    "failed": 100,
    "canceled": 100,
}


def _last_log_step(session: Session, build_id: int) -> str | None:
    row = session.exec(
        select(BuildLog)
        .where(BuildLog.build_id == build_id)
        .order_by(BuildLog.id.desc())  # type: ignore[arg-type]
    ).first()
    return row.step if row is not None else None


def _build_read(session: Session, row: Build) -> BuildRead:
    extra: dict = {}
    profile = session.get(Profile, row.profile_id)
    if profile is not None:
        extra["profile_name"] = profile.name
        app_row = session.get(App, profile.app_id)
        if app_row is not None:
            extra["app_id"] = app_row.id
            extra["package_name"] = app_row.package_name
    count = session.exec(
        select(func.count(Artifact.id)).where(Artifact.build_id == row.id)
    ).one()
    extra["artifact_count"] = int(count)
    extra["step"] = _last_log_step(session, row.id)
    extra["progress"] = PROGRESS_BY_STATUS.get(row.status)
    return BuildRead.from_row(row, **extra)


def _artifact_rows(session: Session, build_id: int) -> list[Artifact]:
    return list(
        session.exec(
            select(Artifact)
            .where(Artifact.build_id == build_id)
            .order_by(Artifact.id)  # type: ignore[arg-type]
        ).all()
    )


def _log_file(settings, build_id: int) -> Path:  # noqa: ANN001
    return settings.builds_dir / str(build_id) / "log.txt"


def _db_logs(session: Session, build_id: int) -> list[BuildLog]:
    return list(
        session.exec(
            select(BuildLog)
            .where(BuildLog.build_id == build_id)
            .order_by(BuildLog.id)  # type: ignore[arg-type]
        ).all()
    )


def _log_lines_from_file(path: Path, offset: int, limit: int) -> tuple[list[BuildLogLine], int]:
    if not path.is_file():
        return [], 0
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return [], 0
    lines = text.splitlines()
    window = lines[offset : offset + limit]
    return [
        BuildLogLine(id=None, step="cli", level="info", message=line, created_at=None)
        for line in window
    ], len(lines)


def _kill_group(pid: int) -> str | None:
    """Terminate a build's process group; returns an error string on failure."""
    result = call(["app.services.proc.kill_group", "app.services.patcher.kill_group"], pid)
    if result.ok:
        return None
    try:
        os.killpg(os.getpgid(pid), signal.SIGTERM)
        return None
    except (ProcessLookupError, PermissionError, OSError) as exc:
        logger.info("killpg(%s) failed: %s", pid, exc)
        return f"{type(exc).__name__}: {exc}"


def _active_build_for_profile(session: Session, profile_id: int) -> Build | None:
    statement = (
        select(Build)
        .where(Build.profile_id == profile_id)
        .where(Build.status.in_(sorted(ACTIVE_BUILD_STATUSES)))  # type: ignore[attr-defined]
        .order_by(Build.id.desc())  # type: ignore[arg-type]
    )
    return session.exec(statement).first()


def _enqueue(session: Session, profile: Profile, trigger: str, force: bool | None) -> Build:
    row = Build(
        profile_id=profile.id,
        trigger=trigger,
        status="queued",
        bundle_versions_json="{}",
    )
    session.add(row)
    session.commit()
    session.refresh(row)
    call(["app.worker.queue.notify", "app.worker.main.notify", "app.worker.main.enqueue"], row.id)
    return row


# ----------------------------------------------------------------- endpoints
@router.post("", response_model=BuildAccepted, status_code=202)
def create_build(payload: BuildCreate, session: SessionDep, settings: SettingsDep):
    profile = _find_profile(session, payload.profile_id)
    source_ids = [int(item) for item in loads_list(profile.enabled_sources_json)]
    validate_sources(session, source_ids)
    if len(source_ids) > 1 and not profile.acknowledged_multi_source:
        raise conflict(
            "profile uses multiple sources without acknowledgement; "
            "set acknowledged_multi_source=true first"
        )
    ensure_options_file(session, settings, profile)

    if payload.trigger == "manual":
        active = _active_build_for_profile(session, profile.id)
        if active is not None:
            raise conflict(
                f"profile {profile.id} already has an active build (id={active.id}, status={active.status})"
            )
    row = _enqueue(session, profile, payload.trigger, payload.force)
    return JSONResponse(
        status_code=202,
        content=BuildAccepted(
            build_id=row.id,
            profile_id=profile.id,
            status=row.status,
            trigger=row.trigger,
            queued=True,
        ).model_dump(mode="json"),
    )


@router.get("", response_model=list[BuildRead])
def list_builds(
    session: SessionDep,
    status: str | None = Query(default=None),
    profile_id: int | None = Query(default=None),
    trigger: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
) -> list[BuildRead]:
    statement = select(Build).order_by(Build.id.desc()).offset(offset).limit(limit)  # type: ignore[arg-type]
    if status:
        statuses = [part.strip() for part in status.split(",") if part.strip()]
        statement = statement.where(Build.status.in_(statuses))  # type: ignore[attr-defined]
    if profile_id is not None:
        statement = statement.where(Build.profile_id == profile_id)
    if trigger:
        statement = statement.where(Build.trigger == trigger)
    return [_build_read(session, row) for row in session.exec(statement).all()]


@router.get("/{build_id}")
def get_build(build_id: int, session: SessionDep, settings: SettingsDep) -> JSONResponse:
    row = _find_build(session, build_id)
    build = _build_read(session, row)
    db_logs = _db_logs(session, build_id)
    if db_logs:
        tail = [
            BuildLogLine(
                id=entry.id,
                build_id=build_id,
                step=entry.step,
                level=entry.level,
                message=entry.message,
                created_at=entry.created_at,
            )
            for entry in db_logs[-200:]
        ]
        log_count = len(db_logs)
    else:
        tail, log_count = _log_lines_from_file(_log_file(settings, build_id), 0, 200)
        tail = [
            line.model_copy(update={"build_id": build_id}) for line in tail
        ]
    artifacts = [ArtifactRead.from_row(item) for item in _artifact_rows(session, build_id)]
    detail = BuildDetail(
        **build.model_dump(),
        logs=tail,
        log_count=log_count,
        artifacts=artifacts,
    )
    payload = detail.model_dump(mode="json")
    # Frontend ``BuildDetail`` contract: {build, logs, artifacts}; flat fields
    # stay for compatibility with simple clients.
    payload["build"] = build.model_dump(mode="json")
    return JSONResponse(content=payload)


@router.get("/{build_id}/logs", response_model=BuildLogsResponse)
def get_build_logs(
    build_id: int,
    session: SessionDep,
    settings: SettingsDep,
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=DEFAULT_LOG_LIMIT, ge=1, le=MAX_LOG_LIMIT),
    source: str = Query(default="auto", pattern="^(auto|db|file)$"),
) -> BuildLogsResponse:
    row = _find_build(session, build_id)
    db_logs = _db_logs(session, build_id)
    if source in {"auto", "db"} and db_logs:
        total = len(db_logs)
        window = db_logs[offset : offset + limit]
        lines = [
            BuildLogLine(
                id=entry.id,
                build_id=row.id,
                step=entry.step,
                level=entry.level,
                message=entry.message,
                created_at=entry.created_at,
            )
            for entry in window
        ]
        next_offset = offset + len(lines)
        return BuildLogsResponse(
            build_id=row.id,
            offset=offset,
            limit=limit,
            total=total,
            next_offset=next_offset,
            eof=next_offset >= total,
            lines=lines,
        )
    if source == "db":
        return BuildLogsResponse(build_id=row.id, offset=offset, limit=limit)

    lines, total = _log_lines_from_file(_log_file(settings, build_id), offset, limit)
    lines = [line.model_copy(update={"build_id": row.id}) for line in lines]
    next_offset = offset + len(lines)
    return BuildLogsResponse(
        build_id=row.id,
        offset=offset,
        limit=limit,
        total=total,
        next_offset=next_offset,
        eof=next_offset >= total,
        lines=lines,
    )


@router.post("/{build_id}/retry", response_model=BuildAccepted, status_code=202)
def retry_build(build_id: int, session: SessionDep, settings: SettingsDep):
    row = _find_build(session, build_id)
    profile = _find_profile(session, row.profile_id)
    source_ids = [int(item) for item in loads_list(profile.enabled_sources_json)]
    validate_sources(session, source_ids)
    ensure_options_file(session, settings, profile)
    new_row = _enqueue(session, profile, "manual", profile.force)
    new_row.error = f"retry of build {row.id}" if row.status == "failed" else new_row.error
    session.add(new_row)
    session.commit()
    session.refresh(new_row)
    return JSONResponse(
        status_code=202,
        content=BuildAccepted(
            build_id=new_row.id,
            profile_id=profile.id,
            status=new_row.status,
            trigger=new_row.trigger,
            queued=True,
        ).model_dump(mode="json"),
    )


@router.post("/{build_id}/cancel", response_model=BuildCancelled)
def cancel_build(build_id: int, session: SessionDep) -> BuildCancelled:
    row = _find_build(session, build_id)
    if row.status in TERMINAL_BUILD_STATUSES:
        raise conflict(f"build {build_id} is already {row.status}")

    error_detail: str | None = None
    if row.pid:
        error_detail = _kill_group(int(row.pid))
    row.status = "canceled"
    row.finished_at = utcnow()
    if error_detail:
        row.error = f"cancel requested; process cleanup reported: {error_detail}"
    else:
        row.error = row.error or "canceled by user"
    session.add(row)
    session.commit()
    session.refresh(row)
    _log(session, row.id, "cancel", "warn", "build canceled by user")
    return BuildCancelled(**_build_read(session, row).model_dump())


def _log(session: Session, build_id: int, step: str, level: str, message: str) -> None:
    session.add(BuildLog(build_id=build_id, step=step, level=level, message=message))
    session.commit()


def _artifact_response(session: Session, build_id: int, *, head: bool) -> Response:
    _find_build(session, build_id)
    artifacts = [item for item in _artifact_rows(session, build_id) if item.apk_path]
    published = [item for item in artifacts if item.published]
    candidate = (published or artifacts or [None])[-1]
    if candidate is None:
        raise http_error(404, f"build {build_id} has no artifact yet")
    path = Path(candidate.apk_path)
    if not path.is_file():
        raise http_error(404, f"artifact file is missing for build {build_id}")
    headers = {
        "Cache-Control": "private, max-age=0, must-revalidate",
        "Content-Disposition": f'attachment; filename="{path.name}"',
    }
    if head:
        stat = path.stat()
        return Response(
            status_code=200,
            media_type=ARTIFACT_MEDIA_TYPE,
            headers={**headers, "Content-Length": str(stat.st_size)},
        )
    return FileResponse(
        path,
        media_type=ARTIFACT_MEDIA_TYPE,
        filename=path.name,
        headers=headers,
    )


@router.get("/{build_id}/artifact")
def download_artifact(build_id: int, session: SessionDep) -> Response:
    return _artifact_response(session, build_id, head=False)


@router.head("/{build_id}/artifact")
def head_artifact(build_id: int, session: SessionDep) -> Response:
    return _artifact_response(session, build_id, head=True)
