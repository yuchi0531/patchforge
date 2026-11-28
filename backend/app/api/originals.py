"""Manual APK/APKM upload (the rescue path of SPEC §2.2).

Every upload is verified against the ``app`` row:

* package id must match (when it can be read),
* the version code/name come from the **base APK manifest** (or the XAPK
  ``manifest.json`` as a weaker fallback) — never from the file name,
* the signing certificate SHA-256 is compared with ``pinned_cert_sha256``.

A successful, fully verified upload clears the "waiting for manual upload"
state of a build.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import shutil
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, File, Form, Query, UploadFile
from sqlmodel import Session, select

from app.api.deps import SessionDep, SettingsDep, http_error, not_found
from app.core.bridge import call
from app.models.schemas import (
    OriginalApkRead,
    OriginalUploadResponse,
    dump_json,
    loads_list,
)
from app.models.tables import App, OriginalApk, utcnow

router = APIRouter(prefix="/api/originals", tags=["originals"])
logger = logging.getLogger("patchforge.originals")

ALLOWED_EXTENSIONS = {"apk", "apkm", "xapk", "apks", "zip"}
SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")


# --------------------------------------------------------------- inspection
def _cert_digest(cert) -> str | None:  # noqa: ANN001
    try:
        der = cert.dump()
    except Exception:  # noqa: BLE001 - androguard objects vary by version
        return None
    return hashlib.sha256(der).hexdigest()


def inspect_base_apk(path: Path) -> dict:
    """Read package/version/cert from a base APK via androguard (guarded)."""
    result: dict = {}
    try:
        from androguard.core.apk import APK  # type: ignore[import-not-found]
    except Exception:  # noqa: BLE001 - androguard is optional at runtime
        return {"notes": ["androguard is not importable"]}
    try:
        apk = APK(str(path))
    except Exception as exc:  # noqa: BLE001 - malformed AXML etc.
        return {"notes": [f"androguard could not parse the base APK: {type(exc).__name__}: {exc}"]}

    try:
        package = apk.get_package()
        if package:
            result["package_name"] = package
    except Exception:  # noqa: BLE001
        pass
    try:
        version_name = apk.get_androidversion_name()
        if version_name:
            result["version_name"] = str(version_name)
    except Exception:  # noqa: BLE001
        pass
    try:
        version_code = apk.get_androidversion_code()
        if version_code is not None:
            result["version_code"] = int(version_code)
    except Exception:  # noqa: BLE001
        pass
    try:
        certificates = apk.get_certificates()
    except Exception:  # noqa: BLE001
        certificates = []
    for certificate in certificates or []:
        digest = _cert_digest(certificate)
        if digest:
            result["cert_sha256"] = digest
            break
    return result


def inspect_bundle(path: Path) -> dict:
    """Inspect an APK / XAPK / APKM / APKS archive."""
    info: dict = {
        "package_name": None,
        "version_code": None,
        "version_name": None,
        "cert_sha256": None,
        "ext": path.suffix.lstrip(".").lower() or "apk",
        "notes": [],
    }
    if not zipfile.is_zipfile(path):
        info.update({key: value for key, value in inspect_base_apk(path).items() if key != "notes"})
        info["ext"] = "apk"
        info["notes"].extend(inspect_base_apk(path).get("notes", []))
        return info

    with zipfile.ZipFile(path) as archive:
        names = set(archive.namelist())
        for manifest_name in ("manifest.json", "info.json", "apkm.json", "meta.json"):
            if manifest_name not in names:
                continue
            try:
                data = json.loads(archive.read(manifest_name))
            except (ValueError, KeyError):
                continue
            if not isinstance(data, dict):
                continue
            info["version_name"] = info["version_name"] or data.get("version_name") or data.get(
                "versionName"
            )
            raw_code = data.get("version_code") or data.get("versionCode")
            if info["version_code"] is None and raw_code is not None:
                try:
                    info["version_code"] = int(raw_code)
                except (TypeError, ValueError):
                    pass
            info["package_name"] = (
                info["package_name"] or data.get("package_name") or data.get("package")
            )

        base_candidates = ["base.apk", "splits/base-master.apk", "splits/base.apk"]
        base_name = next((name for name in base_candidates if name in names), None)
        if base_name is None:
            loose = [name for name in names if name.endswith(".apk") and "/" not in name]
            loose = [name for name in loose if "base" in Path(name).name.lower()] or loose
            base_name = sorted(loose)[0] if loose else None

        if base_name:
            tmp_dir = Path(tempfile.mkdtemp(prefix="patchforge-inspect-"))
            extracted = tmp_dir / "base.apk"
            try:
                with archive.open(base_name) as source, extracted.open("wb") as target:
                    shutil.copyfileobj(source, target, 1024 * 1024)
                base_info = inspect_base_apk(extracted)
                info["notes"].extend(base_info.pop("notes", []))
                # The base APK manifest is the truth (SPEC §2.2).
                info.update({key: value for key, value in base_info.items() if value is not None})
            except (KeyError, OSError) as exc:
                info["notes"].append(f"base APK extraction failed: {type(exc).__name__}: {exc}")
            finally:
                shutil.rmtree(tmp_dir, ignore_errors=True)

    if info["ext"] not in ALLOWED_EXTENSIONS:
        info["notes"].append(f"unexpected extension .{info['ext']}")
    return info


def inspect_original(path: Path, settings) -> dict:  # noqa: ANN001
    """Prefer the services layer inspector, fall back to the local one."""
    result = call(
        ["app.services.acquisition.inspect_file", "app.services.acquisition.inspect"],
        path,
    )
    if result.ok and isinstance(result.value, dict) and result.value.get("package_name"):
        payload = dict(result.value)
        payload.setdefault(
            "ext", path.suffix.lstrip(".").lower() or "apk"
        )
        payload.setdefault("notes", [])
        return payload
    payload = inspect_bundle(path)
    if result.error:
        payload["notes"].append(f"service inspector unavailable ({result.error}); used local parser")
    return payload


# ---------------------------------------------------------------- endpoints
def _safe_slug(value: str) -> str:
    cleaned = SAFE_NAME.sub("-", value).strip(".-")
    return cleaned[:120] or "upload"


def _supported(info: dict, app_row: App) -> bool | None:
    versions: list[str] = []
    for item in loads_list(app_row.supported_versions_json):
        if isinstance(item, dict):
            candidate = item.get("version") or item.get("version_name")
        else:
            candidate = item
        if candidate:
            versions.append(str(candidate))
    if not versions:
        return None
    name = info.get("version_name")
    if name is None:
        return None
    return str(name) in versions


def _existing(session: Session, app_id: int, version_code: int | None) -> OriginalApk | None:
    if version_code is None:
        return None
    return session.exec(
        select(OriginalApk)
        .where(OriginalApk.app_id == app_id)
        .where(OriginalApk.version_code == version_code)
    ).first()


@router.post("", response_model=OriginalUploadResponse, status_code=201)
async def upload_original(
    session: SessionDep,
    settings: SettingsDep,
    app_id: int = Form(...),
    file: UploadFile = File(...),
    version_name: str | None = Form(default=None),
) -> OriginalUploadResponse:
    app_row = session.get(App, app_id)
    if app_row is None:
        raise not_found("app", app_id)

    filename = file.filename or "upload.apk"
    ext = Path(filename).suffix.lstrip(".").lower() or "apk"
    if ext not in ALLOWED_EXTENSIONS:
        raise http_error(400, f"unsupported file extension .{ext}")

    target_dir = settings.originals_dir / _safe_slug(app_row.package_name)
    target_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    target_path = target_dir / f"{stamp}-{_safe_slug(Path(filename).stem)}.{ext}"

    max_bytes = settings.max_upload_mb * 1024 * 1024
    hasher = hashlib.sha256()
    written = 0
    try:
        with target_path.open("wb") as target:
            while True:
                chunk = await file.read(settings.chunk_size)
                if not chunk:
                    break
                written += len(chunk)
                if written > max_bytes:
                    raise http_error(413, f"upload exceeds {settings.max_upload_mb} MiB limit")
                hasher.update(chunk)
                target.write(chunk)
    finally:
        await file.close()

    if written == 0:
        target_path.unlink(missing_ok=True)
        raise http_error(400, "uploaded file is empty")

    sha256 = hasher.hexdigest()
    try:
        info = inspect_original(target_path, settings)
    except Exception as exc:  # noqa: BLE001 - never lose the file over a parser bug
        logger.warning("inspection failed for %s: %s", target_path, exc)
        info = {"package_name": None, "version_code": None, "version_name": None, "notes": [str(exc)]}

    warnings: list[str] = list(info.get("notes") or [])
    if info.get("ext") and info["ext"] != ext:
        warnings.append(f"detected container type .{info['ext']} for a .{ext} upload")

    inspected_package = info.get("package_name")
    if inspected_package and inspected_package != app_row.package_name:
        target_path.unlink(missing_ok=True)
        raise http_error(
            400,
            f"package mismatch: uploaded {inspected_package} but app {app_row.id} is {app_row.package_name}",
        )

    cert = info.get("cert_sha256")
    if app_row.pinned_cert_sha256 and cert and cert.lower() != app_row.pinned_cert_sha256.lower():
        target_path.unlink(missing_ok=True)
        raise http_error(
            400,
            "certificate mismatch: uploaded APK is signed by "
            f"{cert} but {app_row.pinned_cert_sha256} is pinned",
        )
    if app_row.pinned_cert_sha256 and not cert:
        warnings.append("certificate could not be read; pinned certificate not verified")

    version_code = info.get("version_code")
    version_name = info.get("version_name") or (version_name or "").strip() or None
    if info.get("version_name") is None and version_name:
        warnings.append("version name came from the upload form, not the base APK manifest")
    verified = bool(inspected_package and version_code is not None)
    if not verified:
        warnings.append("package/versionCode could not be verified from the uploaded file")

    existing = _existing(session, app_row.id, version_code)
    if existing is not None and Path(existing.path).is_file():
        target_path.unlink(missing_ok=True)
        original = OriginalApkRead.from_row(existing, package_name=app_row.package_name)
        return OriginalUploadResponse(
            **original.model_dump(),
            original=original,
            newly_created=False,
            supported=_supported(info, app_row),
            warnings=warnings,
        )

    row = OriginalApk(
        app_id=app_row.id,
        version_code=version_code,
        version_name=str(version_name) if version_name is not None else None,
        path=str(target_path),
        ext=info.get("ext") or ext,
        source="manual",
        source_url=None,
        sha256=sha256,
        cert_sha256=cert,
        verified_at=utcnow() if verified else None,
    )
    session.add(row)
    session.commit()
    session.refresh(row)

    original = OriginalApkRead.from_row(row, package_name=app_row.package_name)
    return OriginalUploadResponse(
        **original.model_dump(),
        original=original,
        newly_created=True,
        supported=_supported(info, app_row),
        warnings=warnings,
    )


@router.get("", response_model=list[OriginalApkRead])
def list_originals(
    session: SessionDep,
    app_id: int | None = Query(default=None),
    verified_only: bool = Query(default=False),
) -> list[OriginalApkRead]:
    statement = select(OriginalApk).order_by(OriginalApk.id.desc())  # type: ignore[arg-type]
    if app_id is not None:
        statement = statement.where(OriginalApk.app_id == app_id)
    if verified_only:
        statement = statement.where(OriginalApk.verified_at != None)  # noqa: E711
    rows = list(session.exec(statement).all())
    packages = {row.app_id: session.get(App, row.app_id) for row in rows}
    return [
        OriginalApkRead.from_row(
            row, package_name=(packages.get(row.app_id).package_name if packages.get(row.app_id) else None)
        )
        for row in rows
    ]


@router.get("/{original_id}", response_model=OriginalApkRead)
def get_original(original_id: int, session: SessionDep) -> OriginalApkRead:
    row = session.get(OriginalApk, original_id)
    if row is None:
        raise not_found("original APK", original_id)
    app_row = session.get(App, row.app_id)
    return OriginalApkRead.from_row(row, package_name=app_row.package_name if app_row else None)
