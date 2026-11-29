"""App management endpoints (SPEC §8, §4 ``app`` table).

``supported_versions`` caches ``list-versions -x``; ``version_policy`` decides
whether an unsupported latest upstream version may be patched with ``--force``
(``force_latest``) or is rejected as out of range (``latest_supported``).

APKM-required apps (X / Reddit / Instagram ...) are **not** special-cased here:
``acquisition_source`` defaults to ``justapk`` for them too, the worker always
passes ``--no-convert`` and hands split bundles to the Morphe CLI merger, and it
retries another source when a source only returns a single ``.apk``.  ``manual``
upload is a rescue path, not the default (SPEC §2.2 / §5-6).
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Query
from sqlmodel import Session, delete, func, select

from app.api.deps import SessionDep, SettingsDep, conflict, http_error, not_found
from app.api.profiles import build_default_options, profile_read, write_options
from app.core.bridge import call
from app.models.schemas import (
    AppCatalogEntry,
    AppCatalogResponse,
    AppCatalogSourceEntry,
    AppCreate,
    AppRead,
    AppUpdate,
    MessageResponse,
    ProfileRead,
    ResolvedVersion,
    ResolveVersionsResponse,
    dump_json,
    loads_list,
    versions_from,
)
from app.models.tables import (
    App,
    Artifact,
    Build,
    BuildLog,
    OriginalApk,
    PatchBundle,
    PatchCatalog,
    PatchSource,
    Profile,
)

router = APIRouter(prefix="/api/apps", tags=["apps"])
logger = logging.getLogger("patchforge.apps")

DEFAULT_PROFILE_NAME = "Default"
"""Name of the auto-created profile so the UI can jump straight to patches/build."""


KNOWN_DISPLAY_NAMES = {
    "com.google.android.youtube": "YouTube",
    "com.google.android.apps.youtube.music": "YouTube Music",
    "com.reddit.frontpage": "Reddit",
    "com.twitter.android": "X",
    "com.instagram.android": "Instagram",
    "com.spotify.music": "Spotify",
    "com.discord": "Discord",
    "org.telegram.messenger": "Telegram",
}
"""Friendly names for the packages the upstream patch bundles target."""

GENERIC_PACKAGE_SEGMENTS = frozenset(
    {"app", "apps", "android", "main", "mobile", "client", "release", "prod", "production"}
)

WILDCARD_PACKAGES = frozenset({"", "*", "universal", "all", "any", "com.example"})


def is_wildcard_package(package_name: str | None) -> bool:
    """``*``/``universal`` entries match every app, so they cannot be registered."""
    candidate = (package_name or "").strip().lower()
    return candidate in WILDCARD_PACKAGES or "*" in candidate


def guess_display_name(package_name: str) -> str:
    """Human readable label: known map first, then the last meaningful segment."""
    if package_name in KNOWN_DISPLAY_NAMES:
        return KNOWN_DISPLAY_NAMES[package_name]
    segments = [segment for segment in package_name.split(".") if segment]
    chosen: str | None = None
    for segment in reversed(segments):
        lowered = segment.lower()
        if lowered in GENERIC_PACKAGE_SEGMENTS or lowered.isdigit():
            continue
        chosen = segment
        break
    label = chosen or (segments[-1] if segments else package_name)
    words = [word for word in label.replace("-", " ").replace("_", " ").split() if word]
    pretty = " ".join(word[:1].upper() + word[1:] for word in words)
    return pretty or package_name


def _latest_source_pairs(
    session: Session,
    source_id: int | None = None,
) -> list[tuple[PatchSource, PatchBundle]]:
    """Latest ``patch_bundle`` per source (explicit ``source_id`` wins over the flag)."""
    statement = select(PatchSource).order_by(PatchSource.id)  # type: ignore[arg-type]
    if source_id is not None:
        statement = statement.where(PatchSource.id == source_id)
    else:
        statement = statement.where(PatchSource.enabled == True)  # noqa: E712

    pairs: list[tuple[PatchSource, PatchBundle]] = []
    for source in session.exec(statement).all():
        bundle = session.exec(
            select(PatchBundle)
            .where(PatchBundle.source_id == source.id)
            .order_by(PatchBundle.id.desc())  # type: ignore[arg-type]
        ).first()
        if bundle is not None:
            pairs.append((source, bundle))
    return pairs


def _catalog_rows(
    session: Session,
    *,
    source_id: int | None = None,
    package: str | None = None,
) -> list[tuple[PatchSource, PatchBundle, PatchCatalog]]:
    pairs = _latest_source_pairs(session, source_id)
    if not pairs:
        return []
    mapping = {int(bundle.id): (source, bundle) for source, bundle in pairs}
    statement = (
        select(PatchCatalog)
        .where(PatchCatalog.bundle_id.in_(list(mapping)))  # type: ignore[attr-defined]
        .order_by(PatchCatalog.bundle_id, PatchCatalog.patch_name)  # type: ignore[arg-type]
    )
    if package is not None:
        statement = statement.where(PatchCatalog.package_name == package)
    rows = session.exec(statement).all()
    return [(mapping[int(row.bundle_id)][0], mapping[int(row.bundle_id)][1], row) for row in rows]


def package_catalog_metadata(session: Session, package_name: str) -> tuple[list[str], bool]:
    """``(supported_versions, needs_split_bundle)`` from the enabled catalogue."""
    versions: list[str] = []
    needs_apkm = False
    for _source, _bundle, row in _catalog_rows(session, package=package_name):
        if (row.apk_file_type or "").strip().upper() == "APKM":
            needs_apkm = True
        for version in versions_from(row.compatible_versions):
            if version not in versions:
                versions.append(version)
    return versions, needs_apkm


def build_app_catalog(
    session: Session,
    *,
    source_id: int | None = None,
    include_registered: bool = True,
) -> AppCatalogResponse:
    """Aggregate registerable apps from the latest bundle of every enabled source."""
    entries: dict[str, dict] = {}
    for source, bundle, row in _catalog_rows(session, source_id=source_id):
        package_name = (row.package_name or "").strip()
        if is_wildcard_package(package_name):
            continue
        entry = entries.get(package_name)
        if entry is None:
            entry = {
                "patch_count": 0,
                "needs_apkm": False,
                "versions": [],
                "sources": {},
                "app_display_name": None,
            }
            entries[package_name] = entry
        entry["patch_count"] += 1
        if row.app_display_name and not entry["app_display_name"]:
            entry["app_display_name"] = row.app_display_name.strip()
        if (row.apk_file_type or "").strip().upper() == "APKM":
            entry["needs_apkm"] = True
        for version in versions_from(row.compatible_versions):
            if version not in entry["versions"]:
                entry["versions"].append(version)

        by_source = entry["sources"]
        source_entry = by_source.get(int(source.id))
        if source_entry is None:
            source_entry = {
                "source_id": int(source.id),
                "source_name": source.name,
                "bundle_version": bundle.version,
                "patch_count": 0,
            }
            by_source[int(source.id)] = source_entry
        source_entry["patch_count"] += 1

    registered = {
        row.package_name: int(row.id)
        for row in session.exec(select(App)).all()
        if row.package_name and row.id is not None
    }

    apps: list[AppCatalogEntry] = []
    for package_name, entry in entries.items():
        app_id = registered.get(package_name)
        apps.append(
            AppCatalogEntry(
                package_name=package_name,
                display_name=entry["app_display_name"] or guess_display_name(package_name),
                required_input_type="APKM" if entry["needs_apkm"] else "APK",
                patch_count=int(entry["patch_count"]),
                sources=[
                    AppCatalogSourceEntry(**payload)
                    for payload in sorted(
                        entry["sources"].values(), key=lambda item: item["source_id"]
                    )
                ],
                supported_versions=list(entry["versions"]),
                registered=app_id is not None,
                app_id=app_id,
            )
        )
    if not include_registered:
        apps = [entry for entry in apps if not entry.registered]
    apps.sort(key=lambda entry: (-entry.patch_count, entry.package_name))
    return AppCatalogResponse(apps=apps, count=len(apps))


def _find_app(session: Session, app_id: int) -> App:
    row = session.get(App, app_id)
    if row is None:
        raise not_found("app", app_id)
    return row


def _profile_count(session: Session, app_id: int) -> int:
    return int(session.exec(select(func.count(Profile.id)).where(Profile.app_id == app_id)).one())


def _first_source_for_package(session: Session, package_name: str) -> PatchSource | None:
    """First enabled source whose latest bundle carries patches for the package."""
    for source, bundle in _latest_source_pairs(session):
        patch_count = session.exec(
            select(func.count(PatchCatalog.id))
            .where(PatchCatalog.bundle_id == bundle.id)
            .where(PatchCatalog.package_name.in_([package_name, "*"]))  # type: ignore[attr-defined]
        ).one()
        if int(patch_count):
            return source
    return None


def _default_profile(session: Session, app_id: int) -> Profile | None:
    """The auto-created "Default" profile, else the app's oldest profile."""
    named = session.exec(
        select(Profile)
        .where(Profile.app_id == app_id)
        .where(Profile.name == DEFAULT_PROFILE_NAME)
        .order_by(Profile.id)  # type: ignore[arg-type]
    ).first()
    if named is not None:
        return named
    return session.exec(
        select(Profile)
        .where(Profile.app_id == app_id)
        .order_by(Profile.id)  # type: ignore[arg-type]
    ).first()


def _default_profile_id(session: Session, app_id: int) -> int | None:
    profile = _default_profile(session, app_id)
    return int(profile.id) if profile is not None and profile.id is not None else None


def _create_default_profile(session: Session, settings, row: App) -> Profile:  # noqa: ANN001
    """Create the one-click profile (sources + ``options.json``) for a new app."""
    source = _first_source_for_package(session, row.package_name)
    source_ids = [int(source.id)] if source is not None and source.id is not None else []

    profile = Profile(
        app_id=int(row.id),
        name=DEFAULT_PROFILE_NAME,
        enabled_sources_json=dump_json(source_ids),
        acknowledged_multi_source=False,
        force=False,
        output_package_id=f"{row.package_name}.patched",
        auto_apply=True,
    )
    session.add(profile)
    session.commit()
    session.refresh(profile)

    try:
        # Local catalogue defaults keep POST /api/apps fast; the worker re-runs
        # options-create (merge) at build time, so nothing is lost.
        payload = build_default_options(session, row, [source]) if source is not None else []
        write_options(settings, profile, payload)
    except Exception:  # noqa: BLE001 - a broken options file must not block the app
        logger.warning("default options init failed for app %s", row.package_name, exc_info=True)
        try:
            write_options(settings, profile, [])
        except Exception:  # noqa: BLE001
            logger.warning("could not write an empty options file for app %s", row.package_name)
    session.add(profile)
    session.commit()
    session.refresh(profile)
    return profile


def _to_read(session: Session, row: App) -> AppRead:
    return AppRead.from_row(
        row,
        profile_count=_profile_count(session, row.id),
        default_profile_id=_default_profile_id(session, row.id),
    )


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

    # Fill in what the catalogue already knows so the UI can accept a bare package id.
    display_name = (payload.display_name or "").strip() or guess_display_name(payload.package_name)
    explicit_fields = payload.model_fields_set
    supported_versions = list(payload.supported_versions)
    required_input_type = payload.required_input_type
    if not supported_versions or "required_input_type" not in explicit_fields:
        catalog_versions, needs_apkm = package_catalog_metadata(session, payload.package_name)
        if not supported_versions:
            supported_versions = catalog_versions
        if "required_input_type" not in explicit_fields and needs_apkm:
            required_input_type = "apkm"

    row = App(
        package_name=payload.package_name,
        display_name=display_name,
        enabled=payload.enabled,
        required_input_type=required_input_type,
        acquisition_source=payload.acquisition_source,
        supported_versions_json=dump_json(supported_versions),
        pinned_cert_sha256=payload.pinned_cert_sha256,
        version_policy=payload.version_policy,
        auto_patch=payload.auto_patch,
    )
    session.add(row)
    session.commit()
    session.refresh(row)

    try:
        _create_default_profile(session, settings, row)
    except Exception:  # noqa: BLE001 - app creation must not fail on profile setup
        logger.warning("default profile creation failed for %s", row.package_name, exc_info=True)

    return _to_read(session, row)


@router.get("/catalog", response_model=AppCatalogResponse)
def list_app_catalog(
    session: SessionDep,
    source_id: int | None = Query(default=None),
    include_registered: bool = Query(default=True),
) -> AppCatalogResponse:
    """Registerable apps discovered in the patch catalogues (latest bundle per source)."""
    return build_app_catalog(
        session,
        source_id=source_id,
        include_registered=include_registered,
    )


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


@router.post("/{app_id}/ensure-profile", response_model=ProfileRead)
def ensure_profile(app_id: int, session: SessionDep, settings: SettingsDep) -> ProfileRead:
    """Idempotently return the app's default profile, creating it when missing."""
    row = _find_app(session, app_id)
    profile = _default_profile(session, row.id)
    if profile is None:
        profile = _create_default_profile(session, settings, row)
    return profile_read(session, profile)
