"""F-Droid repository status and manual refresh (SPEC §2.4, §8).

The repo itself is a static tree; this router only inspects it and triggers the
one-shot ``fdroid update`` through the services layer.
"""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path

import yaml

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from app.api.deps import SessionDep, SettingsDep
from app.core.bridge import as_dict, available, call, inventory, service_paths
from app.core.security import is_private_mode
from app.core.setting_keys import (
    REPO_DESCRIPTION,
    REPO_FINGERPRINT,
    REPO_LAST_UPDATE,
    REPO_NAME,
    REPO_URL,
)
from app.core.settings_store import get_setting, set_setting
from app.models.schemas import RepoStatus, RepoUpdateAccepted

router = APIRouter(prefix="/api/repo", tags=["repo"])
logger = logging.getLogger("patchforge.repo")

INDEX_FILES = (
    "index-v2.json",
    "index-v1.json",
    "index-v1.jar",
    "index.xml",
    "index.jar",
    "entry.json",
    "entry.jar",
)


def _fingerprint_from_index(repo_dir: Path) -> str | None:
    index = repo_dir / "index-v1.json"
    if not index.is_file():
        return None
    try:
        payload = json.loads(index.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    repo_section = payload.get("repo") if isinstance(payload, dict) else None
    if not isinstance(repo_section, dict):
        return None
    raw = repo_section.get("fingerprint") or repo_section.get("signing_key")
    if not raw:
        return None
    return str(raw).replace(":", "").replace(" ", "").lower()


ENV_REF = re.compile(r"^\{env:\s*([A-Za-z_][A-Za-z0-9_]*)\}$")
HEX_RUN = re.compile(r"[0-9a-fA-F]{32,}")


def _resolve_env_ref(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip().strip("'\"")
    match = ENV_REF.match(text)
    if match:
        return os.environ.get(match.group(1))
    return text


def _repo_keystore_details(settings) -> tuple[Path, str, str | None]:  # noqa: ANN001
    """keystore path / alias / store passphrase, preferring ``fdroid/config.yml``."""
    keystore_path = settings.repo_keystore_path
    alias = settings.repo_key_alias
    storepass = (
        settings.repo_keystore_pass.get_secret_value()
        if settings.repo_keystore_pass is not None
        else None
    )

    config_path = settings.fdroid_config_path
    if config_path.is_file():
        try:
            config = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
        except (OSError, ValueError, yaml.YAMLError):
            config = {}
        if isinstance(config, dict):
            configured_keystore = config.get("keystore")
            if isinstance(configured_keystore, str) and configured_keystore.strip():
                candidate = Path(configured_keystore)
                keystore_path = (
                    candidate if candidate.is_absolute() else settings.fdroid_dir / candidate
                )
            if config.get("repo_keyalias"):
                alias = str(config["repo_keyalias"])
            if not storepass:
                storepass = _resolve_env_ref(config.get("keystorepass"))
    return keystore_path, alias, storepass


def _normalize_fingerprint(value: object) -> str | None:
    if isinstance(value, dict):
        value = value.get("fingerprint") or value.get("sha256")
    if not isinstance(value, str):
        return None
    cleaned = re.sub(r"SHA-?256", "", value, flags=re.IGNORECASE)
    cleaned = cleaned.replace(":", "")
    candidates = HEX_RUN.findall(cleaned)
    if not candidates:
        return None
    longest = max(candidates, key=len)
    return longest.lower() if len(longest) >= 32 else None


def _fingerprint_from_keystore(session, settings) -> str | None:  # noqa: ANN001
    """Derive the repo signing certificate SHA-256 with keytool (best effort)."""
    keystore_path, alias, storepass = _repo_keystore_details(settings)
    if not keystore_path.is_file() or not storepass:
        return None
    result = call(
        ["app.services.publisher.keytool_fingerprint"],
        keystore_path=str(keystore_path),
        storepass=storepass,
        alias=alias,
    )
    if not result.ok:
        if result.available:
            logger.warning("repo keystore fingerprint failed: %s", result.error)
        return None
    fingerprint = _normalize_fingerprint(result.value)
    if fingerprint:
        from app.core.setting_keys import REPO_FINGERPRINT as _KEY
        from app.core.settings_store import set_setting as _set

        _set(session, _KEY, fingerprint)
        session.commit()
    return fingerprint


def _index_mtime(repo_dir: Path) -> datetime | None:
    latest: float | None = None
    for name in INDEX_FILES:
        candidate = repo_dir / name
        if candidate.is_file():
            mtime = candidate.stat().st_mtime
            if latest is None or mtime > latest:
                latest = mtime
    if latest is None:
        return None
    return datetime.fromtimestamp(latest, tz=timezone.utc).replace(microsecond=0)


def repo_tree_stats(repo_dir: Path) -> tuple[int, int]:
    """(apk_count, total_bytes) for the repo tree."""
    apk_count = 0
    total = 0
    if not repo_dir.is_dir():
        return 0, 0
    for path in repo_dir.rglob("*"):
        if not path.is_file():
            continue
        try:
            total += path.stat().st_size
        except OSError:
            continue
        if path.suffix.lower() == ".apk":
            apk_count += 1
    return apk_count, total


@router.get("/status", response_model=RepoStatus)
def repo_status(session: SessionDep, settings: SettingsDep) -> RepoStatus:
    repo_dir = settings.repo_dir
    config_path = settings.fdroid_config_path
    index_v1 = (repo_dir / "index-v1.json").is_file() or (repo_dir / "index-v1.jar").is_file()
    index_v2 = (repo_dir / "index-v2.json").is_file()
    keystore_present = settings.repo_keystore_path.is_file()
    config_present = config_path.is_file()
    apk_count, total_size = repo_tree_stats(repo_dir)
    last_update: datetime | None = None
    stored_last = get_setting(session, REPO_LAST_UPDATE)
    if isinstance(stored_last, str):
        try:
            last_update = datetime.fromisoformat(stored_last)
        except ValueError:
            last_update = None
    if last_update is None:
        last_update = _index_mtime(repo_dir)

    fingerprint = get_setting(session, REPO_FINGERPRINT)
    if not fingerprint:
        fingerprint = _fingerprint_from_index(repo_dir)
    if not fingerprint:
        fingerprint_path = repo_dir / "fingerprint"
        if fingerprint_path.is_file():
            fingerprint = fingerprint_path.read_text(encoding="utf-8").strip() or None

    service = call(["app.services.publisher.repo_status"], paths=service_paths(settings))
    service_payload = as_dict(service.value)
    if service_payload:
        index_v1 = bool(service_payload.get("index_v1", index_v1))
        index_v2 = bool(service_payload.get("index_v2", index_v2))
        apk_count = int(service_payload.get("apk_count", apk_count))
        config_present = bool(service_payload.get("config_yml", config_present))
        fingerprint = fingerprint or service_payload.get("fingerprint")

    if not fingerprint and keystore_present:
        fingerprint = _fingerprint_from_keystore(session, settings)

    return RepoStatus(
        initialized=bool(config_present and keystore_present and repo_dir.is_dir()),
        repo_url=str(get_setting(session, REPO_URL, settings.repo_url)),
        fingerprint=str(fingerprint) if fingerprint else None,
        index_present=index_v1 or index_v2,
        index_v1_present=index_v1,
        index_v2_present=index_v2,
        apk_count=apk_count,
        total_size=total_size,
        last_update=last_update,
        config_present=config_present,
        config_private=is_private_mode(config_path) if config_present else False,
        keystore_present=keystore_present,
        repo_dir=str(repo_dir),
        repo_path=str(repo_dir),
        repo_name=str(get_setting(session, REPO_NAME, settings.repo_name)),
        repo_description=str(get_setting(session, REPO_DESCRIPTION, settings.repo_description)),
        signing_key_present=keystore_present,
        signing_key_fingerprint=str(fingerprint) if fingerprint else None,
        update_running=False,
        last_error=service_payload.get("error") if service_payload else None,
        service_available=available(
            [
                "app.services.publisher.run_fdroid_update",
                "app.services.publisher.update_repo",
                "app.services.fdroid.update_repo",
            ]
        ),
    )


@router.post("/update", response_model=RepoUpdateAccepted, status_code=202)
def update_repo(session: SessionDep, settings: SettingsDep):
    kwargs = {
        "fdroid_dir": str(settings.fdroid_dir),
        "fdroid_bin": settings.fdroid_bin,
        "timeout": float(settings.repo_update_timeout_seconds),
    }
    # ``update_repo`` is the high-level entry point (config.yml 0600 + index);
    # ``run_fdroid_update`` is the lower-level one-shot fallback.
    result = call(
        ["app.services.publisher.update_repo", "app.services.fdroid.update_repo"],
        session,
        **kwargs,
    )
    if not result.available:
        result = call(["app.services.publisher.run_fdroid_update"], **kwargs)
    if not result.ok:
        if result.available:
            # The publisher ran and failed (e.g. missing apksigner): surface it.
            return JSONResponse(
                status_code=502,
                content=RepoUpdateAccepted(
                    ok=False,
                    accepted=False,
                    service_available=True,
                    status="error",
                    message="fdroid update failed",
                    detail=result.error,
                ).model_dump(mode="json"),
            )
        return JSONResponse(
            status_code=202,
            content=RepoUpdateAccepted(
                accepted=True,
                service_available=False,
                status="unavailable",
                message="publisher service is not implemented yet",
                detail=result.error,
            ).model_dump(mode="json"),
        )

    payload = as_dict(result.value)
    status = str(payload.get("status") or "updated")
    if status == "error":
        return JSONResponse(
            status_code=502,
            content=RepoUpdateAccepted(
                ok=False,
                accepted=False,
                service_available=True,
                status="error",
                message=str(payload.get("message") or "fdroid update failed"),
                detail=payload.get("detail") or payload.get("message"),
            ).model_dump(mode="json"),
        )
    fingerprint = payload.get("fingerprint")
    if fingerprint:
        set_setting(session, REPO_FINGERPRINT, str(fingerprint))
    set_setting(session, REPO_LAST_UPDATE, datetime.now(timezone.utc).replace(microsecond=0).isoformat())
    session.commit()
    return JSONResponse(
        status_code=202,
        content=RepoUpdateAccepted(
            accepted=True,
            service_available=True,
            status=str(payload.get("status") or "updated"),
            message=payload.get("message"),
        ).model_dump(mode="json"),
    )


@router.get("/settings", response_model=dict)
def repo_settings(session: SessionDep, settings: SettingsDep) -> dict:
    """Repo identity defaults + DB overrides (never secret values)."""
    return {
        "name": get_setting(session, REPO_NAME, settings.repo_name),
        "description": get_setting(session, REPO_DESCRIPTION, settings.repo_description),
        "repo_url": get_setting(session, REPO_URL, settings.repo_url),
        "fingerprint": get_setting(session, REPO_FINGERPRINT),
        "services": inventory(),
        "secrets": settings.secret_flags(),
    }
