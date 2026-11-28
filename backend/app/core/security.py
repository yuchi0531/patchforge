"""Filesystem/secrets helpers and HTTP hardening headers.

**Authentication was removed by product decision**: this server is LAN-only and
unauthenticated (no login, no session cookie, no CSRF token, no role checks).
Trust is delegated to the network boundary and TLS.  Key material is still
protected on disk, which is what this module guarantees:

* private files (keystores, ``fdroid/config.yml``, generated ``options.json``)
  are written with ``0600`` and replaced atomically,
* ``data/`` and its sensitive subdirectories are ``0700``,
* responses get baseline hardening headers (``nosniff``, ``X-Frame-Options``,
  ``Referrer-Policy``) so a browser on the LAN cannot be used as a trampoline.
"""

from __future__ import annotations

import os
from pathlib import Path

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.types import ASGIApp

SECRET_FILE_MODE = 0o600
PRIVATE_DIR_MODE = 0o700


# ---------------------------------------------------------------- file modes
def chmod_private(path: str | Path, mode: int = SECRET_FILE_MODE) -> None:
    """Restrict a file/dir to ``mode`` (best effort; logs nothing sensitive)."""
    try:
        os.chmod(path, mode)
    except OSError:  # pragma: no cover - exotic filesystems
        pass


def write_private_file(path: str | Path, data: str | bytes, mode: int = SECRET_FILE_MODE) -> Path:
    """Atomically write a private file (0600 by default)."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".tmp")
    if isinstance(data, bytes):
        tmp.write_bytes(data)
    else:
        tmp.write_text(data, encoding="utf-8")
    chmod_private(tmp, mode)
    tmp.replace(target)
    chmod_private(target, mode)
    return target


def is_private_mode(path: str | Path, *, max_mode: int = SECRET_FILE_MODE) -> bool:
    """True when ``path`` is not group/other readable."""
    try:
        mode = Path(path).stat().st_mode & 0o777
    except OSError:
        return False
    return mode & 0o077 <= (max_mode & 0o077) and not (mode & 0o004)


def ensure_private_dir(path: str | Path, mode: int = PRIVATE_DIR_MODE) -> Path:
    target = Path(path)
    target.mkdir(parents=True, exist_ok=True)
    chmod_private(target, mode)
    return target


# ---------------------------------------------------------------- headers
class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Baseline browser hardening for the unauthenticated LAN deployment."""

    def __init__(self, app: ASGIApp) -> None:
        super().__init__(app)

    async def dispatch(self, request, call_next):  # noqa: ANN001, ANN201
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        return response
