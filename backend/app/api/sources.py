"""Patch source registry endpoints (SPEC §8 / §2.1).

Supported registration forms:

* ``github.com/owner/repo`` / ``gitlab.com/owner/repo`` / ``codeberg.org/owner/repo``
* bare manifest URLs (``.../patches-bundle.json``)
* ``.../add-source?github=owner/repo&name=...`` deep links

The manifest URL is derived from the repo URL so the services layer only needs
one value; scheme-less input gets ``https://`` (SPEC §2.1).
"""

from __future__ import annotations

from urllib.parse import parse_qs, urlparse

from fastapi import APIRouter, Query
from sqlmodel import Session, delete, select

from app.api.deps import SessionDep, SettingsDep, conflict, http_error, not_found
from app.core.bridge import call
from app.models.schemas import (
    MessageResponse,
    PatchSourceCreate,
    PatchSourceRead,
    PatchSourceUpdate,
    SourceRefreshResult,
)
from app.models.tables import PatchBundle, PatchCatalog, PatchSource, utcnow

router = APIRouter(prefix="/api/sources", tags=["sources"])

GIT_HOSTS = {
    "github.com": "github",
    "gitlab.com": "gitlab",
    "codeberg.org": "codeberg",
}
ADD_SOURCE_HOSTS = {"patchforge.software", "morphe.software"}


def branch_for_channel(channel: str | None) -> str:
    """``dev`` channel tracks the repository's ``dev`` branch, everything else ``main``."""
    return "dev" if (channel or "").strip().lower() == "dev" else "main"


def default_manifest_url(
    kind: str,
    owner: str,
    repo: str,
    channel: str = "stable",
) -> str | None:
    branch = branch_for_channel(channel)
    if kind == "github":
        return f"https://raw.githubusercontent.com/{owner}/{repo}/{branch}/patches-bundle.json"
    if kind == "gitlab":
        return f"https://gitlab.com/{owner}/{repo}/-/raw/{branch}/patches-bundle.json"
    if kind == "codeberg":
        return f"https://codeberg.org/{owner}/{repo}/raw/branch/{branch}/patches-bundle.json"
    return None


def split_repo_url(url: str) -> tuple[str, str, str] | None:
    """``https://github.com/owner/repo(.git)`` -> (host, owner, repo)."""
    candidate = url.strip()
    if "://" not in candidate:
        candidate = "https://" + candidate
    parsed = urlparse(candidate)
    host = (parsed.netloc or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if host not in GIT_HOSTS:
        return None
    parts = [part for part in parsed.path.split("/") if part]
    if len(parts) < 2:
        return None
    owner, repo = parts[0], parts[1]
    if repo.endswith(".git"):
        repo = repo[: -len(".git")]
    return host, owner, repo


def derive_manifest(
    url: str,
    channel: str = "stable",
) -> tuple[str, str | None, str | None]:
    """Return ``(kind, repo_url, manifest_url)`` for a user supplied URL."""
    parsed = urlparse(url if "://" in url else "https://" + url)
    host = (parsed.netloc or "").lower()
    if host.startswith("www."):
        host = host[4:]

    # Morphe-style deep link: /add-source?github=owner/repo&name=...
    if parsed.path.rstrip("/").endswith("/add-source") or host in ADD_SOURCE_HOSTS:
        query = parse_qs(parsed.query)
        for key in ("github", "gitlab", "codeberg"):
            values = query.get(key) or []
            if values:
                owner_repo = values[0].strip().strip("/")
                if owner_repo.count("/") >= 1:
                    owner, repo = owner_repo.split("/")[:2]
                    kind = GIT_HOSTS[f"{key}.com"] if key != "codeberg" else "codeberg"
                    repo_url = f"https://{kind}.com/{owner}/{repo}" if kind != "codeberg" else f"https://codeberg.org/{owner}/{repo}"
                    return kind, repo_url, default_manifest_url(key, owner, repo, channel)

    if host in GIT_HOSTS:
        parsed_repo = split_repo_url(url)
        if parsed_repo:
            git_host, owner, repo = parsed_repo
            kind = GIT_HOSTS[git_host]
            repo_url = f"https://{git_host}/{owner}/{repo}"
            return kind, repo_url, default_manifest_url(kind, owner, repo, channel)

    if parsed.path.endswith("patches-bundle.json") or parsed.path.endswith(".json"):
        return "manifest", None, url if parsed.scheme else "https://" + url

    # Unknown host: treat as a manifest URL (services will validate it).
    return "manifest", None, url if parsed.scheme else "https://" + url


def normalize_create(payload: PatchSourceCreate) -> dict:
    """Fill ``kind``/``repo_url``/``manifest_url`` from whatever the user gave."""
    kind = payload.kind
    repo_url = payload.repo_url.strip() if payload.repo_url else None
    manifest_url = payload.manifest_url.strip() if payload.manifest_url else None
    name = payload.name.strip()

    if repo_url:
        derived = split_repo_url(repo_url)
        if derived:
            host, owner, repo = derived
            kind = GIT_HOSTS[host]
            repo_url = f"https://{host}/{owner}/{repo}"
            manifest_url = manifest_url or default_manifest_url(kind, owner, repo, payload.channel)
    elif manifest_url:
        derived_kind, derived_repo, derived_manifest = derive_manifest(
            manifest_url, payload.channel
        )
        kind = derived_kind
        repo_url = derived_repo
        manifest_url = derived_manifest or manifest_url
    else:
        raise http_error(400, "either repo_url or manifest_url is required")

    if not repo_url and not manifest_url:
        raise http_error(400, "could not derive a manifest URL from the input")

    return {
        "name": name,
        "kind": kind,
        "repo_url": repo_url,
        "manifest_url": manifest_url,
        "channel": payload.channel,
        "enabled": payload.enabled,
        "check_interval_minutes": payload.check_interval_minutes,
        "pinned_pubkey": payload.pinned_pubkey,
    }


def _find_source(session: Session, source_id: int) -> PatchSource:
    row = session.get(PatchSource, source_id)
    if row is None:
        raise not_found("patch source", source_id)
    return row


@router.get("", response_model=list[PatchSourceRead])
def list_sources(
    session: SessionDep,
    enabled_only: bool = Query(default=False),
    kind: str | None = Query(default=None),
) -> list[PatchSourceRead]:
    statement = select(PatchSource).order_by(PatchSource.id)  # type: ignore[arg-type]
    if enabled_only:
        statement = statement.where(PatchSource.enabled == True)  # noqa: E712
    if kind:
        statement = statement.where(PatchSource.kind == kind)
    return [PatchSourceRead.from_row(row) for row in session.exec(statement).all()]


@router.post("", response_model=PatchSourceRead, status_code=201)
def create_source(payload: PatchSourceCreate, session: SessionDep) -> PatchSourceRead:
    fields = normalize_create(payload)
    existing = session.exec(
        select(PatchSource).where(PatchSource.manifest_url == fields["manifest_url"])
    ).first()
    if existing is not None:
        raise conflict(f"a patch source for {fields['manifest_url']} already exists (id={existing.id})")

    row = PatchSource(**fields)
    session.add(row)
    session.commit()
    session.refresh(row)
    return PatchSourceRead.from_row(row)


@router.get("/{source_id}", response_model=PatchSourceRead)
def get_source(source_id: int, session: SessionDep) -> PatchSourceRead:
    return PatchSourceRead.from_row(_find_source(session, source_id))


@router.patch("/{source_id}", response_model=PatchSourceRead)
def update_source(
    source_id: int,
    payload: PatchSourceUpdate,
    session: SessionDep,
) -> PatchSourceRead:
    row = _find_source(session, source_id)
    data = payload.model_dump(exclude_unset=True)

    channel_changed = "channel" in data and data["channel"] != row.channel
    explicit_manifest = bool(data.get("manifest_url"))

    for key, value in data.items():
        setattr(row, key, value)

    if channel_changed:
        # Follow the channel's branch unless the caller pinned a manifest URL.
        if not explicit_manifest and row.repo_url:
            derived = split_repo_url(row.repo_url)
            if derived is not None:
                host, owner, repo = derived
                row.kind = GIT_HOSTS[host]
                row.manifest_url = default_manifest_url(row.kind, owner, repo, row.channel)
        # Force the next refresh to download the new channel's bundle.
        row.last_version = None

    session.add(row)
    session.commit()
    session.refresh(row)
    return PatchSourceRead.from_row(row)


@router.delete("/{source_id}", response_model=MessageResponse)
def delete_source(source_id: int, session: SessionDep) -> MessageResponse:
    row = _find_source(session, source_id)
    # Keep SQLite foreign_keys=ON happy: remove the cached bundles first.
    bundle_ids = [
        bundle.id
        for bundle in session.exec(select(PatchBundle).where(PatchBundle.source_id == source_id)).all()
    ]
    for bundle_id in bundle_ids:
        session.exec(delete(PatchCatalog).where(PatchCatalog.bundle_id == bundle_id))  # type: ignore[arg-type]
    session.exec(delete(PatchBundle).where(PatchBundle.source_id == source_id))  # type: ignore[arg-type]
    session.delete(row)
    session.commit()
    return MessageResponse(ok=True, message=f"patch source {source_id} deleted")


@router.post("/{source_id}/refresh", response_model=SourceRefreshResult)
def refresh_source(
    source_id: int,
    session: SessionDep,
    settings: SettingsDep,
) -> SourceRefreshResult:
    row = _find_source(session, source_id)
    result = call(
        ["app.services.sources.refresh_source", "app.services.sources.refresh"],
        session,
        row,
        settings,
    )
    checked_at = utcnow()
    row.last_checked_at = checked_at
    session.add(row)

    if not result.ok:
        session.commit()
        return SourceRefreshResult(
            source_id=source_id,
            status="unavailable" if not result.available else "error",
            service_available=result.available,
            message="source service is not implemented yet; refreshed_at recorded"
            if not result.available
            else "source refresh failed",
            checked_at=checked_at,
            detail=result.error,
        )

    payload = result.value if isinstance(result.value, dict) else {}
    version = payload.get("version") or payload.get("last_version")
    if version:
        row.last_version = str(version)
    catalog_count = payload.get("catalog_count") or payload.get("patches")
    if isinstance(catalog_count, list):
        catalog_count = len(catalog_count)
    session.commit()
    return SourceRefreshResult(
        source_id=source_id,
        status="ok",
        service_available=True,
        checked_at=checked_at,
        version=str(version) if version else None,
        catalog_count=int(catalog_count) if isinstance(catalog_count, int) else None,
        message=payload.get("message"),
    )
