"""Patch source handling (SPEC §2.1, §5 steps 2 and 4).

Responsibilities
----------------
* ``patches-bundle.json`` retrieval, including ``https://`` completion for the
  scheme-less ``download_url`` used by the official Morphe bundle (§2.1).
* ``.mpp`` download with SHA-256 pinning and best-effort ``.asc`` verification.
* TOFU public-key pinning: the first key seen for a source is stored in
  ``patch_source.pinned_pubkey``; a later key change is rejected.
* ``patches-list.json`` parsing into ``patch_catalog`` rows.
* ``list-versions`` execution (``--patches=<mpp> -f <pkg> -x``; ``-p`` is not
  accepted by the CLI for this subcommand).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence
from urllib.parse import parse_qs, urlparse

import httpx
from sqlmodel import Session, select

from app.models.tables import App, PatchBundle, PatchCatalog, PatchSource

from .paths import (
    Paths,
    cli_jar_from_settings,
    core_settings,
    default_paths,
    env_from_settings,
    paths_from_settings,
    resolve_cli_jar,
    resolve_java,
)
from .proc import ProcessResult, run_process

USER_AGENT = "patchforge-server/0.1 (+https://patchforge.lan)"
DEFAULT_HTTP_TIMEOUT = 30.0
DEFAULT_BRANCH = "main"
ALLOW_KEY_CHANGE_ENV = "PATCHBAY_ALLOW_SOURCE_KEY_CHANGE"


class SourceError(RuntimeError):
    """Base class for patch-source failures."""


class SourceKeyChangedError(SourceError):
    """The source advertised a different signing key than the pinned TOFU key."""


class BundleVerificationError(SourceError):
    """A downloaded ``.mpp`` did not match the recorded/pinned digest."""


class MorpheCliError(SourceError):
    """The Morphe CLI exited non-zero or produced unparsable output."""


# ---------------------------------------------------------------------------
# URL handling
# ---------------------------------------------------------------------------
def normalize_download_url(url: str) -> str:
    """Complete scheme-less URLs.

    ``github.com/foo/bar/x.mpp`` -> ``https://github.com/foo/bar/x.mpp``
    """
    value = (url or "").strip().strip('"').strip("'")
    if not value:
        raise SourceError("empty download url")
    if value.startswith("//"):
        return "https:" + value
    if "://" in value:
        return value
    return "https://" + value.lstrip("/")


def _github_manifest(owner_repo: str, branch: str) -> str:
    owner_repo = owner_repo.strip().strip("/")
    if owner_repo.count("/") < 1:
        raise SourceError(f"invalid github repo: {owner_repo!r}")
    return f"https://raw.githubusercontent.com/{owner_repo}/{branch}/patches-bundle.json"


def _gitlab_manifest(owner_repo: str, branch: str) -> str:
    return f"https://gitlab.com/{owner_repo.strip('/')}/-/raw/{branch}/patches-bundle.json"


def _codeberg_manifest(owner_repo: str, branch: str) -> str:
    return f"https://codeberg.org/{owner_repo.strip('/')}/raw/branch/{branch}/patches-bundle.json"


_GITHUB_RE = re.compile(r"^(?:https?://)?(?:www\.)?github\.com/([^/]+)/([^/#?@]+)", re.I)
_GITLAB_RE = re.compile(r"^(?:https?://)?(?:www\.)?gitlab\.com/([^/]+)/([^/#?@]+)", re.I)
_CODEBERG_RE = re.compile(r"^(?:https?://)?(?:www\.)?codeberg\.org/([^/]+)/([^/#?@]+)", re.I)


def normalize_repo_url(repo_url: str) -> str:
    value = (repo_url or "").strip().rstrip("/")
    if not value:
        raise SourceError("empty repo url")
    if "://" not in value:
        value = "https://" + value.lstrip("/")
    value = value.removesuffix(".git")
    return value


def manifest_url_for(
    repo_url: str,
    *,
    channel: str = "stable",
    branch: str | None = None,
) -> str:
    """Resolve a Morphe source reference into a ``patches-bundle.json`` URL.

    Accepted forms (SPEC §2.1):
    ``github.com/owner/repo``, ``gitlab.com/owner/repo``,
    ``https://host/.../patches-bundle.json`` and
    ``https://morphe.software/add-source?github=owner/repo``.
    """
    raw = (repo_url or "").strip()
    if not raw:
        raise SourceError("empty repo url")

    default_branch = (
        branch
        or os.environ.get("PATCHBAY_BUNDLE_BRANCH")
        or os.environ.get("PATCHFORGE_BUNDLE_BRANCH")
        or DEFAULT_BRANCH
    )
    normalized = normalize_repo_url(raw)

    if raw.endswith(".json"):
        return normalize_download_url(raw)

    if "add-source" in raw:
        query = parse_qs(urlparse(normalized).query)
        github = (query.get("github") or [None])[0]
        gitlab = (query.get("gitlab") or [None])[0]
        codeberg = (query.get("codeberg") or [None])[0]
        direct = (query.get("url") or [None])[0]
        if direct:
            return manifest_url_for(direct, channel=channel, branch=branch)
        if github:
            return _github_manifest(github, default_branch)
        if gitlab:
            return _gitlab_manifest(gitlab, default_branch)
        if codeberg:
            return _codeberg_manifest(codeberg, default_branch)
        raise SourceError(f"unsupported add-source URL: {raw}")

    for pattern, builder in (
        (_GITHUB_RE, _github_manifest),
        (_GITLAB_RE, _gitlab_manifest),
        (_CODEBERG_RE, _codeberg_manifest),
    ):
        match = pattern.match(normalized)
        if match:
            owner_repo = f"{match.group(1)}/{match.group(2)}"
            remainder = normalized[match.end() :]
            url_branch = None
            if remainder.startswith("@"):
                url_branch = remainder[1:].split("/")[0].split("?")[0] or None
            return builder(owner_repo, url_branch or default_branch)

    if raw.startswith("http://") or raw.startswith("https://"):
        return normalized if normalized.endswith(".json") else normalized + "/patches-bundle.json"
    raise SourceError(f"cannot derive patches-bundle.json URL from {raw!r}")


def patches_list_url_for(manifest_url: str) -> str:
    """``.../patches-bundle.json`` -> ``.../patches-list.json``."""
    base = normalize_download_url(manifest_url)
    return re.sub(r"patches-bundle\.json(\?.*)?$", r"patches-list.json\1", base)


def source_manifest_url(source: PatchSource, *, branch: str | None = None) -> str:
    explicit = getattr(source, "manifest_url", None)
    if explicit:
        return normalize_download_url(explicit)
    repo_url = getattr(source, "repo_url", None)
    if repo_url:
        return manifest_url_for(repo_url, channel=getattr(source, "channel", "stable") or "stable")
    raise SourceError(f"patch source {getattr(source, 'id', '?')} has no manifest/repo URL")


# ---------------------------------------------------------------------------
# Digests and keys
# ---------------------------------------------------------------------------
def sha256_file(path: str | Path, *, chunk_size: int = 1 << 20) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            block = handle.read(chunk_size)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def normalize_sha256(value: str | None) -> str:
    if not value:
        return ""
    return value.strip().lower().removeprefix("sha256:").replace(":", "").replace(" ", "")


@dataclass(frozen=True)
class HashCheck:
    ok: bool
    expected: str
    actual: str
    path: str


def verify_sha256(path: str | Path, expected: str | None) -> HashCheck:
    actual = sha256_file(path)
    normalized = normalize_sha256(expected)
    return HashCheck(
        ok=bool(normalized) and normalized == actual,
        expected=normalized,
        actual=actual,
        path=str(path),
    )


def normalize_public_key(public_key: str | None) -> str:
    """Return a comparable, whitespace-free representation of an armored key."""
    lines: list[str] = []
    for line in (public_key or "").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        lines.append(stripped)
    return "".join(lines)


def key_fingerprint(public_key: str | None) -> str | None:
    normalized = normalize_public_key(public_key)
    if not normalized:
        return None
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class SignatureStatus:
    ok: bool | None  # None = not checked / best effort skipped
    mechanism: str
    detail: str
    key_id: str | None = None

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "mechanism": self.mechanism,
            "detail": self.detail,
            "key_id": self.key_id,
        }


def verify_detached_signature(
    mpp_path: str | Path,
    asc_text: str | None,
    public_key: str | None = None,
    *,
    gpg_bin: str | None = "gpg",
    timeout: float = 60.0,
) -> SignatureStatus:
    """Best-effort PGP verification of ``<mpp>.asc`` (SPEC §2.1).

    A missing ``.asc`` is normal (piko sometimes advertises an empty signature);
    the SHA-256 pin is the authoritative integrity path.
    """
    if not (asc_text or "").strip():
        return SignatureStatus(None, "asc", "source advertises no detached signature; SHA-256 pin only")
    gpg = shutil.which(gpg_bin or "gpg")
    if not gpg:
        return SignatureStatus(None, "asc", "gpg not installed; signature not checked (SHA-256 pin only)")
    if not public_key or "BEGIN PGP PUBLIC KEY BLOCK" not in public_key:
        return SignatureStatus(None, "asc", "source advertises no public key; signature not checked")

    with tempfile.TemporaryDirectory(prefix="morphe-gpg-") as tmp:
        gnupg_home = Path(tmp) / "gnupg"
        gnupg_home.mkdir(mode=0o700)
        env = os.environ.copy()
        env["GNUPGHOME"] = str(gnupg_home)
        key_path = Path(tmp) / "pubkey.asc"
        key_path.write_text(public_key, encoding="utf-8")
        asc_path = Path(tmp) / "bundle.mpp.asc"
        asc_path.write_text(asc_text, encoding="utf-8")
        try:
            imported = subprocess.run(
                [gpg, "--batch", "--yes", "--import", str(key_path)],
                capture_output=True,
                text=True,
                timeout=timeout,
                env=env,
            )
            if imported.returncode != 0:
                return SignatureStatus(
                    None, "asc", f"gpg import failed: {(imported.stderr or '').strip()[:400]}"
                )
            verified = subprocess.run(
                [gpg, "--batch", "--status-fd", "1", "--verify", str(asc_path), str(mpp_path)],
                capture_output=True,
                text=True,
                timeout=timeout,
                env=env,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return SignatureStatus(None, "asc", f"gpg execution failed: {exc}")

    output = (verified.stdout or "") + (verified.stderr or "")
    if verified.returncode == 0 and "GOODSIG" in output:
        key_id = None
        for token in verified.stdout.split():
            if re.fullmatch(r"[0-9A-F]{16,40}", token):
                key_id = token
                break
        return SignatureStatus(True, "asc", "detached signature verified", key_id)
    if "NO_PUBKEY" in output:
        detail = "signature made by an unknown key (NO_PUBKEY); SHA-256 pin only"
    else:
        detail = f"signature verification failed: {output.strip()[:400]}"
    return SignatureStatus(False, "asc", detail)


def ensure_pinned_key(
    source: PatchSource,
    public_key: str | None,
    *,
    allow_change: bool | None = None,
) -> tuple[str | None, bool]:
    """TOFU pinning.  Returns ``(fingerprint, was_newly_pinned)``.

    A changed key raises :class:`SourceKeyChangedError` unless explicitly
    overridden with ``PATCHBAY_ALLOW_SOURCE_KEY_CHANGE=1`` (SPEC §2.1).
    """
    fingerprint = key_fingerprint(public_key)
    if fingerprint is None:
        return None, False
    pinned = getattr(source, "pinned_pubkey", None)
    if pinned:
        if pinned == fingerprint:
            return fingerprint, False
        if allow_change is None:
            allow_change = os.environ.get(ALLOW_KEY_CHANGE_ENV) == "1"
        if not allow_change:
            raise SourceKeyChangedError(
                "patch source signing key changed: "
                f"pinned={pinned} advertised={fingerprint}. "
                "Refusing the new key (TOFU; set PATCHBAY_ALLOW_SOURCE_KEY_CHANGE=1 "
                "after verifying the key out of band)."
            )
    source.pinned_pubkey = fingerprint
    return fingerprint, True


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------
def _client(client: httpx.AsyncClient | None, timeout: float) -> tuple[httpx.AsyncClient, bool]:
    if client is not None:
        return client, False
    verify_tls = getattr(core_settings(), "verify_tls", True)
    return (
        httpx.AsyncClient(
            follow_redirects=True,
            timeout=timeout,
            headers={"User-Agent": USER_AGENT, "Accept": "*/*"},
            verify=bool(verify_tls),
        ),
        True,
    )


async def fetch_json(
    url: str,
    *,
    client: httpx.AsyncClient | None = None,
    timeout: float = DEFAULT_HTTP_TIMEOUT,
) -> Any:
    resolved = normalize_download_url(url)
    http, owned = _client(client, timeout)
    try:
        response = await http.get(resolved)
        response.raise_for_status()
        try:
            return response.json()
        except ValueError as exc:
            raise SourceError(f"{resolved} did not return JSON: {exc}") from exc
    finally:
        if owned:
            await http.aclose()


async def fetch_text(
    url: str,
    *,
    client: httpx.AsyncClient | None = None,
    timeout: float = DEFAULT_HTTP_TIMEOUT,
    allow_404: bool = False,
) -> str | None:
    resolved = normalize_download_url(url)
    http, owned = _client(client, timeout)
    try:
        response = await http.get(resolved)
        if allow_404 and response.status_code == 404:
            return None
        response.raise_for_status()
        return response.text
    finally:
        if owned:
            await http.aclose()


async def download_file(
    url: str,
    destination: str | Path,
    *,
    client: httpx.AsyncClient | None = None,
    timeout: float = 300.0,
) -> Path:
    """Stream to ``<dest>.part`` then atomically move into place."""
    resolved = normalize_download_url(url)
    dest = Path(destination)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    http, owned = _client(client, timeout)
    try:
        async with http.stream("GET", resolved) as response:
            response.raise_for_status()
            with open(tmp, "wb") as handle:
                async for chunk in response.aiter_bytes(chunk_size=1 << 20):
                    handle.write(chunk)
    except httpx.HTTPError as exc:
        tmp.unlink(missing_ok=True)
        raise SourceError(f"download failed for {resolved}: {exc}") from exc
    finally:
        if owned:
            await http.aclose()
    os.replace(tmp, dest)
    return dest


# ---------------------------------------------------------------------------
# Bundle manifests and catalog
# ---------------------------------------------------------------------------
@dataclass
class BundleManifest:
    version: str
    download_url: str
    signature_download_url: str | None = None
    public_key: str | None = None
    description: str | None = None
    created_at: str | None = None
    sha256: str | None = None
    source_url: str | None = None
    raw: dict = field(default_factory=dict)

    @classmethod
    def from_payload(cls, payload: Any, *, source_url: str | None = None) -> "BundleManifest":
        if not isinstance(payload, dict):
            raise SourceError("patches-bundle.json is not an object")
        version = str(payload.get("version") or payload.get("latest_version") or "").strip()
        download = (
            payload.get("download_url")
            or payload.get("downloadUrl")
            or payload.get("url")
        )
        if not download:
            raise SourceError("patches-bundle.json has no download_url")
        signature = (
            payload.get("signature_download_url")
            or payload.get("signatureDownloadUrl")
            or None
        )
        return cls(
            version=version,
            download_url=normalize_download_url(str(download)),
            signature_download_url=normalize_download_url(str(signature)) if signature else None,
            public_key=payload.get("public_key") or payload.get("publicKey"),
            description=payload.get("description"),
            created_at=payload.get("created_at") or payload.get("createdAt"),
            sha256=payload.get("sha256") or payload.get("sha_256") or payload.get("checksum"),
            source_url=source_url,
            raw=payload,
        )

    def to_dict(self) -> dict:
        return {
            "version": self.version,
            "download_url": self.download_url,
            "signature_download_url": self.signature_download_url,
            "description": self.description,
            "created_at": self.created_at,
            "sha256": self.sha256,
            "source_url": self.source_url,
            "key_fingerprint": key_fingerprint(self.public_key),
        }


async def fetch_bundle_manifest(
    manifest_url: str,
    *,
    client: httpx.AsyncClient | None = None,
    timeout: float = DEFAULT_HTTP_TIMEOUT,
) -> BundleManifest:
    payload = await fetch_json(manifest_url, client=client, timeout=timeout)
    return BundleManifest.from_payload(payload, source_url=normalize_download_url(manifest_url))


@dataclass
class CatalogPatch:
    name: str
    description: str = ""
    app_display_name: str | None = None
    default: bool = False
    category: str | None = None
    compatible_packages: list[dict] = field(default_factory=list)
    options: list[dict] = field(default_factory=list)
    apk_file_type: str | None = None
    index: int = 0

    @property
    def default_enabled(self) -> bool:
        return bool(self.default)


@dataclass(frozen=True)
class CatalogUpdate:
    added: int = 0
    updated: int = 0
    removed: int = 0
    total: int = 0
    patch_count: int = 0

    def to_dict(self) -> dict:
        return {
            "added": self.added,
            "updated": self.updated,
            "removed": self.removed,
            "total": self.total,
            "patch_count": self.patch_count,
        }


def parse_patches_list(payload: Any) -> list[CatalogPatch]:
    """Parse ``patches-list.json`` into ``CatalogPatch`` objects (SPEC §2.1)."""
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError as exc:
            raise SourceError(f"patches-list.json is not JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise SourceError("patches-list.json is not an object")
    raw_patches = payload.get("patches") or []
    if not isinstance(raw_patches, list):
        raise SourceError("patches-list.json 'patches' is not a list")

    result: list[CatalogPatch] = []
    for index, item in enumerate(raw_patches):
        if not isinstance(item, dict):
            continue
        compatible = item.get("compatiblePackages") or item.get("compatible_packages") or []
        if isinstance(compatible, dict):
            compatible = [compatible]
        apk_type = None
        for package in compatible:
            if isinstance(package, dict):
                candidate = package.get("apkFileType") or package.get("apk_file_type")
                if candidate:
                    apk_type = str(candidate)
                    break
        display_name = None
        for package in compatible:
            if not isinstance(package, dict):
                continue
            candidate = (
                package.get("name")
                or package.get("displayName")
                or package.get("display_name")
            )
            if candidate:
                display_name = str(candidate).strip() or None
            if display_name:
                break
        result.append(
            CatalogPatch(
                name=str(item.get("name") or f"patch-{index}"),
                description=str(item.get("description") or ""),
                app_display_name=display_name,
                default=bool(item.get("default")),
                category=item.get("category") or None,
                compatible_packages=[p for p in compatible if isinstance(p, dict)],
                options=[o for o in (item.get("options") or []) if isinstance(o, dict)],
                apk_file_type=apk_type,
                index=index,
            )
        )
    return result


def _compatible_versions_json(package: dict) -> str:
    """Store a plain JSON array: the API's ``versions_from`` expects one."""
    versions: list[str] = []
    for target in package.get("targets") or []:
        if not isinstance(target, dict):
            continue
        version = target.get("version")
        if version is not None:
            versions.append(str(version))
    return json.dumps(versions, ensure_ascii=False)


def catalog_metadata(patch: CatalogPatch, package: Mapping[str, Any] | None = None) -> dict:
    """Description / app display name for a catalogue row.

    ``patch_catalog`` may or may not have ``description`` / ``app_display_name``
    columns yet (models are edited in parallel), so the values are computed
    here and assigned only when the columns exist.
    """
    package = package or {}
    display = (
        package.get("name")
        or package.get("displayName")
        or package.get("display_name")
        or patch.app_display_name
    )
    return {
        "description": patch.description or "",
        "app_display_name": str(display).strip() if display else None,
    }


def _catalog_has_column(name: str) -> bool:
    table = getattr(PatchCatalog, "__table__", None)
    return table is not None and name in table.columns


def update_catalog(
    session: Session,
    bundle_id: int,
    patches: Sequence[CatalogPatch],
    *,
    commit: bool = False,
) -> CatalogUpdate:
    """Upsert catalog rows for one bundle; drop patches that disappeared."""
    existing = session.exec(
        select(PatchCatalog).where(PatchCatalog.bundle_id == bundle_id)
    ).all()
    existing_rows: dict[tuple[str, str], PatchCatalog] = {
        (row.package_name, row.patch_name): row for row in existing
    }

    added = 0
    updated = 0
    seen: set[tuple[str, str]] = set()
    for patch in patches:
        packages = patch.compatible_packages or [{}]
        for package in packages:
            package_name = package.get("packageName") or package.get("package_name") or "*"
            key = (package_name, patch.name)
            if key in seen:
                continue
            seen.add(key)
            row = existing_rows.pop(key, None)
            if row is None:
                row = PatchCatalog(
                    bundle_id=bundle_id, package_name=package_name, patch_name=patch.name
                )
                added += 1
            else:
                updated += 1
            row.category = patch.category
            row.default_enabled = patch.default_enabled
            row.options_json = json.dumps(patch.options, ensure_ascii=False)
            row.compatible_versions = _compatible_versions_json(package)
            row.apk_file_type = (
                package.get("apkFileType")
                or package.get("apk_file_type")
                or patch.apk_file_type
            )
            metadata = catalog_metadata(patch, package)
            # Optional columns added by the model workstream; assign only when
            # the mapped table actually has them.
            if _catalog_has_column("description"):
                row.description = metadata["description"]
            if _catalog_has_column("app_display_name"):
                row.app_display_name = metadata["app_display_name"]
            session.add(row)

    removed = 0
    for stale in existing_rows.values():
        session.delete(stale)
        removed += 1

    if commit:
        session.commit()
    return CatalogUpdate(
        added=added,
        updated=updated,
        removed=removed,
        total=len(seen),
        patch_count=len(patches),
    )


# ---------------------------------------------------------------------------
# Source refresh
# ---------------------------------------------------------------------------
@dataclass
class SourceRefreshResult:
    source_id: int
    source_name: str
    manifest_url: str
    manifest: BundleManifest | None = None
    bundle_id: int | None = None
    bundle_version: str | None = None
    mpp_path: str | None = None
    sha256: str | None = None
    new_bundle: bool = False
    signature: SignatureStatus | None = None
    catalog: CatalogUpdate | None = None
    key_fingerprint: str | None = None
    key_newly_pinned: bool = False
    patches_list_error: str | None = None

    def to_dict(self) -> dict:
        return {
            "source_id": self.source_id,
            "source_name": self.source_name,
            "manifest_url": self.manifest_url,
            "version": self.bundle_version,
            "bundle_id": self.bundle_id,
            "mpp_path": self.mpp_path,
            "sha256": self.sha256,
            "new_bundle": self.new_bundle,
            "key_fingerprint": self.key_fingerprint,
            "key_newly_pinned": self.key_newly_pinned,
            "signature": self.signature.to_dict() if self.signature else None,
            "catalog": self.catalog.to_dict() if self.catalog else None,
            "catalog_count": self.catalog.total if self.catalog else 0,
            "patches_list_error": self.patches_list_error,
            "last_version": self.bundle_version,
            "message": (
                f"bundle {self.bundle_version} ready"
                if self.bundle_version
                else "bundle manifest fetched"
            ),
        }


def _safe_version_filename(version: str) -> str:
    cleaned = re.sub(r"[^0-9A-Za-z._+-]", "_", version)[:80] or "bundle"
    return f"{cleaned}.mpp"


def _latest_bundle(session: Session, source_id: int) -> PatchBundle | None:
    rows = session.exec(
        select(PatchBundle)
        .where(PatchBundle.source_id == source_id)
        .order_by(PatchBundle.id.desc())
    ).all()
    return rows[0] if rows else None


def _bundle_with_file(session: Session, source_id: int) -> PatchBundle | None:
    """Newest cached bundle whose ``.mpp`` still exists on disk."""
    rows = session.exec(
        select(PatchBundle)
        .where(PatchBundle.source_id == source_id)
        .order_by(PatchBundle.id.desc())
    ).all()
    for bundle in rows:
        if bundle.mpp_path and Path(bundle.mpp_path).is_file():
            return bundle
    return None


async def refresh_source(
    session: Session,
    source: PatchSource,
    settings: Any = None,
    *,
    paths: Paths | None = None,
    client: httpx.AsyncClient | None = None,
    force: bool = False,
    allow_key_change: bool | None = None,
    now: datetime | None = None,
) -> dict:
    """Fetch a source manifest, sync the ``.mpp`` bundle and its catalog.

    ``settings`` is the API's ``app.core.config.Settings`` (accepted positionally
    so the bridge can pass it); the return value is a JSON-ready dict.
    """
    resolved_paths = paths or paths_from_settings(settings)
    timestamp = now or datetime.now(timezone.utc)
    manifest_url = source_manifest_url(source)

    try:
        manifest = await fetch_bundle_manifest(manifest_url, client=client)
    except (httpx.HTTPError, SourceError) as exc:
        source.last_checked_at = timestamp
        session.add(source)
        session.commit()
        raise SourceError(f"failed to fetch {manifest_url}: {exc}") from exc

    fingerprint, newly_pinned = ensure_pinned_key(
        source, manifest.public_key, allow_change=allow_key_change
    )
    source.pinned_pubkey = fingerprint or getattr(source, "pinned_pubkey", None)

    result = SourceRefreshResult(
        source_id=int(source.id or 0),
        source_name=getattr(source, "name", "") or "",
        manifest_url=manifest_url,
        manifest=manifest,
        key_fingerprint=fingerprint,
        key_newly_pinned=newly_pinned,
    )

    bundle_dir = resolved_paths.bundles / str(source.id or 0)
    bundle_dir.mkdir(parents=True, exist_ok=True)
    previous = _latest_bundle(session, int(source.id or 0))
    previous_version = getattr(previous, "version", None) if previous else None
    # Some sources omit ``version`` in the manifest; reuse the cached label so a
    # version-less source does not grow a new bundle row on every refresh.
    desired_version = manifest.version or previous_version or "latest"
    mpp_path = bundle_dir / _safe_version_filename(desired_version)

    needs_download = force or not mpp_path.is_file() or previous_version != desired_version
    if needs_download:
        await download_file(manifest.download_url, mpp_path, client=client, timeout=600.0)
    result.mpp_path = str(mpp_path)
    result.sha256 = sha256_file(mpp_path)
    if manifest.sha256 and normalize_sha256(manifest.sha256) != result.sha256:
        raise BundleVerificationError(
            "bundle digest does not match patches-bundle.json: "
            f"advertised={normalize_sha256(manifest.sha256)} downloaded={result.sha256}"
        )

    if (
        previous is not None
        and previous_version == desired_version
        and getattr(previous, "sha256", None)
        and normalize_sha256(previous.sha256) != result.sha256
        and not force
    ):
        raise BundleVerificationError(
            "bundle digest changed for the same version "
            f"({desired_version}): recorded={previous.sha256} downloaded={result.sha256}"
        )

    asc_text: str | None = None
    if manifest.signature_download_url:
        try:
            asc_text = await fetch_text(manifest.signature_download_url, client=client, allow_404=True)
        except httpx.HTTPError as exc:
            asc_text = None
            result.signature = SignatureStatus(
                None, "asc", f"signature download failed: {exc}"
            )
    if result.signature is None:
        result.signature = verify_detached_signature(mpp_path, asc_text, manifest.public_key)

    bundle = previous if previous is not None and previous_version == desired_version else None
    if bundle is None:
        bundle = PatchBundle(
            source_id=int(source.id or 0),
            version=desired_version,
            mpp_path=str(mpp_path),
            sha256=result.sha256,
            created_at=timestamp,
        )
        session.add(bundle)
        session.flush()
        result.new_bundle = True
    else:
        bundle.mpp_path = str(mpp_path)
        bundle.sha256 = result.sha256
        session.add(bundle)
    result.bundle_id = int(bundle.id or 0)
    result.bundle_version = desired_version
    # Persist the verified bundle first: a catalog fetch failure must not lose
    # the downloaded .mpp or leave an uncommitted row for a later commit.
    source.last_version = desired_version
    source.last_checked_at = timestamp
    session.add(source)
    session.commit()

    # Catalog ---------------------------------------------------------
    list_url = patches_list_url_for(manifest_url)
    try:
        payload = await fetch_json(list_url, client=client)
        catalog_patches = parse_patches_list(payload)
        if not catalog_patches:
            raise SourceError("patches-list.json contains no patches")
        result.catalog = update_catalog(session, int(bundle.id or 0), catalog_patches)
        session.commit()
    except (httpx.HTTPError, SourceError) as exc:
        session.rollback()
        result.patches_list_error = f"failed to fetch {list_url}: {exc}"
        # An existing catalog stays valid; a brand new bundle without a
        # catalog would make the build unusable, so surface it loudly.
        if not session.exec(
            select(PatchCatalog).where(PatchCatalog.bundle_id == bundle.id)
        ).first():
            raise SourceError(result.patches_list_error) from exc

    return result.to_dict()


@dataclass
class EnabledBundles:
    source: PatchSource
    bundle: PatchBundle

    @property
    def mpp_path(self) -> Path:
        return Path(self.bundle.mpp_path)


def enabled_bundles_for(
    session: Session,
    source_ids: Iterable[int] | None = None,
    *,
    require_enabled: bool = True,
) -> list[EnabledBundles]:
    """Return the newest bundle for each usable source, in UI order."""
    if source_ids is None:
        query = select(PatchSource)
        if require_enabled:
            query = query.where(PatchSource.enabled == True)  # noqa: E712 - SQLModel expression
        candidates = session.exec(query.order_by(PatchSource.id)).all()
    else:
        wanted = [int(sid) for sid in source_ids]
        if not wanted:
            return []
        candidates = session.exec(
            select(PatchSource).where(PatchSource.id.in_(wanted)).order_by(PatchSource.id)
        ).all()
        by_id = {int(row.id or 0): row for row in candidates}
        candidates = [by_id[sid] for sid in wanted if sid in by_id]
        if require_enabled:
            candidates = [row for row in candidates if getattr(row, "enabled", True)]

    bundles: list[EnabledBundles] = []
    for source in candidates:
        bundle = _bundle_with_file(session, int(source.id or 0))
        if bundle is not None:
            bundles.append(EnabledBundles(source=source, bundle=bundle))
    return bundles


# ---------------------------------------------------------------------------
# list-versions
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class SupportedVersion:
    version_name: str
    patch_count: int | None = None
    experimental: bool = False

    def to_dict(self) -> dict:
        return {
            "version": self.version_name,
            "patch_count": self.patch_count,
            "experimental": self.experimental,
        }


_VERSION_TOKEN = re.compile(r"(?<![\w.])(\d+(?:\.\d+){1,}(?:[-.][0-9A-Za-z.+]+)*)")
_PATCH_COUNT = re.compile(r"\(\s*(\d+)\s+patches?\s*\)", re.I)


def parse_list_versions_output(text: str) -> list[SupportedVersion]:
    """Parse ``list-versions`` output.

    The CLI prints one line per supported version, e.g.::

        21.47.483 (128 patches)
        21.46.522🧪 (127 patches)
    """
    parsed: dict[str, SupportedVersion] = {}
    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line or line.startswith(("#", "Usage", "Supported", "Version")):
            continue
        match = _VERSION_TOKEN.search(line)
        if not match:
            continue
        version = match.group(1).rstrip(".")
        if version.lower() in {"version", "versionname", "versioncode"}:
            continue
        count_match = _PATCH_COUNT.search(line)
        patch_count = int(count_match.group(1)) if count_match else None
        experimental = "🧪" in line or "experimental" in line.lower()
        candidate = SupportedVersion(
            version_name=version, patch_count=patch_count, experimental=experimental
        )
        parsed.setdefault(version, candidate)
    return list(parsed.values())


def build_list_versions_args(
    *,
    cli_jar: str | Path,
    mpp_paths: Sequence[str | Path],
    package_name: str,
    include_experimental: bool = True,
    java: str = "java",
    jvm_args: Sequence[str] = (),
) -> list[str]:
    if not mpp_paths:
        raise ValueError("list-versions requires at least one --patches bundle")
    if not package_name:
        raise ValueError("list-versions requires -f <package>")
    args: list[str] = [java, *jvm_args, "-jar", str(cli_jar), "list-versions"]
    for mpp in mpp_paths:
        args.append(f"--patches={mpp}")
    args.extend(["-f", package_name])
    if include_experimental:
        args.append("-x")
    return args


async def list_versions(
    *,
    cli_jar: str | Path,
    mpp_paths: Sequence[str | Path],
    package_name: str,
    include_experimental: bool = True,
    java: str | None = None,
    timeout: float = 300.0,
    env: Mapping[str, str] | None = None,
    log_path: str | Path | None = None,
) -> list[SupportedVersion]:
    """Run ``list-versions --patches=<mpp> -f <pkg> -x`` (SPEC §2.3, §5-4)."""
    jar = Path(cli_jar)
    if not jar.is_file():
        raise FileNotFoundError(f"Morphe CLI jar not found: {jar}")
    java_bin = resolve_java(java)
    run_env = dict(env or {})
    if "MORPHE_DATA_DIR" not in run_env:
        run_env["MORPHE_DATA_DIR"] = str(paths_from_settings(None).morphe_data_dir)
    args = build_list_versions_args(
        cli_jar=jar,
        mpp_paths=mpp_paths,
        package_name=package_name,
        include_experimental=include_experimental,
        java=java_bin,
    )
    result: ProcessResult = await run_process(
        args, timeout=timeout, env=run_env, log_path=log_path
    )
    if not result.ok:
        raise MorpheCliError(
            "list-versions failed "
            f"(exit={result.returncode}, timeout={result.timed_out}): {result.tail(1500)}"
        )
    versions = parse_list_versions_output(result.stdout)
    if not versions:
        raise MorpheCliError(f"list-versions produced no versions: {result.tail(1500)}")
    return versions


def union_versions(*groups: Iterable[SupportedVersion]) -> list[SupportedVersion]:
    merged: dict[str, SupportedVersion] = {}
    for group in groups:
        for version in group:
            existing = merged.get(version.version_name)
            if existing is None:
                merged[version.version_name] = version
                continue
            merged[version.version_name] = SupportedVersion(
                version_name=existing.version_name,
                patch_count=max(
                    [value for value in (existing.patch_count, version.patch_count) if value]
                    or [0]
                )
                or None,
                experimental=existing.experimental and version.experimental,
            )
    return list(merged.values())


def supported_version_names(app: App) -> list[str]:
    payload = getattr(app, "supported_versions_json", None)
    if not payload:
        return []
    try:
        parsed = json.loads(payload) if isinstance(payload, str) else payload
    except ValueError:
        return []
    names: list[str] = []
    if isinstance(parsed, dict):
        parsed = parsed.get("versions") or []
    if isinstance(parsed, list):
        for item in parsed:
            if isinstance(item, str):
                names.append(item)
            elif isinstance(item, dict):
                value = item.get("version") or item.get("version_name")
                if value:
                    names.append(str(value))
    return names


def store_supported_versions(
    app: App,
    versions: Sequence[SupportedVersion],
    *,
    resolved_at: datetime | None = None,
) -> str:
    payload = {
        "versions": [version.version_name for version in versions],
        "detail": [version.to_dict() for version in versions],
        "resolved_at": (resolved_at or datetime.now(timezone.utc)).isoformat(),
    }
    app.supported_versions_json = json.dumps(payload, ensure_ascii=False)
    return app.supported_versions_json


async def resolve_app_supported_versions(
    session: Session,
    app: App,
    bundles: Sequence[EnabledBundles],
    *,
    cli_jar: str | Path | None = None,
    include_experimental: bool = True,
    timeout: float = 300.0,
    env: Mapping[str, str] | None = None,
    log_path: str | Path | None = None,
    now: datetime | None = None,
) -> list[SupportedVersion]:
    """Resolve supported versions for every enabled bundle and cache on ``app``."""
    if not bundles:
        raise SourceError("no enabled bundles to resolve versions from")
    jar = Path(cli_jar) if cli_jar else resolve_cli_jar()
    if env is None:
        env = env_from_settings(None)
    groups: list[list[SupportedVersion]] = []
    for bundle in bundles:
        groups.append(
            await list_versions(
                cli_jar=jar,
                mpp_paths=[bundle.mpp_path],
                package_name=app.package_name,
                include_experimental=include_experimental,
                timeout=timeout,
                env=env,
                log_path=log_path,
            )
        )
    merged = union_versions(*groups)
    store_supported_versions(app, merged, resolved_at=now)
    session.add(app)
    session.commit()
    return merged


# ---------------------------------------------------------------------------
# API-facing helpers (called through ``app.core.bridge``)
# ---------------------------------------------------------------------------
def profile_source_ids(profile: Any) -> list[int]:
    """Parse ``profile.enabled_sources_json`` into a list of source ids."""
    raw = getattr(profile, "enabled_sources_json", None)
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = []
    if not isinstance(raw, (list, tuple)):
        return []
    ids: list[int] = []
    for item in raw:
        try:
            ids.append(int(item))
        except (TypeError, ValueError):
            continue
    return ids


async def resolve_versions(
    session: Session,
    app_row: App,
    settings: Any = None,
) -> list[dict]:
    """``POST /api/apps/{id}/resolve-versions`` (SPEC §5 step 4).

    Runs ``list-versions --patches=<mpp> -f <pkg> -x`` for every enabled bundle
    and returns JSON-ready dicts.
    """
    bundles = enabled_bundles_for(session, None)
    if not bundles:
        raise SourceError(
            "no downloaded patch bundle; refresh a patch source first"
        )
    versions = await resolve_app_supported_versions(
        session,
        app_row,
        bundles,
        cli_jar=cli_jar_from_settings(settings),
        env=env_from_settings(settings),
    )
    return [
        {
            "version": version.version_name,
            "version_name": version.version_name,
            "version_code": None,
            "experimental": version.experimental,
            "patches": version.patch_count,
        }
        for version in versions
    ]


def _options_target(profile: Any, paths: Paths) -> Path:
    raw = getattr(profile, "options_path", None)
    if raw:
        candidate = Path(raw)
        if candidate.is_absolute():
            return candidate
        # Stored relative paths are data-dir relative when they carry a
        # directory; a bare filename lands in the standard per-profile dir.
        if len(candidate.parts) > 1:
            return paths.data / candidate
        return paths.profiles / str(getattr(profile, "id", 0) or 0) / candidate.name
    return paths.profiles / str(getattr(profile, "id", 0) or 0) / "options.json"


async def initialize_options(
    session: Session,
    profile: Profile,
    settings: Any = None,
) -> list[dict]:
    """Generate/merge the profile's ``options.json`` bundle array.

    Used for ``POST /api/profiles`` (first generation) and for
    ``POST /api/profiles/{id}/options/reset`` (merge after a bundle update).
    The CLI keeps user ``enabled:false`` choices and adds new patches with
    their catalogue default (SPEC §2.6, §5-3).
    """
    from . import patcher as patcher_module  # local import avoids an import cycle

    paths = paths_from_settings(settings)
    app_row = session.get(App, profile.app_id)
    if app_row is None:
        raise SourceError(f"app {profile.app_id} not found for profile {profile.id}")

    ids = profile_source_ids(profile)
    if not ids:
        ids = [
            int(row.id or 0)
            for row in session.exec(
                select(PatchSource).where(PatchSource.enabled == True)  # noqa: E712
            ).all()
        ]
    if not ids:
        raise SourceError("profile has no enabled patch source")
    bundles = enabled_bundles_for(session, ids)
    if not bundles:
        raise SourceError("no downloaded patch bundle for the profile's sources")

    target = _options_target(profile, paths)
    target.parent.mkdir(parents=True, exist_ok=True)
    jar = cli_jar_from_settings(settings) or resolve_cli_jar()
    await patcher_module.merge_options(
        cli_jar=jar,
        mpp_paths=[bundle.mpp_path for bundle in bundles],
        options_path=target,
        package_name=app_row.package_name,
        env=env_from_settings(settings),
        log_path=target.parent / "options.log",
        morphe_data_dir=paths.morphe_data_dir,
    )
    profile.options_path = str(target)
    session.add(profile)
    session.commit()
    return patcher_module.load_options(target)


# Bridge aliases (``app.core.bridge`` tries several dotted names in order).
create_options = initialize_options
sync_options = initialize_options
