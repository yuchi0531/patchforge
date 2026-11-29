"""F-Droid repository publishing (SPEC §2.4, §5 step 9).

One-shot ``fdroid update``; ``fdroid publish`` is never used (that subcommand is
for source builds).  APKs are copied into ``repo/`` before the index is
regenerated, mirroring the two-phase ``fdroid deploy`` order: APK then index.

``apksigner`` is mandatory: without it ``fdroid update`` fails while signing
``entry.jar`` with ``KeyError: 'apksigner'`` (SPEC §2.6), so we check up-front
and report a human-readable error.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

import yaml

from . import proc
from .paths import Paths, core_settings, default_paths, resolve_apksigner, resolve_fdroid
from .proc import ProcessResult, run_process


class PublisherError(RuntimeError):
    """Repository publishing failed."""


logger = logging.getLogger("patchforge.publisher")


class _EnvRef(str):
    """YAML marker rendered as an inline ``{env: VAR}`` mapping.

    fdroidserver's ``expand_env_dict`` expects a mapping, not a quoted string,
    so ``keystorepass: '{env: VAR}'`` is broken while ``{env: VAR}`` works.
    """


def _represent_env_ref(dumper, data):
    return dumper.represent_mapping(
        "tag:yaml.org,2002:map", {"env": str(data)}, flow_style=True
    )


yaml.SafeDumper.add_representer(_EnvRef, _represent_env_ref)

SIGNATURE_EXTENSIONS = {".apk", ".jar", ".json", ".xml", ".yml"}
TEXT_EXTENSIONS = {".json", ".xml", ".yml", ".txt"}


# ---------------------------------------------------------------------------
# APK placement
# ---------------------------------------------------------------------------
def repo_apk_name(package_name: str, version_code: int | str) -> str:
    package = (package_name or "").strip()
    if not package:
        raise PublisherError("output package name is empty")
    try:
        code = int(version_code)
    except (TypeError, ValueError) as exc:
        raise PublisherError(f"invalid versionCode for repo placement: {version_code!r}") from exc
    return f"{package}_{code}.apk"


def file_sha256(path: str | Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


@dataclass
class PlacementResult:
    destination: Path
    backup: Path | None = None
    replaced: bool = False
    sha256: str = ""

    def restore(self) -> bool:
        """Put the previous APK back (used when the index step fails).

        * replaced: restore the backup (or remove the new file if the backup
          was lost) so the repo only ever contains a build that produced a
          valid index.
        * not replaced: remove the newly placed APK — leaving an unindexed
          artifact behind would be picked up by the next successful update
          even though this build failed.
        """
        if self.replaced and self.backup and self.backup.is_file():
            os.replace(self.backup, self.destination)
            return True
        try:
            self.destination.unlink(missing_ok=True)
        except OSError:
            return False
        if self.backup and self.backup.is_file():
            try:
                self.backup.unlink(missing_ok=True)
            except OSError:
                pass
        return True


def place_apk(
    *,
    repo_dir: str | Path,
    package_name: str,
    version_code: int | str,
    source_apk: str | Path,
    backup_dir: str | Path | None = None,
) -> PlacementResult:
    """Copy the signed APK into ``repo/`` atomically, keeping a rollback copy."""
    source = Path(source_apk)
    if not source.is_file() or source.stat().st_size == 0:
        raise PublisherError(f"signed APK is missing or empty: {source}")
    repo = Path(repo_dir)
    repo.mkdir(parents=True, exist_ok=True)
    destination = repo / repo_apk_name(package_name, version_code)

    backup: Path | None = None
    replaced = destination.exists()
    if replaced and destination.stat().st_size > 0:
        base = Path(backup_dir) if backup_dir else repo.parent / "backup"
        base.mkdir(parents=True, exist_ok=True)
        backup = base / f"{destination.name}.{int(datetime.now(tz=timezone.utc).timestamp())}.bak"
        shutil.copy2(destination, backup)

    tmp = destination.with_suffix(destination.suffix + ".part")
    shutil.copy2(source, tmp)
    os.chmod(tmp, 0o644)
    os.replace(tmp, destination)
    return PlacementResult(
        destination=destination,
        backup=backup,
        replaced=replaced,
        sha256=file_sha256(destination),
    )


# ---------------------------------------------------------------------------
# config.yml / metadata yml
# ---------------------------------------------------------------------------
def render_config(
    *,
    repo_url: str,
    repo_name: str,
    repo_description: str = "",
    keystore_path: str | Path,
    keyalias: str = "patchforge",
    keydname: str = "CN=PatchForge, OU=PatchForge, O=PatchForge, C=JP",
    storepass_env: str = "PATCHBAY_REPO_KEYSTOREPASS",
    keypass_env: str = "PATCHBAY_REPO_KEYPASS",
    extra: Mapping[str, Any] | None = None,
) -> str:
    """Render ``config.yml``; passwords are unquoted ``{env: VAR}`` mappings (SPEC §2.4)."""
    if not repo_url.rstrip("/").endswith("/repo"):
        raise PublisherError(f"repo_url must end with '/repo': {repo_url!r}")
    if not Path(keystore_path).is_absolute():
        raise PublisherError(f"keystore path must be absolute: {keystore_path!r}")
    payload: dict[str, Any] = {
        "repo_url": repo_url.rstrip("/"),
        "repo_name": repo_name,
        "repo_description": repo_description or repo_name,
        "repo_keyalias": keyalias,
        "keystore": str(keystore_path),
        "keystorepass": _EnvRef(storepass_env),
        "keypass": _EnvRef(keypass_env),
        "keydname": keydname,
    }
    if keypass_env != storepass_env:
        # PKCS12 keystores cannot hold distinct store/key passwords; make the
        # config reference the store password for both.
        logger.warning(
            "PKCS12 keystores share store/key passwords; ignoring keypass env %s in favour of %s",
            keypass_env,
            storepass_env,
        )
        keypass_env = storepass_env
        payload["keypass"] = _EnvRef(storepass_env)
    if extra:
        payload.update(dict(extra))
    return yaml.safe_dump(payload, sort_keys=False, allow_unicode=True)


def write_config_yml(
    path: str | Path,
    *,
    repo_url: str,
    repo_name: str,
    keystore_path: str | Path,
    repo_description: str = "",
    keyalias: str = "patchforge",
    keydname: str = "CN=PatchForge, OU=PatchForge, O=PatchForge, C=JP",
    extra: Mapping[str, Any] | None = None,
) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    content = render_config(
        repo_url=repo_url,
        repo_name=repo_name,
        repo_description=repo_description,
        keystore_path=keystore_path,
        keyalias=keyalias,
        keydname=keydname,
        extra=extra,
    )
    target.write_text(content, encoding="utf-8")
    os.chmod(target, 0o600)
    return target


def normalize_allowed_key(value: str) -> str:
    key = (value or "").strip().lower().removeprefix("sha256:").replace(":", "").replace(" ", "")
    if not re.fullmatch(r"[0-9a-f]{64}", key):
        raise PublisherError(f"AllowedAPKSigningKeys must be a 64-hex SHA-256: {value!r}")
    return key


def normalize_archive_policy(value: int | str | None) -> int | None:
    """``ArchivePolicy`` must be an int; ``None`` means "omit the key"."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"ArchivePolicy must be an integer, found: bool")
    if isinstance(value, int):
        return value
    text = str(value).strip()
    if not text or text.lower() in {"none", "null"}:
        return None
    try:
        return int(text)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"ArchivePolicy must be an integer, found: {value!r}"
        ) from exc


def render_metadata(
    *,
    categories: Sequence[str] = ("Internet",),
    license: str = "Unknown",
    summary: str,
    description: str = "",
    website: str = "",
    source_code: str = "",
    allowed_signing_keys: Sequence[str] = (),
    current_version_code: int | None = None,
    archive_policy: int | str | None = None,
    update_check_mode: str = "Static",
    extra: Mapping[str, Any] | None = None,
) -> str:
    summary_text = (summary or "").strip()
    if not summary_text:
        raise PublisherError("Summary is required for fdroid metadata")
    category_list = (
        [categories] if isinstance(categories, str) else list(categories or [])
    ) or ["Internet"]
    payload: dict[str, Any] = {
        "Categories": category_list, 
        "License": license or "Unknown",
        "Summary": summary_text[:80],
        "Description": (description or summary_text)[:4000],
    }
    if website:
        payload["WebSite"] = website
    if source_code:
        payload["SourceCode"] = source_code
    keys = [normalize_allowed_key(key) for key in allowed_signing_keys]
    if keys:
        payload["AllowedAPKSigningKeys"] = keys
    payload["UpdateCheckMode"] = update_check_mode
    archive_policy_value = normalize_archive_policy(archive_policy)
    if archive_policy_value is not None:
        payload["ArchivePolicy"] = archive_policy_value
    if current_version_code is not None:
        payload["CurrentVersionCode"] = int(current_version_code)
    if extra:
        payload.update(dict(extra))
    return yaml.safe_dump(payload, sort_keys=False, allow_unicode=True)


def write_metadata_yml(
    path: str | Path,
    *,
    summary: str,
    description: str = "",
    categories: Sequence[str] = ("Internet",),
    license: str = "Unknown",
    website: str = "",
    source_code: str = "",
    allowed_signing_keys: Sequence[str] = (),
    current_version_code: int | None = None,
    archive_policy: int | str | None = None,
    extra: Mapping[str, Any] | None = None,
) -> Path:
    """Write ``metadata/<output_package_id>.yml`` (SPEC §2.4)."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    content = render_metadata(
        categories=categories,
        license=license,
        summary=summary,
        description=description,
        website=website,
        source_code=source_code,
        allowed_signing_keys=allowed_signing_keys,
        current_version_code=current_version_code,
        archive_policy=archive_policy,
        extra=extra,
    )
    target.write_text(content, encoding="utf-8")
    os.chmod(target, 0o644)
    return target


# ---------------------------------------------------------------------------
# fdroid update
# ---------------------------------------------------------------------------
_FINGERPRINT_RE = re.compile(r"(?:SHA-?256|Fingerprint)[:]?\s*((?:[0-9A-Fa-f]{2}:){31}[0-9A-Fa-f]{2}|[0-9A-Fa-f]{64})")


def parse_index_fingerprint(output: str) -> str | None:
    """Extract the repo signing certificate SHA-256 from ``fdroid update`` logs."""
    for match in _FINGERPRINT_RE.finditer(output or ""):
        candidate = match.group(1).replace(":", "").lower()
        if re.fullmatch(r"[0-9a-f]{64}", candidate):
            return candidate
    return None


def check_apksigner(apksigner: str | None = None) -> str:
    binary = apksigner or resolve_apksigner()
    if not binary:
        raise PublisherError(
            "apksigner is required for 'fdroid update' (index/entry.jar signing). "
            "Install Android build-tools v30+ and expose it on PATH, or set "
            "PATCHBAY_APKSIGNER=/path/to/apksigner."
        )
    return binary


def _load_core_settings():
    """Cached ``app.core.config.Settings`` (API process only)."""
    return core_settings()


def ensure_fdroid_layout(
    fdroid_dir: str | Path,
    *,
    settings: object | None = None,
    env: Mapping[str, str] | None = None,
) -> dict:
    """Create ``config.yml`` (0600), ``repo/`` and ``metadata/`` when missing.

    The API's ``POST /api/repo/update`` can run before any build, so publishing
    must be able to bootstrap the fdroid layout from ``app.core.config.Settings``
    (repo_url/repo_name/repo keystore/passwords from ``PATCHBAY_REPO_*``).
    """
    directory = Path(fdroid_dir)
    created = {"config_created": False, "config_path": None, "keystore_created": False}
    (directory / "repo").mkdir(parents=True, exist_ok=True)
    (directory / "metadata").mkdir(parents=True, exist_ok=True)
    config_path = directory / "config.yml"
    if config_path.is_file():
        return created
    resolved = settings or _load_core_settings()
    if resolved is None:
        return created
    repo_url = str(getattr(resolved, "repo_url", "") or "")
    repo_name = str(getattr(resolved, "repo_name", "") or "PatchForge")
    keystore_path = getattr(resolved, "repo_keystore_path", None)
    if not repo_url or not keystore_path:
        return created
    alias = str(getattr(resolved, "repo_key_alias", "repo") or "repo")
    dname = str(getattr(resolved, "repo_key_dname", "CN=PatchForge Repository") or "")
    created["keystore_created"] = ensure_repo_keystore(
        keystore_path=Path(keystore_path),
        alias=alias,
        dname=dname,
        storepass=(
            (env or {}).get(REPO_STOREPASS_ENV)
            or (env or {}).get("PATCHFORGE_REPO_KEYSTOREPASS")
        ),
        keypass=(
            (env or {}).get(REPO_KEYPASS_ENV)
            or (env or {}).get("PATCHFORGE_REPO_KEYPASS")
        ),
    )
    write_config_yml(
        config_path,
        repo_url=repo_url,
        repo_name=repo_name,
        repo_description=str(getattr(resolved, "repo_description", "") or ""),
        keystore_path=Path(keystore_path),
        keyalias=alias,
        keydname=dname,
    )
    created["config_created"] = True
    created["config_path"] = str(config_path)
    return created


def index_fingerprint(repo_dir: str | Path) -> str | None:
    """Read the repo signing fingerprint from ``index-v1.json``."""
    index = Path(repo_dir) / "index-v1.json"
    if not index.is_file():
        return None
    try:
        payload = json.loads(index.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    section = payload.get("repo") if isinstance(payload, dict) else None
    if not isinstance(section, dict):
        return None
    raw = section.get("fingerprint") or section.get("signing_key")
    if not raw:
        return None
    return str(raw).replace(":", "").replace(" ", "").lower() or None


def repo_keystore_path(
    fdroid_dir: str | Path,
    *,
    config_path: str | Path | None = None,
    settings: object | None = None,
) -> Path | None:
    """Resolve the repo keystore from ``config.yml`` (or Settings)."""
    config = Path(config_path) if config_path else Path(fdroid_dir) / "config.yml"
    if config.is_file():
        try:
            payload = yaml.safe_load(config.read_text(encoding="utf-8")) or {}
        except (OSError, ValueError):
            payload = {}
        raw = payload.get("keystore") if isinstance(payload, dict) else None
        if isinstance(raw, Mapping):
            env_name = raw.get("env")
            raw = os.environ.get(str(env_name)) if env_name else None
        if raw:
            return Path(str(raw)).expanduser()
    resolved = settings or _load_core_settings()
    raw = getattr(resolved, "repo_keystore_path", None) if resolved is not None else None
    return Path(raw).expanduser() if raw else None


def metadata_exists(metadata_dir: str | Path, package_name: str) -> bool:
    return (Path(metadata_dir) / f"{package_name}.yml").is_file()


def index_exists(repo_dir: str | Path) -> bool:
    repo = Path(repo_dir)
    return (repo / "index-v1.json").is_file() or (repo / "index-v2.json").is_file()


@dataclass
class FdroidUpdateResult:
    returncode: int
    stdout: str
    stderr: str
    created_metadata: bool
    index_generated: bool
    fingerprint: str | None
    duration_seconds: float = 0.0
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.timed_out and self.index_generated

    def tail(self, limit: int = 3000) -> str:
        merged = "\n".join(part for part in (self.stdout, self.stderr) if part.strip())
        return merged[-limit:]

    def to_dict(self) -> dict:
        return {
            "status": "updated" if self.ok else ("timeout" if self.timed_out else "error"),
            "message": "fdroid update completed" if self.ok else "fdroid update failed",
            "returncode": self.returncode,
            "timed_out": self.timed_out,
            "created_metadata": self.created_metadata,
            "index_generated": self.index_generated,
            "fingerprint": self.fingerprint,
            "detail": None if self.ok else self.tail(1500),
        }


async def run_fdroid_update(
    *,
    fdroid_dir: str | Path,
    create_metadata: bool = False,
    create_key: bool = False,
    fdroid_bin: str | None = None,
    timeout: float = 900.0,
    env: Mapping[str, str] | None = None,
    log_path: str | Path | None = None,
    extra_args: Sequence[str] = (),
) -> FdroidUpdateResult:
    """Run ``fdroid update`` (``-c`` on demand); ``publish`` is never called."""
    directory = Path(fdroid_dir)
    if not directory.is_dir():
        raise PublisherError(f"fdroid directory does not exist: {directory}")
    run_env = dict(env or {})
    check_apksigner(run_env.get("PATCHBAY_APKSIGNER") or run_env.get("PATCHFORGE_APKSIGNER"))
    ensure_fdroid_layout(directory, env=run_env)
    first_run = not index_exists(directory / "repo")
    keystore_path = repo_keystore_path(directory)
    keystore_present = bool(keystore_path and keystore_path.is_file())
    binary = (
        fdroid_bin
        or run_env.get("PATCHBAY_FDROID_BIN")
        or run_env.get("PATCHFORGE_FDROID_BIN")
        or resolve_fdroid()
    )
    args: list[str] = [binary, "update"]
    if create_metadata:
        args.append("-c")
    # ``fdroid update --create-key`` refuses to run when a signing key setup
    # already exists ("Cowardily refusing to overwrite..."), so only pass it
    # when there is no keystore file at all.
    if (create_key or first_run) and not keystore_present:
        # First run: let fdroidserver generate the repo key from config.yml
        # (passwords there are ``{env: ...}`` references).
        args.append("--create-key")
    args.extend(extra_args)

    process: ProcessResult = await run_process(
        args, cwd=directory, timeout=timeout, env=env, log_path=log_path
    )
    repo = directory / "repo"
    fingerprint = parse_index_fingerprint(process.stdout + "\n" + process.stderr)
    if not fingerprint:
        fingerprint = index_fingerprint(repo)
    return FdroidUpdateResult(
        returncode=process.returncode,
        stdout=process.stdout,
        stderr=process.stderr,
        created_metadata=create_metadata,
        index_generated=index_exists(repo),
        fingerprint=fingerprint,
        duration_seconds=process.duration_seconds,
        timed_out=process.timed_out,
    )


REPO_STOREPASS_ENV = "PATCHBAY_REPO_KEYSTOREPASS"
REPO_KEYPASS_ENV = "PATCHBAY_REPO_KEYPASS"
REPO_STOREPASS_ALIASES = (REPO_STOREPASS_ENV, "PATCHFORGE_REPO_KEYSTOREPASS")
REPO_KEYPASS_ALIASES = (REPO_KEYPASS_ENV, "PATCHFORGE_REPO_KEYPASS")


def _env_first(names: Sequence[str]) -> str | None:
    for name in names:
        value = os.environ.get(name)
        if value:
            return value
    return None


def ensure_repo_keystore(
    *,
    keystore_path: str | Path,
    alias: str,
    dname: str,
    storepass: str | None = None,
    keypass: str | None = None,
    keytool_bin: str = "keytool",
    validity_days: int = 10000,
) -> bool:
    """Create the repo signing keystore (PKCS12) when it is missing.

    ``fdroid update`` needs a repo key; generating it up-front with ``keytool``
    gives a deterministic error instead of an interactive prompt.  Passwords
    come from ``PATCHBAY_REPO_KEYSTOREPASS`` / ``PATCHBAY_REPO_KEYPASS``.
    Returns ``True`` when a keystore was created.
    """
    target = Path(keystore_path)
    if target.is_file() and target.stat().st_size > 0:
        return False
    store = storepass or _env_first(REPO_STOREPASS_ALIASES)
    requested_key = keypass or _env_first(REPO_KEYPASS_ALIASES) or store
    if not store:
        # Without a password we cannot create it; fdroid will do so itself if
        # its config references a password it can resolve.
        return False
    if requested_key != store:
        # PKCS12 (modern JDK default) ignores a keypass different from storepass.
        logger.warning(
            "PKCS12 repo keystore requires keypass == keystorepass; ignoring the "
            "differing key password for %s",
            target,
        )
    key = store
    binary = shutil.which(keytool_bin)
    if not binary:
        raise PublisherError(
            f"keytool not found ({keytool_bin}); install a JDK to create {target}"
        )
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        completed = subprocess.run(
            [
                binary,
                "-genkeypair",
                "-keystore",
                str(target),
                "-storetype",
                "PKCS12",
                "-alias",
                alias,
                "-storepass",
                store,
                "-keypass",
                key or store,
                "-dname",
                dname,
                "-keyalg",
                "RSA",
                "-keysize",
                "2048",
                "-validity",
                str(validity_days),
            ],
            capture_output=True,
            text=True,
            timeout=120,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise PublisherError(f"keytool failed to create {target}: {exc}") from exc
    if completed.returncode != 0:
        raise PublisherError(
            "keytool failed to create the repo keystore: "
            + ((completed.stderr or completed.stdout or "").strip()[:1500])
        )
    os.chmod(target, 0o600)
    return True


def keytool_fingerprint(*, keystore_path: str | Path, storepass: str, alias: str) -> str | None:
    """Fallback fingerprint extraction when ``fdroid update`` output lacks it."""
    import subprocess

    keytool = shutil.which("keytool")
    if not keytool:
        return None
    try:
        completed = subprocess.run(
            [
                keytool,
                "-list",
                "-v",
                "-alias",
                alias,
                "-keystore",
                str(keystore_path),
                "-storepass",
                storepass,
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return parse_index_fingerprint(completed.stdout or "")


# ---------------------------------------------------------------------------
# Full publish
# ---------------------------------------------------------------------------
@dataclass
class PublishRequest:
    app_name: str
    output_package_name: str
    output_version_code: int
    output_version_name: str
    signed_apk: Path
    signer_sha256: str | None
    categories: Sequence[str] = ("Internet",)
    license: str = "Unknown"
    summary: str = ""
    description: str = ""
    website: str = ""
    source_code: str = ""
    archive_policy: int | str | None = None
    repo_config_path: Path | None = None
    fdroid_dir: Path | None = None
    log_path: Path | None = None
    timeout: float = 900.0
    env: Mapping[str, str] | None = None


@dataclass
class PublishResult:
    apk_path: Path
    version_code: int
    metadata_path: Path
    index_generated: bool
    fingerprint: str | None
    update: FdroidUpdateResult | None = None
    rolled_back: bool = False

    def to_dict(self) -> dict:
        return {
            "apk_path": str(self.apk_path),
            "version_code": self.version_code,
            "metadata_path": str(self.metadata_path),
            "index_generated": self.index_generated,
            "fingerprint": self.fingerprint,
            "rolled_back": self.rolled_back,
        }


async def publish_apk(
    request: PublishRequest,
    *,
    paths: Paths | None = None,
) -> PublishResult:
    """Place APK -> write metadata -> ``fdroid update``.

    If the index step fails the previous APK is restored, so a broken build
    never replaces the last good published artifact (SPEC §5 自動適用の安全装置).
    """
    resolved = paths or default_paths()
    fdroid_dir = Path(request.fdroid_dir) if request.fdroid_dir else resolved.fdroid
    repo_dir = fdroid_dir / "repo"
    metadata_dir = fdroid_dir / "metadata"
    metadata_dir.mkdir(parents=True, exist_ok=True)

    if not request.signer_sha256:
        raise PublisherError(
            "the patched APK has no readable signer certificate; refusing to publish "
            "without AllowedAPKSigningKeys (apksigner verify --print-certs failed)"
        )
    placement = place_apk(
        repo_dir=repo_dir,
        package_name=request.output_package_name,
        version_code=request.output_version_code,
        source_apk=request.signed_apk,
    )

    metadata_path = metadata_dir / f"{request.output_package_name}.yml"
    previous_metadata = metadata_path.read_bytes() if metadata_path.is_file() else None

    def _restore_metadata() -> None:
        try:
            if previous_metadata is None:
                metadata_path.unlink(missing_ok=True)
            else:
                metadata_path.write_bytes(previous_metadata)
        except OSError:
            pass

    try:
        write_metadata_yml(
            metadata_path,
            categories=request.categories or ("Internet",),
            license=request.license or "Unknown",
            summary=request.summary or request.app_name or request.output_package_name,
            description=request.description,
            website=request.website,
            source_code=request.source_code,
            allowed_signing_keys=[request.signer_sha256] if request.signer_sha256 else [],
            current_version_code=request.output_version_code,
            archive_policy=request.archive_policy,
        )
    except Exception:
        placement.restore()
        _restore_metadata()
        raise

    first_run = not index_exists(repo_dir)
    try:
        update = await run_fdroid_update(
            fdroid_dir=fdroid_dir,
            create_metadata=first_run,
            create_key=first_run,
            timeout=request.timeout,
            env=request.env,
            log_path=request.log_path,
        )
    except Exception as exc:
        # The run itself blew up (missing fdroid/apksigner, bad config, ...):
        # never leave the new APK/metadata in place for a later index run.
        placement.restore()
        _restore_metadata()
        raise PublisherError(f"fdroid update could not run: {exc}") from exc

    if not update.ok:
        # Keep the last published artifact: restore the previous APK/metadata and
        # try to rebuild the index without the failed one.
        placement.restore()
        _restore_metadata()
        rollback_ok = False
        try:
            rollback = await run_fdroid_update(
                fdroid_dir=fdroid_dir,
                create_metadata=False,
                timeout=request.timeout,
                env=request.env,
                log_path=None,
            )
            rollback_ok = rollback.ok
        except Exception:  # pragma: no cover - best effort rollback
            rollback_ok = False
        raise PublisherError(
            "fdroid update failed "
            f"(exit={update.returncode}, timed_out={update.timed_out}); "
            f"previous artifact restored={placement.replaced}. "
            f"rollback_update_ok={rollback_ok}. Output: {update.tail(2500)}"
        )

    if placement.backup and placement.backup.is_file():
        try:
            placement.backup.unlink()
        except OSError:
            pass

    return PublishResult(
        apk_path=placement.destination,
        version_code=int(request.output_version_code),
        metadata_path=metadata_path,
        index_generated=update.index_generated,
        fingerprint=update.fingerprint,
        update=update,
    )


def repo_status(*, paths: Paths | None = None) -> dict:
    """Cheap repo status for ``GET /api/repo/status``."""
    resolved = paths or default_paths()
    repo_dir = resolved.repo
    index_v1 = repo_dir / "index-v1.json"
    index_v2 = repo_dir / "index-v2.json"
    apks = sorted(repo_dir.glob("*.apk")) if repo_dir.is_dir() else []
    fingerprint = None
    if index_v1.is_file():
        try:
            payload = json.loads(index_v1.read_text(encoding="utf-8"))
            repo_section = payload.get("repo") or {}
            fingerprint = repo_section.get("fingerprint") or repo_section.get("signing_key")
        except (ValueError, OSError):
            fingerprint = None
    if fingerprint:
        fingerprint = fingerprint.replace(":", "").lower()
    return {
        "repo_dir": str(repo_dir),
        "index_v1": index_v1.is_file(),
        "index_v2": index_v2.is_file(),
        "apk_count": len(apks),
        "fingerprint": fingerprint,
        "config_yml": (resolved.fdroid / "config.yml").is_file(),
    }



async def update_repo(
    session: object | None = None,
    *,
    fdroid_dir: str | Path | None = None,
    fdroid_bin: str | None = None,
    timeout: float = 900.0,
    paths: Paths | None = None,
    settings: object | None = None,
    env: Mapping[str, str] | None = None,
) -> dict:
    """API-facing one-shot ``fdroid update`` (``POST /api/repo/update``)."""
    resolved_paths = paths or default_paths()
    directory = Path(fdroid_dir) if fdroid_dir else resolved_paths.fdroid
    ensure_fdroid_layout(directory, settings=settings, env=env)
    result = await run_fdroid_update(
        fdroid_dir=directory,
        create_metadata=not index_exists(directory / "repo"),
        # ``run_fdroid_update`` already adds ``--create-key`` on a first run;
        # forcing it on every update would touch an already-signed repo.
        create_key=False,
        fdroid_bin=fdroid_bin,
        timeout=timeout,
        env=env,
    )
    payload = result.to_dict()
    if not result.ok:
        raise PublisherError(
            "fdroid update failed "
            f"(exit={result.returncode}, timed_out={result.timed_out}): {result.tail(2000)}"
        )
    payload["apk_count"] = len(list((directory / "repo").glob("*.apk")))
    return payload
