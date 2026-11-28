"""Static F-Droid repository serving (SPEC §2.4, §10).

Hard requirements baked into this handler:

* **no SPA fallback** — a missing file is a 404, never ``index.html`` (F-Droid
  clients would grab HTML and fail signature verification),
* ``HEAD`` returns the same validators as ``GET`` with no body,
* ``Range`` requests return ``206`` + ``Content-Range`` (APKs are large),
* ``ETag`` / ``Last-Modified`` / ``If-None-Match`` / ``If-Modified-Since``
  give ``304``s,
* indexes are cached short, APKs and icons immutable (APK before index order),
* the path is confined to ``data/fdroid/repo`` (no traversal, no directory
  listing, no dotfiles).
"""

from __future__ import annotations

import mimetypes
import re
from email.utils import formatdate, parsedate_to_datetime
from pathlib import Path

from fastapi import APIRouter, Request, Response
from starlette.responses import StreamingResponse

from app.api.deps import SettingsDep

router = APIRouter(tags=["repo-static"])

CHUNK_SIZE = 64 * 1024
RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")

MIME_OVERRIDES = {
    ".apk": "application/vnd.android.package-archive",
    ".jar": "application/java-archive",
    ".json": "application/json",
    ".xml": "application/xml",
    ".yml": "text/yaml",
    ".yaml": "text/yaml",
    ".txt": "text/plain; charset=utf-8",
    ".asc": "application/pgp-signature",
    ".sig": "application/pgp-signature",
    ".png": "image/png",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".ico": "image/x-icon",
    ".gz": "application/gzip",
}

INDEX_NAMES = {
    "index-v1.json",
    "index-v2.json",
    "index-v1.jar",
    "index-v2.jar",
    "index.xml",
    "index.jar",
    "entry.json",
    "entry.jar",
    "categories.json",
}


def content_type_for(path: Path) -> str:
    override = MIME_OVERRIDES.get(path.suffix.lower())
    if override:
        return override
    guessed, _ = mimetypes.guess_type(path.name)
    return guessed or "application/octet-stream"


def cache_control_for(path: Path) -> str:
    name = path.name
    lower = name.lower()
    if lower.endswith(".apk"):
        return "public, max-age=31536000, immutable"
    if lower.endswith((".png", ".webp", ".gif", ".ico")):
        return "public, max-age=31536000, immutable"
    if name in INDEX_NAMES or lower.endswith(".diff"):
        return "public, max-age=60, must-revalidate"
    if lower.endswith((".json", ".jar", ".xml")) and (
        "index" in lower or "entry" in lower
    ):
        return "public, max-age=60, must-revalidate"
    return "public, max-age=300"


def build_validators(path: Path) -> tuple[str, str, int]:
    stat = path.stat()
    etag = f'"{stat.st_size:x}-{int(stat.st_mtime_ns):x}"'
    last_modified = formatdate(stat.st_mtime, usegmt=True)
    return etag, last_modified, stat.st_size


def etag_matches(if_none_match: str | None, etag: str) -> bool:
    if not if_none_match:
        return False
    for candidate in if_none_match.split(","):
        token = candidate.strip()
        if token == "*":
            return True
        if token == etag or token.removeprefix("W/") == etag:
            return True
    return False


def not_modified_since(if_modified_since: str | None, path: Path) -> bool:
    if not if_modified_since:
        return False
    try:
        since = parsedate_to_datetime(if_modified_since)
    except (TypeError, ValueError):
        return False
    if since is None:
        return False
    mtime = path.stat().st_mtime
    return int(mtime) <= int(since.timestamp())


def parse_range(header: str | None, size: int) -> tuple[int, int] | None:
    """Return ``(start, length)`` or ``None`` when the range is unusable."""
    if not header:
        return None
    header = header.strip()
    match = RANGE_RE.match(header)
    if not match:
        return None
    start_raw, end_raw = match.group(1), match.group(2)
    if not start_raw and not end_raw:
        return None
    if start_raw:
        start = int(start_raw)
        end = int(end_raw) if end_raw else size - 1
        if start >= size or start > end:
            return None
        end = min(end, size - 1)
        return start, end - start + 1
    # suffix range: bytes=-N
    suffix = int(end_raw)
    if suffix <= 0:
        return None
    start = max(0, size - suffix)
    return start, size - start


def _iter_file(path: Path, start: int, length: int):
    with path.open("rb") as handle:
        handle.seek(start)
        remaining = length
        while remaining > 0:
            chunk = handle.read(min(CHUNK_SIZE, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
            yield chunk


def _base_headers(path: Path, etag: str, last_modified: str, size: int) -> dict[str, str]:
    return {
        "ETag": etag,
        "Last-Modified": last_modified,
        "Accept-Ranges": "bytes",
        "Content-Type": content_type_for(path),
        "Cache-Control": cache_control_for(path),
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Content-Length": str(size),
    }


def _not_found(reason: str) -> Response:
    return Response(
        status_code=404,
        content=reason,
        media_type="text/plain",
        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
    )


def resolve_target(repo_root: Path, relative: str) -> Path | None:
    """Confine the request to the repo directory (no traversal / dotfiles)."""
    if not relative or relative.endswith("/"):
        return None
    if any(part.startswith(".") for part in Path(relative).parts):
        return None
    target = (repo_root / relative).resolve()
    root = repo_root.resolve()
    if not target.is_relative_to(root):
        return None
    if target == root or not target.is_file():
        return None
    return target


def serve_repo_file(relative: str, request: Request, settings) -> Response:  # noqa: ANN001
    repo_root = settings.repo_dir
    if not repo_root.is_dir():
        return _not_found("repository is not initialized")
    target = resolve_target(repo_root, relative)
    if target is None:
        return _not_found("not found")

    etag, last_modified, size = build_validators(target)
    headers = _base_headers(target, etag, last_modified, size)

    if etag_matches(request.headers.get("if-none-match"), etag) or not_modified_since(
        request.headers.get("if-modified-since"), target
    ):
        return Response(
            status_code=304,
            headers={
                "ETag": etag,
                "Last-Modified": last_modified,
                "Cache-Control": headers["Cache-Control"],
                "Accept-Ranges": "bytes",
            },
        )

    if request.method == "HEAD":
        return Response(status_code=200, headers=headers)

    range_header = request.headers.get("range")
    if range_header:
        parsed = parse_range(range_header, size)
        if parsed is None:
            return Response(
                status_code=416,
                headers={
                    **headers,
                    "Content-Range": f"bytes */{size}",
                    "Content-Length": "0",
                },
            )
        start, length = parsed
        headers["Content-Length"] = str(length)
        headers["Content-Range"] = f"bytes {start}-{start + length - 1}/{size}"
        return StreamingResponse(
            _iter_file(target, start, length),
            status_code=206,
            headers=headers,
            media_type=headers["Content-Type"],
        )

    return StreamingResponse(
        _iter_file(target, 0, size),
        status_code=200,
        headers=headers,
        media_type=headers["Content-Type"],
    )


@router.get("/repo")
@router.head("/repo")
def repo_root(request: Request, settings: SettingsDep) -> Response:
    return _not_found("repository root is not listable; request a specific file")


@router.get("/repo/{path:path}")
@router.head("/repo/{path:path}")
def repo_file(path: str, request: Request, settings: SettingsDep) -> Response:
    return serve_repo_file(path, request, settings)
