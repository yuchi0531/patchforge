"""Filesystem layout and external-binary resolution for the service layer.

The API process and the worker share one data directory (SPEC §9).  Everything
here is derived from the environment so that tests can point ``PATCHBAY_DATA_DIR``
at a ``tmp_path`` without importing the API settings module (which is owned by a
different part of the code base).
"""

from __future__ import annotations

import functools
import glob
import os
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

DATA_DIR_ENV = "PATCHBAY_DATA_DIR"
LEGACY_DATA_DIR_ENV = "MORPHE_SERVER_DATA_DIR"
ALIAS_DATA_DIR_ENV = "MORPHE_DATA_DIR"
def _env_first(*names: str) -> str | None:
    """First non-empty environment value among aliases (PATCHBAY/PATCHFORGE/MORPHE)."""
    for name in names:
        value = os.environ.get(name)
        if value:
            return value
    return None


CLI_JAR_ENV = "PATCHBAY_MORPHE_CLI_JAR"
FDROID_BIN_ENV = "PATCHBAY_FDROID_BIN"
APKSIGNER_ENV = "PATCHBAY_APKSIGNER"
JAVA_ENV = "PATCHBAY_JAVA"
JUSTAPK_BIN_ENV = "PATCHBAY_JUSTAPK_BIN"

_PROJECT_ROOT = Path(__file__).resolve().parents[3]


def default_data_dir() -> Path:
    """Return the configured data directory (``<project>/data`` by default)."""
    raw = _env_first(
        DATA_DIR_ENV,
        "PATCHFORGE_DATA_DIR",
        ALIAS_DATA_DIR_ENV,
        LEGACY_DATA_DIR_ENV,
    )
    if raw:
        return Path(raw).expanduser()
    return _PROJECT_ROOT / "data"


@dataclass(frozen=True)
class Paths:
    """All mutable paths used by the services.

    ``data`` mirrors SPEC §9::

        data/app.db
        data/originals/<pkg>/<versionCode>.<ext>
        data/bundles/<source>/<version>.mpp
        data/builds/<id>/{in,out,scratch,result.json,log.txt}
        data/fdroid/{config.yml,metadata/,repo/,keys/}
    """

    data: Path

    @property
    def db_path(self) -> Path:
        return self.data / "app.db"

    @property
    def originals(self) -> Path:
        return self.data / "originals"

    @property
    def bundles(self) -> Path:
        return self.data / "bundles"

    @property
    def builds(self) -> Path:
        return self.data / "builds"

    @property
    def profiles(self) -> Path:
        """Directory for generated ``options.json`` files (bundle arrays)."""
        return self.data / "profiles"

    @property
    def fdroid(self) -> Path:
        return self.data / "fdroid"

    @property
    def repo(self) -> Path:
        return self.fdroid / "repo"

    @property
    def metadata(self) -> Path:
        return self.fdroid / "metadata"

    @property
    def keys(self) -> Path:
        return self.data / "keys"

    @property
    def morphe_data_dir(self) -> Path:
        """Value exported as ``MORPHE_DATA_DIR`` for the Morphe CLI (SPEC §6)."""
        return self.data / "morphe-data"

    @property
    def heartbeat_path(self) -> Path:
        return self.data / "worker-heartbeat.json"

    def build_dir(self, build_id: int) -> Path:
        return self.builds / str(build_id)

    def ensure(self) -> "Paths":
        for directory in (
            self.data,
            self.originals,
            self.bundles,
            self.builds,
            self.profiles,
            self.fdroid,
            self.repo,
            self.metadata,
            self.keys,
            self.morphe_data_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)
        return self


def default_paths() -> Paths:
    return Paths(data=default_data_dir())


def ensure_paths(paths: Paths | None = None) -> Paths:
    resolved = paths or default_paths()
    resolved.ensure()
    return resolved


def _first_existing(*candidates: str) -> str | None:
    interpreter_dir = Path(sys.executable).resolve().parent
    for candidate in candidates:
        if not candidate:
            continue
        if os.path.sep in candidate or candidate.startswith("."):
            if Path(candidate).is_file():
                return str(Path(candidate).resolve())
            continue
        found = shutil.which(candidate)
        if found:
            return found
        # Tools installed in the running venv are not necessarily on PATH.
        sibling = interpreter_dir / candidate
        if sibling.is_file() and os.access(sibling, os.X_OK):
            return str(sibling)
    return None


def resolve_cli_jar(explicit: str | Path | None = None) -> Path:
    """Locate the Morphe CLI jar (``bin/morphe-desktop-*-all.jar``)."""
    if explicit:
        candidate = Path(explicit).expanduser()
        if not candidate.is_file():
            raise FileNotFoundError(f"Morphe CLI jar not found: {candidate}")
        return candidate
    env_value = _env_first(
        CLI_JAR_ENV,
        "PATCHFORGE_MORPHE_CLI_JAR",
        "PATCHFORGE_CLI_JAR",
        "MORPHE_CLI_JAR",
    )
    if env_value:
        candidate = Path(env_value).expanduser()
        if not candidate.is_file():
            raise FileNotFoundError(f"{CLI_JAR_ENV} does not point at a jar: {candidate}")
        return candidate
    configured = core_settings()
    configured_jar = getattr(configured, "cli_jar", None) if configured is not None else None
    if configured_jar:
        candidate = Path(configured_jar).expanduser()
        if candidate.is_file():
            return candidate
    patterns = [
        str(_PROJECT_ROOT / "bin" / "morphe-desktop-*-all.jar"),
        str(_PROJECT_ROOT / "bin" / "morphe*.jar"),
        str(default_data_dir() / "bin" / "morphe*.jar"),
    ]
    matches: list[str] = []
    for pattern in patterns:
        matches.extend(glob.glob(pattern))
    if not matches:
        # ``bin/morphe.jar`` is accepted as a stable, non-versioned name.
        fallback = _PROJECT_ROOT / "bin" / "morphe.jar"
        if fallback.is_file():
            return fallback
        raise FileNotFoundError(
            "Morphe CLI jar not found. Put morphe-desktop-*-all.jar in bin/ "
            f"or set {CLI_JAR_ENV}."
        )
    newest = max(matches, key=lambda p: Path(p).stat().st_mtime)
    return Path(newest).resolve()


def resolve_java(explicit: str | None = None) -> str:
    configured = getattr(core_settings(), "java_bin", None)
    value = explicit or _env_first(JAVA_ENV, "PATCHFORGE_JAVA", "MORPHE_JAVA") or configured or "java"
    found = _first_existing(value)
    if not found:
        raise FileNotFoundError(
            "Java 21+ is required for the Morphe CLI; 'java' was not found on PATH."
        )
    return found


def resolve_fdroid(explicit: str | None = None) -> str:
    configured = getattr(core_settings(), "fdroid_bin", None)
    value = (
        explicit
        or _env_first(FDROID_BIN_ENV, "PATCHFORGE_FDROID_BIN", "FDROID_BIN")
        or configured
        or "fdroid"
    )
    found = _first_existing(value)
    if not found:
        raise FileNotFoundError(
            "fdroidserver binary not found. Install it in the backend venv "
            f"(``pip install fdroidserver``) or set {FDROID_BIN_ENV}."
        )
    return found


def resolve_apksigner(explicit: str | None = None) -> str | None:
    configured = getattr(core_settings(), "apksigner_bin", None)
    value = (
        explicit
        or _env_first(APKSIGNER_ENV, "PATCHFORGE_APKSIGNER", "APKSIGNER_BIN")
        or configured
        or "apksigner"
    )
    found = _first_existing(value)
    if found:
        return found
    sdk_root = os.environ.get("ANDROID_HOME") or os.environ.get("ANDROID_SDK_ROOT")
    if sdk_root:
        patterns = sorted(
            glob.glob(str(Path(sdk_root) / "build-tools" / "*" / "apksigner")),
            reverse=True,
        )
        for pattern in patterns:
            if Path(pattern).is_file():
                return pattern
    return None


def resolve_justapk(explicit: str | None = None) -> str:
    configured = getattr(core_settings(), "justapk_bin", None)
    value = (
        explicit
        or _env_first(JUSTAPK_BIN_ENV, "PATCHFORGE_JUSTAPK_BIN", "JUSTAPK_BIN")
        or configured
        or "justapk"
    )
    found = _first_existing(value)
    if not found:
        raise FileNotFoundError(
            "justapk CLI not found. Install it (``pip install justapk``) or set "
            f"{JUSTAPK_BIN_ENV}."
        )
    return found


@functools.lru_cache(maxsize=1)
def core_settings() -> object | None:
    """``app.core.config.Settings`` if the API package is importable (cached)."""
    try:
        from app.core.config import get_settings

        return get_settings()
    except Exception:  # pragma: no cover - standalone service mode
        return None


def paths_from_settings(settings: object | None) -> Paths:
    """Build :class:`Paths` from ``app.core.config.Settings`` when available.

    The API layer passes its settings object into service helpers through the
    bridge, so this adapter keeps the service layer free of an import cycle.
    ``settings=None`` falls back to the process environment and then to the
    API settings singleton (so ``.env``-only configuration is honoured).
    """
    resolved = settings if settings is not None else core_settings()
    data = getattr(resolved, "data_dir", None) if resolved is not None else None
    if data is None:
        return default_paths()
    return Paths(data=Path(data).expanduser())


def cli_jar_from_settings(settings: object | None) -> Path | None:
    if settings is None:
        return None
    value = getattr(settings, "cli_jar", None)
    if not value:
        return None
    candidate = Path(value).expanduser()
    return candidate if candidate.is_file() else None


def env_from_settings(settings: object | None, *, extra: Mapping[str, str] | None = None) -> dict[str, str]:
    """Environment for CLI subprocesses derived from settings."""
    if settings is None:
        settings = core_settings()
    env: dict[str, str] = {
        "MORPHE_DATA_DIR": str(paths_from_settings(settings).morphe_data_dir),
    }
    pairs = (
        ("java_bin", "PATCHBAY_JAVA"),
        ("justapk_bin", "PATCHBAY_JUSTAPK_BIN"),
        ("fdroid_bin", "PATCHBAY_FDROID_BIN"),
        ("apksigner_bin", "PATCHBAY_APKSIGNER"),
        ("gpg_bin", "PATCHBAY_GPG"),
    )
    for attribute, variable in pairs:
        value = getattr(settings, attribute, None) if settings is not None else None
        if value:
            env[variable] = str(value)
    if extra:
        env.update({key: str(value) for key, value in extra.items() if value is not None})
    return env


def apksigner_from_settings(settings: object | None) -> str | None:
    value = getattr(settings, "apksigner_bin", None) if settings is not None else None
    return str(value) if value else None
