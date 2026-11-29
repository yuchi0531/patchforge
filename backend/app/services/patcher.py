"""Morphe CLI invocation: ``options-create`` and ``patch`` (SPEC §2.3, §6).

Hard rules enforced here (never overridable by callers):

* ``-p`` is repeated once per bundle; patches are selected **only** through
  ``--options-file``.  ``-e/--enable``, ``-d/--disable``, ``-O``, ``--exclusive``,
  ``--ei``/``--di`` are rejected before the process is spawned, because CLI
  flags override the options file (SPEC §6).
* signing is always the fixed server keystore; ``--unsigned`` is rejected.
* ``--continue-on-error -r result.json -o out.apk`` and
  ``--temporary-files-path`` are always present.
* ``MORPHE_DATA_DIR`` is exported so the CLI keeps its cache inside our data
  directory instead of next to the jar (SPEC §6).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import signal
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from .paths import (
    Paths,
    core_settings,
    paths_from_settings,
    resolve_apksigner,
    resolve_cli_jar,
    resolve_java,
)
from .proc import ProcessResult, run_process

logger = logging.getLogger("patchforge.patcher")

# ``--keystore-<storepass>`` / ``--keystore-entry-<keypass>`` in SPEC §6 map to
# the CLI's password flags.  They are kept configurable because the exact flag
# spelling follows the CLI build, but callers must never drop them silently.
def _env_first(*names: str) -> str | None:
    for name in names:
        value = os.environ.get(name)
        if value:
            return value
    return None


KEYSTORE_STOREPASS_FLAG = _env_first(
    "PATCHBAY_KEYSTORE_STOREPASS_FLAG", "PATCHFORGE_KEYSTORE_STOREPASS_FLAG"
) or "--keystore-storepass"
KEYSTORE_KEYPASS_FLAG = _env_first(
    "PATCHBAY_KEYSTORE_KEYPASS_FLAG", "PATCHFORGE_KEYSTORE_KEYPASS_FLAG"
) or "--keystore-entry-keypass"

# Flags that would bypass the options file or the fixed signing key.
FORBIDDEN_PATCH_FLAGS = frozenset(
    {
        "-e",
        "--enable",
        "-d",
        "--disable",
        "-O",
        "--exclusive",
        "--ei",
        "--enable-index",
        "--di",
        "--disable-index",
        "--unsigned",
    }
)


DEFAULT_PATCH_TIMEOUT = 1800.0
DEFAULT_OPTIONS_TIMEOUT = 300.0


class PatchError(RuntimeError):
    """Patching failed."""


class ArgumentRuleError(PatchError):
    """The generated argument vector violates SPEC §6."""


APP_KEYSTORE_PASS_SUFFIX = ".pass"
DEFAULT_APP_KEYSTORE_DNAME = "CN=PatchForge, OU=LAN, O=PatchForge"


def app_keystore_pass_path(keystore_path: str | Path) -> Path:
    target = Path(keystore_path)
    return target.with_name(target.name + APP_KEYSTORE_PASS_SUFFIX)


def _read_keystore_pass_file(path: Path) -> str | None:
    try:
        value = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return value or None


def _write_keystore_pass_file(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    path.write_text(value + "\n", encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _settings_keystore_pass() -> str | None:
    settings = core_settings()
    value = getattr(settings, "keystore_pass", None) if settings is not None else None
    if value is None:
        return None
    getter = getattr(value, "get_secret_value", None)
    if callable(getter):
        value = getter()
    text = str(value).strip()
    return text or None


def _keytool_bin() -> str | None:
    import shutil

    settings = core_settings()
    candidates = [
        _env_first("PATCHBAY_KEYTOOL_BIN", "PATCHFORGE_KEYTOOL_BIN"),
        getattr(settings, "keytool_bin", None) if settings is not None else None,
        "keytool",
    ]
    for candidate in candidates:
        if not candidate:
            continue
        if os.path.sep in str(candidate) or str(candidate).startswith("."):
            if Path(str(candidate)).is_file():
                return str(Path(str(candidate)).resolve())
            continue
        found = shutil.which(str(candidate))
        if found:
            return found
        sibling = Path(sys.executable).resolve().parent / str(candidate)
        if sibling.is_file() and os.access(sibling, os.X_OK):
            return str(sibling)
    return None


def _secret_from_settings(settings: object | None, names: Sequence[str]) -> str | None:
    if settings is None:
        return None
    for name in names:
        value = getattr(settings, name, None)
        if value is None:
            continue
        getter = getattr(value, "get_secret_value", None)
        if callable(getter):
            value = getter()
        text = str(value).strip()
        if text:
            return text
    return None


def ensure_app_keystore(
    keystore_path: str | Path | object,
    *,
    alias: str = "patchforge",
    storepass: str | None = None,
    keypass: str | None = None,
    dname: str = DEFAULT_APP_KEYSTORE_DNAME,
) -> "KeystoreConfig":
    """Create the fixed signing keystore on first use (SPEC §2.1/§6).

    ``keystore_path`` may be a path *or* an ``app.core.config.Settings``-like
    object (``keystore_path`` / ``keystore_alias``|``key_alias`` /
    ``keystore_pass`` / ``key_dname``), so ``app/main.py`` can call
    ``ensure_app_keystore(settings)`` directly.

    Password resolution order: explicit argument -> environment -> passed
    Settings -> global Settings -> ``<keystore>.pass`` -> newly generated and
    persisted.  PKCS12 keystores cannot hold a key password different from the
    store password, so ``keypass`` is always normalised to ``storepass``.
    """
    settings_obj: object | None = None
    if isinstance(keystore_path, (str, os.PathLike)):
        target = Path(keystore_path).expanduser()
    else:
        settings_obj = keystore_path
        raw_path = getattr(settings_obj, "keystore_path", None)
        if not raw_path:
            data_dir = getattr(settings_obj, "data_dir", None)
            if data_dir:
                raw_path = Path(data_dir) / "keys" / "app.keystore"
        if not raw_path:
            raise PatchError(
                "cannot determine the app keystore path from the provided settings"
            )
        target = Path(raw_path).expanduser()
        configured_alias = getattr(settings_obj, "keystore_alias", None) or getattr(
            settings_obj, "key_alias", None
        )
        if alias == "patchforge" and configured_alias:
            alias = str(configured_alias)
        configured_dname = getattr(settings_obj, "keystore_dname", None) or getattr(
            settings_obj, "key_dname", None
        )
        if dname == DEFAULT_APP_KEYSTORE_DNAME and configured_dname:
            dname = str(configured_dname)

    pass_path = app_keystore_pass_path(target)
    exists = target.is_file() and target.stat().st_size > 0
    settings_store = _secret_from_settings(
        settings_obj, ("keystore_pass", "keystore_storepass")
    )

    store = (
        storepass
        or _env_first(
            "PATCHBAY_KEYSTORE_STOREPASS",
            "PATCHFORGE_KEYSTORE_STOREPASS",
            "MORPHE_KEYSTORE_STORE_PASSWORD",
            "PATCHBAY_KEYSTORE_PASS",
        )
        or settings_store
        or _settings_keystore_pass()
        or _read_keystore_pass_file(pass_path)
    )
    if not store:
        if exists:
            raise PatchError(
                f"existing signing keystore has no password source: {target} "
                f"(set PATCHBAY_KEYSTORE_STOREPASS or restore {pass_path})"
            )
        store = secrets.token_urlsafe(24)
        try:
            _write_keystore_pass_file(pass_path, store)
        except OSError as exc:
            raise PatchError(
                f"cannot persist the generated keystore password to {pass_path}: {exc}"
            ) from exc
    if keypass and keypass != store:
        logger.warning(
            "PKCS12 app keystore requires keypass == keystorepass; ignoring a differing key password"
        )

    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(target.parent, 0o700)
    except OSError:
        pass

    if not exists:
        keytool = _keytool_bin()
        if not keytool:
            raise PatchError(
                "keytool not found; a JDK is required to create "
                f"{target} on first start"
            )
        cmd = [
            keytool,
            "-genkeypair",
            "-keystore",
            str(target),
            "-storetype",
            "PKCS12",
            "-alias",
            str(alias),
            "-keyalg",
            "RSA",
            "-keysize",
            "2048",
            "-validity",
            "10000",
            "-storepass",
            store,
            "-keypass",
            store,
            "-dname",
            str(dname),
        ]
        try:
            completed = subprocess.run(
                cmd, capture_output=True, text=True, timeout=120
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise PatchError(f"keytool could not create {target}: {exc}") from exc
        if completed.returncode != 0:
            raise PatchError(
                "keytool failed to create the app keystore: "
                + ((completed.stderr or completed.stdout or "").strip()[:1500])
            )
        try:
            os.chmod(target, 0o600)
        except OSError:
            pass

    if not target.is_file() or target.stat().st_size == 0:
        raise PatchError(f"signing keystore was not created: {target}")
    return KeystoreConfig(path=target, storepass=store, alias=str(alias), keypass=store)


@dataclass(frozen=True)
class KeystoreConfig:
    path: Path
    storepass: str
    alias: str
    keypass: str

    @classmethod
    def from_env(
        cls,
        *,
        paths: Paths | None = None,
        path: str | Path | None = None,
        storepass: str | None = None,
        alias: str | None = None,
        keypass: str | None = None,
    ) -> "KeystoreConfig":
        resolved_path = path or _env_first(
            "PATCHBAY_KEYSTORE_PATH",
            "PATCHFORGE_KEYSTORE_PATH",
            "MORPHE_KEYSTORE_PATH",
        )
        if resolved_path is None and paths is not None:
            candidate = paths.keys / "app.keystore"
            resolved_path = str(candidate) if candidate.is_file() else None
        if not resolved_path:
            raise PatchError(
                "signing keystore is not configured (set PATCHBAY_KEYSTORE_PATH or "
                "place data/keys/app.keystore)"
            )
        keystore_path = Path(resolved_path).expanduser()
        if not keystore_path.is_file():
            raise PatchError(f"signing keystore not found: {keystore_path}")
        store = storepass or _env_first(
            "PATCHBAY_KEYSTORE_STOREPASS",
            "PATCHFORGE_KEYSTORE_STOREPASS",
            "MORPHE_KEYSTORE_STORE_PASSWORD",
            "PATCHBAY_KEYSTORE_PASS",
        ) or _read_keystore_pass_file(app_keystore_pass_path(keystore_path))
        key = keypass or _env_first(
            "PATCHBAY_KEYSTORE_KEYPASS",
            "PATCHFORGE_KEYSTORE_KEYPASS",
            "MORPHE_KEYSTORE_KEY_PASSWORD",
            "PATCHBAY_KEY_PASS",
        ) or store
        alias_value = (
            alias
            or _env_first("PATCHBAY_KEYSTORE_ALIAS", "PATCHFORGE_KEYSTORE_ALIAS")
            or "patchforge"
        )
        if key and store and key != store:
            logger.warning(
                "PKCS12 app keystore requires keypass == keystorepass; ignoring a differing key password"
            )
            key = store
        if not store:
            raise PatchError("keystore store password is not configured (PATCHBAY_KEYSTORE_STOREPASS)")
        return cls(path=keystore_path, storepass=store, alias=alias_value, keypass=key)

    @classmethod
    def from_settings(cls, settings: object, *, paths: Paths | None = None) -> "KeystoreConfig":
        """Build a config from ``app.core.config.Settings`` (used by the worker)."""
        raw_path = getattr(settings, "keystore_path", None) if settings is not None else None
        if not raw_path and paths is not None:
            candidate = paths.keys / "app.keystore"
            raw_path = candidate if candidate.is_file() else None
        if not raw_path:
            raise PatchError(
                "signing keystore is not configured (settings.keystore_path / "
                "data/keys/app.keystore)"
            )
        keystore_path = Path(raw_path).expanduser()
        if not keystore_path.is_file():
            raise PatchError(f"signing keystore not found: {keystore_path}")

        def secret(name: str, env_name: str) -> str | None:
            value = getattr(settings, name, None) if settings is not None else None
            if value is None:
                return os.environ.get(env_name)
            getter = getattr(value, "get_secret_value", None)
            if callable(getter):
                value = getter()
            text = str(value)
            return text or _env_first(
                env_name,
                env_name.replace("PATCHBAY_", "PATCHFORGE_"),
                env_name.replace("PATCHBAY_KEYSTORE_", "MORPHE_KEYSTORE_"),
            )

        store = secret("keystore_pass", "PATCHBAY_KEYSTORE_STOREPASS")
        if not store:
            store = _read_keystore_pass_file(app_keystore_pass_path(keystore_path))
        key = secret("key_pass", "PATCHBAY_KEYSTORE_KEYPASS") or store
        if key and store and key != store:
            logger.warning(
                "PKCS12 app keystore requires keypass == keystorepass; ignoring a differing key password"
            )
            key = store
        alias_value = (
            getattr(settings, "keystore_alias", None)
            or getattr(settings, "key_alias", None)
            or _env_first("PATCHBAY_KEYSTORE_ALIAS", "PATCHFORGE_KEYSTORE_ALIAS")
            or "server"
        )
        if not store:
            raise PatchError(
                "keystore store password is not configured "
                "(settings.keystore_pass / PATCHBAY_KEYSTORE_STOREPASS)"
            )
        if not key:
            raise PatchError(
                "keystore key password is not configured "
                "(settings.key_pass / PATCHBAY_KEYSTORE_KEYPASS)"
            )
        return cls(path=keystore_path, storepass=store, alias=str(alias_value), keypass=key)


# ---------------------------------------------------------------------------
# Argument construction
# ---------------------------------------------------------------------------
def validate_patch_args(args: Sequence[str]) -> None:
    """Reject forbidden flags (SPEC §6) before spawning the CLI."""
    offending = [token for token in args if token in FORBIDDEN_PATCH_FLAGS]
    if offending:
        raise ArgumentRuleError(
            "refusing to run patcher with flags that override the options file: "
            + ", ".join(sorted(set(offending)))
        )


def _options_entries(mpp_paths: Sequence[str | Path]) -> list[str]:
    entries: list[str] = []
    for mpp in mpp_paths:
        entries.extend(["--patches", str(mpp)])
    return entries


def build_patch_args(
    *,
    cli_jar: str | Path,
    mpp_paths: Sequence[str | Path],
    options_path: str | Path,
    input_path: str | Path,
    output_path: str | Path,
    result_path: str | Path,
    keystore: KeystoreConfig,
    scratch_dir: str | Path | None = None,
    force: bool = False,
    java: str = "java",
    jvm_args: Sequence[str] = (),
) -> list[str]:
    """Build the ``patch`` command exactly as SPEC §6 prescribes.

    Multiple bundles are passed with one ``-p`` each; patch selection lives
    solely in ``--options-file``.
    """
    if not mpp_paths:
        raise ValueError("at least one patch bundle (-p) is required")
    if not Path(options_path).is_file():
        raise PatchError(f"options file not found: {options_path}")
    if not Path(input_path).is_file():
        raise PatchError(f"input APK not found: {input_path}")
    if not keystore.path.is_file():
        raise PatchError(f"signing keystore not found: {keystore.path}")

    args: list[str] = [java, *jvm_args, "-jar", str(cli_jar), "patch"]
    for mpp in mpp_paths:
        args.extend(["-p", str(mpp)])
    args.extend(["--options-file", str(options_path)])
    args.extend(
        [
            "--keystore",
            str(keystore.path),
            KEYSTORE_STOREPASS_FLAG,
            keystore.storepass,
            "--keystore-entry-alias",
            keystore.alias,
            KEYSTORE_KEYPASS_FLAG,
            keystore.keypass,
        ]
    )
    scratch = Path(scratch_dir) if scratch_dir is not None else Path(result_path).parent / "scratch"
    args.extend(["--temporary-files-path", str(scratch)])
    if force:
        args.append("--force")
    args.extend(
        [
            "--continue-on-error",
            "-r",
            str(result_path),
            "-o",
            str(output_path),
            str(input_path),
        ]
    )
    validate_patch_args(args)
    return args


def build_options_create_args(
    *,
    cli_jar: str | Path,
    mpp_paths: Sequence[str | Path],
    options_path: str | Path,
    package_name: str,
    java: str = "java",
    jvm_args: Sequence[str] = (),
) -> list[str]:
    if not mpp_paths:
        raise ValueError("options-create requires at least one --patches bundle")
    args: list[str] = [java, *jvm_args, "-jar", str(cli_jar), "options-create"]
    for mpp in mpp_paths:
        args.append(f"--patches={mpp}")
    args.extend(["-o", str(options_path), "-f", package_name])
    return args


# ---------------------------------------------------------------------------
# Options file (bundle array) helpers
# ---------------------------------------------------------------------------
def load_options(path: str | Path) -> list[dict]:
    """Load an ``options-create`` file; tolerate legacy single-object files."""
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(payload, dict):
        return [payload]
    if not isinstance(payload, list):
        raise PatchError(f"{path} is not a bundle array: {type(payload).__name__}")
    return payload


def save_options(path: str | Path, payload: Sequence[dict]) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(list(payload), indent=2, ensure_ascii=False) + "\n"
    with tempfile.NamedTemporaryFile(
        "w", dir=str(target.parent), delete=False, encoding="utf-8", prefix=".options-"
    ) as handle:
        handle.write(data)
        tmp_name = handle.name
    os.replace(tmp_name, target)
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass
    return target


def prune_options_bundles(bundles: Sequence[dict], mpp_paths: Sequence[str | Path]) -> list[dict]:
    """Drop bundle entries whose ``meta.source`` is no longer an enabled ``-p``.

    ``options-create`` only merges the bundles it is given; a bundle removed
    from the profile must not linger in the options array.  When the CLI stores
    a path style we cannot match, the list is left untouched.
    """
    resolved = set()
    for path in mpp_paths:
        try:
            resolved.add(Path(path).resolve())
        except OSError:
            continue
    matched: list[dict] = []
    for bundle in bundles:
        source = None
        meta = bundle.get("meta") if isinstance(bundle, dict) else None
        if isinstance(meta, dict):
            source = meta.get("source")
        if not source:
            matched.append(bundle)
            continue
        try:
            if Path(str(source)).resolve() in resolved:
                matched.append(bundle)
        except OSError:
            matched.append(bundle)
    # If nothing matched, the CLI used a different path representation: keep
    # everything rather than silently deleting the user's selections.
    if bundles and not matched:
        return list(bundles)
    return matched


def file_sha256(path: str | Path) -> str | None:
    target = Path(path)
    if not target.is_file():
        return None
    digest = hashlib.sha256()
    with open(target, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


@dataclass
class OptionsFile:
    """Thin view over the bundle array; ``meta.source`` identifies the bundle."""

    bundles: list[dict] = field(default_factory=list)

    @classmethod
    def from_path(cls, path: str | Path) -> "OptionsFile":
        return cls(bundles=load_options(path))

    @property
    def sources(self) -> list[str]:
        return [str(bundle.get("meta", {}).get("source") or "") for bundle in self.bundles]

    def patches_for(self, source: str | None = None) -> dict[str, dict]:
        if source is None:
            merged: dict[str, dict] = {}
            for bundle in self.bundles:
                merged.update(dict(bundle.get("patches") or {}))
            return merged
        for bundle in self.bundles:
            if str(bundle.get("meta", {}).get("source") or "") == str(source):
                return dict(bundle.get("patches") or {})
        return {}

    def enabled_patch_names(self, source: str | None = None) -> list[str]:
        return [
            name for name, entry in self.patches_for(source).items() if bool(entry.get("enabled"))
        ]

    def set_enabled(self, patch_name: str, enabled: bool, *, source: str | None = None) -> bool:
        changed = False
        for bundle in self.bundles:
            if source is not None and str(bundle.get("meta", {}).get("source") or "") != str(source):
                continue
            entry = (bundle.get("patches") or {}).get(patch_name)
            if entry is None:
                continue
            if bool(entry.get("enabled")) != bool(enabled):
                entry["enabled"] = bool(enabled)
                changed = True
        return changed

    def patch_count(self) -> int:
        return sum(len(bundle.get("patches") or {}) for bundle in self.bundles)

    def to_dict(self) -> list[dict]:
        return self.bundles


@dataclass(frozen=True)
class OptionsMergeResult:
    options_path: str
    sources: list[str]
    patch_count: int
    before_sha256: str | None
    after_sha256: str | None
    created: bool
    changed: bool
    process: ProcessResult | None = None

    def to_dict(self) -> dict:
        return {
            "options_path": self.options_path,
            "sources": self.sources,
            "patch_count": self.patch_count,
            "before_sha256": self.before_sha256,
            "after_sha256": self.after_sha256,
            "created": self.created,
            "changed": self.changed,
        }


def _restore_options_file(path: Path, previous_bytes: bytes | None) -> None:
    """Do not leave a corrupted options.json after a failed merge."""
    try:
        if previous_bytes is None:
            path.unlink(missing_ok=True)
        else:
            path.write_bytes(previous_bytes)
    except OSError:
        pass


async def merge_options(
    *,
    cli_jar: str | Path,
    mpp_paths: Sequence[str | Path],
    options_path: str | Path,
    package_name: str,
    java: str | None = None,
    timeout: float = DEFAULT_OPTIONS_TIMEOUT,
    env: Mapping[str, str] | None = None,
    log_path: str | Path | None = None,
    morphe_data_dir: str | Path | None = None,
) -> OptionsMergeResult:
    """Run ``options-create`` (idempotent merge, SPEC §2.6 / §5-3).

    The CLI keeps ``enabled:false`` choices, drops removed patches and adds new
    patches with their ``patches-list.json`` default, so re-running it is the
    supported way to refresh a profile after a bundle update.
    """
    target = Path(options_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    before = file_sha256(target)
    created = before is None
    previous_bytes = target.read_bytes() if target.is_file() else None

    jar = Path(cli_jar)
    if not jar.is_file():
        raise FileNotFoundError(f"Morphe CLI jar not found: {jar}")
    java_bin = resolve_java(java)
    args = build_options_create_args(
        cli_jar=jar,
        mpp_paths=mpp_paths,
        options_path=target,
        package_name=package_name,
        java=java_bin,
    )
    run_env = dict(env or {})
    if morphe_data_dir is not None:
        run_env.setdefault("MORPHE_DATA_DIR", str(morphe_data_dir))
    if "MORPHE_DATA_DIR" not in run_env:
        from .paths import paths_from_settings

        run_env["MORPHE_DATA_DIR"] = str(paths_from_settings(None).morphe_data_dir)

    try:
        process = await run_process(args, timeout=timeout, env=run_env, log_path=log_path)
    except Exception:
        _restore_options_file(target, previous_bytes)
        raise
    if not process.ok:
        _restore_options_file(target, previous_bytes)
        raise PatchError(
            "options-create failed "
            f"(exit={process.returncode}, timeout={process.timed_out}): {process.tail(1500)}"
        )
    if not target.is_file():
        _restore_options_file(target, previous_bytes)
        raise PatchError(f"options-create did not write {target}: {process.tail(800)}")

    try:
        options = OptionsFile.from_path(target)
    except Exception as exc:
        _restore_options_file(target, previous_bytes)
        raise PatchError(f"options-create wrote an unreadable options file: {exc}") from exc
    if not options.bundles:
        _restore_options_file(target, previous_bytes)
        raise PatchError(f"options-create produced an empty bundle array: {target}")
    pruned = prune_options_bundles(options.bundles, mpp_paths)
    if len(pruned) != len(options.bundles):
        save_options(target, pruned)
        options = OptionsFile(bundles=pruned)
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass
    after = file_sha256(target)
    return OptionsMergeResult(
        options_path=str(target),
        sources=options.sources,
        patch_count=options.patch_count(),
        before_sha256=before,
        after_sha256=after,
        created=created,
        changed=before != after,
        process=process,
    )


# ---------------------------------------------------------------------------
# result.json
# ---------------------------------------------------------------------------
_NAME_KEYS = ("name", "patchName", "patch")


def _entry_name(entry: Any) -> str | None:
    if isinstance(entry, str):
        return entry
    if isinstance(entry, dict):
        for key in _NAME_KEYS:
            if entry.get(key):
                return str(entry[key])
    return None


def _as_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


@dataclass
class PatchResult:
    success: bool
    applied: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    package_version: str | None = None
    package_version_code: int | None = None
    errors: list[str] = field(default_factory=list)
    raw: dict = field(default_factory=dict)

    @property
    def failure_count(self) -> int:
        return len(self.failed) + len(self.errors)

    def to_dict(self) -> dict:
        return {
            "success": self.success,
            "applied": list(self.applied),
            "failed": list(self.failed),
            "skipped": list(self.skipped),
            "package_version": self.package_version,
            "package_version_code": self.package_version_code,
            "errors": list(self.errors),
        }


def parse_result_json(payload: Any) -> PatchResult:
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError as exc:
            raise PatchError(f"result.json is not JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise PatchError("result.json is not an object")

    applied: list[str] = []
    for key in ("appliedPatches", "applied_patches", "patches"):
        for entry in payload.get(key) or []:
            name = _entry_name(entry)
            if name:
                applied.append(name)

    failed: list[str] = []
    for key in ("failedPatches", "failed_patches"):
        for entry in payload.get(key) or []:
            name = _entry_name(entry)
            if name:
                failed.append(name)

    skipped: list[str] = []
    for entry in payload.get("skippedPatches") or payload.get("skipped_patches") or []:
        name = _entry_name(entry)
        if name:
            skipped.append(name)

    errors: list[str] = []
    for key in ("errors", "error"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            errors.append(value.strip())
        elif isinstance(value, list):
            for item in value:
                if isinstance(item, str) and item.strip():
                    errors.append(item.strip())
                elif isinstance(item, dict):
                    text = item.get("message") or item.get("error")
                    if text:
                        errors.append(str(text))

    success = payload.get("success")
    if success is None:
        success = not failed and not errors

    return PatchResult(
        success=bool(success),
        applied=applied,
        failed=failed,
        skipped=skipped,
        package_version=(
            payload.get("packageVersion")
            or payload.get("package_version")
            or payload.get("versionName")
        ),
        package_version_code=_as_int(
            payload.get("packageVersionCode")
            or payload.get("package_version_code")
            or payload.get("versionCode")
        ),
        errors=errors,
        raw=payload,
    )


def load_result_json(path: str | Path) -> PatchResult:
    target = Path(path)
    if not target.is_file():
        raise PatchError(f"result file not written: {target}")
    return parse_result_json(target.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# Patch execution
# ---------------------------------------------------------------------------
@dataclass
class PatchRequest:
    cli_jar: Path
    mpp_paths: Sequence[Path]
    options_path: Path
    input_path: Path
    output_path: Path
    result_path: Path
    keystore: KeystoreConfig
    scratch_dir: Path | None = None
    build_dir: Path | None = None
    force: bool = False
    java: str | None = None
    jvm_args: Sequence[str] = ()
    timeout: float = DEFAULT_PATCH_TIMEOUT
    morphe_data_dir: Path | None = None
    env: Mapping[str, str] | None = None
    log_path: Path | None = None
    on_pid: Callable[[int], None] | None = None


@dataclass
class PatchOutcome:
    process: ProcessResult
    result: PatchResult | None
    output_path: Path
    output_exists: bool
    log_path: Path | None = None

    def to_dict(self) -> dict:
        return {
            "process": self.process.to_dict(),
            "result": self.result.to_dict() if self.result else None,
            "output_path": str(self.output_path),
            "output_exists": self.output_exists,
        }


class PatchRunner:
    """One ``patch`` invocation with cancellable process group."""

    def __init__(self, request: PatchRequest) -> None:
        self.request = request
        self._runner = None
        self._process: ProcessResult | None = None

    @property
    def pid(self) -> int | None:
        return self._runner.pid if self._runner else None

    def cancel(self, sig: int = signal.SIGTERM) -> bool:
        if self._runner is None:
            return False
        return self._runner.cancel(sig)

    async def run(self) -> PatchOutcome:
        from .proc import ProcessRunner  # local import keeps the public API small

        request = self.request
        output = Path(request.output_path)
        output.parent.mkdir(parents=True, exist_ok=True)
        # A stale result.json from a previous attempt would mask a crash.
        Path(request.result_path).unlink(missing_ok=True)
        scratch = (
            Path(request.scratch_dir)
            if request.scratch_dir is not None
            else output.parent / "scratch"
        )
        scratch.mkdir(parents=True, exist_ok=True)
        run_env = dict(request.env or {})
        if request.morphe_data_dir is not None:
            run_env.setdefault("MORPHE_DATA_DIR", str(request.morphe_data_dir))
        if "MORPHE_DATA_DIR" not in run_env:
            from .paths import paths_from_settings

            run_env["MORPHE_DATA_DIR"] = str(paths_from_settings(None).morphe_data_dir)
        args = build_patch_args(
            cli_jar=request.cli_jar,
            mpp_paths=request.mpp_paths,
            options_path=request.options_path,
            input_path=request.input_path,
            output_path=output,
            result_path=request.result_path,
            keystore=request.keystore,
            scratch_dir=request.scratch_dir,
            force=request.force,
            java=resolve_java(request.java),
            jvm_args=request.jvm_args,
        )

        self._runner = ProcessRunner(
            timeout=request.timeout,
            env=run_env,
            log_path=request.log_path,
            on_start=request.on_pid,
        )
        process = await self._runner.run(args)
        self._process = process
        try:
            result = load_result_json(request.result_path)
        except PatchError:
            result = None
        return PatchOutcome(
            process=process,
            result=result,
            output_path=output,
            output_exists=output.is_file() and output.stat().st_size > 0,
            log_path=request.log_path,
        )


async def run_patch(request: PatchRequest) -> PatchOutcome:
    return await PatchRunner(request).run()


# ---------------------------------------------------------------------------
# Miscellaneous
# ---------------------------------------------------------------------------
def summarize_options(options: OptionsFile) -> dict:
    return {
        "bundles": [
            {
                "source": bundle.get("meta", {}).get("source"),
                "sha256": bundle.get("meta", {}).get("sha256"),
                "patches": len(bundle.get("patches") or {}),
                "enabled": sum(
                    1
                    for entry in (bundle.get("patches") or {}).values()
                    if bool(entry.get("enabled"))
                ),
            }
            for bundle in options.bundles
        ],
        "patch_count": options.patch_count(),
    }


def options_mtime_iso(path: str | Path) -> str | None:
    target = Path(path)
    if not target.is_file():
        return None
    return datetime.fromtimestamp(target.stat().st_mtime, tz=timezone.utc).isoformat()



def kill_group(pid: int, sig: int = signal.SIGTERM) -> bool:
    """Alias for :func:`app.services.proc.kill_group` (API bridge candidate)."""
    from .proc import kill_group as _kill_group

    return _kill_group(pid, sig)



# ---------------------------------------------------------------------------
# Post-patch re-signing (v1 + v2 + v3)
# ---------------------------------------------------------------------------
RESIGN_STOREPASS_ENV = "PATCHBAY_KEYSTORE_STOREPASS"
RESIGN_KEYPASS_ENV = "PATCHBAY_KEYSTORE_KEYPASS"
RESIGN_STEP_NAME = "RESIGNING"


class ResignError(PatchError):
    """Re-signing failed and the original APK was preserved."""


@dataclass
class ResignResult:
    apk_path: Path
    returncode: int
    duration_seconds: float = 0.0
    command: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "apk_path": str(self.apk_path),
            "returncode": self.returncode,
            "duration_seconds": round(self.duration_seconds, 3),
            # ``ProcessRunner`` already redacts secret values from ``cmd``.
            "command": list(self.command),
        }


def build_resign_args(
    *,
    apksigner: str | Path,
    keystore: KeystoreConfig,
    apk_path: str | Path,
    out_path: str | Path,
    storepass_env: str = RESIGN_STOREPASS_ENV,
    keypass_env: str = RESIGN_KEYPASS_ENV,
) -> list[str]:
    """``apksigner sign`` with v1+v2+v3; passwords only as ``env:`` references."""
    return [
        str(apksigner),
        "sign",
        "--ks",
        str(keystore.path),
        "--ks-key-alias",
        keystore.alias,
        "--ks-pass",
        f"env:{storepass_env}",
        "--key-pass",
        f"env:{keypass_env}",
        "--v1-signing-enabled",
        "true",
        "--v2-signing-enabled",
        "true",
        "--v3-signing-enabled",
        "true",
        "--out",
        str(out_path),
        str(apk_path),
    ]


def update_result_step_results(
    result_path: str | Path | None,
    *,
    step: str,
    success: bool,
    message: str | None = None,
) -> bool:
    """Append a re-signing entry to ``result.json`` ``stepResults``.

    Handles both list and dict shapes; malformed/missing JSON is ignored so a
    re-signing success is never reported as a pipeline failure because of it.
    """
    if not result_path:
        return False
    target = Path(result_path)
    if not target.is_file():
        return False
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(payload, dict):
        return False
    entry = {
        "name": step,
        "step": step,
        "success": bool(success),
    }
    if message:
        entry["message"] = message
    existing = payload.get("stepResults")
    if isinstance(existing, list):
        existing.append(entry)
    elif isinstance(existing, dict):
        existing[step] = entry
    else:
        payload["stepResults"] = [entry]
    tmp = target.with_name(target.name + ".tmp")
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, target)
    except OSError:
        tmp.unlink(missing_ok=True)
        return False
    return True


async def resign_apk(
    *,
    apk_path: str | Path,
    keystore: KeystoreConfig,
    result_path: str | Path | None = None,
    apksigner: str | Path | None = None,
    timeout: float = 300.0,
    env: Mapping[str, str] | None = None,
    log_path: str | Path | None = None,
) -> ResignResult:
    """Re-sign the patched APK with v1+v2+v3 signatures, atomically.

    The password values are passed through the subprocess environment only;
    ``argv`` contains just the ``env:<NAME>`` references.
    """
    target = Path(apk_path)
    if not target.is_file() or target.stat().st_size == 0:
        raise ResignError(f"patched APK is missing or empty: {target}")
    binary = str(apksigner) if apksigner else resolve_apksigner()
    if not binary:
        raise ResignError(
            "apksigner was not found (Android build-tools v30+ is required); "
            "cannot enable v1/v2/v3 signatures. Set PATCHBAY_APKSIGNER or ANDROID_HOME."
        )
    in_place_tmp = target.with_name(target.name + ".resigned")
    in_place_tmp.unlink(missing_ok=True)
    args = build_resign_args(
        apksigner=binary,
        keystore=keystore,
        apk_path=target,
        out_path=in_place_tmp,
    )
    run_env = dict(env or {})
    run_env[RESIGN_STOREPASS_ENV] = keystore.storepass
    run_env[RESIGN_KEYPASS_ENV] = keystore.keypass

    try:
        process = await run_process(
            args, timeout=timeout, env=run_env, log_path=log_path
        )
    except Exception as exc:  # noqa: BLE001 - keep the original APK intact
        in_place_tmp.unlink(missing_ok=True)
        update_result_step_results(
            result_path, step=RESIGN_STEP_NAME, success=False, message=str(exc)
        )
        raise ResignError(f"apksigner could not be executed: {exc}") from exc

    if not process.ok:
        in_place_tmp.unlink(missing_ok=True)
        update_result_step_results(
            result_path,
            step=RESIGN_STEP_NAME,
            success=False,
            message=f"exit={process.returncode}",
        )
        raise ResignError(
            "apksigner sign failed "
            f"(exit={process.returncode}, timeout={process.timed_out}): {process.tail(1500)}"
        )
    if not in_place_tmp.is_file() or in_place_tmp.stat().st_size == 0:
        in_place_tmp.unlink(missing_ok=True)
        update_result_step_results(
            result_path, step=RESIGN_STEP_NAME, success=False, message="no output"
        )
        raise ResignError(f"apksigner did not write the re-signed APK: {in_place_tmp}")

    os.replace(in_place_tmp, target)
    update_result_step_results(
        result_path,
        step=RESIGN_STEP_NAME,
        success=True,
        message="v1+v2+v3 re-signing completed",
    )
    return ResignResult(
        apk_path=target,
        returncode=process.returncode,
        duration_seconds=process.duration_seconds,
        command=process.cmd,
    )
