"""Original APK acquisition and verification (SPEC §2.2, §5 step 6).

Design notes
------------
* ``justapk`` always runs with ``--no-convert`` so XAPK/APKM/APKS bundles reach
  the Morphe CLI untouched (Morphe merges internally; APKEditor's ``convert``
  would re-sign with a debug key and break the certificate pin).
* ``-v/--app-version`` is never passed: per SPEC §2.6 it only changes the file
  name while the tool silently downloads the newest build.  Version truth comes
  from the downloaded artifact itself.
* Verification reads the *real* ``package_name`` / ``version_code`` /
  ``version_name`` from the base APK (``base.apk`` in XAPK/APKM,
  ``splits/base-master.apk`` in APKS) and the signer certificate SHA-256, and
  compares them against the pinned values.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse
from typing import Any, Iterable, Iterator, Mapping, Sequence

import httpx

from .paths import resolve_apksigner, resolve_justapk
from .proc import ProcessResult, run_process

CONTAINER_EXTENSIONS = {
    ".apk": "apk",
    ".xapk": "xapk",
    ".apkm": "apkm",
    ".apks": "apks",
}

SPLIT_BUNDLE_CONTAINERS = frozenset({"apkm", "xapk", "apks"})
"""Containers the Morphe CLI merges internally (SPEC §2.6)."""

SPLIT_BUNDLE_SOURCES = ("apkpure", "apk20", "apkcombo", "uptodown")
"""justapk sources with a track record of serving split bundles."""

APKPURE_HISTORY_URL = "https://tapi.pureapk.com/v3/get_app_his_version"
"""APKPure mobile API that lists the last ~20 versions with direct assets."""

BASE_APK_CANDIDATES = (
    "base.apk",
    "splits/base-master.apk",
    "base-master.apk",
    "splits/base.apk",
)


class AcquisitionError(RuntimeError):
    """Acquisition or verification failed."""


class VerificationError(AcquisitionError):
    """The downloaded artifact is not what we expected."""


# ---------------------------------------------------------------------------
# Small helpers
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


def normalize_fingerprint(value: str | None) -> str:
    if not value:
        return ""
    return value.strip().lower().removeprefix("sha256:").replace(":", "").replace(" ", "")


def detect_container(path: str | Path) -> str:
    suffix = Path(path).suffix.lower()
    return CONTAINER_EXTENSIONS.get(suffix, "apk" if suffix == ".apk" else suffix.lstrip("."))


def is_split_bundle_container(container: str | None) -> bool:
    return (container or "").strip().lower() in SPLIT_BUNDLE_CONTAINERS


def is_split_bundle_artifact(path: str | Path) -> bool:
    return is_split_bundle_container(detect_container(path))


def _zip_names(archive: Path) -> list[str]:
    try:
        with zipfile.ZipFile(archive) as zf:
            return zf.namelist()
    except zipfile.BadZipFile:
        return []


def base_apk_entry_name(path: str | Path) -> str | None:
    """Return the base APK member name for a bundle, or ``None`` for a plain APK."""
    archive = Path(path)
    if archive.suffix.lower() == ".apk":
        return None
    names = _zip_names(archive)
    for candidate in BASE_APK_CANDIDATES:
        if candidate in names:
            return candidate
    for name in names:
        if name.lower() == "base.apk":
            return name
    return None


@contextlib.contextmanager
def open_base_apk(path: str | Path) -> Iterator[Path]:
    """Yield a filesystem path to the base APK, extracting it if necessary."""
    source = Path(path)
    if source.suffix.lower() == ".apk":
        yield source
        return
    entry = base_apk_entry_name(source)
    if entry is None:
        raise AcquisitionError(f"no base APK inside bundle {source.name}")
    with tempfile.TemporaryDirectory(prefix="patchforge-base-") as tmp:
        target = Path(tmp) / "base.apk"
        try:
            with zipfile.ZipFile(source) as zf:
                with zf.open(entry) as reader, open(target, "wb") as writer:
                    shutil.copyfileobj(reader, writer, length=1 << 20)
        except (zipfile.BadZipFile, KeyError) as exc:
            raise AcquisitionError(f"failed to extract {entry} from {source.name}: {exc}") from exc
        yield target


def read_bundle_json(path: str | Path) -> dict | None:
    """Read ``manifest.json`` (XAPK) or ``info.json`` (APKM) if present."""
    archive = Path(path)
    if archive.suffix.lower() == ".apk":
        return None
    names = _zip_names(archive)
    for member in ("manifest.json", "info.json"):
        if member not in names:
            continue
        try:
            with zipfile.ZipFile(archive) as zf:
                payload = json.loads(zf.read(member).decode("utf-8", "replace"))
        except (zipfile.BadZipFile, KeyError, ValueError):
            continue
        if isinstance(payload, dict):
            return payload
    return None


# ---------------------------------------------------------------------------
# Identity reading
# ---------------------------------------------------------------------------
@dataclass
class ApkIdentity:
    package_name: str | None
    version_code: int | None
    version_name: str | None
    cert_sha256: str | None = None
    container: str = "apk"
    read_from: str = "unknown"
    base_apk_path: str | None = None

    def to_dict(self) -> dict:
        return {
            "package_name": self.package_name,
            "version_code": self.version_code,
            "version_name": self.version_name,
            "cert_sha256": self.cert_sha256,
            "container": self.container,
            "read_from": self.read_from,
        }


def _run_capture(argv: Sequence[str], *, timeout: float = 120.0) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(
            [str(part) for part in argv],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _androguard_identity(base_apk: Path) -> tuple[str | None, int | None, str | None]:
    try:  # androguard==4.1.4 (SPEC §2.2 pins this version)
        from androguard.core.apk import APK as AndroguardAPK  # type: ignore
    except Exception:
        try:
            from androguard.core.bytecodes.apk import APK as AndroguardAPK  # type: ignore
        except Exception:
            return None, None, None
    try:
        parsed = AndroguardAPK(str(base_apk))
    except Exception:
        return None, None, None
    package = parsed.get_package()
    try:
        version_code = int(parsed.get_androidversion_code() or 0)
    except (TypeError, ValueError):
        version_code = None
    return package, version_code, parsed.get_androidversion_name()


def _apkanalyzer_identity(base_apk: Path) -> tuple[str | None, int | None, str | None]:
    binary = shutil.which("apkanalyzer")
    if not binary:
        return None, None, None
    package = _run_capture([binary, "manifest", "application-id", str(base_apk)])
    code = _run_capture([binary, "manifest", "version-code", str(base_apk)])
    name = _run_capture([binary, "manifest", "version-name", str(base_apk)])

    def value(proc: subprocess.CompletedProcess | None) -> str | None:
        if proc is None or proc.returncode != 0:
            return None
        text = (proc.stdout or "").strip().splitlines()
        return text[0].strip() if text else None

    package_name = value(package)
    version_code: int | None = None
    raw_code = value(code)
    if raw_code:
        try:
            version_code = int(raw_code)
        except ValueError:
            version_code = None
    return package_name, version_code, value(name)


_AAPT_BADGING = re.compile(
    r"package:\s+name='(?P<package>[^']+)'\s+versionCode='(?P<code>[^']*)'\s+versionName='(?P<name>[^']*)'"
)


def _aapt_identity(base_apk: Path) -> tuple[str | None, int | None, str | None]:
    for binary_name in ("aapt2", "aapt"):
        binary = shutil.which(binary_name)
        if not binary:
            continue
        proc = _run_capture([binary, "dump", "badging", str(base_apk)])
        if proc is None or proc.returncode != 0:
            continue
        match = _AAPT_BADGING.search(proc.stdout or "")
        if not match:
            continue
        code_text = match.group("code")
        try:
            version_code = int(code_text) if code_text else None
        except ValueError:
            version_code = None
        return match.group("package"), version_code, match.group("name")
    return None, None, None


def _cert_sha256_apksigner(base_apk: Path, apksigner: str | None = None) -> str | None:
    binary = apksigner or resolve_apksigner()
    if not binary:
        return None
    proc = _run_capture([binary, "verify", "--print-certs", str(base_apk)])
    if proc is None:
        return None
    output = (proc.stdout or "") + (proc.stderr or "")
    match = re.search(r"certificate SHA-256 digest:\s*([0-9a-fA-F:]{64,95})", output)
    if not match:
        return None
    return normalize_fingerprint(match.group(1))


def _cert_sha256_androguard(base_apk: Path) -> str | None:
    try:
        from androguard.core.apk import APK as AndroguardAPK  # type: ignore
    except Exception:
        try:
            from androguard.core.bytecodes.apk import APK as AndroguardAPK  # type: ignore
        except Exception:
            return None
    try:
        parsed = AndroguardAPK(str(base_apk))
    except Exception:
        return None
    for getter in (
        "get_certificates_der_v3",
        "get_certificates_der_v2",
        "get_certificates_der_v1",
        "get_certificates",
    ):
        method = getattr(parsed, getter, None)
        if method is None:
            continue
        try:
            certificates = method()
        except Exception:
            continue
        for der in certificates or []:
            if isinstance(der, bytes):
                return hashlib.sha256(der).hexdigest()
    return None


def read_identity(path: str | Path) -> ApkIdentity:
    """Read the *real* identity of an APK/XAPK/APKM/APKS artifact."""
    artifact = Path(path)
    if not artifact.is_file():
        raise AcquisitionError(f"artifact not found: {artifact}")
    container = detect_container(artifact)
    bundle_json = read_bundle_json(artifact)

    package_name: str | None = None
    version_code: int | None = None
    version_name: str | None = None
    cert: str | None = None
    base_path: str | None = None
    read_from = "unknown"

    try:
        with open_base_apk(artifact) as base_apk:
            base_path = str(base_apk) if base_apk.is_file() else None
            package_name, version_code, version_name = _androguard_identity(base_apk)
            read_from = "androguard"
            if package_name is None:
                package_name, version_code, version_name = _apkanalyzer_identity(base_apk)
                read_from = "apkanalyzer"
            if package_name is None:
                package_name, version_code, version_name = _aapt_identity(base_apk)
                read_from = "aapt"
            cert = _cert_sha256_apksigner(base_apk)
            if cert is None:
                cert = _cert_sha256_androguard(base_apk)
    except AcquisitionError:
        # No base APK inside the container (or a truncated bundle): the
        # XAPK ``manifest.json`` / APKM ``info.json`` is the best remaining
        # source of truth, but it is only trusted for identification.
        base_path = None

    if package_name is None and bundle_json:
        package_name = bundle_json.get("package_name") or bundle_json.get("package")
        raw_code = bundle_json.get("version_code") or bundle_json.get("versionCode")
        try:
            version_code = int(raw_code) if raw_code is not None else version_code
        except (TypeError, ValueError):
            pass
        version_name = bundle_json.get("version_name") or bundle_json.get("versionName") or version_name
        read_from = "manifest.json"

    return ApkIdentity(
        package_name=package_name,
        version_code=version_code,
        version_name=version_name,
        cert_sha256=cert,
        container=container,
        read_from=read_from,
        base_apk_path=base_path,
    )


def is_version_supported(
    identity: ApkIdentity,
    supported_versions: Iterable[str] | None,
    supported_version_codes: Iterable[int] | None = None,
) -> bool:
    if supported_version_codes:
        if identity.version_code is not None and int(identity.version_code) in {
            int(code) for code in supported_version_codes
        }:
            return True
    if not supported_versions:
        return False
    names = {str(value) for value in supported_versions}
    if identity.version_name and identity.version_name in names:
        return True
    # Tolerate a leading "v" used by some sources (both directions).
    if identity.version_name and f"v{identity.version_name}" in names:
        return True
    if identity.version_name and identity.version_name.lower().startswith("v"):
        if identity.version_name[1:] in names:
            return True
    return False


@dataclass
class VerificationReport:
    identity: ApkIdentity
    package_ok: bool
    cert_ok: bool | None
    supported: bool | None
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors and self.package_ok

    def require_ok(self) -> None:
        if self.errors:
            raise VerificationError("; ".join(self.errors))

    def to_dict(self) -> dict:
        return {
            "identity": self.identity.to_dict(),
            "package_ok": self.package_ok,
            "cert_ok": self.cert_ok,
            "supported": self.supported,
            "errors": list(self.errors),
            "warnings": list(self.warnings),
            "ok": self.ok,
        }


def verify_artifact(
    path: str | Path,
    *,
    expected_package: str,
    pinned_cert_sha256: str | None = None,
    supported_versions: Iterable[str] | None = None,
    supported_version_codes: Iterable[int] | None = None,
    expected_sha256: str | None = None,
    require_supported: bool = False,
    force_latest: bool = False,
) -> VerificationReport:
    """Verify an acquired artifact (SPEC §2.2 取り込み検証)."""
    artifact = Path(path)
    errors: list[str] = []
    warnings: list[str] = []

    if expected_sha256:
        actual = sha256_file(artifact)
        if normalize_fingerprint(expected_sha256) != actual:
            errors.append(f"sha256 mismatch: expected={expected_sha256} actual={actual}")

    identity = read_identity(artifact)
    if not identity.package_name:
        errors.append("could not read package name from the artifact")
    package_ok = identity.package_name == expected_package
    if identity.package_name and not package_ok:
        errors.append(
            f"package mismatch: artifact={identity.package_name} expected={expected_package}"
        )
    if identity.version_code is None:
        warnings.append("versionCode could not be read from the artifact")
    if identity.read_from == "manifest.json":
        warnings.append(
            "identity was read from the bundle manifest.json because the base APK manifest "
            "could not be parsed; the base APK remains the source of truth (SPEC §2.2)"
        )

    cert_ok: bool | None = None
    if pinned_cert_sha256:
        pinned = normalize_fingerprint(pinned_cert_sha256)
        if not identity.cert_sha256:
            # A pinned certificate that cannot be read is not a warning: the
            # artifact is unverified and must not be patched (SPEC §2.2).
            errors.append(
                "signer certificate could not be read (apksigner/androguard unavailable); "
                "the pinned certificate could not be verified"
            )
        else:
            cert_ok = normalize_fingerprint(identity.cert_sha256) == pinned
            if not cert_ok:
                errors.append(
                    "signer certificate mismatch: "
                    f"artifact={identity.cert_sha256} pinned={pinned}"
                )

    supported: bool | None = None
    if supported_versions or supported_version_codes:
        supported = is_version_supported(identity, supported_versions, supported_version_codes)
        if not supported:
            message = (
                f"version {identity.version_name or '?'} (code {identity.version_code}) "
                f"is not in the supported version list"
            )
            if require_supported and not force_latest:
                errors.append(message + "; upload the target build manually or set version_policy=force_latest")
            else:
                warnings.append(message + ("; --force will be used" if force_latest else ""))

    return VerificationReport(
        identity=identity,
        package_ok=package_ok,
        cert_ok=cert_ok,
        supported=supported,
        errors=errors,
        warnings=warnings,
    )


# ---------------------------------------------------------------------------
# justapk output parsing
# ---------------------------------------------------------------------------
def extract_json_object(text: str) -> dict | None:
    """Find the last JSON object in mixed stdout (justapk prints progress lines)."""
    if not text:
        return None
    stripped = text.strip()
    if stripped.startswith("{"):
        try:
            payload = json.loads(stripped)
            if isinstance(payload, dict):
                return payload
        except ValueError:
            pass
    depth = 0
    start: int | None = None
    candidates: list[str] = []
    in_string = False
    escape = False
    for index, char in enumerate(text):
        if in_string:
            if escape:
                escape = False
            elif char == "\\":
                escape = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            if depth == 0:
                start = index
            depth += 1
        elif char == "}":
            if depth:
                depth -= 1
                if depth == 0 and start is not None:
                    candidates.append(text[start : index + 1])
                    start = None
    for candidate in reversed(candidates):
        try:
            payload = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(payload, dict):
            return payload
    return None


def _newest_artifact(directory: Path, before: set[str]) -> Path | None:
    """Only files created by *this* invocation (never a stale previous download)."""
    candidates = [
        item
        for item in directory.iterdir()
        if item.is_file() and item.name not in before and item.suffix.lower() in CONTAINER_EXTENSIONS
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda item: item.stat().st_mtime)


@dataclass
class AcquisitionRequest:
    package_name: str
    output_dir: Path
    source: str | None = None
    input_path: Path | None = None
    expected_cert_sha256: str | None = None
    supported_versions: Sequence[str] | None = None
    supported_version_codes: Sequence[int] | None = None
    force_latest: bool = False
    require_supported: bool = False
    # ``apk`` | ``apkm`` | ``xapk`` | ``apks`` (SPEC §4 ``app.required_input_type``).
    # When a split bundle is required, justapk keeps retrying sources until it
    # finds one that serves ``.xapk``/``.apkm``/``.apks``.
    required_input_type: str | None = None
    # Strict mode turns "single .apk for a split-bundle app" into a failure.
    strict_split: bool = False
    env: Mapping[str, str] | None = None
    timeout: float = 3600.0
    log_path: Path | None = None


@dataclass
class AcquisitionResult:
    path: Path
    source: str
    container: str
    sha256: str
    size: int
    identity: ApkIdentity
    verification: VerificationReport
    command: list[str] = field(default_factory=list)
    raw_output: str = ""

    def to_dict(self) -> dict:
        return {
            "path": str(self.path),
            "source": self.source,
            "container": self.container,
            "sha256": self.sha256,
            "size": self.size,
            "identity": self.identity.to_dict(),
            "verification": self.verification.to_dict(),
        }


class AcquisitionAdapter:
    """Interface for APK acquisition strategies."""

    name: str = "abstract"

    def _select_history_asset(
        self,
        entries: Sequence[Mapping[str, Any]],
        request: AcquisitionRequest,
    ) -> tuple[Mapping[str, Any], dict] | None:
        supported = [str(version) for version in (request.supported_versions or [])]
        codes = {int(code) for code in (request.supported_version_codes or []) if code is not None}
        wants_split = (request.required_input_type or "").strip().lower() in SPLIT_BUNDLE_CONTAINERS

        def pick_asset(entry: Mapping[str, Any]) -> dict | None:
            assets = [asset for asset in entry.get("assets") or [] if asset.get("url")]
            if not assets:
                return None
            if wants_split:
                for asset in assets:
                    if asset.get("type") in {"XAPK", "APKM", "APKS"}:
                        return asset
            for asset in assets:
                if asset.get("type") in {"APK", ""}:
                    return asset
            return assets[0]

        for wanted in supported:
            for entry in entries:
                if not _version_matches(str(entry.get("version_name")), wanted):
                    continue
                asset = pick_asset(entry)
                if asset is not None:
                    return entry, asset
        if codes:
            for entry in sorted(
                entries,
                key=lambda item: int(item.get("version_code") or 0),
                reverse=True,
            ):
                if int(entry.get("version_code") or 0) not in codes:
                    continue
                asset = pick_asset(entry)
                if asset is not None:
                    return entry, asset
        return None

    async def _download_history_asset(
        self,
        asset: Mapping[str, Any],
        target: Path,
        timeout: float,
    ) -> Path:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(target.suffix + ".part")
        owned = self._client is None
        http = self._client or httpx.AsyncClient(
            timeout=max(10.0, timeout), follow_redirects=True
        )
        try:
            async with http.stream("GET", str(asset["url"]), headers=_apkpure_headers()) as response:
                response.raise_for_status()
                with open(tmp, "wb") as handle:
                    async for chunk in response.aiter_bytes(chunk_size=1 << 20):
                        handle.write(chunk)
            os.replace(tmp, target)
        except Exception:
            tmp.unlink(missing_ok=True)
            raise
        finally:
            if owned:
                await http.aclose()
        return target

    async def _acquire_from_history(
        self,
        request: AcquisitionRequest,
        output_dir: Path,
    ) -> AcquisitionResult | None:
        entries = await fetch_apkpure_history(
            request.package_name,
            client=self._client,
            timeout=min(self.history_timeout, max(10.0, request.timeout)),
            url=self.history_url,
        )
        selection = self._select_history_asset(entries, request)
        if selection is None:
            return None
        entry, asset = selection
        version = str(entry.get("version_name") or "unknown")
        suffix = _asset_suffix(asset)
        target = output_dir / (
            f"{_safe_filename_part(request.package_name)}-"
            f"{_safe_filename_part(version)}-history{suffix}"
        )
        await self._download_history_asset(
            asset, target, timeout=min(600.0, max(10.0, request.timeout))
        )
        return _finalize(
            path=target,
            source="apkpure-history",
            request=request,
            command=[str(asset["url"])],
            stdout="",
            expected_sha256=asset.get("sha256"),
        )

    async def acquire(self, request: AcquisitionRequest) -> AcquisitionResult:  # pragma: no cover
        raise NotImplementedError


def _finalize(
    *,
    path: Path,
    source: str,
    request: AcquisitionRequest,
    command: Sequence[str],
    stdout: str,
    expected_sha256: str | None = None,
) -> AcquisitionResult:
    report = verify_artifact(
        path,
        expected_package=request.package_name,
        pinned_cert_sha256=request.expected_cert_sha256,
        supported_versions=request.supported_versions,
        supported_version_codes=request.supported_version_codes,
        expected_sha256=expected_sha256,
        require_supported=request.require_supported,
        force_latest=request.force_latest,
    )
    required = (request.required_input_type or "").strip().lower()
    if required in SPLIT_BUNDLE_CONTAINERS and not is_split_bundle_container(report.identity.container):
        message = (
            f"required_input_type={required} but the acquired artifact is a single "
            f".{report.identity.container or 'apk'}; the Morphe CLI cannot merge a split "
            "APK from it. A .xapk/.apkm/.apks source (or manual upload) is preferable"
        )
        if request.strict_split:
            report.errors.append(message)
        else:
            report.warnings.append(message)
    report.require_ok()
    return AcquisitionResult(
        path=path,
        source=source,
        container=report.identity.container,
        sha256=sha256_file(path),
        size=path.stat().st_size,
        identity=report.identity,
        verification=report,
        command=[str(part) for part in command],
        raw_output=stdout,
    )


def build_justapk_download_args(
    package_name: str,
    output_dir: str | Path,
    *,
    source: str | None = None,
    binary: str = "justapk",
) -> list[str]:
    """Build the justapk download command.

    ``--no-convert`` is mandatory; ``-v`` is deliberately never used (§2.6).
    """
    if not package_name:
        raise ValueError("package name is required")
    args = [binary, "download", package_name, "--no-convert", "-o", str(output_dir)]
    if source:
        args.extend(["-s", source])
    if any(flag in args for flag in ("-v", "--app-version")):
        raise ValueError("justapk -v must not be used: it does not select a version (SPEC §2.6)")
    return args


def _apkpure_headers() -> dict[str, str]:
    """Headers matching the APKPure Android app (reuse justapk's helper)."""
    try:
        from justapk.sources.apkpure import _make_headers

        return _make_headers()
    except Exception:  # pragma: no cover - justapk missing/reworked
        return {
            "User-Agent": "APKPure/3.20.6309 (Linux; Android 14)",
            "Accept": "application/json",
            "Accept-Encoding": "gzip",
        }


def _normalise_history_entry(item: Mapping[str, Any]) -> dict | None:
    name = (
        item.get("version_name")
        or item.get("versionName")
        or item.get("version")
        or item.get("name")
    )
    if not name:
        return None
    try:
        code = int(item.get("version_code") or item.get("versionCode") or 0)
    except (TypeError, ValueError):
        code = 0
    raw_assets = item.get("assets")
    if isinstance(raw_assets, dict):
        raw_assets = [raw_assets]
    if not isinstance(raw_assets, list):
        raw_assets = []
    single = item.get("asset")
    if isinstance(single, Mapping):
        raw_assets.append(single)
    for key in ("downloads", "download", "files"):
        value = item.get(key)
        if isinstance(value, Mapping):
            raw_assets.append(value)
        elif isinstance(value, list):
            raw_assets.extend(value)

    assets: list[dict] = []
    for asset in raw_assets:
        if not isinstance(asset, Mapping):
            continue
        url = (
            asset.get("url")
            or asset.get("download_url")
            or asset.get("downloadUrl")
            or asset.get("link")
        )
        if not url:
            continue
        asset_type = str(
            asset.get("type") or asset.get("type_name") or asset.get("format") or ""
        ).strip().upper()
        sha = (
            asset.get("file_sha256")
            or asset.get("sha256")
            or asset.get("fileSha256")
            or asset.get("md5")
        )
        assets.append(
            {
                "type": asset_type,
                "url": str(url),
                "sha256": normalize_fingerprint(sha) if sha else None,
            }
        )
    return {
        "version_name": str(name),
        "version_code": code,
        "assets": assets,
    }


def normalise_history_entries(payload: Any) -> list[dict]:
    """Extract ``version_list`` entries from the APKPure history response."""
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError:
            return []
    if not isinstance(payload, Mapping):
        return []
    raw = (
        payload.get("version_list")
        or payload.get("versionList")
        or payload.get("versions")
    )
    if raw is None and isinstance(payload.get("data"), Mapping):
        data = payload["data"]
        raw = (
            data.get("version_list")
            or data.get("versionList")
            or data.get("versions")
        )
    if not isinstance(raw, list):
        return []
    entries: list[dict] = []
    for item in raw:
        if isinstance(item, Mapping):
            normalized = _normalise_history_entry(item)
            if normalized is not None:
                entries.append(normalized)
    return entries


async def fetch_apkpure_history(
    package_name: str,
    *,
    client: httpx.AsyncClient | None = None,
    timeout: float = 30.0,
    url: str = APKPURE_HISTORY_URL,
) -> list[dict]:
    """Query APKPure's last ~20 versions (direct XAPK/APK asset URLs)."""
    if not package_name:
        return []
    owned = client is None
    http = client or httpx.AsyncClient(timeout=timeout, follow_redirects=True)
    try:
        response = await http.get(
            url,
            params={"package_name": package_name},
            headers=_apkpure_headers(),
        )
        response.raise_for_status()
        return normalise_history_entries(response.json())
    finally:
        if owned:
            await http.aclose()


def _version_matches(entry_version: str, wanted: str) -> bool:
    left = str(entry_version).strip()
    right = str(wanted).strip()
    if left == right:
        return True
    return left.lstrip("vV") == right.lstrip("vV")


def _asset_suffix(asset: Mapping[str, Any]) -> str:
    asset_type = str(asset.get("type") or "").strip().lower()
    if asset_type in {"xapk", "apkm", "apks"}:
        return f".{asset_type}"
    suffix = Path(urlparse(str(asset.get("url") or "")).path).suffix.lower()
    return suffix if suffix in CONTAINER_EXTENSIONS else ".apk"


def _safe_filename_part(value: str) -> str:
    cleaned = re.sub(r"[^0-9A-Za-z._-]+", "_", str(value)).strip("._")
    return cleaned or "asset"


@dataclass
class _DownloadAttempt:
    artifact: Path
    payload: dict
    command: list[str]
    stdout: str

    @property
    def container(self) -> str:
        return detect_container(self.artifact)


class JustApkAdapter(AcquisitionAdapter):
    """``justapk download`` with ``--no-convert`` and split-bundle retries.

    SPEC §2.6: ``-v`` never selects a version, so it is never passed.  For apps
    whose patches demand a split bundle (``apkFileType=APKM``), a single ``.apk``
    is not enough for the Morphe CLI's internal merge; the adapter retries
    sources known to serve ``.xapk``/``.apkm``/``.apks``.
    """

    name = "justapk"

    def __init__(
        self,
        *,
        binary: str | None = None,
        timeout: float = 3600.0,
        source_retry_order: Sequence[str] | None = None,
        client: httpx.AsyncClient | None = None,
        history_url: str | None = None,
        history_timeout: float = 30.0,
    ) -> None:
        self.binary = binary or resolve_justapk()
        self.timeout = timeout
        self.source_retry_order = tuple(source_retry_order or SPLIT_BUNDLE_SOURCES)
        self._client = client
        self.history_url = history_url or APKPURE_HISTORY_URL
        self.history_timeout = history_timeout

    async def _download_once(
        self,
        request: AcquisitionRequest,
        output_dir: Path,
        before: set[str],
        source: str | None,
    ) -> _DownloadAttempt:
        args = build_justapk_download_args(
            request.package_name,
            output_dir,
            source=source,
            binary=self.binary,
        )
        process: ProcessResult = await run_process(
            args,
            timeout=request.timeout or self.timeout,
            env=request.env,
            log_path=request.log_path,
        )
        if not process.ok:
            raise AcquisitionError(
                "justapk download failed "
                f"(source={source or 'auto'}, exit={process.returncode}, "
                f"timeout={process.timed_out}): {process.tail(1200)}"
            )
        payload = extract_json_object(process.stdout) or {}
        raw_path = payload.get("path")
        if raw_path and Path(str(raw_path)).is_file():
            artifact = Path(str(raw_path))
        else:
            artifact = _newest_artifact(output_dir, before)
        if artifact is None:
            raise AcquisitionError(
                f"justapk reported success but no artifact appeared in {output_dir} "
                f"(source={source or 'auto'}): {process.tail(800)}"
            )
        return _DownloadAttempt(
            artifact=artifact, payload=payload, command=args, stdout=process.stdout
        )

    async def acquire(self, request: AcquisitionRequest) -> AcquisitionResult:
        output_dir = Path(request.output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)

        # A supported upstream version is usually not the newest one.  Ask
        # APKPure's history API for the exact build before falling back to
        # justapk (which only downloads the latest).  Any failure here must not
        # block the normal path.
        if request.supported_versions and not request.force_latest:
            try:
                history = await self._acquire_from_history(request, output_dir)
            except Exception:  # noqa: BLE001 - best effort only
                history = None
            if history is not None:
                return history

        required = (request.required_input_type or "").strip().lower()
        wants_split = required in SPLIT_BUNDLE_CONTAINERS

        order: list[str | None] = [request.source] if request.source else [None]
        if wants_split:
            order.extend(source for source in self.source_retry_order if source != request.source)

        attempts: list[_DownloadAttempt] = []
        errors: list[str] = []
        used_sources: set[str] = set()
        for source in order:
            if source and source in used_sources:
                continue
            before = {item.name for item in output_dir.iterdir() if item.is_file()}
            try:
                attempt = await self._download_once(request, output_dir, before, source)
            except AcquisitionError as exc:
                errors.append(str(exc))
                continue
            actual_source = str(attempt.payload.get("source") or source or "").strip().lower()
            if actual_source:
                used_sources.add(actual_source)
            attempts.append(attempt)
            if not wants_split or is_split_bundle_container(attempt.container):
                break

        chosen: _DownloadAttempt | None = None
        if wants_split:
            chosen = next(
                (attempt for attempt in attempts if is_split_bundle_container(attempt.container)),
                None,
            )
        if chosen is None and attempts:
            chosen = attempts[0]
        if chosen is None:
            detail = "; ".join(errors) or "no artifact was produced"
            raise AcquisitionError(
                f"justapk could not download {request.package_name}: {detail}"
            )

        expected_sha = (
            chosen.payload.get("sha256") if isinstance(chosen.payload, dict) else None
        )
        label = str(chosen.payload.get("source") or request.source or "auto")
        return _finalize(
            path=chosen.artifact,
            source=f"justapk:{label}",
            request=request,
            command=chosen.command,
            stdout=chosen.stdout,
            expected_sha256=normalize_fingerprint(expected_sha) or None,
        )


class ManualUploadAdapter(AcquisitionAdapter):
    """Use an APK/APKM uploaded through ``POST /api/originals``."""

    name = "manual"

    def __init__(self, *, input_path: str | Path | None = None) -> None:
        self.input_path = Path(input_path) if input_path else None

    async def acquire(self, request: AcquisitionRequest) -> AcquisitionResult:
        path = Path(request.input_path or self.input_path or "")
        if not path or not path.is_file():
            raise AcquisitionError(
                f"manual upload required: no artifact available for {request.package_name}"
            )
        return _finalize(
            path=path,
            source="manual",
            request=request,
            command=[],
            stdout="",
        )


def adapter_for(
    source: str | None,
    *,
    justapk_binary: str | None = None,
    manual_path: str | Path | None = None,
) -> AcquisitionAdapter:
    normalized = (source or "justapk").strip().lower()
    if normalized in {"justapk", "auto", ""}:
        return JustApkAdapter(binary=justapk_binary)
    if normalized in {"manual", "upload"}:
        return ManualUploadAdapter(input_path=manual_path)
    raise AcquisitionError(f"unsupported acquisition source: {source!r}")


# ---------------------------------------------------------------------------
# Signature verification of the patched output
# ---------------------------------------------------------------------------
@dataclass
class SignerInfo:
    verified: bool
    cert_sha256: str | None = None
    cert_dn: str | None = None
    detail: str = ""


def verify_signer(apk_path: str | Path, *, apksigner: str | None = None) -> SignerInfo:
    """``apksigner verify --print-certs`` on the patched output (SPEC §5-8)."""
    binary = apksigner or resolve_apksigner()
    if not binary:
        raise VerificationError(
            "apksigner was not found (Android build-tools v30+ is required). "
            "Set PATCHBAY_APKSIGNER or ANDROID_HOME."
        )
    proc = _run_capture([binary, "verify", "--print-certs", str(apk_path)], timeout=180.0)
    if proc is None:
        raise VerificationError("apksigner could not be executed")
    output = (proc.stdout or "") + (proc.stderr or "")
    cert = None
    match = re.search(r"certificate SHA-256 digest:\s*([0-9a-fA-F:]{64,95})", output)
    if match:
        cert = normalize_fingerprint(match.group(1))
    dn_match = re.search(r"certificate DN:\s*(.+)", output)
    return SignerInfo(
        verified=proc.returncode == 0,
        cert_sha256=cert,
        cert_dn=dn_match.group(1).strip() if dn_match else None,
        detail=output.strip()[:2000],
    )


# ---------------------------------------------------------------------------
# API-facing inspectors (``app.core.bridge`` candidates)
# ---------------------------------------------------------------------------
def inspect_file(path: str | Path) -> dict:
    """Inspect an uploaded APK/XAPK/APKM/APKS and return a JSON-ready dict.

    ``POST /api/originals`` uses this to display the *real* package/version and
    signer fingerprint before the file is attached to an app (SPEC §2.2).
    """
    artifact = Path(path)
    identity = read_identity(artifact)
    notes: list[str] = []
    if identity.read_from == "manifest.json":
        notes.append("identity read from bundle manifest.json (base APK unavailable)")
    if identity.cert_sha256 is None:
        notes.append("signer certificate could not be read (apksigner/androguard unavailable)")
    return {
        "path": str(artifact),
        "ext": artifact.suffix.lstrip(".").lower() or "apk",
        "container": identity.container,
        "package_name": identity.package_name,
        "version_code": identity.version_code,
        "version_name": identity.version_name,
        "cert_sha256": identity.cert_sha256,
        "sha256": sha256_file(artifact),
        "size": artifact.stat().st_size,
        "read_from": identity.read_from,
        "notes": notes,
    }


# Alias used by the API bridge fallback chain.
inspect = inspect_file
