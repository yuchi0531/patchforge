"""Unit tests for the service layer and the worker (SPEC §5).

Everything that talks to a subprocess, HTTP or the filesystem is mocked or
pointed at ``tmp_path``; no Java, justapk or fdroidserver is required.  The
database tests use an in-memory SQLite built from the SQLModel metadata, so
they exercise the real schema from ``app.models.tables``.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib
import json
import sys
import os
import stat
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import yaml
from sqlmodel import Session, SQLModel, create_engine, select

from app.models.tables import (
    App,
    Artifact,
    Build,
    BuildLog,
    OriginalApk,
    PatchBundle,
    PatchCatalog,
    PatchSource,
    Profile,
    Setting,
)
from app.services import acquisition, patcher, publisher, scheduler, sources
from app.services.paths import Paths
from app.services.proc import ProcessResult


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------
@pytest.fixture
def paths(tmp_path: Path) -> Paths:
    resolved = Paths(data=tmp_path / "data")
    resolved.ensure()
    return resolved


@pytest.fixture
def session() -> Session:
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)
    with Session(engine) as handle:
        yield handle


def run(coro):
    return asyncio.run(coro)


def fake_result(cmd: list[str] | None = None, *, rc: int = 0, stdout: str = "", stderr: str = "") -> ProcessResult:
    return ProcessResult(cmd=list(cmd or []), returncode=rc, stdout=stdout, stderr=stderr)


def make_xapk(path: Path, *, package: str, version_code: int, version_name: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            "manifest.json",
            json.dumps(
                {
                    "package_name": package,
                    "version_code": version_code,
                    "version_name": version_name,
                }
            ),
        )
    return path


# ---------------------------------------------------------------------------
# sources.py
# ---------------------------------------------------------------------------
def test_normalize_download_url_completes_scheme():
    assert sources.normalize_download_url("github.com/MorpheApp/morphe-patches/patches-2.4.0.mpp").startswith("https://")
    assert sources.normalize_download_url("//example.com/a.mpp") == "https://example.com/a.mpp"
    assert sources.normalize_download_url("https://example.com/a.mpp") == "https://example.com/a.mpp"


def test_manifest_url_for_github_and_deep_link():
    url = sources.manifest_url_for("github.com/MorpheApp/morphe-patches")
    assert url == "https://raw.githubusercontent.com/MorpheApp/morphe-patches/main/patches-bundle.json"
    deep = sources.manifest_url_for(
        "https://morphe.software/add-source?github=crimera/piko&name=piko"
    )
    assert deep == "https://raw.githubusercontent.com/crimera/piko/main/patches-bundle.json"
    direct = sources.manifest_url_for("https://example.com/patches-bundle.json")
    assert direct == "https://example.com/patches-bundle.json"
    assert sources.patches_list_url_for(direct).endswith("/patches-list.json")


def test_patches_list_parsing_and_catalog_upsert(session: Session):
    payload = {
        "version": "2.4.0",
        "patches": [
            {
                "name": "Hide ads",
                "description": "removes ads",
                "default": True,
                "category": "Ads",
                "compatiblePackages": [
                    {
                        "packageName": "com.google.android.youtube",
                        "name": "YouTube",
                        "apkFileType": "APK_REQUIRED",
                        "targets": [{"version": "21.47.483", "versionCodes": [1561317016]}],
                    }
                ],
                "options": [],
            },
            {
                "name": "Clone app",
                "default": False,
                "category": "Utility",
                "compatiblePackages": [],
            },
        ],
    }
    patches = sources.parse_patches_list(payload)
    assert [patch.name for patch in patches] == ["Hide ads", "Clone app"]
    assert patches[0].default_enabled is True
    assert patches[0].apk_file_type == "APK_REQUIRED"
    assert patches[0].description == "removes ads"
    assert patches[0].app_display_name == "YouTube"

    bundle = PatchBundle(
        source_id=1,
        version="2.4.0",
        mpp_path="/tmp/a.mpp",
        sha256="0" * 64,
        created_at=datetime.now(timezone.utc),
    )
    session.add(bundle)
    session.commit()

    update = sources.update_catalog(session, int(bundle.id or 0), patches, commit=True)
    rows = session.exec(select(PatchCatalog)).all()
    assert update.total == 2
    assert len(rows) == 2
    assert {row.package_name for row in rows} == {"com.google.android.youtube", "*"}
    first = session.exec(select(PatchCatalog).where(PatchCatalog.patch_name == "Hide ads")).first()
    assert first.default_enabled is True
    assert json.loads(first.compatible_versions) == ["21.47.483"]

    # Re-ingesting an empty list removes stale rows (patch dropped upstream).
    update2 = sources.update_catalog(session, int(bundle.id or 0), [], commit=True)
    assert update2.removed == 2
    assert session.exec(select(PatchCatalog)).all() == []


def test_parse_list_versions_output():
    text = "\n".join(
        [
            "Supported versions for com.google.android.youtube:",
            "21.47.483🧪 (128 patches)",
            "21.30.216 (120 patches)",
            "junk line",
            "21.30.216 (120 patches)",
        ]
    )
    versions = sources.parse_list_versions_output(text)
    assert [version.version_name for version in versions] == ["21.47.483", "21.30.216"]
    assert versions[0].experimental is True
    assert versions[0].patch_count == 128


def test_parse_list_versions_output_ignores_cli_log_lines():
    text = "\n".join(
        [
            "INFO: Morphe data root: /opt/patchforge/bin/morphe-data (JAR-adjacent)",
            "WARN: No compatible versions found in: /opt/patchforge/data/bundles/2/3.12.0-dev.9.mpp",
            "1.16.40 [versionCodes: 11640] (3 patches)",
        ]
    )
    versions = sources.parse_list_versions_output(text)
    assert [version.version_name for version in versions] == ["1.16.40"]
    assert versions[0].patch_count == 3

    warn_only = sources.parse_list_versions_output(
        "WARN: No compatible versions found in: /opt/patchforge/data/bundles/2/3.12.0-dev.9.mpp"
    )
    assert warn_only == []


def test_parse_list_versions_output_rejects_archive_tokens():
    text = "\n".join(
        [
            "2.4.0.mpp (3 patches)",
            "3.12.0-dev.9.apk",
            "1.16.40 (3 patches)",
        ]
    )
    versions = sources.parse_list_versions_output(text)
    assert [version.version_name for version in versions] == ["1.16.40"]


def test_list_versions_args_use_patches_flag():
    args = sources.build_list_versions_args(
        cli_jar="/bin/morphe.jar",
        mpp_paths=["/tmp/a.mpp", "/tmp/b.mpp"],
        package_name="com.google.android.youtube",
    )
    assert args[3:5] == ["list-versions", "--patches=/tmp/a.mpp"]
    assert "--patches=/tmp/b.mpp" in args
    assert "-p" not in args
    assert args[-1] == "-x"
    assert args[args.index("-f") + 1] == "com.google.android.youtube"


def test_sha256_pin_detects_mismatch(tmp_path: Path):
    target = tmp_path / "bundle.mpp"
    target.write_bytes(b"bundle-bytes")
    actual = sources.sha256_file(target)
    ok = sources.verify_sha256(target, "sha256:" + actual.upper())
    assert ok.ok and ok.actual == actual
    bad = sources.verify_sha256(target, "0" * 64)
    assert not bad.ok


def test_key_pinning_rejects_change():
    key_a = "-----BEGIN PGP PUBLIC KEY BLOCK-----\nabc\n-----END PGP PUBLIC KEY BLOCK-----"
    key_b = "-----BEGIN PGP PUBLIC KEY BLOCK-----\ndef\n-----END PGP PUBLIC KEY BLOCK-----"
    source = SimpleNamespace(pinned_pubkey=None)
    fingerprint, newly = sources.ensure_pinned_key(source, key_a)
    assert fingerprint and newly
    same, newly_again = sources.ensure_pinned_key(source, key_a)
    assert same == fingerprint and not newly_again
    with pytest.raises(sources.SourceKeyChangedError):
        sources.ensure_pinned_key(source, key_b)


def test_sha256_adapter_and_process_helpers():
    args = acquisition.build_justapk_download_args("com.example.app", "/tmp/out")
    assert "--no-convert" in args
    assert "-v" not in args and "--app-version" not in args
    assert args[-2:] == ["-o", "/tmp/out"]


# ---------------------------------------------------------------------------
# acquisition.py
# ---------------------------------------------------------------------------
def test_justapk_adapter_verifies_manifest_fallback(tmp_path: Path, monkeypatch):
    apk = make_xapk(
        tmp_path / "com.example.app-1.2.3.xapk",
        package="com.example.app",
        version_code=123,
        version_name="1.2.3",
    )
    sha = acquisition.sha256_file(apk)
    captured: dict[str, list[str]] = {}

    async def fake_run(cmd, *, timeout=None, env=None, log_path=None, on_line=None, on_start=None):
        captured["cmd"] = list(cmd)
        return fake_result(
            list(cmd),
            stdout="Trying apk20...\n"
            + json.dumps({"path": str(apk), "sha256": sha, "source": "apk20", "version": "1.2.3"}),
        )

    monkeypatch.setattr(acquisition, "run_process", fake_run)
    adapter = acquisition.JustApkAdapter(binary="justapk")
    request = acquisition.AcquisitionRequest(
        package_name="com.example.app",
        output_dir=tmp_path / "originals",
        require_supported=False,
    )
    result = run(adapter.acquire(request))
    assert captured["cmd"][:4] == ["justapk", "download", "com.example.app", "--no-convert"]
    assert result.path == apk
    assert result.identity.package_name == "com.example.app"
    assert result.identity.version_code == 123
    assert result.identity.version_name == "1.2.3"
    assert result.verification.package_ok
    assert result.verification.errors == []


def test_verification_requires_supported_version(tmp_path: Path):
    apk = make_xapk(tmp_path / "bundle.xapk", package="com.example.app", version_code=1, version_name="1.0.0")
    report = acquisition.verify_artifact(
        apk,
        expected_package="com.example.app",
        supported_versions=["2.0.0"],
        require_supported=True,
    )
    assert not report.ok
    assert any("not in the supported version list" in error for error in report.errors)

    forced = acquisition.verify_artifact(
        apk,
        expected_package="com.example.app",
        supported_versions=["2.0.0"],
        require_supported=True,
        force_latest=True,
    )
    assert forced.ok
    assert any("--force" in warning for warning in forced.warnings)


def test_manual_upload_adapter_rejects_missing_file(tmp_path: Path):
    adapter = acquisition.ManualUploadAdapter(input_path=None)
    request = acquisition.AcquisitionRequest(package_name="com.example.app", output_dir=tmp_path)
    with pytest.raises(acquisition.AcquisitionError):
        run(adapter.acquire(request))


# ---------------------------------------------------------------------------
# patcher.py
# ---------------------------------------------------------------------------
def _touch(path: Path, content: str = "{}") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def test_build_patch_args_follows_spec(tmp_path: Path):
    keystore = tmp_path / "app.keystore"
    keystore.write_bytes(b"ks")
    options = _touch(tmp_path / "options.json", "[]")
    mpp_a = _touch(tmp_path / "a.mpp")
    mpp_b = _touch(tmp_path / "b.mpp")
    apk = _touch(tmp_path / "in.apk", "apk")

    args = patcher.build_patch_args(
        cli_jar="/bin/morphe.jar",
        mpp_paths=[mpp_a, mpp_b],
        options_path=options,
        input_path=apk,
        output_path=tmp_path / "out.apk",
        result_path=tmp_path / "result.json",
        keystore=patcher.KeystoreConfig(path=keystore, storepass="sp", alias="server", keypass="kp"),
        scratch_dir=tmp_path / "scratch",
        force=True,
    )
    assert args.count("-p") == 2
    assert "--options-file" in args
    assert "--continue-on-error" in args
    assert "-r" in args and "-o" in args
    assert "--temporary-files-path" in args
    assert "--force" in args
    assert "--unsigned" not in args
    for forbidden in ("-e", "-d", "-O", "--exclusive", "--ei", "--di"):
        assert forbidden not in args
    assert args[-1] == str(apk)
    patcher.validate_patch_args(args)

    no_scratch = patcher.build_patch_args(
        cli_jar="/bin/morphe.jar",
        mpp_paths=[mpp_a],
        options_path=options,
        input_path=apk,
        output_path=tmp_path / "out2.apk",
        result_path=tmp_path / "result2.json",
        keystore=patcher.KeystoreConfig(
            path=keystore, storepass="sp", alias="server", keypass="kp"
        ),
    )
    assert "--temporary-files-path" in no_scratch
    scratch_index = no_scratch.index("--temporary-files-path")
    assert no_scratch[scratch_index + 1].endswith("scratch")


def test_validate_patch_args_rejects_forbidden_flags():
    with pytest.raises(patcher.ArgumentRuleError):
        patcher.validate_patch_args(["java", "-jar", "m.jar", "patch", "-e", "Hide ads"])
    with pytest.raises(patcher.ArgumentRuleError):
        patcher.validate_patch_args(["java", "-jar", "m.jar", "patch", "--unsigned"])


def test_options_file_keeps_user_opt_out():
    payload = [
        {
            "meta": {"source": "/tmp/a.mpp", "sha256": "abc"},
            "patches": {"Hide ads": {"enabled": True}, "Clone app": {"enabled": False}},
        },
        {
            "meta": {"source": "/tmp/b.mpp", "sha256": "def"},
            "patches": {"Copy media link": {"enabled": True}},
        },
    ]
    view = patcher.OptionsFile(bundles=payload)
    assert view.patch_count() == 3
    assert view.enabled_patch_names("/tmp/a.mpp") == ["Hide ads"]
    assert view.set_enabled("Hide ads", False, source="/tmp/a.mpp")
    assert view.enabled_patch_names("/tmp/a.mpp") == []
    assert view.sources == ["/tmp/a.mpp", "/tmp/b.mpp"]


def test_merge_options_invokes_options_create(tmp_path: Path, monkeypatch):
    mpp = _touch(tmp_path / "a.mpp")
    jar = _touch(tmp_path / "morphe.jar", "jar")
    target = tmp_path / "options.json"
    captured: dict[str, object] = {}

    async def fake_run(cmd, *, timeout=None, env=None, log_path=None, on_line=None, on_start=None):
        captured["cmd"] = list(cmd)
        captured["env"] = dict(env or {})
        _touch(
            target,
            json.dumps(
                [
                    {
                        "meta": {"source": str(mpp), "sha256": "x"},
                        "patches": {"Hide ads": {"enabled": True}, "Clone app": {"enabled": False}},
                    }
                ]
            ),
        )
        return fake_result(list(cmd))

    monkeypatch.setattr(patcher, "run_process", fake_run)
    result = run(
        patcher.merge_options(
            cli_jar=jar,
            mpp_paths=[mpp],
            options_path=target,
            package_name="com.google.android.youtube",
            morphe_data_dir=tmp_path / "morphe-data",
        )
    )
    assert captured["cmd"][3:5] == ["options-create", f"--patches={mpp}"]
    assert all(flag not in captured["cmd"] for flag in ("-e", "-d", "-O", "--exclusive", "--ei", "--di"))
    assert captured["env"]["MORPHE_DATA_DIR"].endswith("morphe-data")
    assert result.created is True
    assert result.patch_count == 2
    assert result.sources == [str(mpp)]


def test_parse_result_json_tolerates_shapes():
    payload = {
        "success": True,
        "appliedPatches": ["Hide ads", {"name": "Clone app"}],
        "failedPatches": [],
        "packageVersion": "21.47.483",
    }
    result = patcher.parse_result_json(payload)
    assert result.applied == ["Hide ads", "Clone app"]
    assert result.success and result.failure_count == 0
    assert result.package_version == "21.47.483"

    failed = patcher.parse_result_json(
        {"success": False, "appliedPatches": [], "errors": ["boom"], "failedPatches": [{"name": "X"}]}
    )
    assert failed.success is False
    assert failed.failure_count == 2


# ---------------------------------------------------------------------------
# publisher.py
# ---------------------------------------------------------------------------
def test_render_config_requires_repo_suffix_and_env_passwords(tmp_path: Path):
    with pytest.raises(publisher.PublisherError):
        publisher.render_config(
            repo_url="https://patchforge.lan/fdroid",
            repo_name="PatchForge",
            keystore_path=tmp_path / "k.p12",
        )
    text = publisher.render_config(
        repo_url="https://patchforge.lan/fdroid/repo",
        repo_name="PatchForge",
        repo_description="LAN repo",
        keystore_path=tmp_path / "k.p12",
    )
    assert "repo_url: https://patchforge.lan/fdroid/repo" in text
    # fdroidserver's expand_env_dict expects a YAML mapping, not a quoted string.
    assert "'{env:" not in text
    assert "keystorepass: {env: PATCHBAY_REPO_KEYSTOREPASS}" in text
    assert "keypass: {env: PATCHBAY_REPO_KEYSTOREPASS}" in text
    payload = yaml.safe_load(text)
    assert payload["keystorepass"] == {"env": "PATCHBAY_REPO_KEYSTOREPASS"}
    assert payload["keypass"] == {"env": "PATCHBAY_REPO_KEYSTOREPASS"}


def test_write_config_yml_is_private(tmp_path: Path):
    target = publisher.write_config_yml(
        tmp_path / "fdroid" / "config.yml",
        repo_url="https://patchforge.lan/fdroid/repo",
        repo_name="PatchForge",
        keystore_path=tmp_path / "keys" / "repo.p12",
    )
    assert target.is_file()
    assert stat.S_IMODE(target.stat().st_mode) == 0o600


def test_render_metadata_spec_fields():
    text = publisher.render_metadata(
        summary="A" * 120,
        categories=["Internet", "Tools"],
        license="GPL-3.0-only",
        allowed_signing_keys=["sha256:" + "AB" * 32],
        current_version_code=123,
    )
    assert "UpdateCheckMode: Static" in text
    assert "CurrentVersionCode: 123" in text
    assert "AllowedAPKSigningKeys:\n- " + "ab" * 32 in text
    assert len(text.split("Summary: ")[1].splitlines()[0]) <= 80
    with pytest.raises(publisher.PublisherError):
        publisher.render_metadata(summary="x", allowed_signing_keys=["not-a-hash"])


def test_place_apk_is_atomic_and_keeps_backup(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    old = repo / "com.example.patched_1.apk"
    old.write_bytes(b"old-apk")
    new = tmp_path / "out.apk"
    new.write_bytes(b"new-apk")

    placement = publisher.place_apk(
        repo_dir=repo,
        package_name="com.example.patched",
        version_code=1,
        source_apk=new,
    )
    assert placement.destination.read_bytes() == b"new-apk"
    assert placement.replaced and placement.backup and placement.backup.is_file()
    placement.restore()
    assert placement.destination.read_bytes() == b"old-apk"


def test_parse_index_fingerprint_variants():
    coloured = "Signing repo...\nSHA-256: " + ":".join(["ab"] * 32) + "\n"
    assert publisher.parse_index_fingerprint(coloured) == "ab" * 32
    plain = "Fingerprint: " + "CD" * 32
    assert publisher.parse_index_fingerprint(plain) == "cd" * 32
    assert publisher.parse_index_fingerprint("nothing here") is None


def test_publish_apk_restores_previous_artifact_on_index_failure(tmp_path: Path, paths: Paths, monkeypatch):
    repo = paths.repo
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "index-v1.json").write_text("{}", encoding="utf-8")
    existing = repo / "com.example.patched_1.apk"
    existing.write_bytes(b"old-apk")
    new = tmp_path / "out.apk"
    new.write_bytes(b"new-apk")

    async def failing_update(*, fdroid_dir, create_metadata=False, **kwargs):
        return publisher.FdroidUpdateResult(
            returncode=1,
            stdout="",
            stderr="KeyError: 'apksigner'",
            created_metadata=create_metadata,
            index_generated=False,
            fingerprint=None,
        )

    monkeypatch.setattr(publisher, "run_fdroid_update", failing_update)
    request = publisher.PublishRequest(
        app_name="Example",
        output_package_name="com.example.patched",
        output_version_code=1,
        output_version_name="1.0.0",
        signed_apk=new,
        signer_sha256="ab" * 32,
        fdroid_dir=paths.fdroid,
        summary="Example patched",
    )
    with pytest.raises(publisher.PublisherError) as excinfo:
        run(publisher.publish_apk(request, paths=paths))
    assert "previous artifact restored=True" in str(excinfo.value)
    assert existing.read_bytes() == b"old-apk"


# ---------------------------------------------------------------------------
# scheduler.py
# ---------------------------------------------------------------------------
def _profile(**overrides):
    base = dict(
        id=1,
        app_id=1,
        name="default",
        enabled_sources_json=json.dumps([3, 1]),
        options_path=None,
        output_package_id="com.example.patched",
        force=False,
        acknowledged_multi_source=False,
        auto_apply=True,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def test_compute_profile_hash_tracks_options_and_sources(tmp_path: Path):
    options = tmp_path / "options.json"
    options.write_text("[]", encoding="utf-8")
    first = scheduler.compute_profile_hash(_profile(options_path=str(options)))
    same = scheduler.compute_profile_hash(_profile(options_path=str(options)))
    assert first == same

    options.write_text('[{"patches": {}}]', encoding="utf-8")
    changed = scheduler.compute_profile_hash(_profile(options_path=str(options)))
    assert changed != first

    reordered_sources = scheduler.compute_profile_hash(
        _profile(options_path=str(options), enabled_sources_json=json.dumps([1, 3]))
    )
    assert reordered_sources == changed  # source order is normalised


def test_is_source_due_honours_interval():
    now = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)
    source = SimpleNamespace(last_checked_at=now - timedelta(minutes=30), check_interval_minutes=360)
    assert not scheduler.is_source_due(source, now=now)
    due = SimpleNamespace(last_checked_at=now - timedelta(hours=7), check_interval_minutes=360)
    assert scheduler.is_source_due(due, now=now)
    fresh = SimpleNamespace(last_checked_at=None, check_interval_minutes=360)
    assert scheduler.is_source_due(fresh, now=now)


def _seed_app(session: Session, paths: Paths, *, bundle_version: str, source_sha: str) -> tuple[App, Profile, PatchSource]:
    source = PatchSource(
        name="morphe-patches",
        kind="github",
        repo_url="github.com/MorpheApp/morphe-patches",
        channel="stable",
        enabled=True,
        check_interval_minutes=360,
        last_version=bundle_version,
        last_checked_at=datetime.now(timezone.utc),
    )
    session.add(source)
    session.commit()

    mpp = paths.bundles / str(source.id) / "bundle.mpp"
    mpp.parent.mkdir(parents=True, exist_ok=True)
    mpp.write_bytes(b"mpp")
    bundle = PatchBundle(
        source_id=int(source.id or 0),
        version=bundle_version,
        mpp_path=str(mpp),
        sha256=source_sha,
        created_at=datetime.now(timezone.utc),
    )
    session.add(bundle)

    app = App(
        package_name="com.google.android.youtube",
        display_name="YouTube",
        enabled=True,
        acquisition_source="justapk",
        version_policy="latest_supported",
        auto_patch=True,
    )
    session.add(app)
    session.commit()

    options = paths.profiles / "profile-1.json"
    options.parent.mkdir(parents=True, exist_ok=True)
    options.write_text("[]", encoding="utf-8")
    profile = Profile(
        app_id=int(app.id or 0),
        name="default",
        enabled_sources_json=json.dumps([int(source.id or 0)]),
        options_path=str(options),
        acknowledged_multi_source=False,
        auto_apply=True,
        force=False,
        output_package_id="com.google.android.youtube.patched",
    )
    session.add(profile)
    session.commit()
    return app, profile, source


def test_scan_once_queues_only_on_diff(session: Session, paths: Paths):
    app, profile, source = _seed_app(session, paths, bundle_version="2.4.0", source_sha="a" * 64)
    versions = [sources.SupportedVersion("21.47.483", 128, True)]

    def lister(_app, _bundles):
        return versions

    report = run(
        scheduler.scan_once(
            session,
            paths=paths,
            refresh_sources=False,
            version_lister=lister,
        )
    )
    assert report.builds_queued and len(report.builds_queued) == 1
    build = session.get(Build, report.builds_queued[0])
    assert build is not None and build.status == "queued" and build.trigger == "scheduled"
    payload = json.loads(build.bundle_versions_json)
    assert payload["bundles"][0]["version"] == "2.4.0"
    assert payload["profile_hash"]

    # Same state, but the queued build is already waiting.
    report2 = run(
        scheduler.scan_once(session, paths=paths, refresh_sources=False, version_lister=lister)
    )
    assert report2.builds_queued == []
    assert "already queued" in report2.skipped[0]["reason"]

    # Pretend the queued build published successfully: no diff -> skipped.
    build.status = "published"
    build.finished_at = datetime.now(timezone.utc)
    session.add(build)
    session.commit()
    report3 = run(
        scheduler.scan_once(session, paths=paths, refresh_sources=False, version_lister=lister)
    )
    assert report3.builds_queued == []
    assert report3.skipped[0]["reason"] == "no diff (published)"

    # Bundle update -> diff -> new build.
    source.last_version = "2.5.0"
    bundle = session.exec(select(PatchBundle)).all()[-1]
    bundle.version = "2.5.0"
    bundle.sha256 = "b" * 64
    session.add(source)
    session.add(bundle)
    session.commit()

    def lister_new(_app, _bundles):
        return [sources.SupportedVersion("21.48.0", 130, True)]

    report4 = run(
        scheduler.scan_once(session, paths=paths, refresh_sources=False, version_lister=lister_new)
    )
    assert len(report4.builds_queued) == 1
    assert "21.47.483" not in json.loads(
        session.get(Build, report4.builds_queued[0]).bundle_versions_json
    )["supported_versions"]


def test_scheduler_status_payload(session: Session, paths: Paths):
    _seed_app(session, paths, bundle_version="1.0.0", source_sha="c" * 64)
    status = scheduler.scheduler_status(session)
    assert status["monitored_apps"] == 1
    assert status["auto_apply_profiles"] == 1
    assert status["interval_minutes"] == 360
    assert "next_check_at" in status


# ---------------------------------------------------------------------------
# worker
# ---------------------------------------------------------------------------
def test_recover_stale_builds(session: Session):
    worker_main = importlib.import_module("app.worker.main")

    profile = Profile(app_id=1, name="p", enabled_sources_json="[]", auto_apply=True)
    session.add(profile)
    session.commit()
    for status in ("running", "fetching", "patching", "publishing"):
        session.add(Build(profile_id=int(profile.id or 0), trigger="manual", status=status, bundle_versions_json="{}"))
    session.add(Build(profile_id=int(profile.id or 0), trigger="manual", status="queued", bundle_versions_json="{}"))
    session.commit()

    recovered = worker_main.recover_stale_builds(session)
    assert len(recovered) == 4
    rows = session.exec(select(Build)).all()
    assert sorted(row.status for row in rows) == ["failed"] * 4 + ["queued"]
    failed = [row for row in rows if row.status == "failed"]
    assert all(row.error == "interrupted by restart" for row in failed)
    assert all(row.pid is None for row in failed)
    logs = session.exec(select(BuildLog).where(BuildLog.step == "recover")).all()
    assert len(logs) == 4


def test_write_heartbeat_and_evaluate(tmp_path: Path):
    import app.worker.healthcheck as healthcheck
    worker_main = importlib.import_module("app.worker.main")

    target = tmp_path / "worker-heartbeat.json"
    payload = worker_main.write_heartbeat(target, status="idle", now=datetime.now(timezone.utc))
    assert target.is_file()
    assert payload["status"] == "idle"

    fresh = healthcheck.evaluate_heartbeat(
        payload, max_age_seconds=120, now=datetime.now(timezone.utc), check_pid=False
    )
    assert fresh.ok and fresh.age_seconds is not None

    stale = healthcheck.evaluate_heartbeat(
        payload,
        max_age_seconds=10,
        now=datetime.now(timezone.utc) + timedelta(minutes=5),
        check_pid=False,
    )
    assert not stale.ok and "stale heartbeat" in stale.detail
    assert not healthcheck.evaluate_heartbeat(None).ok


def test_executor_marks_build_failed_when_profile_missing(tmp_path: Path, paths: Paths):
    worker_main = importlib.import_module("app.worker.main")
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)

    def factory():
        return Session(engine, expire_on_commit=False)

    with factory() as session:
        build = Build(profile_id=999, trigger="manual", status="queued", bundle_versions_json="{}")
        session.add(build)
        session.commit()
        build_id = int(build.id or 0)

    executor = worker_main.BuildExecutor(
        paths=paths,
        session_factory=factory,
        worker_settings=worker_main.WorkerSettings(once=True, scheduler_enabled=False),
    )
    assert run(executor.execute(build_id)) is False

    with factory() as session:
        row = session.get(Build, build_id)
        assert row is not None
        assert row.status == "failed"
        assert "profile 999 not found" in (row.error or "")
        log = session.exec(select(BuildLog).where(BuildLog.build_id == build_id)).all()
        assert any(entry.step == "load-profile" and entry.level == "error" for entry in log)
    assert paths.build_dir(build_id).is_dir()


def test_claim_next_build_sets_running(session: Session):
    worker_main = importlib.import_module("app.worker.main")
    profile = Profile(app_id=1, name="p", enabled_sources_json="[]", auto_apply=True)
    session.add(profile)
    session.commit()
    session.add(Build(profile_id=int(profile.id or 0), trigger="manual", status="queued", bundle_versions_json="{}"))
    session.commit()

    claimed = worker_main.claim_next_build(session)
    assert claimed is not None
    assert claimed.status == "running"
    assert claimed.started_at is not None
    assert worker_main.claim_next_build(session) is None


def test_refresh_source_pins_key_downloads_bundle_and_catalog(
    session: Session, paths: Paths
):
    public_key = (
        "-----BEGIN PGP PUBLIC KEY BLOCK-----\n\nYWJjZGVm\n"
        "-----END PGP PUBLIC KEY BLOCK-----\n"
    )
    mpp_bytes = b"mpp-bytes-for-test"
    patches = {
        "version": "2.4.0",
        "patches": [
            {
                "name": "Hide ads",
                "default": True,
                "category": "Ads",
                "compatiblePackages": [
                    {"packageName": "com.google.android.youtube", "apkFileType": "APK_REQUIRED"}
                ],
            }
        ],
    }
    manifest = {
        "version": "2.4.0",
        # Scheme-less on purpose: the official bundle ships it like this.
        "download_url": "example.test/patches-2.4.0.mpp",
        "public_key": public_key,
        "signature_download_url": None,
    }

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("patches-bundle.json"):
            return httpx.Response(200, json=manifest)
        if path.endswith("patches-2.4.0.mpp"):
            return httpx.Response(200, content=mpp_bytes)
        if path.endswith("patches-list.json"):
            return httpx.Response(200, json=patches)
        return httpx.Response(404)

    source = PatchSource(
        name="example",
        kind="manifest",
        manifest_url="https://example.test/patches-bundle.json",
        enabled=True,
    )
    session.add(source)
    session.commit()

    async def refresh():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await sources.refresh_source(session, source, paths=paths, client=client)

    result = run(refresh())
    assert result["version"] == "2.4.0"
    assert result["sha256"] == hashlib.sha256(mpp_bytes).hexdigest()
    assert result["new_bundle"] is True
    assert result["catalog_count"] == 1
    assert source.pinned_pubkey == sources.key_fingerprint(public_key)
    assert Path(result["mpp_path"]).read_bytes() == mpp_bytes
    assert session.exec(select(PatchCatalog)).all()

    # Same key again: no new bundle row, key stays pinned.
    again = run(refresh())
    assert again["new_bundle"] is False
    assert again["sha256"] == result["sha256"]

    # A different key must be refused (TOFU).
    manifest["public_key"] = public_key.replace("YWJjZGVm", "ZmVkY2Jh")
    with pytest.raises(sources.SourceKeyChangedError):
        run(refresh())


def test_pipeline_publishes_and_records_artifact(
    session: Session, tmp_path: Path, paths: Paths, monkeypatch
):
    """End-to-end orchestration with every external call stubbed out."""
    worker_main = importlib.import_module("app.worker.main")
    app, profile, source = _seed_app(session, paths, bundle_version="2.4.0", source_sha="a" * 64)
    bundle = session.exec(select(PatchBundle)).all()[-1]
    app_id = int(app.id or 0)

    build = Build(
        profile_id=int(profile.id or 0),
        trigger="manual",
        status="queued",
        bundle_versions_json="{}",
    )
    session.add(build)
    session.commit()
    build_id = int(build.id or 0)

    input_artifact = make_xapk(
        paths.originals / app.package_name / "in.xapk",
        package=app.package_name,
        version_code=1,
        version_name="1.0.0",
    )

    async def fake_refresh(session_arg, source_arg, settings=None, **kwargs):
        return {
            "source_id": int(source.id or 0),
            "version": "2.4.0",
            "sha256": "a" * 64,
            "new_bundle": False,
            "signature": {"detail": "sha256 pin only"},
            "catalog_count": 1,
        }

    async def fake_merge(**kwargs):
        target = Path(kwargs["options_path"])
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text('[{"meta": {"source": "%s"}, "patches": {"Hide ads": {"enabled": true}}}]' % bundle.mpp_path)
        return patcher.OptionsMergeResult(
            options_path=str(target),
            sources=[str(bundle.mpp_path)],
            patch_count=1,
            before_sha256=None,
            after_sha256="f" * 64,
            created=True,
            changed=True,
        )

    async def fake_resolve_versions(session_arg, app_arg, bundles_arg, **kwargs):
        versions = [sources.SupportedVersion("1.0.0", 1, False)]
        sources.store_supported_versions(app_arg, versions)
        session_arg.add(app_arg)
        session_arg.commit()
        return versions

    identity = acquisition.ApkIdentity(
        package_name=app.package_name,
        version_code=1,
        version_name="1.0.0",
        cert_sha256="cd" * 32,
        container="xapk",
        read_from="manifest.json",
    )
    report = acquisition.VerificationReport(
        identity=identity, package_ok=True, cert_ok=None, supported=True, errors=[], warnings=[]
    )
    acquired = acquisition.AcquisitionResult(
        path=input_artifact,
        source="justapk:apk20",
        container="xapk",
        sha256=acquisition.sha256_file(input_artifact),
        size=input_artifact.stat().st_size,
        identity=identity,
        verification=report,
    )

    class FakeAdapter:
        async def acquire(self, request):
            return acquired

    monkeypatch.setattr(acquisition, "adapter_for", lambda *a, **k: FakeAdapter())
    monkeypatch.setattr(sources, "refresh_source", fake_refresh)
    monkeypatch.setattr(patcher, "merge_options", fake_merge)
    monkeypatch.setattr(sources, "resolve_app_supported_versions", fake_resolve_versions)

    class FakeRunner:
        def __init__(self, request):
            self.request = request
            self.pid = None

        def cancel(self):
            return False

        async def run(self):
            self.request.output_path.write_bytes(b"patched-apk")
            return patcher.PatchOutcome(
                process=fake_result(list(self.request.cli_jar.__str__()), rc=0),
                result=patcher.PatchResult(
                    success=True, applied=["Hide ads"], package_version="1.0.0"
                ),
                output_path=self.request.output_path,
                output_exists=True,
            )

    monkeypatch.setattr(patcher, "PatchRunner", FakeRunner)

    async def fake_resign(**kwargs):
        return patcher.ResignResult(apk_path=Path(kwargs["apk_path"]), returncode=0)

    monkeypatch.setattr(patcher, "resign_apk", fake_resign)
    monkeypatch.setenv("PATCHBAY_KEYSTORE_PATH", str(paths.keys / "app.keystore"))
    monkeypatch.setenv("PATCHBAY_KEYSTORE_STOREPASS", "store")
    monkeypatch.setenv("PATCHBAY_KEYSTORE_KEYPASS", "key")
    (paths.keys / "app.keystore").write_bytes(b"keystore")

    monkeypatch.setattr(
        acquisition,
        "verify_signer",
        lambda path, **kwargs: acquisition.SignerInfo(
            verified=True,
            cert_sha256="ef" * 32,
            cert_dn="CN=PatchForge",
            detail="ok",
        ),
    )
    monkeypatch.setattr(
        acquisition,
        "read_identity",
        lambda path, **kwargs: acquisition.ApkIdentity(
            package_name=app.package_name,
            version_code=1,
            version_name="1.0.0",
            cert_sha256="ef" * 32,
            container="apk",
            read_from="aapt",
        ),
    )

    async def fake_publish(request, paths=None):
        destination = request.fdroid_dir / "repo" / "published.apk"
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(b"published")
        return publisher.PublishResult(
            apk_path=destination,
            version_code=request.output_version_code,
            metadata_path=request.fdroid_dir / "metadata" / "x.yml",
            index_generated=True,
            fingerprint="ab" * 32,
        )

    monkeypatch.setattr(publisher, "publish_apk", fake_publish)

    executor = worker_main.BuildExecutor(
        paths=paths,
        session_factory=lambda: session,
        worker_settings=worker_main.WorkerSettings(once=True, scheduler_enabled=False),
        cli_jar=tmp_path / "morphe.jar",
    )

    assert run(executor.execute(build_id)) is True

    session.expire_all()
    stored = session.get(Build, build_id)
    assert stored is not None
    assert stored.status == "published"
    assert stored.upstream_version_code == 1
    assert stored.output_sha256
    assert stored.pid is None
    payload = json.loads(stored.bundle_versions_json)
    assert payload["supported_versions"] == ["1.0.0"]
    assert payload["bundles"][0]["version"] == "2.4.0"

    artifacts = session.exec(select(Artifact).where(Artifact.build_id == build_id)).all()
    assert len(artifacts) == 1
    assert artifacts[0].published is True
    assert artifacts[0].version_code == 1
    assert artifacts[0].signer_sha256 == "ef" * 32

    originals = session.exec(select(OriginalApk).where(OriginalApk.app_id == app_id)).all()
    assert len(originals) == 1
    assert originals[0].version_code == 1

    steps = [row.step for row in session.exec(select(BuildLog).where(BuildLog.build_id == build_id)).all()]
    for expected in (
        "resolve-bundles",
        "merge-options",
        "resolve-versions",
        "acquire",
        "patch",
        "resign",
        "verify",
        "publish",
        "record",
    ):
        assert expected in steps, (expected, steps)


def test_ensure_repo_keystore_uses_env_passwords(tmp_path: Path, monkeypatch):
    target = tmp_path / "repo.keystore"
    monkeypatch.setenv("PATCHBAY_REPO_KEYSTOREPASS", "store")
    monkeypatch.setenv("PATCHBAY_REPO_KEYPASS", "key")
    captured: dict[str, list[str]] = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = list(cmd)
        target.write_bytes(b"pkcs12")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(publisher.subprocess, "run", fake_run)
    assert publisher.ensure_repo_keystore(keystore_path=target, alias="repo", dname="CN=x") is True
    assert "-genkeypair" in captured["cmd"]
    assert str(target) in captured["cmd"]
    assert stat.S_IMODE(target.stat().st_mode) == 0o600

    # An existing keystore is never regenerated.
    assert publisher.ensure_repo_keystore(keystore_path=target, alias="repo", dname="CN=x") is False


def test_api_helpers_initialize_options_and_resolve_versions(
    session: Session, tmp_path: Path, paths: Paths, monkeypatch
):
    app, profile, source = _seed_app(session, paths, bundle_version="2.4.0", source_sha="a" * 64)
    bundle = session.exec(select(PatchBundle)).all()[-1]
    (tmp_path / "morphe.jar").write_bytes(b"jar")
    settings = SimpleNamespace(
        data_dir=paths.data,
        cli_jar=tmp_path / "morphe.jar",
        java_bin="java",
        justapk_bin="justapk",
        fdroid_bin="fdroid",
        apksigner_bin=None,
        gpg_bin="gpg",
    )

    async def fake_merge(**kwargs):
        target = Path(kwargs["options_path"])
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps(
                [
                    {
                        "meta": {"source": str(bundle.mpp_path), "sha256": "a" * 64},
                        "patches": {"Hide ads": {"enabled": True}},
                    }
                ]
            )
        )
        return patcher.OptionsMergeResult(
            options_path=str(target),
            sources=[str(bundle.mpp_path)],
            patch_count=1,
            before_sha256=None,
            after_sha256="b" * 64,
            created=True,
            changed=True,
        )

    monkeypatch.setattr(patcher, "merge_options", fake_merge)
    payload = run(sources.initialize_options(session, profile, settings))
    assert len(payload) == 1
    assert payload[0]["patches"]["Hide ads"]["enabled"] is True
    assert profile.options_path and Path(profile.options_path).is_file()

    async def fake_resolve(session_arg, app_arg, bundles_arg, **kwargs):
        return [sources.SupportedVersion("21.47.483", 128, True)]

    monkeypatch.setattr(sources, "resolve_app_supported_versions", fake_resolve)
    versions = run(sources.resolve_versions(session, app, settings))
    assert versions[0]["version"] == "21.47.483"
    assert versions[0]["experimental"] is True
    assert versions[0]["patches"] == 128


def test_resolve_versions_uses_profile_sources_only(
    session: Session, paths: Paths, monkeypatch
):
    app, _profile, source_a = _seed_app(
        session, paths, bundle_version="2.4.0", source_sha="a" * 64
    )
    source_b = PatchSource(
        name="other-patches",
        kind="github",
        repo_url="github.com/other/patches",
        channel="stable",
        enabled=True,
        check_interval_minutes=360,
        last_version="3.3.0",
        last_checked_at=datetime.now(timezone.utc),
    )
    session.add(source_b)
    session.commit()
    mpp_b = paths.bundles / str(source_b.id) / "bundle.mpp"
    mpp_b.parent.mkdir(parents=True, exist_ok=True)
    mpp_b.write_bytes(b"mpp")
    session.add(
        PatchBundle(
            source_id=int(source_b.id or 0),
            version="3.3.0",
            mpp_path=str(mpp_b),
            sha256="b" * 64,
            created_at=datetime.now(timezone.utc),
        )
    )
    session.commit()

    captured: dict[str, list] = {}

    async def fake_resolve(session_arg, app_arg, bundles_arg, **kwargs):
        captured["bundles"] = list(bundles_arg)
        return [sources.SupportedVersion("2.4.0", 3, False)]

    monkeypatch.setattr(sources, "resolve_app_supported_versions", fake_resolve)
    versions = run(sources.resolve_versions(session, app, None))
    assert [version["version"] for version in versions] == ["2.4.0"]
    assert [int(item.source.id or 0) for item in captured["bundles"]] == [
        int(source_a.id or 0)
    ]


def test_resolve_versions_rejects_profile_without_sources(
    session: Session, paths: Paths, monkeypatch
):
    app, profile, _source = _seed_app(
        session, paths, bundle_version="2.4.0", source_sha="a" * 64
    )
    profile.enabled_sources_json = "[]"
    session.add(profile)
    session.commit()

    async def fake_resolve(session_arg, app_arg, bundles_arg, **kwargs):
        raise AssertionError("resolve_app_supported_versions must not run")

    monkeypatch.setattr(sources, "resolve_app_supported_versions", fake_resolve)
    with pytest.raises(sources.SourceError, match="has no enabled patch sources"):
        run(sources.resolve_versions(session, app, None))


def test_resolve_app_supported_versions_tolerates_bundle_without_versions(
    session: Session, paths: Paths, tmp_path: Path, monkeypatch
):
    app, _profile, source_a = _seed_app(
        session, paths, bundle_version="dev-3.12.0-dev.9", source_sha="a" * 64
    )
    source_b = PatchSource(
        name="heval-patches",
        kind="github",
        repo_url="github.com/heval99/Heval-Morphe-Patches",
        channel="stable",
        enabled=True,
        check_interval_minutes=360,
        last_version="3.3.0",
        last_checked_at=datetime.now(timezone.utc),
    )
    session.add(source_b)
    session.commit()
    mpp_b = paths.bundles / str(source_b.id) / "bundle.mpp"
    mpp_b.parent.mkdir(parents=True, exist_ok=True)
    mpp_b.write_bytes(b"mpp")
    session.add(
        PatchBundle(
            source_id=int(source_b.id or 0),
            version="3.3.0",
            mpp_path=str(mpp_b),
            sha256="b" * 64,
            created_at=datetime.now(timezone.utc),
        )
    )
    session.commit()

    bundles = sources.enabled_bundles_for(
        session, [int(source_a.id or 0), int(source_b.id or 0)]
    )
    failing = str(paths.bundles / str(source_a.id) / "bundle.mpp")

    async def fake_list_versions(*, mpp_paths, **kwargs):
        if str(mpp_paths[0]) == failing:
            raise sources.MorpheCliError("list-versions produced no versions")
        return [sources.SupportedVersion("1.16.40", 3, False)]

    monkeypatch.setattr(sources, "list_versions", fake_list_versions)
    (tmp_path / "morphe.jar").write_bytes(b"jar")
    merged = run(
        sources.resolve_app_supported_versions(
            session, app, bundles, cli_jar=tmp_path / "morphe.jar"
        )
    )
    assert [version.version_name for version in merged] == ["1.16.40"]
    assert sources.supported_version_names(app) == ["1.16.40"]
    assert "1.16.40" in (app.supported_versions_json or "")


def test_resolve_app_supported_versions_reraises_when_all_bundles_fail(
    session: Session, paths: Paths, tmp_path: Path, monkeypatch
):
    app, _profile, source_a = _seed_app(
        session, paths, bundle_version="2.4.0", source_sha="a" * 64
    )
    bundles = sources.enabled_bundles_for(session, [int(source_a.id or 0)])

    async def fake_list_versions(*, mpp_paths, **kwargs):
        raise sources.MorpheCliError("list-versions produced no versions")

    monkeypatch.setattr(sources, "list_versions", fake_list_versions)
    (tmp_path / "morphe.jar").write_bytes(b"jar")
    with pytest.raises(sources.MorpheCliError, match="no versions"):
        run(
            sources.resolve_app_supported_versions(
                session, app, bundles, cli_jar=tmp_path / "morphe.jar"
            )
        )
    assert sources.supported_version_names(app) == []


def test_inspect_file_reports_identity(tmp_path: Path):
    artifact = make_xapk(
        tmp_path / "bundle.xapk", package="com.example.app", version_code=7, version_name="7.0.0"
    )
    info = acquisition.inspect_file(artifact)
    assert info["package_name"] == "com.example.app"
    assert info["version_code"] == 7
    assert info["version_name"] == "7.0.0"
    assert info["ext"] == "xapk"
    assert info["sha256"] == acquisition.sha256_file(artifact)
    assert isinstance(info["notes"], list)


def test_run_fdroid_update_bootstraps_config_and_create_key(tmp_path: Path, monkeypatch):
    fdroid_dir = tmp_path / "fdroid"
    fdroid_dir.mkdir()
    stub = SimpleNamespace(
        repo_url="https://patchforge.lan/repo",
        repo_name="PatchForge",
        repo_description="LAN repo",
        repo_keystore_path=tmp_path / "keys" / "repo.keystore",
        repo_key_alias="repo",
        repo_key_dname="CN=PatchForge Repository",
    )
    monkeypatch.setattr(publisher, "_load_core_settings", lambda: stub)
    monkeypatch.setattr(publisher, "check_apksigner", lambda *a, **k: "/bin/true")
    captured: dict[str, list[str]] = {}

    async def fake_run(cmd, **kwargs):
        captured["cmd"] = list(cmd)
        return fake_result(list(cmd))

    monkeypatch.setattr(publisher, "run_process", fake_run)
    result = run(publisher.run_fdroid_update(fdroid_dir=fdroid_dir, fdroid_bin="/bin/true"))
    config = fdroid_dir / "config.yml"
    assert config.is_file()
    assert stat.S_IMODE(config.stat().st_mode) == 0o600
    config_text = config.read_text()
    assert "keystorepass: {env: PATCHBAY_REPO_KEYSTOREPASS}" in config_text
    assert yaml.safe_load(config_text)["keystorepass"] == {
        "env": "PATCHBAY_REPO_KEYSTOREPASS"
    }
    assert captured["cmd"][0] == "/bin/true"
    assert "--create-key" in captured["cmd"]
    assert not result.index_generated


def test_update_repo_returns_api_payload(tmp_path: Path, monkeypatch):
    paths = Paths(data=tmp_path / "data")
    paths.ensure()

    async def fake_update(**kwargs):
        return publisher.FdroidUpdateResult(
            returncode=0,
            stdout="",
            stderr="",
            created_metadata=True,
            index_generated=True,
            fingerprint="ab" * 32,
        )

    monkeypatch.setattr(publisher, "run_fdroid_update", fake_update)
    payload = run(publisher.update_repo(paths=paths))
    assert payload["status"] == "updated"
    assert payload["fingerprint"] == "ab" * 32
    assert payload["index_generated"] is True
    assert payload["apk_count"] == 0


def test_scheduler_run_all_uses_session_and_reports(paths: Paths, session: Session, monkeypatch):
    async def fake_scan(session_arg, **kwargs):
        return scheduler.ScanReport(
            started_at=datetime.now(timezone.utc),
            finished_at=datetime.now(timezone.utc),
            apps_scanned=1,
            profiles_scanned=1,
            builds_queued=[42],
        )

    monkeypatch.setattr(scheduler, "scan_once", fake_scan)
    report = run(scheduler.run_all(session, paths=paths))
    assert report["builds_queued"] == [42]
    assert report["apps_scanned"] == 1


def test_scheduler_status_exposes_last_run_at(session: Session):
    scheduler.set_setting(
        session,
        scheduler.LAST_SCAN_SETTING,
        {
            "started_at": "2026-11-29T00:00:00+00:00",
            "finished_at": "2026-11-29T00:00:05+00:00",
        },
        commit=True,
    )
    status = scheduler.scheduler_status(session)
    assert status["last_run_at"] == "2026-11-29T00:00:05+00:00"


# ---------------------------------------------------------------------------
# Split-bundle (APKM/XAPK/APKS) acquisition
# ---------------------------------------------------------------------------
def _fake_verify_by_container(expected_package: str):
    def fake_verify(path, *, expected_package, supported_versions=None, **kwargs):
        container = acquisition.detect_container(path)
        identity = acquisition.ApkIdentity(
            package_name=expected_package,
            version_code=1,
            version_name="1.0.0",
            cert_sha256=None,
            container=container,
            read_from="manifest.json",
        )
        return acquisition.VerificationReport(
            identity=identity,
            package_ok=True,
            cert_ok=None,
            supported=True,
        )

    return fake_verify


def test_justapk_adapter_accepts_xapk_for_apkm_requirement(tmp_path: Path, monkeypatch):
    bundle = make_xapk(
        tmp_path / "com.example.app-1.0.0.xapk",
        package="com.example.app",
        version_code=1,
        version_name="1.0.0",
    )
    calls: list[list[str]] = []

    async def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        return fake_result(
            list(cmd),
            stdout=json.dumps(
                {"path": str(bundle), "sha256": acquisition.sha256_file(bundle), "source": "apkpure"}
            ),
        )

    monkeypatch.setattr(acquisition, "run_process", fake_run)
    monkeypatch.setattr(
        acquisition, "verify_artifact", _fake_verify_by_container("com.example.app")
    )
    adapter = acquisition.JustApkAdapter(binary="justapk")
    request = acquisition.AcquisitionRequest(
        package_name="com.example.app",
        output_dir=tmp_path / "originals",
        required_input_type="apkm",
    )
    result = run(adapter.acquire(request))
    assert result.container == "xapk"
    assert result.source == "justapk:apkpure"
    assert len(calls) == 1  # split bundle on the first try: no retries
    assert not any("required_input_type" in w for w in result.verification.warnings)


def test_justapk_adapter_retries_sources_until_split_bundle(tmp_path: Path, monkeypatch):
    single = tmp_path / "single.apk"
    single.write_bytes(b"single-apk")
    bundle = make_xapk(
        tmp_path / "bundle.xapk",
        package="com.example.app",
        version_code=1,
        version_name="1.0.0",
    )
    calls: list[list[str]] = []

    async def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        source = cmd[cmd.index("-s") + 1] if "-s" in cmd else "apk20"
        chosen = bundle if source == "apkpure" else single
        return fake_result(
            list(cmd),
            stdout=json.dumps(
                {"path": str(chosen), "sha256": acquisition.sha256_file(chosen), "source": source}
            ),
        )

    monkeypatch.setattr(acquisition, "run_process", fake_run)
    monkeypatch.setattr(
        acquisition, "verify_artifact", _fake_verify_by_container("com.example.app")
    )
    adapter = acquisition.JustApkAdapter(binary="justapk")
    request = acquisition.AcquisitionRequest(
        package_name="com.example.app",
        output_dir=tmp_path / "originals",
        required_input_type="xapk",
    )
    result = run(adapter.acquire(request))
    assert result.container == "xapk"
    assert result.source == "justapk:apkpure"
    first, second = calls[0], calls[1]
    assert "-s" not in first  # plain --no-convert download first
    assert "-s" in second and second[second.index("-s") + 1] == "apkpure"
    assert all("--no-convert" in cmd for cmd in calls)
    assert all("-v" not in cmd for cmd in calls)


def test_justapk_adapter_warns_or_fails_when_only_single_apk(tmp_path: Path, monkeypatch):
    single = tmp_path / "single.apk"
    single.write_bytes(b"single-apk")

    async def fake_run(cmd, **kwargs):
        return fake_result(
            list(cmd),
            stdout=json.dumps(
                {"path": str(single), "sha256": acquisition.sha256_file(single), "source": "apkpure"}
            ),
        )

    monkeypatch.setattr(acquisition, "run_process", fake_run)
    monkeypatch.setattr(
        acquisition, "verify_artifact", _fake_verify_by_container("com.example.app")
    )
    adapter = acquisition.JustApkAdapter(
        binary="justapk", source_retry_order=("apkpure", "apk20")
    )

    lenient = run(
        adapter.acquire(
            acquisition.AcquisitionRequest(
                package_name="com.example.app",
                output_dir=tmp_path / "originals",
                required_input_type="apkm",
            )
        )
    )
    assert lenient.container == "apk"
    assert any("required_input_type=apkm" in w for w in lenient.verification.warnings)

    with pytest.raises(acquisition.VerificationError):
        run(
            adapter.acquire(
                acquisition.AcquisitionRequest(
                    package_name="com.example.app",
                    output_dir=tmp_path / "originals",
                    required_input_type="apkm",
                    strict_split=True,
                )
            )
        )


def test_worker_acquire_falls_back_to_verified_original(
    session: Session, paths: Paths, tmp_path: Path, monkeypatch
):
    worker_main = importlib.import_module("app.worker.main")
    app, profile, _source = _seed_app(session, paths, bundle_version="2.4.0", source_sha="a" * 64)
    app.supported_versions_json = json.dumps({"versions": ["1.0.0"]})
    app.required_input_type = "apkm"
    session.add(app)
    session.commit()

    build = Build(
        profile_id=int(profile.id or 0),
        trigger="manual",
        status="queued",
        bundle_versions_json="{}",
    )
    session.add(build)
    session.commit()

    fallback_file = make_xapk(
        paths.originals / app.package_name / "manual-1.0.0.xapk",
        package=app.package_name,
        version_code=1,
        version_name="1.0.0",
    )
    session.add(
        OriginalApk(
            app_id=int(app.id or 0),
            version_code=1,
            version_name="1.0.0",
            path=str(fallback_file),
            ext="xapk",
            source="manual",
            sha256=acquisition.sha256_file(fallback_file),
            cert_sha256=None,
            verified_at=datetime.now(timezone.utc),
        )
    )
    session.commit()

    class FailingAdapter:
        async def acquire(self, request):
            raise acquisition.AcquisitionError("all justapk sources failed")

    monkeypatch.setattr(acquisition, "adapter_for", lambda *a, **k: FailingAdapter())
    executor = worker_main.BuildExecutor(
        paths=paths,
        session_factory=lambda: session,
        worker_settings=worker_main.WorkerSettings(once=True, scheduler_enabled=False),
        cli_jar=tmp_path / "morphe.jar",
    )
    build_dir = paths.build_dir(int(build.id or 0))
    build_dir.mkdir(parents=True, exist_ok=True)
    log_path = build_dir / "log.txt"

    result = run(executor._acquire(session, build, app, build_dir, log_path))
    assert result.path == fallback_file
    assert result.container == "xapk"
    assert result.identity.version_name == "1.0.0"

    session.refresh(build)
    assert build.upstream_version_code == 1
    logs = session.exec(select(BuildLog).where(BuildLog.build_id == build.id)).all()
    assert any("falling back to verified original" in row.message for row in logs)


def test_worker_acquire_without_fallback_reports_failure(
    session: Session, paths: Paths, tmp_path: Path, monkeypatch
):
    worker_main = importlib.import_module("app.worker.main")
    app, profile, _source = _seed_app(session, paths, bundle_version="2.4.0", source_sha="a" * 64)
    app.supported_versions_json = json.dumps({"versions": ["1.0.0"]})
    session.add(app)
    session.commit()
    build = Build(
        profile_id=int(profile.id or 0),
        trigger="manual",
        status="queued",
        bundle_versions_json="{}",
    )
    session.add(build)
    session.commit()

    class FailingAdapter:
        async def acquire(self, request):
            raise acquisition.AcquisitionError("all justapk sources failed")

    monkeypatch.setattr(acquisition, "adapter_for", lambda *a, **k: FailingAdapter())
    executor = worker_main.BuildExecutor(
        paths=paths,
        session_factory=lambda: session,
        worker_settings=worker_main.WorkerSettings(once=True, scheduler_enabled=False),
        cli_jar=tmp_path / "morphe.jar",
    )
    build_dir = paths.build_dir(int(build.id or 0))
    build_dir.mkdir(parents=True, exist_ok=True)
    with pytest.raises(worker_main.BuildFailure) as excinfo:
        run(executor._acquire(session, build, app, build_dir, build_dir / "log.txt"))
    assert "all justapk sources failed" in str(excinfo.value)


# ---------------------------------------------------------------------------
# Audit fixes (SPEC §2/§5/§6, secrets, env, dedupe)
# ---------------------------------------------------------------------------
def test_manifest_url_supports_branch_override():
    assert sources.manifest_url_for("github.com/owner/repo@dev") == (
        "https://raw.githubusercontent.com/owner/repo/dev/patches-bundle.json"
    )
    assert sources.manifest_url_for("gitlab.com/owner/repo@release") == (
        "https://gitlab.com/owner/repo/-/raw/release/patches-bundle.json"
    )
    # Default branch is main for both stable and dev channels.
    assert sources.manifest_url_for("github.com/owner/repo").endswith("/main/patches-bundle.json")


def test_relative_options_path_resolution(paths: Paths):
    nested = SimpleNamespace(id=7, options_path="profiles/7/options.json")
    assert scheduler.resolve_options_path(nested, paths) == paths.data / "profiles/7/options.json"
    bare = SimpleNamespace(id=7, options_path="options.json")
    assert scheduler.resolve_options_path(bare, paths) == paths.profiles / "7" / "options.json"
    absolute = SimpleNamespace(id=7, options_path=str(paths.profiles / "7" / "options.json"))
    assert scheduler.resolve_options_path(absolute, paths) == paths.profiles / "7" / "options.json"


def test_redact_argv_hides_keystore_passwords(tmp_path: Path):
    from app.services import proc

    argv = [
        "java",
        "-jar",
        "morphe.jar",
        "patch",
        "--keystore",
        "/data/keys/app.keystore",
        "--keystore-storepass",
        "store-secret",
        "--keystore-entry-keypass",
        "key-secret",
        "--options-file",
        "/data/profiles/1/options.json",
    ]
    redacted = proc.redact_argv(argv)
    assert redacted[redacted.index("--keystore-storepass") + 1] == "[REDACTED]"
    assert redacted[redacted.index("--keystore-entry-keypass") + 1] == "[REDACTED]"
    assert "store-secret" not in redacted and "key-secret" not in redacted
    assert redacted[redacted.index("--options-file") + 1].endswith("options.json")

    log_path = tmp_path / "log.txt"

    async def run_command():
        return await proc.ProcessRunner(log_path=log_path).run(
            [sys.executable, "-c", "print('ok')", "--keystore-storepass", "store-secret"]
        )

    result = run(run_command())
    assert result.returncode == 0
    assert "store-secret" not in log_path.read_text(encoding="utf-8")
    assert "--keystore-storepass [REDACTED]" in log_path.read_text(encoding="utf-8")
    assert "store-secret" not in " ".join(result.cmd)


def test_force_patch_allowed_only_for_force_latest():
    worker_main = importlib.import_module("app.worker.main")
    assert worker_main.force_patch_allowed(SimpleNamespace(version_policy="force_latest")) is True
    assert worker_main.force_patch_allowed(SimpleNamespace(version_policy="latest_supported")) is False
    assert worker_main.force_patch_allowed(SimpleNamespace()) is False


def test_worker_dedupe_includes_bundle_versions(session: Session, paths: Paths, tmp_path: Path):
    worker_main = importlib.import_module("app.worker.main")
    app, profile, source = _seed_app(session, paths, bundle_version="2.4.0", source_sha="a" * 64)
    bundle_payload = {
        "bundles": [
            {
                "source_id": int(source.id or 0),
                "version": "2.4.0",
                "sha256": "a" * 64,
            }
        ],
        "supported_fingerprint": "f" * 64,
        "profile_hash": "h" * 64,
    }
    session.add(
        Build(
            profile_id=int(profile.id or 0),
            trigger="scheduled",
            status="published",
            upstream_version_code=1,
            bundle_versions_json=json.dumps(bundle_payload),
            finished_at=datetime.now(timezone.utc),
        )
    )
    session.commit()

    executor = worker_main.BuildExecutor(
        paths=paths,
        session_factory=lambda: session,
        worker_settings=worker_main.WorkerSettings(once=True, scheduler_enabled=False),
        cli_jar=tmp_path / "morphe.jar",
    )
    input_path = tmp_path / "in.apk"
    input_path.write_bytes(b"in")

    identical = Build(
        profile_id=int(profile.id or 0),
        trigger="manual",
        status="running",
        upstream_version_code=1,
        bundle_versions_json=json.dumps(bundle_payload),
    )
    session.add(identical)
    session.commit()
    with pytest.raises(worker_main._DedupeSkip):
        run(executor._dedupe(session, identical, profile, input_path))
    session.refresh(identical)
    assert identical.status == "canceled"

    changed_bundle = dict(bundle_payload)
    changed_bundle["bundles"] = [
        {"source_id": int(source.id or 0), "version": "2.5.0", "sha256": "b" * 64}
    ]
    rebuilt = Build(
        profile_id=int(profile.id or 0),
        trigger="manual",
        status="running",
        upstream_version_code=1,
        bundle_versions_json=json.dumps(changed_bundle),
    )
    session.add(rebuilt)
    session.commit()
    run(executor._dedupe(session, rebuilt, profile, input_path))  # no skip
    session.refresh(rebuilt)
    assert rebuilt.status == "running"


def test_scheduler_due_respects_interval(paths: Paths):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)
    factory = lambda: Session(engine, expire_on_commit=False)  # noqa: E731
    worker_main = importlib.import_module("app.worker.main")

    with factory() as session:
        scheduler.set_setting(
            session,
            scheduler.LAST_SCAN_SETTING,
            {
                "started_at": datetime.now(timezone.utc).isoformat(),
                "finished_at": datetime.now(timezone.utc).isoformat(),
            },
            commit=True,
        )
    assert worker_main.scheduler_due(factory, paths=paths) is False

    with factory() as session:
        scheduler.set_setting(
            session,
            scheduler.LAST_SCAN_SETTING,
            {
                "started_at": (datetime.now(timezone.utc) - timedelta(hours=7)).isoformat(),
                "finished_at": (datetime.now(timezone.utc) - timedelta(hours=7)).isoformat(),
            },
            commit=True,
        )
    assert worker_main.scheduler_due(factory, paths=paths) is True


def test_publisher_requires_signer_and_removes_new_apk_on_failure(
    tmp_path: Path, paths: Paths, monkeypatch
):
    repo = paths.repo
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "index-v1.json").write_text("{}", encoding="utf-8")
    new = tmp_path / "out.apk"
    new.write_bytes(b"new-apk")
    target = repo / "com.example.patched_2.apk"

    async def failing_update(*, fdroid_dir, create_metadata=False, **kwargs):
        return publisher.FdroidUpdateResult(
            returncode=1,
            stdout="",
            stderr="boom",
            created_metadata=create_metadata,
            index_generated=False,
            fingerprint=None,
        )

    monkeypatch.setattr(publisher, "run_fdroid_update", failing_update)
    base_request = dict(
        app_name="Example",
        output_package_name="com.example.patched",
        output_version_code=2,
        output_version_name="2.0.0",
        signed_apk=new,
        fdroid_dir=paths.fdroid,
        summary="Example patched",
    )

    with pytest.raises(publisher.PublisherError):
        run(publisher.publish_apk(publisher.PublishRequest(signer_sha256=None, **base_request), paths=paths))
    assert not target.exists()

    with pytest.raises(publisher.PublisherError):
        run(
            publisher.publish_apk(
                publisher.PublishRequest(signer_sha256="ab" * 32, **base_request), paths=paths
            )
        )
    # No previous artifact existed, so the failed build must not leave an APK
    # or metadata behind for the next successful index run to pick up.
    assert not target.exists()
    assert not (paths.metadata / "com.example.patched.yml").exists()


def test_publisher_metadata_is_rolled_back_on_failure(
    tmp_path: Path, paths: Paths, monkeypatch
):
    repo = paths.repo
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "index-v1.json").write_text("{}", encoding="utf-8")
    previous_apk = repo / "com.example.patched_1.apk"
    previous_apk.write_bytes(b"old-apk")
    metadata = paths.metadata / "com.example.patched.yml"
    metadata.parent.mkdir(parents=True, exist_ok=True)
    metadata.write_text("Summary: old\n", encoding="utf-8")
    new = tmp_path / "out.apk"
    new.write_bytes(b"new-apk")

    async def failing_update(*, fdroid_dir, create_metadata=False, **kwargs):
        return publisher.FdroidUpdateResult(
            returncode=1,
            stdout="",
            stderr="boom",
            created_metadata=create_metadata,
            index_generated=False,
            fingerprint=None,
        )

    monkeypatch.setattr(publisher, "run_fdroid_update", failing_update)
    request = publisher.PublishRequest(
        app_name="Example",
        output_package_name="com.example.patched",
        output_version_code=2,
        output_version_name="2.0.0",
        signed_apk=new,
        signer_sha256="ab" * 32,
        fdroid_dir=paths.fdroid,
        summary="Example patched",
    )
    with pytest.raises(publisher.PublisherError):
        run(publisher.publish_apk(request, paths=paths))
    assert previous_apk.read_bytes() == b"old-apk"
    assert metadata.read_text(encoding="utf-8") == "Summary: old\n"


def test_refresh_source_keeps_bundle_when_catalog_fetch_fails(
    session: Session, paths: Paths
):
    # Both manifest-sibling and release-sibling catalog URLs return 500 and no
    # CLI is available: the refresh must still keep the verified bundle.
    mpp_bytes = b"mpp-bytes"
    manifest = {
        "version": "2.4.0",
        "download_url": "example.test/patches-2.4.0.mpp",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("patches-bundle.json"):
            return httpx.Response(200, json=manifest)
        if path.endswith("patches-2.4.0.mpp"):
            return httpx.Response(200, content=mpp_bytes)
        return httpx.Response(500, text="catalog unavailable")

    source = PatchSource(
        name="example",
        kind="manifest",
        manifest_url="https://example.test/patches-bundle.json",
        enabled=True,
    )
    session.add(source)
    session.commit()

    async def refresh():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await sources.refresh_source(
                session,
                source,
                paths=paths,
                client=client,
                cli_jar=paths.data / "missing-cli.jar",
            )

    result = run(refresh())
    assert result["version"] == "2.4.0"
    assert "catalog" not in result or result["catalog"] is None

    bundles = session.exec(select(PatchBundle)).all()
    assert len(bundles) == 1
    assert Path(bundles[0].mpp_path).is_file()
    assert session.exec(
        select(PatchCatalog).where(PatchCatalog.bundle_id == bundles[0].id)
    ).all() == []


def test_merge_options_restores_previous_file_on_failure(tmp_path: Path, monkeypatch):
    options = tmp_path / "options.json"
    options.write_text('[{"meta": {}, "patches": {}}]', encoding="utf-8")

    async def failing_run(cmd, **kwargs):
        raise OSError("javac crashed")

    monkeypatch.setattr(patcher, "run_process", failing_run)
    mpp = tmp_path / "a.mpp"
    mpp.write_bytes(b"mpp")
    jar = tmp_path / "morphe.jar"
    jar.write_bytes(b"jar")
    with pytest.raises(OSError):
        run(
            patcher.merge_options(
                cli_jar=jar,
                mpp_paths=[mpp],
                options_path=options,
                package_name="com.example.app",
            )
        )
    assert json.loads(options.read_text(encoding="utf-8")) == [{"meta": {}, "patches": {}}]


def test_worker_prefers_split_original_over_single_apk(
    session: Session, paths: Paths, tmp_path: Path, monkeypatch
):
    worker_main = importlib.import_module("app.worker.main")
    app, profile, _source = _seed_app(session, paths, bundle_version="2.4.0", source_sha="a" * 64)
    app.supported_versions_json = json.dumps({"versions": ["1.0.0"]})
    app.required_input_type = "apkm"
    session.add(app)
    session.commit()
    build = Build(
        profile_id=int(profile.id or 0),
        trigger="manual",
        status="queued",
        bundle_versions_json="{}",
    )
    session.add(build)
    session.commit()

    single = make_xapk(
        paths.originals / app.package_name / "single.apk",
        package=app.package_name,
        version_code=1,
        version_name="1.0.0",
    )
    split = make_xapk(
        paths.originals / app.package_name / "manual.xapk",
        package=app.package_name,
        version_code=1,
        version_name="1.0.0",
    )
    session.add(
        OriginalApk(
            app_id=int(app.id or 0),
            version_code=1,
            version_name="1.0.0",
            path=str(split),
            ext="xapk",
            source="manual",
            sha256=acquisition.sha256_file(split),
            cert_sha256=None,
            verified_at=datetime.now(timezone.utc),
        )
    )
    session.commit()

    identity = acquisition.ApkIdentity(
        package_name=app.package_name,
        version_code=1,
        version_name="1.0.0",
        container="apk",
    )
    report = acquisition.VerificationReport(
        identity=identity, package_ok=True, cert_ok=None, supported=True
    )
    single_result = acquisition.AcquisitionResult(
        path=single,
        source="justapk:apk20",
        container="apk",
        sha256=acquisition.sha256_file(single),
        size=single.stat().st_size,
        identity=identity,
        verification=report,
    )

    class SingleApkAdapter:
        async def acquire(self, request):
            return single_result

    monkeypatch.setattr(acquisition, "adapter_for", lambda *a, **k: SingleApkAdapter())
    executor = worker_main.BuildExecutor(
        paths=paths,
        session_factory=lambda: session,
        worker_settings=worker_main.WorkerSettings(once=True, scheduler_enabled=False),
        cli_jar=tmp_path / "morphe.jar",
    )
    build_dir = paths.build_dir(int(build.id or 0))
    build_dir.mkdir(parents=True, exist_ok=True)
    result = run(executor._acquire(session, build, app, build_dir, build_dir / "log.txt"))
    assert result.path == split
    assert result.container == "xapk"

    logs = session.exec(select(BuildLog).where(BuildLog.build_id == build.id)).all()
    assert any("falling back to verified original" in row.message for row in logs)


def test_env_aliases_patchforge(monkeypatch, tmp_path: Path):
    from app.services import paths as paths_module

    for name in (
        "PATCHBAY_DATA_DIR",
        "PATCHFORGE_DATA_DIR",
        "MORPHE_DATA_DIR",
        "MORPHE_SERVER_DATA_DIR",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PATCHFORGE_DATA_DIR", str(tmp_path / "pf"))
    assert paths_module.default_data_dir() == tmp_path / "pf"

    monkeypatch.setenv("PATCHFORGE_JUSTAPK_BIN", "/bin/true")
    assert Path(paths_module.resolve_justapk()).name == "true"


def test_pinned_certificate_must_be_readable(tmp_path: Path):
    apk = make_xapk(
        tmp_path / "bundle.xapk", package="com.example.app", version_code=1, version_name="1.0.0"
    )
    report = acquisition.verify_artifact(
        apk,
        expected_package="com.example.app",
        pinned_cert_sha256="ab" * 32,
    )
    assert not report.ok
    assert any("pinned certificate could not be verified" in error for error in report.errors)


def test_empty_catalog_does_not_fail_refresh(session: Session, paths: Paths):
    mpp_bytes = b"mpp-bytes"
    manifest = {"version": "2.4.0", "download_url": "example.test/patches-2.4.0.mpp"}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("patches-bundle.json"):
            return httpx.Response(200, json=manifest)
        if path.endswith("patches-2.4.0.mpp"):
            return httpx.Response(200, content=mpp_bytes)
        return httpx.Response(200, json={"version": "2.4.0", "patches": []})

    source = PatchSource(
        name="example",
        kind="manifest",
        manifest_url="https://example.test/patches-bundle.json",
        enabled=True,
    )
    session.add(source)
    session.commit()

    async def refresh():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await sources.refresh_source(
                session,
                source,
                paths=paths,
                client=client,
                cli_jar=paths.data / "missing-cli.jar",
            )

    result = run(refresh())
    assert result["version"] == "2.4.0"
    assert session.exec(select(PatchCatalog)).all() == []


def test_publish_success_cleans_backup_and_writes_metadata(tmp_path: Path, paths: Paths, monkeypatch):
    repo = paths.repo
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "index-v1.json").write_text("{}", encoding="utf-8")
    existing = repo / "com.example.patched_1.apk"
    existing.write_bytes(b"old-apk")
    new = tmp_path / "out.apk"
    new.write_bytes(b"new-apk")

    async def ok_update(*, fdroid_dir, create_metadata=False, **kwargs):
        return publisher.FdroidUpdateResult(
            returncode=0,
            stdout="SHA-256: " + ":".join(["ab"] * 32),
            stderr="",
            created_metadata=create_metadata,
            index_generated=True,
            fingerprint="ab" * 32,
        )

    monkeypatch.setattr(publisher, "run_fdroid_update", ok_update)
    request = publisher.PublishRequest(
        app_name="Example",
        output_package_name="com.example.patched",
        output_version_code=2,
        output_version_name="2.0.0",
        signed_apk=new,
        signer_sha256="cd" * 32,
        categories="Internet",  # a plain string must not be iterated per character
        fdroid_dir=paths.fdroid,
        summary="Example patched",
    )
    result = run(publisher.publish_apk(request, paths=paths))
    assert result.index_generated is True
    assert result.fingerprint == "ab" * 32
    assert (repo / "com.example.patched_2.apk").read_bytes() == b"new-apk"
    metadata = (paths.metadata / "com.example.patched.yml").read_text(encoding="utf-8")
    assert "Categories:\n- Internet" in metadata
    assert "UpdateCheckMode: Static" in metadata
    assert "AllowedAPKSigningKeys:\n- " + "cd" * 32 in metadata
    assert "ArchivePolicy" not in yaml.safe_load(metadata)
    assert not list((paths.fdroid / "backup").glob("*.bak"))


def test_executor_stops_when_api_cancels_mid_pipeline(
    session: Session, paths: Paths, tmp_path: Path, monkeypatch
):
    worker_main = importlib.import_module("app.worker.main")
    app, profile, source = _seed_app(session, paths, bundle_version="2.4.0", source_sha="a" * 64)
    build = Build(
        profile_id=int(profile.id or 0),
        trigger="manual",
        status="queued",
        bundle_versions_json="{}",
    )
    session.add(build)
    session.commit()
    build_id = int(build.id or 0)

    executor = worker_main.BuildExecutor(
        paths=paths,
        session_factory=lambda: session,
        worker_settings=worker_main.WorkerSettings(once=True, scheduler_enabled=False),
        cli_jar=tmp_path / "morphe.jar",
    )

    async def fake_resolve(session_arg, build_arg, app_arg, profile_arg, log_path):
        # Simulate POST /api/builds/{id}/cancel from another connection.
        build_arg.status = "canceled"
        session_arg.add(build_arg)
        session_arg.commit()
        return {"bundles": [], "mpp_paths": []}

    monkeypatch.setattr(executor, "_resolve_bundles", fake_resolve)
    assert run(executor.execute(build_id)) is False

    session.expire_all()
    stored = session.get(Build, build_id)
    assert stored is not None
    assert stored.status == "canceled"
    assert stored.finished_at is not None

    logs = session.exec(select(BuildLog).where(BuildLog.build_id == build_id)).all()
    assert any(row.step == "cancel" for row in logs)
    assert not any(row.level == "error" and row.step == "unknown" for row in logs)


def test_failure_does_not_overwrite_canceled_status(
    session: Session, paths: Paths, tmp_path: Path
):
    worker_main = importlib.import_module("app.worker.main")
    app, profile, _source = _seed_app(session, paths, bundle_version="2.4.0", source_sha="a" * 64)
    build = Build(
        profile_id=int(profile.id or 0),
        trigger="manual",
        status="canceled",
        finished_at=datetime.now(timezone.utc),
        bundle_versions_json="{}",
    )
    session.add(build)
    session.commit()
    executor = worker_main.BuildExecutor(
        paths=paths,
        session_factory=lambda: session,
        worker_settings=worker_main.WorkerSettings(once=True, scheduler_enabled=False),
        cli_jar=tmp_path / "morphe.jar",
    )
    executor._fail(session, build, worker_main.BuildFailure("patch", "killed by cancel"))
    session.refresh(build)
    assert build.status == "canceled"
    assert "killed by cancel" in (build.error or "") or any(
        "killed by cancel" in row.message
        for row in session.exec(select(BuildLog).where(BuildLog.build_id == build.id)).all()
    )


def test_merge_options_restores_when_cli_writes_invalid_json(tmp_path: Path, monkeypatch):
    options = tmp_path / "options.json"
    options.write_text('[{"meta": {}, "patches": {}}]', encoding="utf-8")
    mpp = tmp_path / "a.mpp"
    mpp.write_bytes(b"mpp")
    jar = tmp_path / "morphe.jar"
    jar.write_bytes(b"jar")

    async def bad_run(cmd, **kwargs):
        target_index = cmd.index("-o")
        Path(cmd[target_index + 1]).write_text("not-json", encoding="utf-8")
        return fake_result(list(cmd))

    monkeypatch.setattr(patcher, "run_process", bad_run)
    with pytest.raises(patcher.PatchError):
        run(
            patcher.merge_options(
                cli_jar=jar,
                mpp_paths=[mpp],
                options_path=options,
                package_name="com.example.app",
            )
        )
    assert json.loads(options.read_text(encoding="utf-8")) == [{"meta": {}, "patches": {}}]


def test_process_runner_timeout_and_cancel():
    from app.services import proc

    async def timed():
        runner = proc.ProcessRunner(timeout=0.3)
        return await runner.run([sys.executable, "-c", "import time; time.sleep(5)"])

    result = run(timed())
    assert result.timed_out is True
    assert result.returncode != 0
    assert result.duration_seconds < 5

    async def cancelled():
        runner = proc.ProcessRunner(timeout=10)
        task = asyncio.create_task(
            runner.run([sys.executable, "-c", "import time; time.sleep(5)"])
        )
        await asyncio.sleep(0.4)
        assert runner.cancel() is True
        return await task

    result = run(cancelled())
    assert result.cancelled is True


def test_publish_restores_artifact_when_fdroid_run_raises(
    tmp_path: Path, paths: Paths, monkeypatch
):
    repo = paths.repo
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "index-v1.json").write_text("{}", encoding="utf-8")
    existing = repo / "com.example.patched_1.apk"
    existing.write_bytes(b"old-apk")
    new = tmp_path / "out.apk"
    new.write_bytes(b"new-apk")

    async def exploding_update(**kwargs):
        raise RuntimeError("apksigner missing")

    monkeypatch.setattr(publisher, "run_fdroid_update", exploding_update)
    request = publisher.PublishRequest(
        app_name="Example",
        output_package_name="com.example.patched",
        output_version_code=2,
        output_version_name="2.0.0",
        signed_apk=new,
        signer_sha256="ab" * 32,
        fdroid_dir=paths.fdroid,
        summary="Example patched",
    )
    with pytest.raises(publisher.PublisherError) as excinfo:
        run(publisher.publish_apk(request, paths=paths))
    assert "apksigner missing" in str(excinfo.value)
    assert existing.read_bytes() == b"old-apk"
    assert not (repo / "com.example.patched_2.apk").exists()
    assert not (paths.metadata / "com.example.patched.yml").exists()


def test_executor_heartbeat_loop_writes_live_status(paths: Paths, tmp_path: Path):
    worker_main = importlib.import_module("app.worker.main")
    executor = worker_main.BuildExecutor(
        paths=paths,
        session_factory=lambda: None,
        worker_settings=worker_main.WorkerSettings(
            heartbeat_interval=1.0, once=True, scheduler_enabled=False
        ),
        cli_jar=tmp_path / "morphe.jar",
    )

    async def beat():
        task = asyncio.create_task(executor._heartbeat_loop(123))
        await asyncio.sleep(0.2)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    run(beat())
    payload = json.loads(paths.heartbeat_path.read_text(encoding="utf-8"))
    assert payload["status"] == "working"
    assert payload["current_build_id"] == 123


def test_prune_options_bundles_drops_removed_sources(tmp_path: Path):
    mpp_a = tmp_path / "a.mpp"
    mpp_b = tmp_path / "b.mpp"
    mpp_a.write_bytes(b"a")
    mpp_b.write_bytes(b"b")
    bundles = [
        {"meta": {"source": str(mpp_a)}, "patches": {"A": {"enabled": True}}},
        {"meta": {"source": str(mpp_b)}, "patches": {"B": {"enabled": True}}},
    ]
    pruned = patcher.prune_options_bundles(bundles, [mpp_a])
    assert len(pruned) == 1
    assert pruned[0]["meta"]["source"] == str(mpp_a)

    # Unresolvable CLI path style: keep everything rather than deleting choices.
    odd = [{"meta": {"source": "bundle-a.mpp"}, "patches": {}}]
    assert patcher.prune_options_bundles(odd, [mpp_a]) == odd


def test_render_config_aligns_keypass_env_to_storepass():
    text = publisher.render_config(
        repo_url="https://patchforge.lan/fdroid/repo",
        repo_name="PatchForge",
        keystore_path="/tmp/keys/repo.keystore",
        keypass_env="PATCHBAY_REPO_KEYPASS",
    )
    payload = yaml.safe_load(text)
    assert payload["keystorepass"] == {"env": "PATCHBAY_REPO_KEYSTOREPASS"}
    # PKCS12 cannot hold a different key password; the config must reference
    # the same env var for both.
    assert payload["keypass"] == {"env": "PATCHBAY_REPO_KEYSTOREPASS"}


def test_ensure_repo_keystore_forces_keypass_equal_storepass(tmp_path: Path, monkeypatch):
    target = tmp_path / "repo.keystore"
    captured: dict[str, list[str]] = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = list(cmd)
        target.write_bytes(b"pkcs12")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(publisher.subprocess, "run", fake_run)
    assert (
        publisher.ensure_repo_keystore(
            keystore_path=target,
            alias="repo",
            dname="CN=PatchForge Repository",
            storepass="store-secret",
            keypass="different-secret",
        )
        is True
    )
    cmd = captured["cmd"]
    assert cmd[cmd.index("-storepass") + 1] == "store-secret"
    # keytool/Java ignore a differing keypass for PKCS12, so we normalise it.
    assert cmd[cmd.index("-keypass") + 1] == "store-secret"


def test_run_fdroid_update_never_passes_create_key_with_existing_keystore(
    tmp_path: Path, monkeypatch
):
    fdroid_dir = tmp_path / "fdroid"
    fdroid_dir.mkdir()
    keystore = tmp_path / "keys" / "repo.keystore"
    keystore.parent.mkdir(parents=True)
    keystore.write_bytes(b"pkcs12")
    stub = SimpleNamespace(
        repo_url="https://patchforge.lan/repo",
        repo_name="PatchForge",
        repo_description="LAN repo",
        repo_keystore_path=keystore,
        repo_key_alias="repo",
        repo_key_dname="CN=PatchForge Repository",
    )
    monkeypatch.setattr(publisher, "_load_core_settings", lambda: stub)
    monkeypatch.setattr(publisher, "check_apksigner", lambda *a, **k: "/bin/true")
    captured: dict[str, list[str]] = {}

    async def fake_run(cmd, **kwargs):
        captured["cmd"] = list(cmd)
        return fake_result(list(cmd))

    monkeypatch.setattr(publisher, "run_process", fake_run)
    # Even an explicit create_key request must be suppressed: fdroidserver
    # would abort with "Cowardily refusing to overwrite existing signing key setup!".
    result = run(
        publisher.run_fdroid_update(
            fdroid_dir=fdroid_dir, fdroid_bin="/bin/true", create_key=True
        )
    )
    assert "--create-key" not in captured["cmd"]
    assert captured["cmd"][1] == "update"
    assert not result.index_generated


def test_run_fdroid_update_passes_create_key_only_without_keystore(
    tmp_path: Path, monkeypatch
):
    fdroid_dir = tmp_path / "fdroid"
    fdroid_dir.mkdir()
    keystore = tmp_path / "keys" / "repo.keystore"  # deliberately absent
    stub = SimpleNamespace(
        repo_url="https://patchforge.lan/repo",
        repo_name="PatchForge",
        repo_description="LAN repo",
        repo_keystore_path=keystore,
        repo_key_alias="repo",
        repo_key_dname="CN=PatchForge Repository",
    )
    monkeypatch.setattr(publisher, "_load_core_settings", lambda: stub)
    monkeypatch.setattr(publisher, "check_apksigner", lambda *a, **k: "/bin/true")
    captured: dict[str, list[str]] = {}

    async def fake_run(cmd, **kwargs):
        captured["cmd"] = list(cmd)
        return fake_result(list(cmd))

    monkeypatch.setattr(publisher, "run_process", fake_run)
    run(publisher.run_fdroid_update(fdroid_dir=fdroid_dir, fdroid_bin="/bin/true"))
    assert "--create-key" in captured["cmd"]


def test_catalog_description_and_app_display_name(session: Session):
    payload = {
        "version": "2.4.0",
        "patches": [
            {
                "name": "Hide ads",
                "description": "Hides in-feed ads",
                "default": True,
                "compatiblePackages": [
                    {
                        "packageName": "com.google.android.youtube",
                        "name": "YouTube",
                        "apkFileType": "APK_REQUIRED",
                        "targets": [{"version": "21.47.483"}],
                    }
                ],
            }
        ],
    }
    patches = sources.parse_patches_list(payload)
    patch = patches[0]
    assert patch.description == "Hides in-feed ads"
    assert patch.app_display_name == "YouTube"
    metadata = sources.catalog_metadata(patch, patch.compatible_packages[0])
    assert metadata == {
        "description": "Hides in-feed ads",
        "app_display_name": "YouTube",
    }

    bundle = PatchBundle(
        source_id=1,
        version="2.4.0",
        mpp_path="/tmp/a.mpp",
        sha256="0" * 64,
        created_at=datetime.now(timezone.utc),
    )
    session.add(bundle)
    session.commit()
    sources.update_catalog(session, int(bundle.id or 0), patches, commit=True)
    row = session.exec(select(PatchCatalog)).all()[0]
    # ``patch_catalog.description`` / ``app_display_name`` are being added by the
    # model workstream; persist when present and stay a no-op otherwise.
    if sources._catalog_has_column("description"):
        assert row.description == "Hides in-feed ads"
    if sources._catalog_has_column("app_display_name"):
        assert row.app_display_name == "YouTube"


def test_scheduler_interval_settings_are_consistent(session: Session, paths: Paths):
    now = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)
    # PATCH /api/settings writes the dotted keys from app/core/setting_keys.py.
    scheduler.set_setting(session, "scheduler.interval_minutes", 120, commit=True)
    scheduler.set_setting(session, "default_check_interval_minutes", 30, commit=True)
    assert scheduler.scheduler_interval_minutes(session) == 120
    assert scheduler.default_check_interval_minutes(session) == 30

    status = scheduler.scheduler_status(session, now=now)
    assert status["interval_minutes"] == 120
    assert status["default_check_interval_minutes"] == 30

    source = PatchSource(
        name="example",
        kind="manifest",
        manifest_url="https://example.test/patches-bundle.json",
        enabled=True,
        check_interval_minutes=None,
        last_checked_at=now - timedelta(minutes=60),
    )
    session.add(source)
    session.commit()
    # default_check_interval_minutes=30 => a 60 minute old source is due.
    assert scheduler.due_source_ids(session, now=now) == [int(source.id or 0)]

    scheduler.set_setting(session, "default_check_interval_minutes", 120, commit=True)
    assert scheduler.due_source_ids(session, now=now) == []


def test_scheduler_interval_legacy_key_fallback(session: Session):
    session.add(Setting(key="scheduler_interval_minutes", value_json="90"))
    session.commit()
    assert scheduler.scheduler_interval_minutes(session) == 90


def test_refresh_source_falls_back_to_release_asset_catalog(session: Session, paths: Paths):
    """piko-newx: no repo-root patches-list.json, but a release asset list[str]."""
    names = ["NewX: Remove ads", "NewX: Disable blur effects"]
    mpp_bytes = b"piko-newx-mpp"
    manifest = {
        "version": "3.75.0",
        "app_version": "3.75.0",
        # Scheme-less like the official Morphe bundle.
        "download_url": "github.com/crimera/piko-newx/releases/download/v3.75.0/patches-3.75.0.mpp",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("patches-bundle.json"):
            return httpx.Response(200, json=manifest)
        if path.endswith("patches-3.75.0.mpp"):
            return httpx.Response(200, content=mpp_bytes)
        if path.endswith("patches-list.json"):
            if "/releases/download/" in path:
                return httpx.Response(200, json=names)
            return httpx.Response(404)
        return httpx.Response(404)

    source = PatchSource(
        name="piko-newx",
        kind="manifest",
        manifest_url="https://raw.githubusercontent.com/crimera/piko-newx/main/patches-bundle.json",
        enabled=True,
    )
    session.add(source)
    session.commit()

    async def refresh():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await sources.refresh_source(
                session,
                source,
                paths=paths,
                client=client,
                cli_jar=paths.data / "missing-cli.jar",
            )

    result = run(refresh())
    assert result["version"] == "3.75.0"
    assert result["catalog_count"] == 2
    assert "/releases/download/" in (result["catalog_url"] or "")
    rows = session.exec(select(PatchCatalog)).all()
    assert {row.patch_name for row in rows} == set(names)
    assert all(row.default_enabled for row in rows)
    assert all(row.package_name == "*" for row in rows)
    first = next(row for row in rows if row.patch_name == names[0])
    assert json.loads(first.compatible_versions) == ["3.75.0"]


def test_parse_list_patches_output_extracts_full_catalog(tmp_path: Path, monkeypatch):
    text = "\n".join(
        [
            "Name: NewX: Remove ads",
            "Description: Removes ads from the NewX timeline",
            "Enabled: true",
            "Compatible packages:",
            "  com.newx.app",
            "Compatible versions:",
            "  3.75.0",
            "Options:",
            '  [{"key":"hide-ads","title":"Hide ads","type":"kotlin.Boolean","default":true}]',
            "Name: NewX: Disable blur effects",
            "Description: Turns off blur effects",
            "Enabled: false",
            "Compatible packages:",
            "  com.newx.app",
            "Compatible versions:",
            "  3.75.0",
        ]
    )
    patches = sources.parse_list_patches_output(text, app_version="3.75.0")
    assert [patch.name for patch in patches] == [
        "NewX: Remove ads",
        "NewX: Disable blur effects",
    ]
    first = patches[0]
    assert first.description == "Removes ads from the NewX timeline"
    assert first.default_enabled is True
    assert first.compatible_packages[0]["packageName"] == "com.newx.app"
    assert first.compatible_packages[0]["targets"] == [{"version": "3.75.0"}]
    assert first.options[0]["key"] == "hide-ads"
    assert patches[1].default_enabled is False

    jar = tmp_path / "morphe.jar"
    jar.write_bytes(b"jar")
    mpp = tmp_path / "patches.mpp"
    mpp.write_bytes(b"mpp")
    captured: dict[str, list[str]] = {}

    async def fake_run(cmd, **kwargs):
        captured["cmd"] = list(cmd)
        return fake_result(list(cmd), stdout=text)

    monkeypatch.setattr(sources, "run_process", fake_run)
    cli_patches = run(
        sources.list_patches_via_cli(cli_jar=jar, mpp_path=mpp, app_version="3.75.0")
    )
    assert [patch.name for patch in cli_patches] == [
        "NewX: Remove ads",
        "NewX: Disable blur effects",
    ]
    assert "list-patches" in captured["cmd"]
    assert "--with-packages" in captured["cmd"]
    assert "--with-versions" in captured["cmd"]
    assert "--with-options" in captured["cmd"]
    assert f"--patches={mpp}" in captured["cmd"]


def test_refresh_source_prefers_cli_catalog_over_names_only_json(
    session: Session, paths: Paths, tmp_path: Path, monkeypatch
):
    mpp_bytes = b"piko-mpp"
    manifest = {
        "version": "3.75.0",
        "app_version": "3.75.0",
        "download_url": "github.com/crimera/piko-newx/releases/download/v3.75.0/patches-3.75.0.mpp",
    }
    names = ["NewX: Remove ads"]

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("patches-bundle.json"):
            return httpx.Response(200, json=manifest)
        if path.endswith("patches-3.75.0.mpp"):
            return httpx.Response(200, content=mpp_bytes)
        if path.endswith("patches-list.json") and "/releases/download/" in path:
            return httpx.Response(200, json=names)
        return httpx.Response(404)

    source = PatchSource(
        name="piko-newx",
        kind="manifest",
        manifest_url="https://raw.githubusercontent.com/crimera/piko-newx/main/patches-bundle.json",
        enabled=True,
    )
    session.add(source)
    session.commit()

    async def fake_cli(**kwargs):
        return [
            sources.CatalogPatch(
                name="NewX: Remove ads",
                description="Removes ads",
                default=False,
                compatible_packages=[
                    {
                        "packageName": "com.newx.app",
                        "targets": [{"version": "3.75.0"}],
                    }
                ],
                options=[{"key": "hide-ads", "type": "kotlin.Boolean", "default": True}],
            )
        ]

    monkeypatch.setattr(sources, "list_patches_via_cli", fake_cli)
    jar = tmp_path / "morphe.jar"
    jar.write_bytes(b"jar")

    async def refresh():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await sources.refresh_source(
                session,
                source,
                paths=paths,
                client=client,
                cli_jar=jar,
            )

    result = run(refresh())
    assert result["catalog_source"] == "cli"
    row = session.exec(select(PatchCatalog)).all()[0]
    assert row.package_name == "com.newx.app"
    assert row.default_enabled is False
    assert json.loads(row.options_json)[0]["key"] == "hide-ads"


def test_scan_once_resolves_supported_versions_from_catalog(
    session: Session, paths: Paths
):
    app, profile, source = _seed_app(session, paths, bundle_version="2.4.0", source_sha="a" * 64)
    bundle = session.exec(select(PatchBundle)).all()[-1]
    app.supported_versions_json = "[]"
    session.add(app)
    session.add(
        PatchCatalog(
            bundle_id=int(bundle.id or 0),
            package_name=app.package_name,
            patch_name="Hide ads",
            default_enabled=True,
            options_json="[]",
            compatible_versions=json.dumps(["1.0.0", "1.1.0"]),
        )
    )
    session.commit()

    report = run(
        scheduler.scan_once(
            session,
            paths=paths,
            refresh_sources=False,
            cli_jar=paths.data / "missing-cli.jar",
        )
    )
    assert len(report.builds_queued) == 1
    assert report.supported_versions_updated == [int(app.id or 0)]
    assert report.warnings  # CLI failed, catalogue fallback used
    session.expire_all()
    stored = session.get(App, app.id)
    assert sources.supported_version_names(stored) == ["1.0.0", "1.1.0"]

    # The queued build is published, then the catalogue gains a version: the
    # change must trigger a new scheduled build.
    build = session.get(Build, report.builds_queued[0])
    build.status = "published"
    build.finished_at = datetime.now(timezone.utc)
    session.add(build)
    session.add(
        PatchCatalog(
            bundle_id=int(bundle.id or 0),
            package_name="*",
            patch_name="Universal tweak",
            default_enabled=True,
            options_json="[]",
            compatible_versions=json.dumps(["1.0.0", "1.1.0", "1.2.0"]),
        )
    )
    session.commit()

    report2 = run(
        scheduler.scan_once(
            session,
            paths=paths,
            refresh_sources=False,
            cli_jar=paths.data / "missing-cli.jar",
        )
    )
    assert len(report2.builds_queued) == 1
    assert int(app.id or 0) in report2.supported_versions_updated
    session.expire_all()
    stored = session.get(App, app.id)
    assert sources.supported_version_names(stored) == ["1.0.0", "1.1.0", "1.2.0"]


def test_justapk_adapter_prefers_apkpure_history_version(tmp_path: Path, monkeypatch):
    target = make_xapk(
        tmp_path / "ytmusic-9.47.51.xapk",
        package="com.google.android.apps.youtube.music",
        version_code=947510000,
        version_name="9.47.51",
    )
    sha = acquisition.sha256_file(target)
    asset_url = "https://cdn.example.test/ytmusic-9.47.51.xapk"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/get_app_his_version"):
            return httpx.Response(
                200,
                json={
                    "version_list": [
                        {
                            "version_name": "9.47.52",
                            "version_code": 947520000,
                            "asset": {
                                "type": "APK",
                                "url": "https://cdn.example.test/ytmusic-9.47.52.apk",
                                "file_sha256": "0" * 64,
                            },
                        },
                        {
                            "version_name": "9.47.51",
                            "version_code": 947510000,
                            "asset": {
                                "type": "XAPK",
                                "url": asset_url,
                                "file_sha256": sha,
                            },
                        },
                    ]
                },
            )
        if str(request.url) == asset_url:
            return httpx.Response(200, content=target.read_bytes())
        return httpx.Response(404)

    calls: list[list[str]] = []

    async def fake_justapk(cmd, **kwargs):
        calls.append(list(cmd))
        raise AssertionError("justapk must not run when the history API matched")

    monkeypatch.setattr(acquisition, "run_process", fake_justapk)
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    adapter = acquisition.JustApkAdapter(binary="justapk", client=client)
    request = acquisition.AcquisitionRequest(
        package_name="com.google.android.apps.youtube.music",
        output_dir=tmp_path / "originals",
        supported_versions=["9.47.51"],
        required_input_type="xapk",
        force_latest=False,
    )
    result = run(adapter.acquire(request))
    run(client.aclose())
    assert result.source == "apkpure-history"
    assert result.identity.version_name == "9.47.51"
    assert result.container == "xapk"
    assert calls == []


def test_justapk_adapter_falls_back_when_history_has_no_match(tmp_path: Path, monkeypatch):
    bundle = make_xapk(
        tmp_path / "latest.xapk",
        package="com.example.app",
        version_code=1,
        version_name="1.0.0",
    )

    async def no_history(package_name, **kwargs):
        return [
            {
                "version_name": "2.0.0",
                "version_code": 2,
                "assets": [
                    {"type": "APK", "url": "https://cdn.example.test/2.0.0.apk", "sha256": None}
                ],
            }
        ]

    monkeypatch.setattr(acquisition, "fetch_apkpure_history", no_history)
    calls: list[list[str]] = []

    async def fake_justapk(cmd, **kwargs):
        calls.append(list(cmd))
        return fake_result(
            list(cmd),
            stdout=json.dumps(
                {
                    "path": str(bundle),
                    "sha256": acquisition.sha256_file(bundle),
                    "source": "apkpure",
                }
            ),
        )

    monkeypatch.setattr(acquisition, "run_process", fake_justapk)
    adapter = acquisition.JustApkAdapter(binary="justapk")
    request = acquisition.AcquisitionRequest(
        package_name="com.example.app",
        output_dir=tmp_path / "originals",
        supported_versions=["1.0.0"],
    )
    result = run(adapter.acquire(request))
    assert result.source.startswith("justapk:")
    assert result.container == "xapk"
    assert calls and "--no-convert" in calls[0]


def _clear_keystore_env(monkeypatch):
    for name in (
        "PATCHBAY_KEYSTORE_PATH",
        "PATCHFORGE_KEYSTORE_PATH",
        "PATCHBAY_KEYSTORE_STOREPASS",
        "PATCHFORGE_KEYSTORE_STOREPASS",
        "MORPHE_KEYSTORE_STORE_PASSWORD",
        "PATCHBAY_KEYSTORE_PASS",
        "PATCHBAY_KEYSTORE_KEYPASS",
        "PATCHFORGE_KEYSTORE_KEYPASS",
        "MORPHE_KEYSTORE_KEY_PASSWORD",
        "PATCHBAY_KEY_PASS",
    ):
        monkeypatch.delenv(name, raising=False)


def test_ensure_app_keystore_generates_and_reuses(tmp_path: Path, monkeypatch):
    target = tmp_path / "data" / "keys" / "app.keystore"
    _clear_keystore_env(monkeypatch)
    monkeypatch.setattr(patcher, "_settings_keystore_pass", lambda: None)
    calls: list[list[str]] = []

    def fake_keytool(cmd, **kwargs):
        calls.append(list(cmd))
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"pkcs12")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(patcher.subprocess, "run", fake_keytool)
    config = patcher.ensure_app_keystore(target)
    pass_path = target.with_name(target.name + ".pass")
    assert target.is_file() and target.stat().st_size > 0
    assert pass_path.is_file()
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert stat.S_IMODE(pass_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(target.parent.stat().st_mode) == 0o700
    assert pass_path.read_text(encoding="utf-8").strip() == config.storepass
    assert config.keypass == config.storepass
    cmd = calls[0]
    assert "-genkeypair" in cmd
    assert cmd[cmd.index("-storetype") + 1] == "PKCS12"
    assert cmd[cmd.index("-alias") + 1] == "patchforge"
    assert cmd[cmd.index("-storepass") + 1] == config.storepass
    assert cmd[cmd.index("-keypass") + 1] == config.storepass
    assert cmd[cmd.index("-dname") + 1] == patcher.DEFAULT_APP_KEYSTORE_DNAME

    # Second call reuses the existing key and persisted password (no keytool).
    config2 = patcher.ensure_app_keystore(target)
    assert config2.storepass == config.storepass
    assert len(calls) == 1


def test_ensure_app_keystore_accepts_settings_object(tmp_path: Path, monkeypatch):
    target = tmp_path / "settings" / "keys" / "app.keystore"
    _clear_keystore_env(monkeypatch)
    calls: list[list[str]] = []

    def fake_keytool(cmd, **kwargs):
        calls.append(list(cmd))
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"pkcs12")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(patcher.subprocess, "run", fake_keytool)
    settings = SimpleNamespace(
        keystore_path=target,
        data_dir=tmp_path / "settings",
        keystore_alias="custom-alias",
        keystore_pass="settings-secret",
        keystore_dname="CN=Custom, OU=Lab",
    )
    config = patcher.ensure_app_keystore(settings)
    assert config.alias == "custom-alias"
    assert config.storepass == "settings-secret"
    assert config.keypass == "settings-secret"
    cmd = calls[0]
    assert cmd[cmd.index("-alias") + 1] == "custom-alias"
    assert cmd[cmd.index("-dname") + 1] == "CN=Custom, OU=Lab"
    assert cmd[cmd.index("-storepass") + 1] == "settings-secret"
    # Password came from Settings, so no .pass file is generated.
    assert not (target.with_name(target.name + ".pass")).exists()


def test_keystore_config_reads_pass_file_when_password_unset(tmp_path: Path, monkeypatch):
    target = tmp_path / "keys" / "app.keystore"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"pkcs12")
    pass_file = target.with_name(target.name + ".pass")
    pass_file.write_text("file-secret\n", encoding="utf-8")
    _clear_keystore_env(monkeypatch)
    settings = SimpleNamespace(
        keystore_path=str(target),
        keystore_pass=None,
        key_pass=None,
        key_alias="server",
        keystore_alias=None,
    )
    config = patcher.KeystoreConfig.from_settings(settings)
    assert config.storepass == "file-secret"
    assert config.keypass == "file-secret"


def test_build_resign_args_uses_env_passwords_only(tmp_path: Path):
    keystore = patcher.KeystoreConfig(
        path=tmp_path / "app.keystore",
        storepass="store-secret-value",
        alias="server",
        keypass="store-secret-value",
    )
    args = patcher.build_resign_args(
        apksigner="/opt/android/apksigner",
        keystore=keystore,
        apk_path=tmp_path / "out.apk",
        out_path=tmp_path / "out.apk.resigned",
    )
    joined = " ".join(args)
    assert args[0] == "/opt/android/apksigner"
    assert args[1] == "sign"
    assert args[args.index("--ks") + 1] == str(keystore.path)
    assert args[args.index("--ks-key-alias") + 1] == "server"
    assert args[args.index("--ks-pass") + 1] == "env:PATCHBAY_KEYSTORE_STOREPASS"
    assert args[args.index("--key-pass") + 1] == "env:PATCHBAY_KEYSTORE_KEYPASS"
    for flag in ("--v1-signing-enabled", "--v2-signing-enabled", "--v3-signing-enabled"):
        assert args[args.index(flag) + 1] == "true"
    assert args[args.index("--out") + 1] == str(tmp_path / "out.apk.resigned")
    assert args[-1] == str(tmp_path / "out.apk")
    # The actual password must never be on argv.
    assert "store-secret-value" not in joined


def test_resign_apk_success_is_atomic_and_records_step(tmp_path: Path, monkeypatch):
    apk = tmp_path / "out.apk"
    apk.write_bytes(b"patched-apk")
    result_path = tmp_path / "result.json"
    result_path.write_text(
        json.dumps({"success": True, "stepResults": [{"name": "PATCHING", "success": True}]}),
        encoding="utf-8",
    )
    keystore = patcher.KeystoreConfig(
        path=tmp_path / "app.keystore",
        storepass="store-secret-value",
        alias="server",
        keypass="store-secret-value",
    )
    (tmp_path / "app.keystore").write_bytes(b"keystore")
    captured: dict[str, object] = {}

    async def fake_run(cmd, *, timeout=None, env=None, log_path=None, **kwargs):
        captured["cmd"] = list(cmd)
        captured["env"] = dict(env or {})
        out = Path(cmd[cmd.index("--out") + 1])
        assert out.parent == apk.parent  # same-directory temporary file
        out.write_bytes(b"resigned-apk")
        return fake_result(list(cmd), rc=0)

    monkeypatch.setattr(patcher, "run_process", fake_run)
    result = run(
        patcher.resign_apk(
            apk_path=apk,
            keystore=keystore,
            result_path=result_path,
            apksigner="/bin/true",
            env={"KEEP": "1"},
        )
    )
    assert result.returncode == 0
    assert apk.read_bytes() == b"resigned-apk"
    assert not (tmp_path / "out.apk.resigned").exists()
    assert "store-secret-value" not in " ".join(captured["cmd"])
    assert captured["env"][patcher.RESIGN_STOREPASS_ENV] == "store-secret-value"
    assert captured["env"][patcher.RESIGN_KEYPASS_ENV] == "store-secret-value"
    assert captured["env"]["KEEP"] == "1"

    steps = json.loads(result_path.read_text(encoding="utf-8"))["stepResults"]
    assert steps[-1]["name"] == "RESIGNING"
    assert steps[-1]["success"] is True


def test_resign_apk_failure_preserves_original_apk(tmp_path: Path, monkeypatch):
    apk = tmp_path / "out.apk"
    apk.write_bytes(b"original-patated-apk")
    result_path = tmp_path / "result.json"
    result_path.write_text(json.dumps({"success": True}), encoding="utf-8")
    keystore = patcher.KeystoreConfig(
        path=tmp_path / "app.keystore",
        storepass="store-secret-value",
        alias="server",
        keypass="store-secret-value",
    )

    async def failing_run(cmd, *, timeout=None, env=None, log_path=None, **kwargs):
        Path(cmd[cmd.index("--out") + 1]).write_bytes(b"partial")
        return fake_result(list(cmd), rc=1, stderr="ERROR: Invalid signature")

    monkeypatch.setattr(patcher, "run_process", failing_run)
    with pytest.raises(patcher.ResignError):
        run(
            patcher.resign_apk(
                apk_path=apk, keystore=keystore, result_path=result_path, apksigner="/bin/true"
            )
        )
    assert apk.read_bytes() == b"original-patated-apk"
    assert not (tmp_path / "out.apk.resigned").exists()


def test_resign_apk_requires_apksigner(tmp_path: Path, monkeypatch):
    apk = tmp_path / "out.apk"
    apk.write_bytes(b"patched")
    monkeypatch.setattr(patcher, "resolve_apksigner", lambda explicit=None: None)
    keystore = patcher.KeystoreConfig(
        path=tmp_path / "app.keystore",
        storepass="s",
        alias="server",
        keypass="s",
    )
    with pytest.raises(patcher.ResignError) as excinfo:
        run(patcher.resign_apk(apk_path=apk, keystore=keystore))
    assert "apksigner was not found" in str(excinfo.value)


def test_pipeline_runs_patch_resign_verify_in_order(
    session: Session, paths: Paths, tmp_path: Path, monkeypatch
):
    worker_main = importlib.import_module("app.worker.main")
    app, profile, source = _seed_app(session, paths, bundle_version="2.4.0", source_sha="a" * 64)
    build = Build(
        profile_id=int(profile.id or 0),
        trigger="manual",
        status="running",
        bundle_versions_json="{}",
    )
    session.add(build)
    session.commit()
    input_file = tmp_path / "in.xapk"
    input_file.write_bytes(b"input")
    build_dir = paths.build_dir(int(build.id or 0))
    build_dir.mkdir(parents=True, exist_ok=True)
    order: list[str] = []

    outcome = patcher.PatchOutcome(
        process=fake_result([], rc=0),
        result=patcher.PatchResult(success=True, applied=["Hide ads"]),
        output_path=build_dir / "out.apk",
        output_exists=True,
    )
    (build_dir / "out.apk").write_bytes(b"patched")
    signer = acquisition.SignerInfo(verified=True, cert_sha256="ab" * 32)
    identity = acquisition.ApkIdentity(
        package_name=app.package_name, version_code=1, version_name="1.0.0", container="apk"
    )

    async def fake_resolve_bundles(*args, **kwargs):
        return {"bundles": [], "mpp_paths": []}

    async def fake_merge(*args, **kwargs):
        return Path(args[5]) if len(args) > 5 else build_dir / "options.json"

    async def fake_versions(*args, **kwargs):
        return [sources.SupportedVersion("1.0.0", 1, False)]

    async def fake_acquire(*args, **kwargs):
        return SimpleNamespace(path=input_file)

    async def fake_dedupe(*args, **kwargs):
        return None

    async def fake_patch(*args, **kwargs):
        order.append("patch")
        return outcome

    async def fake_resign(*args, **kwargs):
        order.append("resign")
        return outcome

    async def fake_verify(*args, **kwargs):
        order.append("verify")
        return signer, identity

    async def fake_publish(*args, **kwargs):
        order.append("publish")
        return publisher.PublishResult(
            apk_path=build_dir / "repo.apk",
            version_code=1,
            metadata_path=build_dir / "meta.yml",
            index_generated=True,
            fingerprint="ab" * 32,
        )

    def fake_record(*args, **kwargs):
        order.append("record")

    executor = worker_main.BuildExecutor(
        paths=paths,
        session_factory=lambda: session,
        worker_settings=worker_main.WorkerSettings(once=True, scheduler_enabled=False),
        cli_jar=tmp_path / "morphe.jar",
    )
    monkeypatch.setattr(executor, "_resolve_bundles", fake_resolve_bundles)
    monkeypatch.setattr(executor, "_merge_options", fake_merge)
    monkeypatch.setattr(executor, "_resolve_versions", fake_versions)
    monkeypatch.setattr(executor, "_acquire", fake_acquire)
    monkeypatch.setattr(executor, "_dedupe", fake_dedupe)
    monkeypatch.setattr(executor, "_patch", fake_patch)
    monkeypatch.setattr(executor, "_resign", fake_resign)
    monkeypatch.setattr(executor, "_verify", fake_verify)
    monkeypatch.setattr(executor, "_publish", fake_publish)
    monkeypatch.setattr(executor, "_record", fake_record)

    run(executor._pipeline(session, build, app, profile, build_dir, build_dir / "log.txt"))
    assert order == ["patch", "resign", "verify", "publish", "record"]

    # A resign failure must stop before verify/publish.
    order.clear()

    async def failing_resign(*args, **kwargs):
        order.append("resign")
        raise worker_main.BuildFailure("resign", "boom")

    monkeypatch.setattr(executor, "_resign", failing_resign)
    with pytest.raises(worker_main.BuildFailure):
        run(executor._pipeline(session, build, app, profile, build_dir, build_dir / "log.txt"))
    assert order == ["patch", "resign"]


def test_render_metadata_archive_policy_is_int_or_omitted():
    parsed = yaml.safe_load(publisher.render_metadata(summary="Example"))
    assert "ArchivePolicy" not in parsed

    # Legacy callers passing the string "None" must not emit a broken key.
    for legacy in ("None", "none", "", "null", None):
        payload = yaml.safe_load(
            publisher.render_metadata(summary="Example", archive_policy=legacy)
        )
        assert "ArchivePolicy" not in payload

    for value in (0, 3, "3", " 0 "):
        payload = yaml.safe_load(
            publisher.render_metadata(summary="Example", archive_policy=value)
        )
        assert isinstance(payload["ArchivePolicy"], int)
        assert not isinstance(payload["ArchivePolicy"], bool)
        assert payload["ArchivePolicy"] == int(str(value).strip())

    with pytest.raises(ValueError):
        publisher.render_metadata(summary="Example", archive_policy="abc")
    with pytest.raises(ValueError):
        publisher.render_metadata(summary="Example", archive_policy=True)


def test_manifest_url_for_channel_dev_and_branch_precedence():
    assert sources.manifest_url_for("https://github.com/crimera/piko", channel="dev") == (
        "https://raw.githubusercontent.com/crimera/piko/dev/patches-bundle.json"
    )
    assert sources.manifest_url_for("https://github.com/crimera/piko", channel="stable") == (
        "https://raw.githubusercontent.com/crimera/piko/main/patches-bundle.json"
    )
    assert sources.manifest_url_for("gitlab.com/crimera/piko", channel="dev") == (
        "https://gitlab.com/crimera/piko/-/raw/dev/patches-bundle.json"
    )
    assert sources.manifest_url_for("codeberg.org/crimera/piko", channel="dev") == (
        "https://codeberg.org/crimera/piko/raw/branch/dev/patches-bundle.json"
    )
    # ``@branch`` in the URL and the explicit ``branch`` argument win.
    assert sources.manifest_url_for("https://github.com/crimera/piko@custom", channel="dev") == (
        "https://raw.githubusercontent.com/crimera/piko/custom/patches-bundle.json"
    )
    assert sources.manifest_url_for(
        "https://github.com/crimera/piko", channel="dev", branch="release"
    ) == "https://raw.githubusercontent.com/crimera/piko/release/patches-bundle.json"


def test_source_manifest_url_respects_channel_and_stale_rows():
    def source(**kwargs):
        base = dict(
            id=1,
            repo_url="https://github.com/crimera/piko",
            channel="dev",
            manifest_url=None,
        )
        base.update(kwargs)
        return SimpleNamespace(**base)

    # (a) no manifest_url + dev channel -> dev branch.
    assert sources.source_manifest_url(source()) == (
        "https://raw.githubusercontent.com/crimera/piko/dev/patches-bundle.json"
    )
    # (b) stale auto-derived main URL stored by the old bug -> dev wins.
    assert sources.source_manifest_url(
        source(manifest_url="https://raw.githubusercontent.com/crimera/piko/main/patches-bundle.json")
    ) == "https://raw.githubusercontent.com/crimera/piko/dev/patches-bundle.json"
    # ...and the reverse (dev stored, stable channel).
    assert sources.source_manifest_url(
        source(
            channel="stable",
            manifest_url="https://raw.githubusercontent.com/crimera/piko/dev/patches-bundle.json",
        )
    ) == "https://raw.githubusercontent.com/crimera/piko/main/patches-bundle.json"
    # (c) a genuinely custom manifest URL is preserved.
    custom = "https://patches.example.test/crimera/piko.json"
    assert sources.source_manifest_url(source(manifest_url=custom)) == custom
    # explicit @branch in the repo URL also wins over the channel.
    assert sources.source_manifest_url(
        source(repo_url="https://github.com/crimera/piko@custom")
    ) == "https://raw.githubusercontent.com/crimera/piko/custom/patches-bundle.json"
