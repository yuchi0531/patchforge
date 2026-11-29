"""Profiles: source selection + the ``options.json`` single source of truth.

SPEC §4 / §6: the patch selection lives *only* in ``options.json`` (a per-bundle
array produced by ``options-create``).  The UI shows the ``default`` selection
first; toggling a patch flips its ``enabled`` flag.  Re-running
``options-create`` after a bundle update merges new patches (defaults) and drops
removed ones, so the server never emits ``-e/-d/-O`` flags.

Multi-source profiles require an explicit acknowledgement, mirroring the
conflict warning in Morphe Manager (SPEC §4).
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Body, Query, Response
from sqlmodel import Session, delete, select

from app.api.deps import SessionDep, SettingsDep, conflict, http_error, not_found
from app.core.bridge import call
from app.core.security import chmod_private, write_private_file
from app.models.schemas import (
    MessageResponse,
    ProfileCreate,
    ProfileRead,
    ProfileUpdate,
    dump_json,
    loads_list,
)
from app.models.tables import (
    App,
    Artifact,
    Build,
    BuildLog,
    PatchBundle,
    PatchCatalog,
    PatchSource,
    Profile,
    utcnow,
)

router = APIRouter(prefix="/api/profiles", tags=["profiles"])
logger = logging.getLogger("patchforge.profiles")


# ------------------------------------------------------------------ helpers
def profile_read(session: Session, row: Profile) -> ProfileRead:
    """Public serializer used by other routers (apps' ensure-profile)."""
    return _to_read(session, row)


def _find_profile(session: Session, profile_id: int) -> Profile:
    row = session.get(Profile, profile_id)
    if row is None:
        raise not_found("profile", profile_id)
    return row


def _find_app(session: Session, app_id: int) -> App:
    row = session.get(App, app_id)
    if row is None:
        raise not_found("app", app_id)
    return row


def _to_read(session: Session, row: Profile) -> ProfileRead:
    app_row = session.get(App, row.app_id)
    return ProfileRead.from_row(
        row,
        package_name=app_row.package_name if app_row else None,
        display_name=app_row.display_name if app_row else None,
    )


def options_path_for(settings, profile_id: int) -> Path:  # noqa: ANN001
    return settings.profiles_dir / str(profile_id) / "options.json"


def validate_sources(session: Session, source_ids: list[int]) -> list[PatchSource]:
    if not source_ids:
        raise http_error(400, "select at least one patch source")
    rows = [session.get(PatchSource, source_id) for source_id in source_ids]
    missing = [source_id for source_id, row in zip(source_ids, rows) if row is None]
    if missing:
        raise http_error(400, f"unknown patch source ids: {missing}")
    return [row for row in rows if row is not None]


def require_multi_source_ack(source_count: int, acknowledged: bool) -> None:
    if source_count > 1 and not acknowledged:
        raise conflict(
            "multiple patch sources can apply conflicting patches; "
            "set acknowledged_multi_source=true to confirm"
        )


def _default_option_values(options_json: str) -> dict[str, Any]:
    values: dict[str, Any] = {}
    for option in loads_list(options_json):
        if not isinstance(option, dict):
            continue
        key = option.get("key")
        if not key:
            continue
        if "default" in option and option["default"] is not None:
            values[str(key)] = option["default"]
    return values


def build_default_options(session: Session, app_row: App, sources: list[PatchSource]) -> list[dict]:
    """Local fallback for ``options-create``: bundle array from catalogue defaults."""
    payload: list[dict] = []
    for source in sources:
        bundles = session.exec(
            select(PatchBundle)
            .where(PatchBundle.source_id == source.id)
            .order_by(PatchBundle.id.desc())  # type: ignore[arg-type]
        ).all()
        chosen: tuple[PatchBundle, list[PatchCatalog]] | None = None
        for bundle in bundles:
            entries = session.exec(
                select(PatchCatalog)
                .where(PatchCatalog.bundle_id == bundle.id)
                .where(PatchCatalog.package_name == app_row.package_name)
                .order_by(PatchCatalog.patch_name)  # type: ignore[arg-type]
            ).all()
            if entries:
                chosen = (bundle, entries)
                break
        if chosen is None:
            continue
        bundle, entries = chosen
        meta = {
            "source": bundle.mpp_path or f"source-{source.id}",
            "source_id": source.id,
            "source_name": source.name,
            "bundle_id": bundle.id,
            "version": bundle.version,
            "sha256": bundle.sha256,
            "created_at": utcnow().isoformat(),
        }
        patches = {
            entry.patch_name: {
                "enabled": bool(entry.default_enabled),
                "options": _default_option_values(entry.options_json),
            }
            for entry in entries
        }
        payload.append({"meta": meta, "patches": patches})
    return payload


def _initialize_options(
    session: Session,
    settings,  # noqa: ANN001
    profile: Profile,
    app_row: App,
    sources: list[PatchSource],
) -> list[dict]:
    """Run ``options-create`` through the service layer, else use defaults."""
    result = call(
        ["app.services.sources.initialize_options", "app.services.sources.create_options"],
        session,
        profile,
        settings,
    )
    if result.ok and isinstance(result.value, list) and result.value:
        payload = result.value
    else:
        payload = build_default_options(session, app_row, sources)
    write_options(settings, profile, payload)
    return payload


def write_options(settings, profile: Profile, payload: list) -> Path:  # noqa: ANN001
    path = Path(profile.options_path) if profile.options_path else options_path_for(settings, profile.id)
    path.parent.mkdir(parents=True, exist_ok=True)
    write_private_file(
        path,
        json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=False) + "\n",
        mode=0o600,
    )
    chmod_private(path.parent, 0o700)
    profile.options_path = str(path)
    return path


def read_options(profile: Profile) -> list:
    if not profile.options_path:
        return []
    path = Path(profile.options_path)
    if not path.is_file():
        return []
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return payload if isinstance(payload, list) else []


def ensure_options_file(
    session: Session,
    settings,  # noqa: ANN001
    profile: Profile,
) -> list:
    """Read ``options.json``; create it from catalogue defaults when missing."""
    payload = read_options(profile)
    if payload:
        return payload
    app_row = _find_app(session, profile.app_id)
    sources = validate_sources(session, [int(v) for v in loads_list(profile.enabled_sources_json)])
    payload = _initialize_options(session, settings, profile, app_row, sources)
    session.add(profile)
    session.commit()
    session.refresh(profile)
    return payload


def _bundle_lookup(session: Session) -> tuple[dict[str, PatchBundle], dict[int, PatchSource]]:
    bundles = list(session.exec(select(PatchBundle)).all())
    sources = {int(row.id): row for row in session.exec(select(PatchSource)).all()}
    by_path: dict[str, PatchBundle] = {}
    for bundle in bundles:
        if bundle.mpp_path:
            by_path[str(bundle.mpp_path)] = bundle
    return by_path, sources


def enrich_options(session: Session, payload: list) -> list:
    """Add top-level ``source_id``/``meta.source_name`` for the UI tabs.

    The file on disk stays exactly in ``options-create`` shape (``meta`` +
    ``patches``); only the HTTP response is enriched so the patches screen can
    map a bundle back to a patch source.
    """
    by_path, sources = _bundle_lookup(session)
    enriched: list = []
    for item in payload:
        if not isinstance(item, dict):
            enriched.append(item)
            continue
        meta = item.get("meta") if isinstance(item.get("meta"), dict) else {}
        bundle = None
        raw_source_id = item.get("source_id") or meta.get("source_id")
        if isinstance(raw_source_id, int):
            bundle = next((b for b in by_path.values() if b.source_id == raw_source_id), None)
        if bundle is None:
            bundle = by_path.get(str(meta.get("source") or ""))
        if bundle is None and isinstance(meta.get("bundle_id"), int):
            bundle = session.get(PatchBundle, meta["bundle_id"])
        copy = dict(item)
        if bundle is not None:
            copy["source_id"] = bundle.source_id
            copy["bundle_id"] = bundle.id
            meta = dict(meta)
            meta.setdefault("source_id", bundle.source_id)
            meta.setdefault("bundle_id", bundle.id)
            meta.setdefault("version", bundle.version)
            source = sources.get(bundle.source_id)
            if source is not None:
                meta.setdefault("source_name", source.name)
            copy["meta"] = meta
        enriched.append(copy)
    return enriched


def _source_lookup_for_entries(session: Session, sources: list[PatchSource]) -> dict[str, int]:
    """Map ``meta.source`` values (mpp paths / source names / ``source-<id>``) to ids."""
    mapping: dict[str, int] = {}
    for source in sources:
        source_id = int(source.id)
        mapping[f"source-{source_id}"] = source_id
        if source.name:
            mapping[source.name.strip().lower()] = source_id
        bundles = session.exec(
            select(PatchBundle)
            .where(PatchBundle.source_id == source_id)
            .order_by(PatchBundle.id.desc())  # type: ignore[arg-type]
        ).all()
        for bundle in bundles:
            if bundle.mpp_path:
                mapping[str(bundle.mpp_path)] = source_id
    return mapping


def _entry_source_id(entry: Any, mapping: dict[str, int]) -> int | None:
    """Resolve which source an ``options.json`` entry belongs to."""
    if not isinstance(entry, dict):
        return None
    meta = entry.get("meta") if isinstance(entry.get("meta"), dict) else {}
    for candidate in (entry.get("source_id"), meta.get("source_id")):
        if candidate is None or candidate == "":
            continue
        try:
            return int(candidate)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
    raw = str(meta.get("source") or "").strip()
    if not raw:
        return None
    if raw in mapping:
        return mapping[raw]
    lowered = raw.lower()
    if lowered in mapping:
        return mapping[lowered]
    if lowered.startswith("source-"):
        tail = lowered.split("-", 1)[1]
        if tail.isdigit():
            candidate_id = int(tail)
            if candidate_id in set(mapping.values()):
                return candidate_id
    return None


def _defaults_by_source(
    session: Session,
    app_row: App,
    sources: list[PatchSource],
) -> dict[int, dict]:
    defaults = build_default_options(session, app_row, sources)
    return {
        int(entry["meta"]["source_id"]): entry
        for entry in defaults
        if isinstance(entry, dict) and isinstance(entry.get("meta"), dict)
    }


def _assemble_entries(
    base_entries: list,
    sources: list[PatchSource],
    defaults: dict[int, dict],
    mapping: dict[str, int],
) -> list[dict]:
    """Keep one entry per enabled source (existing selection first, defaults otherwise)."""
    allowed = {int(source.id) for source in sources}
    kept: dict[int, dict] = {}
    for entry in base_entries:
        source_id = _entry_source_id(entry, mapping)
        if source_id is None or source_id not in allowed or source_id in kept:
            continue
        kept[source_id] = entry
    merged: list[dict] = []
    for source in sources:
        source_id = int(source.id)
        chosen = kept.get(source_id) or defaults.get(source_id)
        if chosen is not None:
            merged.append(chosen)
    return merged


def merge_options_for_sources(
    session: Session,
    settings,  # noqa: ANN001
    profile: Profile,
    app_row: App,
    sources: list[PatchSource],
) -> list[dict]:
    """Re-align ``options.json`` after ``enabled_sources`` changed.

    - retained sources keep the user's selection exactly as saved,
    - newly added sources get their catalogue defaults (CLI ``options-create``
      semantics when the services layer is available),
    - removed sources' entries are dropped.
    """
    existing = read_options(profile)
    mapping = _source_lookup_for_entries(session, sources)
    defaults = _defaults_by_source(session, app_row, sources)

    result = call(
        ["app.services.sources.sync_options", "app.services.sources.initialize_options"],
        session,
        profile,
        settings,
    )
    if result.ok and isinstance(result.value, list) and result.value:
        base_entries = result.value
    else:
        base_entries = existing
    merged = _assemble_entries(base_entries, sources, defaults, mapping)
    write_options(settings, profile, merged)
    return merged


def _normalize_options_body(body: Any) -> list:
    if isinstance(body, dict):
        for key in ("options", "bundles", "patches"):
            candidate = body.get(key)
            if isinstance(candidate, list):
                body = candidate
                break
    if not isinstance(body, list):
        raise http_error(400, "options must be a JSON array of bundle objects")
    for item in body:
        if not isinstance(item, dict):
            raise http_error(400, "each options entry must be an object")
        if "patches" in item and not isinstance(item["patches"], dict):
            raise http_error(400, "each options entry needs a 'patches' object")
        if "meta" in item and not isinstance(item["meta"], dict):
            raise http_error(400, "each options entry needs a 'meta' object")
    return body


# ----------------------------------------------------------------- endpoints
@router.get("", response_model=list[ProfileRead])
def list_profiles(
    session: SessionDep,
    app_id: int | None = Query(default=None),
    auto_apply_only: bool = Query(default=False),
) -> list[ProfileRead]:
    statement = select(Profile).order_by(Profile.id)  # type: ignore[arg-type]
    if app_id is not None:
        statement = statement.where(Profile.app_id == app_id)
    if auto_apply_only:
        statement = statement.where(Profile.auto_apply == True)  # noqa: E712
    return [_to_read(session, row) for row in session.exec(statement).all()]


@router.post("", response_model=ProfileRead, status_code=201)
def create_profile(payload: ProfileCreate, session: SessionDep, settings: SettingsDep) -> ProfileRead:
    app_row = _find_app(session, payload.app_id)
    source_rows = validate_sources(session, payload.enabled_sources)
    require_multi_source_ack(len(source_rows), payload.acknowledged_multi_source)

    row = Profile(
        app_id=app_row.id,
        name=payload.name,
        enabled_sources_json=dump_json([source.id for source in source_rows]),
        acknowledged_multi_source=payload.acknowledged_multi_source,
        force=payload.force,
        output_package_id=payload.output_package_id,
        auto_apply=payload.auto_apply,
    )
    session.add(row)
    session.commit()
    session.refresh(row)

    try:
        _initialize_options(session, settings, row, app_row, source_rows)
    except Exception:  # noqa: BLE001 - a broken options file must not block the profile
        row.options_path = str(options_path_for(settings, row.id))
        logger.warning("options initialization failed for profile %s", row.id, exc_info=True)

    session.add(row)
    session.commit()
    session.refresh(row)
    return _to_read(session, row)


@router.get("/{profile_id}", response_model=ProfileRead)
def get_profile(profile_id: int, session: SessionDep) -> ProfileRead:
    return _to_read(session, _find_profile(session, profile_id))


@router.patch("/{profile_id}", response_model=ProfileRead)
def update_profile(
    profile_id: int,
    payload: ProfileUpdate,
    session: SessionDep,
    settings: SettingsDep,
) -> ProfileRead:
    row = _find_profile(session, profile_id)
    data = payload.model_dump(exclude_unset=True)

    source_rows: list[PatchSource] | None = None
    if "enabled_sources" in data and data["enabled_sources"] is not None:
        source_rows = validate_sources(session, data["enabled_sources"])
        acknowledged = bool(data.get("acknowledged_multi_source", row.acknowledged_multi_source))
        require_multi_source_ack(len(source_rows), acknowledged)
        row.enabled_sources_json = dump_json([source.id for source in source_rows])

    if "acknowledged_multi_source" in data:
        row.acknowledged_multi_source = bool(data["acknowledged_multi_source"])
    for key in ("name", "force", "output_package_id", "auto_apply"):
        if key in data:
            setattr(row, key, data[key])
    session.add(row)
    session.commit()
    session.refresh(row)

    if source_rows is not None:
        # Re-align options.json: keep user choices, add new defaults, drop removed.
        try:
            app_row = _find_app(session, row.app_id)
            merge_options_for_sources(session, settings, row, app_row, source_rows)
            session.add(row)
            session.commit()
            session.refresh(row)
        except Exception:  # noqa: BLE001 - the profile update itself stays valid
            logger.warning("options merge failed for profile %s", row.id, exc_info=True)

    return _to_read(session, row)


@router.delete("/{profile_id}", response_model=MessageResponse)
def delete_profile(profile_id: int, session: SessionDep) -> MessageResponse:
    row = _find_profile(session, profile_id)
    build_ids = [
        build.id for build in session.exec(select(Build).where(Build.profile_id == profile_id)).all()
    ]
    for build_id in build_ids:
        session.exec(delete(BuildLog).where(BuildLog.build_id == build_id))  # type: ignore[arg-type]
        session.exec(delete(Artifact).where(Artifact.build_id == build_id))  # type: ignore[arg-type]
        session.delete(session.get(Build, build_id))
    options_path = Path(row.options_path) if row.options_path else None
    session.delete(row)
    session.commit()
    if options_path and options_path.is_file():
        try:
            options_path.unlink()
        except OSError:  # pragma: no cover
            pass
    return MessageResponse(ok=True, message=f"profile {profile_id} deleted")


@router.get("/{profile_id}/options", response_model=list[Any])
def get_profile_options(
    profile_id: int,
    response: Response,
    session: SessionDep,
    settings: SettingsDep,
) -> list[Any]:
    row = _find_profile(session, profile_id)
    payload = read_options(row)
    initialized = bool(row.options_path and Path(row.options_path).is_file())
    if not initialized:
        source_ids = [int(v) for v in loads_list(row.enabled_sources_json)]
        if source_ids:
            app_row = _find_app(session, row.app_id)
            sources = validate_sources(session, source_ids)
            payload = _initialize_options(session, settings, row, app_row, sources)
            session.add(row)
            session.commit()
        else:
            # A profile without sources is valid (the UI can add them later).
            payload = []
            write_options(settings, row, payload)
            session.add(row)
            session.commit()
    response.headers["X-Options-Path"] = row.options_path or ""
    response.headers["X-Options-Initialized"] = "true" if payload else "false"
    response.headers["Cache-Control"] = "no-store"
    return enrich_options(session, payload)


@router.put("/{profile_id}/options", response_model=list[Any])
def put_profile_options(
    profile_id: int,
    session: SessionDep,
    settings: SettingsDep,
    body: Any = Body(...),
) -> list[Any]:
    row = _find_profile(session, profile_id)
    source_ids = [int(v) for v in loads_list(row.enabled_sources_json)]
    require_multi_source_ack(len(source_ids), row.acknowledged_multi_source)

    payload = _normalize_options_body(body)
    write_options(settings, row, payload)
    session.add(row)
    session.commit()
    return payload


@router.post("/{profile_id}/options/reset", response_model=list[Any])
def reset_profile_options(
    profile_id: int,
    session: SessionDep,
    settings: SettingsDep,
) -> list[Any]:
    """Re-run ``options-create`` (merges new bundle patches with defaults)."""
    row = _find_profile(session, profile_id)
    source_ids = [int(v) for v in loads_list(row.enabled_sources_json)]
    if not source_ids:
        write_options(settings, row, [])
        session.add(row)
        session.commit()
        return []
    app_row = _find_app(session, row.app_id)
    sources = validate_sources(session, source_ids)
    result = call(
        ["app.services.sources.sync_options", "app.services.sources.initialize_options"],
        session,
        row,
        settings,
    )
    if result.ok and isinstance(result.value, list) and result.value:
        payload = result.value
    else:
        payload = build_default_options(session, app_row, sources)
    write_options(settings, row, payload)
    session.add(row)
    session.commit()
    return enrich_options(session, payload)
