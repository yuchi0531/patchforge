"""App management endpoints (SPEC §8, §4 ``app`` table).

``supported_versions`` caches ``list-versions -x``; ``version_policy`` decides
whether an unsupported latest upstream version may be patched with ``--force``
(``force_latest``) or must wait for a manual upload (``latest_supported``).
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Query
from sqlmodel import Session, delete, func, select

from app.api.deps import SessionDep, SettingsDep, conflict, http_error, not_found
from app.core.bridge import call
from app.models.schemas import (
    AppCreate,
    AppRead,
    AppUpdate,
    MessageResponse,
    ResolvedVersion,
    ResolveVersionsResponse,
    dump_json,
    loads_list,
)
from app.models.tables import App, Artifact, Build, BuildLog, OriginalApk, Profile, utcnow

router = APIRouter(prefix="/api/apps", tags=["apps"])


def _find_app(session: Session, app_id: int) -> App:
    row = session.get(App, app_id)
    if row is None:
        raise not_found("app", app_id)
    return row


def _profile_count(session: Session, app_id: int) -> int:
    return int(session.exec(select(func.count(Profile.id)).where(Profile.app_id == app_id)).one())


def _to_read(session: Session, row: App) -> AppRead:
    return AppRead.from_row(row, profile_count=_profile_count(session, row.id))


@router.get("", response_model=list[AppRead])
def list_apps(
    session: SessionDep,
    enabled_only: bool = Query(default=False),
    auto_patch_only: bool = Query(default=False),
) -> list[AppRead]:
    statement = select(App).order_by(App.display_name, App.package_name)  # type: ignore[arg-type]
    if enabled_only:
        statement = statement.where(App.enabled == True)  # noqa: E712
    if auto_patch_only:
        statement = statement.where(App.auto_patch == True)  # noqa: E712
    return [_to_read(session, row) for row in session.exec(statement).all()]


@router.post("", response_model=AppRead, status_code=201)
def create_app(payload: AppCreate, session: SessionDep, settings: SettingsDep) -> AppRead:
    existing = session.exec(select(App).where(App.package_name == payload.package_name)).first()
    if existing is not None:
        raise conflict(f"app {payload.package_name} already exists (id={existing.id})")
    row = App(
        package_name=payload.package_name,
        display_name=payload.display_name,
        enabled=payload.enabled,
        required_input_type=payload.required_input_type,
        acquisition_source=payload.acquisition_source,
        supported_versions_json=dump_json(payload.supported_versions),
        pinned_cert_sha256=payload.pinned_cert_sha256,
        version_policy=payload.version_policy,
        auto_patch=payload.auto_patch,
    )
    session.add(row)
    session.commit()
    session.refresh(row)
    return _to_read(session, row)


@router.get("/{app_id}", response_model=AppRead)
def get_app(app_id: int, session: SessionDep) -> AppRead:
    return _to_read(session, _find_app(session, app_id))


@router.patch("/{app_id}", response_model=AppRead)
def update_app(app_id: int, payload: AppUpdate, session: SessionDep) -> AppRead:
    row = _find_app(session, app_id)
    data = payload.model_dump(exclude_unset=True)
    if "supported_versions" in data:
        row.supported_versions_json = dump_json(data.pop("supported_versions"))
    if "package_name" in data and data["package_name"] != row.package_name:
        clash = session.exec(select(App).where(App.package_name == data["package_name"])).first()
        if clash is not None and clash.id != row.id:
            raise conflict(f"app {data['package_name']} already exists (id={clash.id})")
    for key, value in data.items():
        setattr(row, key, value)
    session.add(row)
    session.commit()
    session.refresh(row)
    return _to_read(session, row)


@router.delete("/{app_id}", response_model=MessageResponse)
def delete_app(app_id: int, session: SessionDep) -> MessageResponse:
    row = _find_app(session, app_id)
    # Cascade by hand so ``PRAGMA foreign_keys=ON`` stays satisfied.
    profile_ids = [
        profile.id for profile in session.exec(select(Profile).where(Profile.app_id == app_id)).all()
    ]
    build_ids = [
        build.id
        for build in session.exec(select(Build).where(Build.profile_id.in_(profile_ids))).all()
    ] if profile_ids else []
    for build_id in build_ids:
        session.exec(delete(BuildLog).where(BuildLog.build_id == build_id))  # type: ignore[arg-type]
        session.exec(delete(Artifact).where(Artifact.build_id == build_id))  # type: ignore[arg-type]
        session.exec(delete(Build).where(Build.id == build_id))  # type: ignore[arg-type]
    for profile_id in profile_ids:
        session.delete(session.get(Profile, profile_id))
    session.exec(delete(OriginalApk).where(OriginalApk.app_id == app_id))  # type: ignore[arg-type]
    session.delete(row)
    session.commit()
    return MessageResponse(ok=True, message=f"app {app_id} deleted")


def _versions_from_service(value: Any) -> list[ResolvedVersion]:
    items: list[dict] = []
    if isinstance(value, list):
        items = [item for item in value if isinstance(item, dict)]
    elif isinstance(value, dict):
        raw = value.get("versions")
        if isinstance(raw, list):
            items = [item for item in raw if isinstance(item, dict)]
    versions: list[ResolvedVersion] = []
    for item in items:
        version = str(item.get("version") or item.get("version_name") or item.get("name") or "").strip()
        if not version:
            continue
        code = item.get("version_code") or item.get("versionCode")
        try:
            code_int = int(code) if code is not None else None
        except (TypeError, ValueError):
            code_int = None
        versions.append(
            ResolvedVersion(
                version=version,
                name=item.get("name") or item.get("display_name"),
                version_code=code_int,
                experimental=bool(item.get("experimental") or item.get("is_experimental")),
            )
        )
    return versions


def _versions_from_cache(row: App) -> list[ResolvedVersion]:
    versions: list[ResolvedVersion] = []
    for item in loads_list(row.supported_versions_json):
        if isinstance(item, dict):
            version = str(item.get("version") or item.get("version_name") or "").strip()
            if not version:
                continue
            code = item.get("version_code")
            try:
                code_int = int(code) if code is not None else None
            except (TypeError, ValueError):
                code_int = None
            versions.append(
                ResolvedVersion(
                    version=version,
                    name=item.get("name"),
                    version_code=code_int,
                    experimental=bool(item.get("experimental")),
                )
            )
        else:
            text = str(item).strip()
            if text:
                versions.append(ResolvedVersion(version=text))
    return versions


@router.post("/{app_id}/resolve-versions", response_model=ResolveVersionsResponse)
def resolve_versions(app_id: int, session: SessionDep, settings: SettingsDep) -> ResolveVersionsResponse:
    row = _find_app(session, app_id)
    result = call(
        [
            "app.services.sources.resolve_versions",
            "app.services.acquisition.resolve_versions",
        ],
        session,
        row,
        settings,
    )
    if result.ok:
        versions = _versions_from_service(result.value)
        if versions:
            row.supported_versions_json = dump_json([v.model_dump() for v in versions])
            session.add(row)
            session.commit()
        return ResolveVersionsResponse(
            app_id=row.id,
            package_name=row.package_name,
            service_available=True,
            versions=versions,
        )
    return ResolveVersionsResponse(
        app_id=row.id,
        package_name=row.package_name,
        service_available=result.available,
        versions=_versions_from_cache(row),
        detail=result.error,
    )


@router.post("/{app_id}/check-supported", response_model=ResolveVersionsResponse)
def check_supported(app_id: int, session: SessionDep, settings: SettingsDep) -> ResolveVersionsResponse:
    """Alias kept for clients that call the endpoint by its older name."""
    return resolve_versions(app_id, session, settings)


@router.post("/{app_id}/verify-cert", response_model=MessageResponse)
def verify_cert(app_id: int, session: SessionDep, settings: SettingsDep) -> MessageResponse:
    """Pin the developer certificate of the newest verified original."""
    row = _find_app(session, app_id)
    original = session.exec(
        select(OriginalApk)
        .where(OriginalApk.app_id == app_id)
        .order_by(OriginalApk.id.desc())  # type: ignore[arg-type]
    ).first()
    if original is None:
        raise http_error(404, f"no original APK stored for app {row.package_name}")
    if not original.cert_sha256:
        raise http_error(409, "the stored original has no certificate digest yet")
    row.pinned_cert_sha256 = original.cert_sha256
    session.add(row)
    session.commit()
    return MessageResponse(
        ok=True,
        message=f"pinned {original.cert_sha256} for {row.package_name}",
    )


def apps_metadata_changed(session: Session, app_id: int) -> None:
    """Touch the app row so scheduler diffing notices metadata edits."""
    row = session.get(App, app_id)
    if row is not None:
        session.add(row)
        session.commit()


__all__ = ["router", "utcnow"] + ["App"]
