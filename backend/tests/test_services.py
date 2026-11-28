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
import os
import stat
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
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
    captured: dict[str, list[str]] = {}

    async def fake_run(cmd, *, timeout=None, env=None, log_path=None, on_line=None, on_start=None):
        captured["cmd"] = list(cmd)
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
            repo_url="https://patchbay.lan/fdroid",
            repo_name="Patchbay",
            keystore_path=tmp_path / "k.p12",
        )
    text = publisher.render_config(
        repo_url="https://patchbay.lan/fdroid/repo",
        repo_name="Patchbay",
        repo_description="LAN repo",
        keystore_path=tmp_path / "k.p12",
    )
    assert "repo_url: https://patchbay.lan/fdroid/repo" in text
    assert "keystorepass: '{env: PATCHBAY_REPO_KEYSTOREPASS}'" in text
    assert "keypass: '{env: PATCHBAY_REPO_KEYPASS}'" in text


def test_write_config_yml_is_private(tmp_path: Path):
    target = publisher.write_config_yml(
        tmp_path / "fdroid" / "config.yml",
        repo_url="https://patchbay.lan/fdroid/repo",
        repo_name="Patchbay",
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
        return [sources.SupportedVersion("1.0.0", 1, False)]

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
            cert_dn="CN=Patchbay",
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
        repo_url="https://patchbay.lan/repo",
        repo_name="Patchbay",
        repo_description="LAN repo",
        repo_keystore_path=tmp_path / "keys" / "repo.keystore",
        repo_key_alias="repo",
        repo_key_dname="CN=Patchbay Repository",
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
    assert "keystorepass: '{env: PATCHBAY_REPO_KEYSTOREPASS}'" in config.read_text()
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
