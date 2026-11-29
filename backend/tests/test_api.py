"""API unit/integration tests for the PatchForge backend.

Run with::

    cd backend && .venv/bin/python -m pytest tests/test_api.py -q

Design notes
------------
* The data directory is a throw-away temp dir; ``Settings`` reads
  ``MORPHE_DATA_DIR`` (alias) so nothing touches the real ``data/``.
* The service/worker layer is implemented by a parallel workstream, so every
  test runs with ``app.core.bridge.resolve`` patched to ``None``: endpoints use
  their documented fallbacks and the suite stays offline and deterministic.
  Bridge/ARgument-adaptation itself is tested separately.
* Each test gets a fresh database and a fresh ``TestClient`` (cookie jar).
"""

from __future__ import annotations

import io
import json
import os
import shutil
import sys
import tempfile
import zipfile
from pathlib import Path

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

DATA_DIR = Path(tempfile.mkdtemp(prefix="patchforge-tests-"))
DIST_DIR = Path(tempfile.mkdtemp(prefix="patchforge-dist-"))
(DIST_DIR / "index.html").write_text("<html><body>PatchForge UI</body></html>", encoding="utf-8")
(DIST_DIR / "assets").mkdir(exist_ok=True)
(DIST_DIR / "assets" / "app.js").write_text("console.log('ui')", encoding="utf-8")

CSRF = {"X-Requested-With": "XMLHttpRequest"}  # ignored by the server: proves no CSRF gate exists

os.environ.update(
    {
        "MORPHE_DATA_DIR": str(DATA_DIR),
        "PATCHBAY_DATA_DIR": str(DATA_DIR),
        "PATCHBAY_ENVIRONMENT": "test",
        "PATCHBAY_FRONTEND_ENABLED": "true",
        "PATCHBAY_FRONTEND_DIST": str(DIST_DIR),
        "PATCHBAY_MORPHE_CLI_JAR": str(DATA_DIR / "nope.jar"),
    }
)

from fastapi.testclient import TestClient  # noqa: E402
from sqlmodel import SQLModel  # noqa: E402

from app import core  # noqa: E402,F401
from app.core import bridge  # noqa: E402
from app.core.config import get_settings  # noqa: E402
from app.core.db import get_engine, init_db, session_scope  # noqa: E402
from app.core.security import chmod_private, is_private_mode  # noqa: E402
from app.main import app  # noqa: E402
from app.models.tables import (  # noqa: E402
    Artifact,
    PatchBundle,
    PatchCatalog,
    PatchSource,
)

_REAL_BRIDGE_RESOLVE = bridge.resolve
SETTINGS = get_settings()


def pytest_sessionfinish(session, exitstatus):  # noqa: ANN001, ARG001
    shutil.rmtree(DATA_DIR, ignore_errors=True)
    shutil.rmtree(DIST_DIR, ignore_errors=True)


# --------------------------------------------------------------------- fixtures
@pytest.fixture(autouse=True)
def offline_services(monkeypatch):
    """Pretend the parallel services layer is not there yet."""
    monkeypatch.setattr(bridge, "resolve", lambda dotted: None)
    yield


def _clear_tree(path: Path) -> None:
    if not path.is_dir():
        return
    for child in path.iterdir():
        if child.is_dir():
            shutil.rmtree(child, ignore_errors=True)
        else:
            child.unlink(missing_ok=True)


@pytest.fixture(autouse=True)
def fresh_db(monkeypatch):
    engine = get_engine()
    SQLModel.metadata.drop_all(engine)
    init_db(engine)
    for directory in (
        SETTINGS.repo_dir,
        SETTINGS.builds_dir,
        SETTINGS.profiles_dir,
        SETTINGS.originals_dir,
        SETTINGS.uploads_dir,
    ):
        _clear_tree(directory)
    (SETTINGS.data_dir / "worker-heartbeat.json").unlink(missing_ok=True)
    yield
    SQLModel.metadata.drop_all(engine)


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def auth_client(client):
    """No authentication exists; the name stays so the rest of the suite reads uniformly."""
    return client


def seed_catalog(
    package_name: str = "com.example.app",
    *,
    source_name: str = "Test Source",
    version: str = "1.0.0",
    enabled: bool = True,
    patches: tuple[tuple[str, bool], ...] = (("Hide ads", True), ("Clone app", False)),
    apk_file_type: str = "APK_REQUIRED",
    versions: str = "1.0.0,1.0.1",
) -> dict:
    """Create a source + bundle + catalogue rows; returns ids."""
    with session_scope() as session:
        source = PatchSource(
            name=source_name,
            kind="github",
            repo_url=f"https://github.com/example/{source_name.lower().replace(' ', '-')}",
            manifest_url=f"https://example.com/{source_name.lower().replace(' ', '-')}/patches-bundle.json",
            enabled=enabled,
        )
        session.add(source)
        session.flush()
        bundle = PatchBundle(
            source_id=source.id,
            version=version,
            mpp_path=f"/tmp/source-{source.id}/{version}.mpp",
            sha256="a" * 64,
        )
        session.add(bundle)
        session.flush()
        for patch_name, default in patches:
            session.add(
                PatchCatalog(
                    bundle_id=bundle.id,
                    package_name=package_name,
                    patch_name=patch_name,
                    category="Ads",
                    default_enabled=default,
                    options_json=json.dumps(
                        [
                            {
                                "key": "hide-player-buttons",
                                "title": "Hide player buttons",
                                "required": False,
                                "type": "kotlin.Boolean",
                                "default": True,
                            }
                        ]
                    ),
                    compatible_versions=versions,
                    apk_file_type=apk_file_type,
                )
            )
        return {"source_id": source.id, "bundle_id": bundle.id}


def make_app(client: TestClient, package_name: str = "com.example.app", **extra) -> int:
    payload = {"package_name": package_name, "display_name": "Example", **extra}
    response = client.post("/api/apps", json=payload, headers=CSRF)
    assert response.status_code == 201, response.text
    return response.json()["id"]


def make_profile(client: TestClient, app_id: int, source_ids: list[int], **extra) -> int:
    payload = {
        "app_id": app_id,
        "name": "default",
        "enabled_sources": source_ids,
        "acknowledged_multi_source": False,
        **extra,
    }
    response = client.post("/api/profiles", json=payload, headers=CSRF)
    assert response.status_code in {201, 409}, response.text
    return response


# ------------------------------------------------------------------- settings
def test_settings_alias_and_paths():
    settings = get_settings()
    assert settings.data_dir.resolve() == DATA_DIR.resolve()
    assert settings.frontend_dist.resolve() == DIST_DIR.resolve()
    assert settings.db_path.parent == DATA_DIR.resolve()
    assert settings.db_path.name == "app.db"
    flags = settings.secret_flags()
    assert "keystore" in flags and flags["keystore"] is False
    assert settings.public_dict()["auth_mode"] == "none"
    assert settings.repo_dir == DATA_DIR / "fdroid" / "repo"


def test_ensure_dirs_are_private():
    get_settings().ensure_dirs()
    assert (DATA_DIR / "keys").is_dir()
    mode = (DATA_DIR / "keys").stat().st_mode & 0o777
    assert mode & 0o077 == 0


# --------------------------------------------------------------------- security



def test_private_file_helpers(tmp_path: Path):
    target = tmp_path / "secret.txt"
    target.write_text("x", encoding="utf-8")
    chmod_private(target, 0o600)
    assert is_private_mode(target)
    target.chmod(0o644)
    assert not is_private_mode(target)


def test_db_pragmas():
    with get_engine().connect() as connection:
        assert connection.exec_driver_sql("PRAGMA journal_mode").scalar().lower() == "wal"
        assert int(connection.exec_driver_sql("PRAGMA busy_timeout").scalar()) == 5000
        assert int(connection.exec_driver_sql("PRAGMA foreign_keys").scalar()) == 1


# ------------------------------------------------------------------------ auth
def test_health(client):
    response = client.get("/api/health")
    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "ok"
    assert payload["database"] == "ok"
    assert payload["app"] == "PatchForge"


def test_endpoints_are_open_without_auth(client):
    for path in (
        "/api/sources",
        "/api/apps",
        "/api/patches",
        "/api/profiles",
        "/api/builds",
        "/api/settings",
        "/api/scheduler/status",
        "/api/repo/status",
        "/api/originals",
    ):
        response = client.get(path)
        assert response.status_code == 200, f"{path} -> {response.status_code}"





def test_no_csrf_gate(client):
    created = client.post("/api/sources", json={"name": "no-csrf", "repo_url": "github.com/a/b"})
    assert created.status_code == 201
    deleted = client.delete(f"/api/sources/{created.json()['id']}")
    assert deleted.status_code == 200








# --------------------------------------------------------------------- sources
def test_source_crud_and_manifest_normalisation(auth_client):
    created = auth_client.post(
        "/api/sources",
        json={"name": "Morphe", "repo_url": "github.com/MorpheApp/morphe-patches"},
        headers=CSRF,
    )
    assert created.status_code == 201
    payload = created.json()
    assert payload["kind"] == "github"
    assert payload["repo_url"] == "https://github.com/MorpheApp/morphe-patches"
    assert payload["manifest_url"].startswith("https://raw.githubusercontent.com/")

    duplicate = auth_client.post(
        "/api/sources",
        json={"name": "Dup", "repo_url": "https://github.com/MorpheApp/morphe-patches"},
        headers=CSRF,
    )
    assert duplicate.status_code == 409

    listed = auth_client.get("/api/sources")
    assert [row["id"] for row in listed.json()] == [payload["id"]]

    patched = auth_client.patch(
        f"/api/sources/{payload['id']}",
        json={"channel": "dev", "enabled": False},
        headers=CSRF,
    )
    assert patched.status_code == 200
    assert patched.json()["channel"] == "dev"
    assert patched.json()["enabled"] is False

    enabled_only = auth_client.get("/api/sources?enabled_only=true")
    assert enabled_only.json() == []

    deleted = auth_client.delete(f"/api/sources/{payload['id']}", headers=CSRF)
    assert deleted.status_code == 200
    assert auth_client.get(f"/api/sources/{payload['id']}").status_code == 404


def test_source_registration_forms(auth_client):
    deep_link = auth_client.post(
        "/api/sources",
        json={"name": "Piko", "manifest_url": "https://patchforge.software/add-source?github=crimera/piko"},
        headers=CSRF,
    )
    assert deep_link.status_code == 201
    assert deep_link.json()["manifest_url"].endswith("crimera/piko/main/patches-bundle.json")

    direct = auth_client.post(
        "/api/sources",
        json={"name": "Direct", "manifest_url": "https://example.org/patches-bundle.json"},
        headers=CSRF,
    )
    assert direct.status_code == 201
    assert direct.json()["kind"] == "manifest"
    assert direct.json()["manifest_url"] == "https://example.org/patches-bundle.json"

    invalid = auth_client.post(
        "/api/sources",
        json={"name": "Nothing"},
        headers=CSRF,
    )
    assert invalid.status_code == 400


def test_source_refresh_without_services(auth_client):
    created = auth_client.post(
        "/api/sources", json={"name": "S", "repo_url": "github.com/a/b"}, headers=CSRF
    )
    source_id = created.json()["id"]
    refreshed = auth_client.post(f"/api/sources/{source_id}/refresh", headers=CSRF)
    assert refreshed.status_code == 200
    body = refreshed.json()
    assert body["service_available"] is False
    assert body["status"] == "unavailable"
    assert body["checked_at"] is not None
    row = auth_client.get(f"/api/sources/{source_id}").json()
    assert row["last_checked_at"] is not None


# ------------------------------------------------------------------------ apps
def test_app_crud(auth_client):
    app_id = make_app(auth_client)
    assert auth_client.get(f"/api/apps/{app_id}").status_code == 200

    duplicate = auth_client.post("/api/apps", json={"package_name": "com.example.app"}, headers=CSRF)
    assert duplicate.status_code == 409

    patched = auth_client.patch(
        f"/api/apps/{app_id}",
        json={
            "supported_versions": ["1.0.0", "1.0.1"],
            "pinned_cert_sha256": "AA:BB:" + "C" * 60,
            "version_policy": "force_latest",
            "required_input_type": "apkm",
            "enabled": False,
        },
        headers=CSRF,
    )
    assert patched.status_code == 200
    body = patched.json()
    assert body["supported_versions"] == ["1.0.0", "1.0.1"]
    assert body["pinned_cert_sha256"] == "aabb" + "c" * 60
    assert body["version_policy"] == "force_latest"
    assert body["required_input_type"] == "APKM"
    assert body["enabled"] is False

    bad = auth_client.patch(f"/api/apps/{app_id}", json={"pinned_cert_sha256": "zz"}, headers=CSRF)
    assert bad.status_code == 422

    invalid_source = auth_client.patch(
        f"/api/apps/{app_id}", json={"acquisition_source": "gplay"}, headers=CSRF
    )
    assert invalid_source.status_code == 422

    assert auth_client.delete(f"/api/apps/{app_id}", headers=CSRF).status_code == 200
    assert auth_client.get(f"/api/apps/{app_id}").status_code == 404


def test_resolve_versions_uses_cache_without_services(auth_client):
    app_id = make_app(auth_client, supported_versions=["1.0.0", "1.2.3"])
    response = auth_client.post(f"/api/apps/{app_id}/resolve-versions", headers=CSRF)
    assert response.status_code == 200
    body = response.json()
    assert body["service_available"] is False
    assert [item["version"] for item in body["versions"]] == ["1.0.0", "1.2.3"]
    assert body["package_name"] == "com.example.app"


# --------------------------------------------------------------------- patches
def test_patch_catalogue_grouped_by_source(auth_client):
    ids_a = seed_catalog(source_name="Source A")
    ids_b = seed_catalog(source_name="Source B")

    response = auth_client.get("/api/patches")
    assert response.status_code == 200
    groups = response.json()["sources"]
    assert len(groups) == 2
    assert {group["source_id"] for group in groups} == {ids_a["source_id"], ids_b["source_id"]}
    first = groups[0]
    assert first["bundle_id"] == ids_a["bundle_id"]
    assert first["bundle_version"] == "1.0.0"
    names = [patch["name"] for patch in first["patches"]]
    assert names == ["Clone app", "Hide ads"]
    hide_ads = next(patch for patch in first["patches"] if patch["name"] == "Hide ads")
    assert hide_ads["default"] is True
    assert hide_ads["package_name"] == "com.example.app"
    assert hide_ads["apk_file_type"] == "APK_REQUIRED"
    assert hide_ads["compatible_versions"] == ["1.0.0", "1.0.1"]
    assert hide_ads["options"][0]["key"] == "hide-player-buttons"

    filtered = auth_client.get("/api/patches?source_id=%d" % ids_b["source_id"])
    assert [group["source_id"] for group in filtered.json()["sources"]] == [ids_b["source_id"]]

    other_package = auth_client.get("/api/patches?package=com.other.app")
    assert other_package.json()["sources"] == []

    packages = auth_client.get("/api/patches/packages")
    assert packages.status_code == 200
    assert packages.json() == ["com.example.app"]


def test_patch_catalogue_hides_disabled_sources(auth_client):
    ids = seed_catalog(source_name="Off", enabled=False)
    assert auth_client.get("/api/patches").json()["sources"] == []
    included = auth_client.get("/api/patches?include_disabled=true&source_id=%d" % ids["source_id"])
    assert len(included.json()["sources"]) == 1


# -------------------------------------------------------------------- profiles
def test_profile_requires_multi_source_ack(auth_client):
    first = seed_catalog(source_name="A")
    second = seed_catalog(source_name="B")
    app_id = make_app(auth_client)

    rejected = make_profile(auth_client, app_id, [first["source_id"], second["source_id"]])
    assert rejected.status_code == 409
    assert "acknowledged_multi_source" in rejected.json()["detail"]

    accepted = make_profile(
        auth_client,
        app_id,
        [first["source_id"], second["source_id"]],
        acknowledged_multi_source=True,
    )
    assert accepted.status_code == 201
    body = accepted.json()
    assert body["enabled_sources"] == [first["source_id"], second["source_id"]]
    assert body["multi_source"] is True
    assert body["options_initialized"] is True
    assert Path(body["options_path"]).is_file()


def test_profile_options_roundtrip(auth_client):
    ids = seed_catalog()
    app_id = make_app(auth_client)
    created = make_profile(auth_client, app_id, [ids["source_id"]])
    assert created.status_code == 201
    profile = created.json()

    options = auth_client.get(f"/api/profiles/{profile['id']}/options")
    assert options.status_code == 200
    payload = options.json()
    assert payload[0]["source_id"] == ids["source_id"]  # response enrichment for the UI tabs
    assert isinstance(payload, list) and payload
    entry = payload[0]
    assert entry["meta"]["source_id"] == ids["source_id"]
    assert entry["patches"]["Hide ads"]["enabled"] is True
    assert entry["patches"]["Clone app"]["enabled"] is False
    assert entry["patches"]["Hide ads"]["options"]["hide-player-buttons"] is True
    assert options.headers["X-Options-Initialized"] == "true"

    modified = [
        {
            "meta": entry["meta"],
            "patches": {
                "Hide ads": {"enabled": False, "options": {"hide-player-buttons": False}},
                "Clone app": {"enabled": True, "options": {}},
            },
        }
    ]
    put = auth_client.put(f"/api/profiles/{profile['id']}/options", json=modified, headers=CSRF)
    assert put.status_code == 200
    assert put.json() == modified
    stored = json.loads(Path(profile["options_path"]).read_text(encoding="utf-8"))
    assert stored == modified

    invalid = auth_client.put(f"/api/profiles/{profile['id']}/options", json={"nope": 1}, headers=CSRF)
    assert invalid.status_code == 400


def test_profile_options_put_requires_ack(auth_client):
    first = seed_catalog(source_name="A")
    second = seed_catalog(source_name="B")
    app_id = make_app(auth_client)
    profile = make_profile(
        auth_client, app_id, [first["source_id"], second["source_id"]], acknowledged_multi_source=True
    ).json()
    # Drop the acknowledgement after creation, then the PUT must be refused.
    auth_client.patch(f"/api/profiles/{profile['id']}", json={"acknowledged_multi_source": False}, headers=CSRF)
    response = auth_client.put(f"/api/profiles/{profile['id']}/options", json=[], headers=CSRF)
    assert response.status_code == 409


def test_profile_update_and_delete(auth_client):
    ids = seed_catalog()
    app_id = make_app(auth_client)
    profile = make_profile(auth_client, app_id, [ids["source_id"]]).json()

    patched = auth_client.patch(
        f"/api/profiles/{profile['id']}",
        json={"name": "nightly", "auto_apply": True, "force": True, "output_package_id": "com.example.patched"},
        headers=CSRF,
    )
    assert patched.status_code == 200
    assert patched.json()["auto_apply"] is True
    assert patched.json()["output_package_id"] == "com.example.patched"

    bad_package = auth_client.patch(
        f"/api/profiles/{profile['id']}", json={"output_package_id": "bad id!"}, headers=CSRF
    )
    assert bad_package.status_code == 422

    assert auth_client.delete(f"/api/profiles/{profile['id']}", headers=CSRF).status_code == 200
    assert not Path(profile["options_path"]).exists()


def test_profile_without_sources_is_rejected(auth_client):
    app_id = make_app(auth_client)
    response = auth_client.post(
        "/api/profiles", json={"app_id": app_id, "name": "empty"}, headers=CSRF
    )
    assert response.status_code == 400
    unknown = auth_client.post(
        "/api/profiles", json={"app_id": app_id, "name": "x", "enabled_sources": [999]}, headers=CSRF
    )
    assert unknown.status_code == 400


# ---------------------------------------------------------------------- builds
def test_build_lifecycle(auth_client):
    ids = seed_catalog()
    app_id = make_app(auth_client)
    profile = make_profile(auth_client, app_id, [ids["source_id"]]).json()

    created = auth_client.post("/api/builds", json={"profile_id": profile["id"]}, headers=CSRF)
    assert created.status_code == 202
    build_id = created.json()["build_id"]
    assert created.json()["status"] == "queued"

    duplicate = auth_client.post("/api/builds", json={"profile_id": profile["id"]}, headers=CSRF)
    assert duplicate.status_code == 409
    assert str(build_id) in duplicate.json()["detail"]

    detail = auth_client.get(f"/api/builds/{build_id}")
    assert detail.status_code == 200
    body = detail.json()
    assert body["trigger"] == "manual"
    assert body["profile_name"] == "default"
    assert body["package_name"] == "com.example.app"
    assert body["step"] is None
    assert body["progress"] == 5
    assert body["logs"] == [] and body["artifacts"] == []

    logs = auth_client.get(f"/api/builds/{build_id}/logs?offset=0")
    assert logs.status_code == 200
    assert logs.json()["lines"] == []

    listing = auth_client.get("/api/builds?limit=10")
    assert [row["id"] for row in listing.json()] == [build_id]

    canceled = auth_client.post(f"/api/builds/{build_id}/cancel", headers=CSRF)
    assert canceled.status_code == 200
    assert canceled.json()["status"] == "canceled"
    assert canceled.json()["finished_at"] is not None

    again = auth_client.post(f"/api/builds/{build_id}/cancel", headers=CSRF)
    assert again.status_code == 409

    retried = auth_client.post(f"/api/builds/{build_id}/retry", headers=CSRF)
    assert retried.status_code == 202
    assert retried.json()["build_id"] != build_id
    assert retried.json()["status"] == "queued"

    artifact = auth_client.get(f"/api/builds/{build_id}/artifact")
    assert artifact.status_code == 404


def test_build_logs_from_db_and_file(auth_client):
    ids = seed_catalog()
    app_id = make_app(auth_client)
    profile = make_profile(auth_client, app_id, [ids["source_id"]]).json()
    build_id = auth_client.post(
        "/api/builds", json={"profile_id": profile["id"]}, headers=CSRF
    ).json()["build_id"]

    build_dir = SETTINGS.builds_dir / str(build_id)
    build_dir.mkdir(parents=True, exist_ok=True)
    (build_dir / "log.txt").write_text("\n".join(f"line {index}" for index in range(6)), encoding="utf-8")

    from app.models.tables import BuildLog

    with session_scope() as session:
        session.add(BuildLog(build_id=build_id, step="patch", level="info", message="db line 1"))
        session.add(BuildLog(build_id=build_id, step="patch", level="warn", message="db line 2"))

    db_logs = auth_client.get(f"/api/builds/{build_id}/logs").json()
    assert db_logs["total"] == 2
    assert [line["message"] for line in db_logs["lines"]] == ["db line 1", "db line 2"]
    assert db_logs["eof"] is True

    second_page = auth_client.get(f"/api/builds/{build_id}/logs?offset=1&limit=1").json()
    assert [line["message"] for line in second_page["lines"]] == ["db line 2"]
    assert second_page["next_offset"] == 2

    file_logs = auth_client.get(f"/api/builds/{build_id}/logs?source=file&offset=2&limit=2").json()
    assert [line["message"] for line in file_logs["lines"]] == ["line 2", "line 3"]
    assert file_logs["total"] == 6

    detail = auth_client.get(f"/api/builds/{build_id}").json()
    assert detail["log_count"] == 2
    assert [line["message"] for line in detail["logs"]] == ["db line 1", "db line 2"]


def test_build_artifact_download(auth_client):
    ids = seed_catalog()
    app_id = make_app(auth_client)
    profile = make_profile(auth_client, app_id, [ids["source_id"]]).json()
    build_id = auth_client.post(
        "/api/builds", json={"profile_id": profile["id"]}, headers=CSRF
    ).json()["build_id"]

    apk_path = SETTINGS.builds_dir / str(build_id) / "out.apk"
    apk_path.parent.mkdir(parents=True, exist_ok=True)
    apk_path.write_bytes(b"PK\x03\x04fake-apk-bytes")
    with session_scope() as session:
        session.add(
            Artifact(
                build_id=build_id,
                apk_path=str(apk_path),
                version_name="1.0.0",
                version_code=100,
                signer_sha256="b" * 64,
                size=apk_path.stat().st_size,
                published=True,
            )
        )

    response = auth_client.get(f"/api/builds/{build_id}/artifact")
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/vnd.android.package-archive"
    assert response.content == b"PK\x03\x04fake-apk-bytes"

    head = auth_client.head(f"/api/builds/{build_id}/artifact")
    assert head.status_code == 200
    assert head.headers["content-length"] == str(len(b"PK\x03\x04fake-apk-bytes"))

    detail = auth_client.get(f"/api/builds/{build_id}").json()
    assert len(detail["artifacts"]) == 1
    assert detail["artifacts"][0]["file_name"] == "out.apk"


def test_build_for_unknown_profile(auth_client):
    response = auth_client.post("/api/builds", json={"profile_id": 404}, headers=CSRF)
    assert response.status_code == 404


# ------------------------------------------------------------------ originals
def _xapk_bytes(package_name: str, version_name: str = "1.0.0", version_code: int = 100) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(
            "manifest.json",
            json.dumps(
                {
                    "package_name": package_name,
                    "version_name": version_name,
                    "version_code": version_code,
                    "name": "Example",
                }
            ),
        )
    return buffer.getvalue()


def test_original_upload_verifies_manifest(auth_client):
    app_id = make_app(auth_client)
    payload = _xapk_bytes("com.example.app")
    response = auth_client.post(
        "/api/originals",
        data={"app_id": str(app_id)},
        files={"file": ("youtube-1.0.0.xapk", payload, "application/octet-stream")},
        headers=CSRF,
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["newly_created"] is True
    assert body["version_name"] == "1.0.0"
    assert body["version_code"] == 100
    assert body["ext"] == "xapk"
    assert body["verified"] is True
    assert body["package_name"] == "com.example.app"
    assert body["supported"] is None  # no cached supported versions
    assert Path(body["path"]).is_file()

    duplicate = auth_client.post(
        "/api/originals",
        data={"app_id": str(app_id)},
        files={"file": ("again.xapk", payload, "application/octet-stream")},
        headers=CSRF,
    )
    assert duplicate.status_code == 201
    assert duplicate.json()["newly_created"] is False
    assert duplicate.json()["id"] == body["id"]

    listed = auth_client.get(f"/api/originals?app_id={app_id}").json()
    assert [row["id"] for row in listed] == [body["id"]]


def test_original_upload_rejects_package_mismatch(auth_client):
    app_id = make_app(auth_client)
    response = auth_client.post(
        "/api/originals",
        data={"app_id": str(app_id)},
        files={"file": ("wrong.xapk", _xapk_bytes("com.other.app"), "application/octet-stream")},
        headers=CSRF,
    )
    assert response.status_code == 400
    assert "package mismatch" in response.json()["detail"]


def test_original_upload_rejects_bad_extension(auth_client):
    app_id = make_app(auth_client)
    response = auth_client.post(
        "/api/originals",
        data={"app_id": str(app_id)},
        files={"file": ("notes.txt", b"hello", "text/plain")},
        headers=CSRF,
    )
    assert response.status_code == 400


def test_original_upload_enforces_size_limit(monkeypatch, auth_client):
    app_id = make_app(auth_client)
    monkeypatch.setattr(SETTINGS, "max_upload_mb", 1)
    big = _xapk_bytes("com.example.app") + b"\x00" * (1024 * 1024 + 10)
    response = auth_client.post(
        "/api/originals",
        data={"app_id": str(app_id)},
        files={"file": ("big.xapk", big, "application/octet-stream")},
        headers=CSRF,
    )
    assert response.status_code == 413


def test_original_package_verification_marks_unsupported(auth_client):
    app_id = make_app(auth_client, supported_versions=["2.0.0"])
    response = auth_client.post(
        "/api/originals",
        data={"app_id": str(app_id)},
        files={"file": ("v.xapk", _xapk_bytes("com.example.app"), "application/octet-stream")},
        headers=CSRF,
    )
    assert response.status_code == 201
    assert response.json()["supported"] is False


# ----------------------------------------------------------------- repo static
def test_repo_static_headers_and_ranges(client):
    repo_dir = SETTINGS.repo_dir
    repo_dir.mkdir(parents=True, exist_ok=True)
    (repo_dir / "index-v1.json").write_text('{"repo":{}}', encoding="utf-8")
    (repo_dir / "com.example.app_100.apk").write_bytes(b"0123456789")

    index = client.get("/repo/index-v1.json")
    assert index.status_code == 200
    assert index.headers["content-type"].startswith("application/json")
    assert index.headers["cache-control"] == "public, max-age=60, must-revalidate"
    assert index.headers["accept-ranges"] == "bytes"
    etag = index.headers["etag"]

    cached = client.get("/repo/index-v1.json", headers={"If-None-Match": etag})
    assert cached.status_code == 304
    assert cached.content == b""

    apk = client.get("/repo/com.example.app_100.apk")
    assert apk.status_code == 200
    assert apk.headers["content-type"] == "application/vnd.android.package-archive"
    assert apk.headers["cache-control"] == "public, max-age=31536000, immutable"
    assert apk.content == b"0123456789"

    partial = client.get("/repo/com.example.app_100.apk", headers={"Range": "bytes=2-4"})
    assert partial.status_code == 206
    assert partial.content == b"234"
    assert partial.headers["content-range"] == "bytes 2-4/10"
    assert partial.headers["content-length"] == "3"

    suffix = client.get("/repo/com.example.app_100.apk", headers={"Range": "bytes=-3"})
    assert suffix.status_code == 206
    assert suffix.content == b"789"

    invalid = client.get("/repo/com.example.app_100.apk", headers={"Range": "bytes=100-200"})
    assert invalid.status_code == 416
    assert invalid.headers["content-range"] == "bytes */10"

    head = client.head("/repo/com.example.app_100.apk")
    assert head.status_code == 200
    assert head.headers["content-length"] == "10"
    assert head.content == b""


def test_repo_static_never_falls_back_to_spa(client):
    repo_dir = SETTINGS.repo_dir
    repo_dir.mkdir(parents=True, exist_ok=True)
    missing = client.get("/repo/missing.json")
    assert missing.status_code == 404
    assert missing.headers["content-type"].startswith("text/plain")
    assert b"PatchForge UI" not in missing.content

    root = client.get("/repo")
    assert root.status_code == 404

    traversal = client.get("/repo/%2e%2e/app.db")
    assert traversal.status_code == 404

    hidden = client.get("/repo/.hidden")
    assert hidden.status_code == 404

    directory = client.get("/repo/icons")
    assert directory.status_code == 404


def test_frontend_spa_fallback_still_works(client):
    index = client.get("/")
    assert index.status_code == 200
    assert "PatchForge UI" in index.text
    deep_link = client.get("/builds/12")
    assert deep_link.status_code == 200
    assert "PatchForge UI" in deep_link.text
    asset = client.get("/assets/app.js")
    assert asset.status_code == 200


# ----------------------------------------------------------------------- repo
def test_repo_status_and_update(auth_client):
    status = auth_client.get("/api/repo/status")
    assert status.status_code == 200
    body = status.json()
    assert body["repo_url"].startswith("https://")
    assert body["initialized"] is False
    assert body["index_present"] is False

    repo_dir = SETTINGS.repo_dir
    repo_dir.mkdir(parents=True, exist_ok=True)
    (repo_dir / "index-v1.json").write_text(
        json.dumps({"repo": {"fingerprint": "AB" * 32}}), encoding="utf-8"
    )
    (repo_dir / "com.example.app_100.apk").write_bytes(b"x" * 32)

    refreshed = auth_client.get("/api/repo/status").json()
    assert refreshed["index_present"] is True
    assert refreshed["index_v1_present"] is True
    assert refreshed["apk_count"] == 1
    assert refreshed["fingerprint"] == ("ab" * 32)
    assert refreshed["total_size"] >= 32

    update = auth_client.post("/api/repo/update", headers=CSRF)
    assert update.status_code == 202
    assert update.json()["service_available"] is False
    assert update.json()["status"] == "unavailable"


def test_repo_settings_view(auth_client):
    body = auth_client.get("/api/repo/settings").json()
    assert body["name"] == "PatchForge"
    assert isinstance(body["services"], dict) and "sources" in body["services"]
    assert body["secrets"]["keystore"] is False


# ------------------------------------------------------------------ scheduler
def test_scheduler_status_and_run(auth_client):
    seed_catalog(source_name="A")
    make_app(auth_client)
    status = auth_client.get("/api/scheduler/status").json()
    assert status["monitored_apps"] == 1
    assert status["enabled_sources"] == 1
    assert status["interval_minutes"] == SETTINGS.scheduler_interval_minutes
    assert status["service_available"] is False
    assert status["next_run_at"] is not None

    run = auth_client.post("/api/scheduler/run", headers=CSRF)
    assert run.status_code == 202
    body = run.json()
    assert body["service_available"] is False
    assert body["status"] == "deferred"
    assert body["started_at"] is not None

    again = auth_client.get("/api/scheduler/status").json()
    assert again["last_run_at"] is not None


def test_worker_heartbeat_endpoint(auth_client):
    heartbeat = SETTINGS.data_dir / "worker-heartbeat.json"
    heartbeat.write_text(
        json.dumps(
            {
                "pid": 1,
                "status": "idle",
                "updated_at": "2000-01-01T00:00:00+00:00",
                "current_build_id": None,
            }
        ),
        encoding="utf-8",
    )
    body = auth_client.get("/api/scheduler/heartbeat").json()
    assert body["alive"] is False
    assert body["fresh"] is False
    assert body["status"] == "idle"
    assert body["heartbeat"]["pid"] == 1


# ------------------------------------------------------------------- settings
def test_settings_get_and_patch(auth_client):
    view = auth_client.get("/api/settings")
    assert view.status_code == 200
    body = view.json()
    assert body["settings"]["app_name"] == "PatchForge"
    assert body["access"]["mode"] == "none"
    assert body["paths"]["db_path"].endswith("app.db")
    assert body["paths"]["disk_total"] is not None

    patched = auth_client.patch(
        "/api/settings",
        json={"settings": {"scheduler.interval_minutes": 45, "repo_name": "PatchForge LAN"}},
        headers=CSRF,
    )
    assert patched.status_code == 200
    assert patched.json()["editable"]["scheduler.interval_minutes"] == 45
    assert patched.json()["editable"]["repo.name"] == "PatchForge LAN"
    assert auth_client.get("/api/scheduler/status").json()["interval_minutes"] == 45

    flat = auth_client.patch("/api/settings", json={"repo_description": "desc"}, headers=CSRF)
    assert flat.status_code == 200
    assert flat.json()["editable"]["repo.description"] == "desc"

    unknown = auth_client.patch("/api/settings", json={"settings": {"auth.password_hash": "x"}}, headers=CSRF)
    assert unknown.status_code == 422

    typo = auth_client.patch("/api/settings", json={"repo_nam": "x"}, headers=CSRF)
    assert typo.status_code == 422

    bad_int = auth_client.patch(
        "/api/settings", json={"settings": {"scheduler.interval_minutes": 0}}, headers=CSRF
    )
    assert bad_int.status_code == 422

    schema = auth_client.get("/api/settings/schema").json()
    assert "scheduler.interval_minutes" in schema["editable"]





# ---------------------------------------------------------------------- bridge
def test_bridge_adapts_keyword_only_services(monkeypatch):
    import types

    module = types.ModuleType("patchforge_fake_service")
    calls: list[dict] = []

    def scan_once(session, *, paths=None):
        calls.append({"session": session, "paths": paths})
        return {"ok": True}

    module.scan_once = scan_once
    sys.modules["patchforge_fake_service"] = module
    monkeypatch.setattr(bridge, "resolve", lambda dotted: _REAL_BRIDGE_RESOLVE(dotted))
    try:
        result = bridge.call(["patchforge_fake_service.scan_once"], "SESSION", paths="P")
        assert result.ok is True
        assert result.value == {"ok": True}
        assert calls == [{"session": "SESSION", "paths": "P"}]

        missing = bridge.call(["patchforge_fake_service.nope"], "SESSION")
        assert missing.ok is False
        assert missing.available is False

        failing = bridge.call(["patchforge_fake_service.explode"])
        assert failing.ok is False
        assert failing.error is None or "AttributeError" not in failing.error
    finally:
        sys.modules.pop("patchforge_fake_service", None)


def test_bridge_dataclass_and_to_dict_normalisation():
    import types

    module = types.ModuleType("patchforge_fake_models")

    class Thing:
        def to_dict(self):
            return {"a": 1}

    module.Thing = Thing
    sys.modules["patchforge_fake_models"] = module
    try:
        thing = Thing()
        assert bridge.as_dict(thing) == {"a": 1}
        assert bridge.as_dict(None) == {}
        assert bridge.as_dict({"b": 2}) == {"b": 2}
    finally:
        sys.modules.pop("patchforge_fake_models", None)


# ----------------------------------------------------------------------- misc
def test_engine_reuse_and_settings_store():
    from app.core.settings_store import delete_setting, get_setting, set_setting

    with session_scope() as session:
        set_setting(session, "unit.key", {"value": 1})
    with session_scope() as session:
        assert get_setting(session, "unit.key") == {"value": 1}
        delete_setting(session, "unit.key")
    with session_scope() as session:
        assert get_setting(session, "unit.key") is None


def test_openapi_and_docs_are_available(auth_client):
    openapi = auth_client.get("/api/openapi.json")
    assert openapi.status_code == 200
    paths = openapi.json()["paths"]
    for expected in (
        "/api/sources",
        "/api/apps",
        "/api/patches",
        "/api/profiles",
        "/api/builds",
        "/api/builds/{build_id}/logs",
        "/api/builds/{build_id}/artifact",
        "/api/originals",
        "/api/repo/status",
        "/api/repo/update",
        "/api/scheduler/status",
        "/api/scheduler/run",
        "/api/settings",
        "/repo/{path}",
    ):
        assert expected in paths, expected


# --------------------------------------------------- frontend contract aliases
def test_app_accepts_ui_payload_aliases(auth_client):
    """The UI posts ``supported_versions_json`` and uppercased input types."""
    response = auth_client.post(
        "/api/apps",
        json={
            "package_name": "com.example.app",
            "display_name": "Example",
            "required_input_type": "APK",
            "acquisition_source": "justapk",
            "version_policy": "latest_supported",
            "supported_versions_json": ["1.0.0", "2.0.0"],
            "pinned_cert_sha256": None,
            "enabled": True,
            "auto_patch": True,
        },
        headers=CSRF,
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["required_input_type"] == "APK"
    assert body["supported_versions"] == ["1.0.0", "2.0.0"]
    assert body["supported_versions_json"] == ["1.0.0", "2.0.0"]

    lower = auth_client.patch(
        f"/api/apps/{body['id']}", json={"required_input_type": "xapk"}, headers=CSRF
    )
    assert lower.status_code == 200
    assert lower.json()["required_input_type"] == "XAPK"


def test_profile_read_exposes_json_aliases(auth_client):
    ids = seed_catalog()
    app_id = make_app(auth_client)
    profile = make_profile(auth_client, app_id, [ids["source_id"]]).json()
    assert profile["enabled_sources"] == [ids["source_id"]]
    assert profile["enabled_sources_json"] == [ids["source_id"]]
    assert profile["app_package"] == "com.example.app"
    assert profile["app_display_name"] == "Example"
    assert profile["multi_source"] is False


def test_build_detail_matches_frontend_contract(auth_client):
    ids = seed_catalog()
    app_id = make_app(auth_client)
    profile = make_profile(auth_client, app_id, [ids["source_id"]]).json()
    build_id = auth_client.post(
        "/api/builds", json={"profile_id": profile["id"]}, headers=CSRF
    ).json()["build_id"]

    detail = auth_client.get(f"/api/builds/{build_id}").json()
    assert detail["build"]["id"] == build_id
    assert detail["build"]["app_package"] == "com.example.app"
    assert detail["build"]["bundle_versions_json"] == {}
    assert isinstance(detail["logs"], list)
    assert isinstance(detail["artifacts"], list)
    # flat compatibility
    assert detail["status"] == "queued"

    canceled = auth_client.post(f"/api/builds/{build_id}/cancel", headers=CSRF).json()
    assert canceled["ok"] is True
    assert canceled["status"] == "canceled"


def test_settings_flat_keys_for_dashboard(auth_client):
    body = auth_client.get("/api/settings").json()
    assert body["default_check_interval_minutes"] == SETTINGS.default_check_interval_minutes
    assert body["scheduler_interval_minutes"] == SETTINGS.scheduler_interval_minutes
    assert body["check_interval_minutes"] == SETTINGS.scheduler_interval_minutes
    assert body["data_dir"] == str(DATA_DIR)
    assert body["disk_total_bytes"] is not None
    assert body["disk_used_bytes"] is not None
    assert body["justapk_available"] in {True, False}
    assert body["repo_name"] == "PatchForge"


def test_justapk_test_endpoint(monkeypatch, auth_client):
    class FakeCompleted:
        returncode = 0
        stdout = "justapk, version 0.1.1\n"
        stderr = ""

    def fake_run(*args, **kwargs):
        return FakeCompleted()

    monkeypatch.setattr("app.api.settings.subprocess.run", fake_run)
    response = auth_client.post("/api/settings/justapk-test", headers=CSRF)
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["version"] == "justapk, version 0.1.1"
    assert auth_client.get("/api/settings").json()["justapk_version"] == body["version"]


def test_artifact_upload_and_repo_ok_flags(auth_client):
    app_id = make_app(auth_client)
    upload = auth_client.post(
        "/api/originals",
        data={"app_id": str(app_id), "version_name": "1.0.0"},
        files={"file": ("v.xapk", _xapk_bytes("com.example.app"), "application/octet-stream")},
        headers=CSRF,
    ).json()
    assert upload["ok"] is True
    assert upload["original"]["id"] == upload["id"]
    assert upload["original"]["version_code"] == 100

    assert auth_client.post("/api/repo/update", headers=CSRF).json()["ok"] is True
    assert auth_client.post("/api/scheduler/run", headers=CSRF).json()["ok"] is True


def test_repo_update_success_records_fingerprint(monkeypatch, auth_client):
    """Publisher success path: fingerprint + last_update are persisted."""
    from app.core.bridge import ServiceCall

    monkeypatch.setattr(
        "app.api.repo.call",
        lambda candidates, *args, **kwargs: ServiceCall(
            ok=True,
            value={"status": "updated", "fingerprint": "cd" * 32, "index_generated": True},
            target="app.services.publisher.update_repo",
        ),
    )
    response = auth_client.post("/api/repo/update", headers=CSRF)
    assert response.status_code == 202, response.text
    body = response.json()
    assert body["ok"] is True
    assert body["status"] == "updated"
    status = auth_client.get("/api/repo/status").json()
    assert status["fingerprint"] == "cd" * 32
    assert status["last_update"] is not None


def test_repo_update_service_failure_returns_502(monkeypatch, auth_client):
    from app.core.bridge import ServiceCall

    monkeypatch.setattr(
        "app.api.repo.call",
        lambda candidates, *args, **kwargs: ServiceCall(
            ok=False,
            error="PublisherError: apksigner is required for fdroid update",
            target="app.services.publisher.update_repo",
        ),
    )
    response = auth_client.post("/api/repo/update", headers=CSRF)
    assert response.status_code == 502, response.text
    body = response.json()
    assert body["ok"] is False
    assert body["status"] == "error"
    assert "apksigner" in body["detail"]


def test_scheduler_run_success_uses_service_report(monkeypatch, auth_client):
    from app.core.bridge import ServiceCall

    monkeypatch.setattr(
        "app.api.scheduler.call",
        lambda candidates, *args, **kwargs: ServiceCall(
            ok=True,
            value={"builds_queued": [], "sources_refreshed": 0, "errors": []},
            target="app.services.scheduler.run_all",
        ),
    )
    response = auth_client.post("/api/scheduler/run", headers=CSRF)
    assert response.status_code == 202
    body = response.json()
    assert body["ok"] is True
    assert body["service_available"] is True
    assert body["status"] == "running"


def test_auth_endpoints_are_removed(client):
    for method, path in (
        ("get", "/api/auth/me"),
        ("post", "/api/auth/login"),
        ("post", "/api/auth/logout"),
    ):
        response = getattr(client, method)(path)
        assert response.status_code == 404, f"{method} {path} -> {response.status_code}"

    openapi = client.get("/api/openapi.json").json()["paths"]
    assert not any(path.startswith("/api/auth") for path in openapi)


def test_repository_spa_route_is_separated_from_repo_tree(client):
    # The UI route is ``/repository`` (React Router), served by the SPA fallback.
    page = client.get("/repository")
    assert page.status_code == 200
    assert page.headers["content-type"].startswith("text/html")
    nested = client.get("/repository/anything")
    assert nested.status_code == 200
    assert nested.headers["content-type"].startswith("text/html")

    # The F-Droid tree never falls back to HTML, including near-miss prefixes.
    for path in ("/repo", "/repo/", "/repo/nonexistent", "/repo/index-v1.json"):
        response = client.get(path)
        assert response.status_code == 404, path
        assert response.headers["content-type"].startswith("text/plain"), path


def test_timestamps_roundtrip_timezone_aware():
    from datetime import timezone

    from sqlmodel import select

    from app.models.tables import Build, BuildLog, PatchBundle, PatchSource

    from app.models.tables import App, Profile

    with session_scope() as session:
        source = PatchSource(name="tz", kind="manifest", manifest_url="https://example.org/tz.json")
        session.add(source)
        session.flush()
        session.add(PatchBundle(source_id=source.id, version="1.0.0"))
        session.flush()
        bundle = session.exec(select(PatchBundle)).first()
        assert bundle.created_at.tzinfo is not None
        assert bundle.created_at.utcoffset() == timezone.utc.utcoffset(None)

        app_row = App(package_name="com.tz.app", display_name="TZ")
        session.add(app_row)
        session.flush()
        profile = Profile(app_id=app_row.id, name="tz", enabled_sources_json="[]")
        session.add(profile)
        session.flush()
        build = Build(profile_id=profile.id, status="queued")
        session.add(build)
        session.flush()
        session.add(BuildLog(build_id=build.id, step="tz", level="info", message="aware check"))

    with session_scope() as session:
        entry = session.exec(select(BuildLog)).first()
        assert entry.created_at.tzinfo is not None
        assert entry.created_at.utcoffset() == timezone.utc.utcoffset(None)

    # Build rows written by the API use the same aware default (no naive values).
    with session_scope() as session:
        build = session.exec(select(Build)).first()
    assert build is None or build.started_at is None or build.started_at.tzinfo is not None


def test_verify_cert_pins_latest_original(auth_client):
    app_id = make_app(auth_client)
    xapk = _xapk_bytes("com.example.app")
    c = auth_client
    upload = c.post(
        "/api/originals",
        data={"app_id": str(app_id)},
        files={"file": ("v.xapk", xapk, "application/octet-stream")},
    )
    assert upload.status_code == 201
    original_id = upload.json()["id"]

    # Stored originals from a ZIP fallback have no certificate digest yet.
    response = c.post(f"/api/apps/{app_id}/verify-cert")
    assert response.status_code == 409

    with session_scope() as session:
        from sqlmodel import select

        from app.models.tables import App, OriginalApk

        original = session.exec(select(OriginalApk).where(OriginalApk.id == original_id)).first()
        original.cert_sha256 = "e" * 64
        session.add(original)
        session.flush()
        app_row = session.get(App, app_id)
        app_row.pinned_cert_sha256 = None
        session.add(app_row)

    pinned = c.post(f"/api/apps/{app_id}/verify-cert")
    assert pinned.status_code == 200
    assert pinned.json()["ok"] is True
    assert "e" * 64 in pinned.json()["message"]
    assert c.get(f"/api/apps/{app_id}").json()["pinned_cert_sha256"] == "e" * 64


def test_settings_schema_lists_editable_keys(auth_client):
    schema = auth_client.get("/api/settings/schema")
    assert schema.status_code == 200
    body = schema.json()
    assert "scheduler.interval_minutes" in body["editable"]
    assert "repo.name" in body["editable"]
    assert "auth_fields" not in body


def test_patches_defaults_to_enabled_sources(auth_client):
    enabled = seed_catalog(source_name="On")
    disabled = seed_catalog(source_name="Off", enabled=False)
    default = auth_client.get("/api/patches").json()["sources"]
    assert [group["source_id"] for group in default] == [enabled["source_id"]]
    included = auth_client.get(
        f"/api/patches?include_disabled=true&source_id={disabled['source_id']}"
    ).json()["sources"]
    assert [group["source_id"] for group in included] == [disabled["source_id"]]


# --------------------------------------------------------------- app catalog
def test_app_catalog_aggregates_and_filters(auth_client):
    youtube = seed_catalog(
        package_name="com.google.android.youtube",
        source_name="Source A",
        patches=(("Hide ads", True),),
        versions="21.47.483,21.30.216",
    )
    twitter = seed_catalog(
        package_name="com.twitter.android",
        source_name="Source A",
        patches=(("Hide ads", True), ("Copy media link", False)),
        apk_file_type="APKM",
        versions="12.19.1-release.0",
    )
    seed_catalog(
        package_name="com.reddit.frontpage",
        source_name="Source B",
        patches=(("Hide ads", True),),
        enabled=False,
    )
    # Wildcard catalogue rows cannot be registered and must be filtered out.
    with session_scope() as session:
        for index, wildcard in enumerate(("*", "universal", "ALL")):
            session.add(
                PatchCatalog(
                    bundle_id=youtube["bundle_id"],
                    package_name=wildcard,
                    patch_name=f"Universal patch {index}",
                    apk_file_type="APK_REQUIRED",
                )
            )

    response = auth_client.get("/api/apps/catalog")
    assert response.status_code == 200
    body = response.json()
    assert body["count"] == 2
    entries = {entry["package_name"]: entry for entry in body["apps"]}

    yt = entries["com.google.android.youtube"]
    assert yt["display_name"] == "YouTube"
    assert yt["required_input_type"] == "APK"
    assert yt["patch_count"] == 1
    assert yt["supported_versions"] == ["21.47.483", "21.30.216"]
    assert yt["registered"] is False and yt["app_id"] is None
    assert [source["source_name"] for source in yt["sources"]] == ["Source A"]
    assert yt["sources"][0]["bundle_version"] == "1.0.0"

    x = entries["com.twitter.android"]
    assert x["display_name"] == "X"
    assert x["required_input_type"] == "APKM"
    assert x["patch_count"] == 2
    assert x["sources"][0]["patch_count"] == 2
    assert x["supported_versions"] == ["12.19.1-release.0"]

    # Disabled sources are excluded by default but usable when explicitly selected.
    assert "com.reddit.frontpage" not in entries
    explicit = auth_client.get(f"/api/apps/catalog?source_id={twitter['source_id']}")
    assert explicit.status_code == 200
    assert [entry["package_name"] for entry in explicit.json()["apps"]] == ["com.twitter.android"]

    # Registration flags follow the App table.
    app_id = make_app(auth_client, "com.google.android.youtube", display_name="YouTube")
    refreshed = auth_client.get("/api/apps/catalog").json()
    yt = next(e for e in refreshed["apps"] if e["package_name"] == "com.google.android.youtube")
    assert yt["registered"] is True
    assert yt["app_id"] == app_id
    hidden = auth_client.get("/api/apps/catalog?include_registered=false").json()
    assert all(not entry["registered"] for entry in hidden["apps"])
    assert [entry["package_name"] for entry in hidden["apps"]] == ["com.twitter.android"]


def test_app_catalog_uses_latest_bundle_per_source(auth_client):
    ids = seed_catalog(package_name="com.example.app", source_name="Source L")
    with session_scope() as session:
        older = session.get(PatchBundle, ids["bundle_id"])
        newer = PatchBundle(
            source_id=older.source_id,
            version="2.0.0",
            mpp_path="/tmp/2.0.0.mpp",
            sha256="b" * 64,
        )
        session.add(newer)
        session.flush()
        session.add(
            PatchCatalog(
                bundle_id=newer.id,
                package_name="com.other.app",
                patch_name="Other patch",
                apk_file_type="APK_REQUIRED",
            )
        )

    packages = [
        entry["package_name"] for entry in auth_client.get("/api/apps/catalog").json()["apps"]
    ]
    assert packages == ["com.other.app"]


def test_app_create_autofills_from_catalog(auth_client):
    seed_catalog(
        package_name="com.google.android.youtube",
        source_name="Auto Source",
        patches=(("Hide ads", True),),
        versions="21.47.483,21.30.216",
    )
    seed_catalog(
        package_name="com.twitter.android",
        source_name="Auto Source",
        patches=(("Hide ads", True),),
        apk_file_type="APKM",
        versions="12.19.1-release.0",
    )

    created = auth_client.post("/api/apps", json={"package_name": "com.google.android.youtube"})
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["display_name"] == "YouTube"
    assert body["supported_versions"] == ["21.47.483", "21.30.216"]
    assert body["required_input_type"] == "APK"

    apkm = auth_client.post("/api/apps", json={"package_name": "com.twitter.android"})
    assert apkm.status_code == 201
    assert apkm.json()["display_name"] == "X"
    assert apkm.json()["required_input_type"] == "APKM"
    assert apkm.json()["supported_versions"] == ["12.19.1-release.0"]

    # Explicit values always win over catalogue inference.
    seed_catalog(
        package_name="com.instagram.android",
        source_name="Auto Source",
        patches=(("Hide ads", True),),
        apk_file_type="APKM",
        versions="452.1.0.53.64",
    )
    explicit = auth_client.post(
        "/api/apps",
        json={
            "package_name": "com.instagram.android",
            "display_name": "IG custom",
            "required_input_type": "apk",
            "supported_versions": ["9.9.9"],
        },
    )
    assert explicit.status_code == 201
    assert explicit.json()["display_name"] == "IG custom"
    assert explicit.json()["required_input_type"] == "APK"
    assert explicit.json()["supported_versions"] == ["9.9.9"]

    guessed = auth_client.post("/api/apps", json={"package_name": "com.example.app"})
    assert guessed.status_code == 201
    assert guessed.json()["display_name"] == "Example"
    assert guessed.json()["supported_versions"] == []


# ------------------------------------------------------- Hydrogen UX audit P0/P1
def test_init_db_migrates_legacy_patch_catalog():
    """An old DB without description/app_display_name must upgrade in place."""
    engine = get_engine()
    with engine.begin() as connection:
        connection.exec_driver_sql("DROP TABLE patch_catalog")
        connection.exec_driver_sql(
            """
            CREATE TABLE patch_catalog (
                id INTEGER PRIMARY KEY,
                bundle_id INTEGER,
                package_name TEXT,
                patch_name TEXT,
                category TEXT,
                default_enabled BOOLEAN,
                options_json TEXT,
                compatible_versions TEXT,
                apk_file_type TEXT
            )
            """
        )
    init_db(engine)
    with engine.connect() as connection:
        columns = {
            str(row[1])
            for row in connection.exec_driver_sql("PRAGMA table_info(patch_catalog)").fetchall()
        }
    assert {"description", "app_display_name"} <= columns


def test_patches_expose_description_and_include_universal(auth_client):
    from sqlmodel import select

    from app.models.tables import PatchCatalog

    ids = seed_catalog(package_name="com.example.app", patches=(("Hide ads", True),))
    with session_scope() as session:
        row = session.exec(select(PatchCatalog).where(PatchCatalog.patch_name == "Hide ads")).first()
        row.description = "Removes ads everywhere"
        row.app_display_name = "Example App"
        session.add(row)
        session.add(
            PatchCatalog(
                bundle_id=ids["bundle_id"],
                package_name="*",
                patch_name="Universal tweaks",
                description="Applies to every app",
                apk_file_type="APK_REQUIRED",
            )
        )

    patches = auth_client.get("/api/patches?package=com.example.app").json()["sources"][0]["patches"]
    by_name = {patch["name"]: patch for patch in patches}
    assert "Universal tweaks" in by_name
    assert by_name["Universal tweaks"]["package_name"] == "*"
    assert by_name["Hide ads"]["description"] == "Removes ads everywhere"
    assert by_name["Hide ads"]["app_display_name"] == "Example App"

    without_universal = auth_client.get(
        "/api/patches?package=com.example.app&include_universal=false"
    ).json()["sources"][0]["patches"]
    assert "Universal tweaks" not in {patch["name"] for patch in without_universal}


def test_app_catalog_prefers_app_display_name(auth_client):
    from sqlmodel import select

    from app.models.tables import PatchCatalog

    seed_catalog(package_name="com.example.custom", source_name="Named Source", patches=(("P", True),))
    with session_scope() as session:
        row = session.exec(
            select(PatchCatalog).where(PatchCatalog.package_name == "com.example.custom")
        ).first()
        row.app_display_name = "Custom App"
        session.add(row)

    entry = auth_client.get("/api/apps/catalog").json()["apps"][0]
    assert entry["package_name"] == "com.example.custom"
    assert entry["display_name"] == "Custom App"


def test_profile_source_change_merges_options(auth_client):
    source_a = seed_catalog(
        package_name="com.example.app",
        source_name="Source A",
        patches=(("Hide ads", True),),
    )
    source_b = seed_catalog(
        package_name="com.example.app",
        source_name="Source B",
        patches=(("Clone app", False),),
    )
    app_id = make_app(auth_client)
    profile = make_profile(auth_client, app_id, [source_a["source_id"]]).json()

    # The user turns "Hide ads" off; the selection must survive a source change.
    options_path = Path(profile["options_path"])
    payload = json.loads(options_path.read_text(encoding="utf-8"))
    payload[0]["patches"]["Hide ads"]["enabled"] = False
    options_path.write_text(json.dumps(payload), encoding="utf-8")

    added = auth_client.patch(
        f"/api/profiles/{profile['id']}",
        json={
            "enabled_sources": [source_a["source_id"], source_b["source_id"]],
            "acknowledged_multi_source": True,
        },
    )
    assert added.status_code == 200
    merged = json.loads(Path(added.json()["options_path"]).read_text(encoding="utf-8"))
    assert len(merged) == 2
    assert merged[0]["meta"]["source_id"] == source_a["source_id"]
    assert merged[0]["patches"]["Hide ads"]["enabled"] is False  # user choice kept
    assert merged[1]["meta"]["source_id"] == source_b["source_id"]
    assert merged[1]["patches"]["Clone app"]["enabled"] is False  # new source default

    removed = auth_client.patch(
        f"/api/profiles/{profile['id']}",
        json={"enabled_sources": [source_b["source_id"]]},
    )
    assert removed.status_code == 200
    final = json.loads(Path(removed.json()["options_path"]).read_text(encoding="utf-8"))
    assert len(final) == 1
    assert "Clone app" in final[0]["patches"]
    assert "Hide ads" not in final[0]["patches"]


def test_default_check_interval_syncs_scheduler_key(auth_client):
    patched = auth_client.patch(
        "/api/settings", json={"default_check_interval_minutes": 45}
    )
    assert patched.status_code == 200
    assert patched.json()["default_check_interval_minutes"] == 45
    assert patched.json()["scheduler_interval_minutes"] == 45
    assert auth_client.get("/api/scheduler/status").json()["interval_minutes"] == 45

    view = auth_client.get("/api/settings").json()
    assert view["editable"]["default_check_interval_minutes"] == 45
    assert view["editable"]["scheduler.interval_minutes"] == 45


# ------------------------------------------------- default profile on app create
def test_create_app_creates_default_profile(auth_client):
    source_a = seed_catalog(
        package_name="com.default.app",
        source_name="Primary",
        patches=(("Hide ads", True),),
        versions="1.0.0",
    )
    source_b = seed_catalog(
        package_name="com.other.app",
        source_name="Universal Only",
        patches=(("Universal tweak", True),),
        versions="2.0.0",
    )
    # Only source B carries a universal patch, so it can serve any package.
    with session_scope() as session:
        session.add(
            PatchCatalog(
                bundle_id=source_b["bundle_id"],
                package_name="*",
                patch_name="Universal only patch",
                apk_file_type="APK_REQUIRED",
            )
        )

    created = auth_client.post("/api/apps", json={"package_name": "com.default.app"})
    assert created.status_code == 201, created.text
    body = created.json()
    default_id = body["default_profile_id"]
    assert isinstance(default_id, int)

    profile = auth_client.get(f"/api/profiles/{default_id}").json()
    assert profile["name"] == "Default"
    assert profile["app_id"] == body["id"]
    assert profile["auto_apply"] is True
    assert profile["output_package_id"] == "com.default.app.patched"
    assert profile["enabled_sources"] == [source_a["source_id"]]
    assert profile["options_initialized"] is True
    options = auth_client.get(f"/api/profiles/{default_id}/options").json()
    assert any("Hide ads" in entry["patches"] for entry in options)

    listed = auth_client.get("/api/apps").json()
    listed_app = next(item for item in listed if item["id"] == body["id"])
    assert listed_app["default_profile_id"] == default_id
    assert listed_app["profile_count"] == 1

    # Universal patches count as coverage for otherwise-unknown packages.
    universal = auth_client.post("/api/apps", json={"package_name": "com.uni.app"})
    assert universal.status_code == 201
    uni_profile = auth_client.get(
        f"/api/profiles/{universal.json()['default_profile_id']}"
    ).json()
    assert uni_profile["enabled_sources"] == [source_b["source_id"]]


def test_create_app_without_matching_source_makes_empty_default_profile(auth_client):
    created = auth_client.post("/api/apps", json={"package_name": "com.no.catalog"})
    assert created.status_code == 201
    body = created.json()
    assert body["default_profile_id"] is not None
    profile = auth_client.get(f"/api/profiles/{body['default_profile_id']}").json()
    assert profile["name"] == "Default"
    assert profile["enabled_sources"] == []
    assert profile["options_initialized"] is True  # empty [] file is written
    assert auth_client.get(f"/api/profiles/{body['default_profile_id']}/options").json() == []


def test_ensure_profile_is_idempotent(auth_client):
    source = seed_catalog(
        package_name="com.ensure.app",
        source_name="Ensure Source",
        patches=(("Hide ads", True),),
    )
    created = auth_client.post("/api/apps", json={"package_name": "com.ensure.app"}).json()
    app_id = created["id"]
    first_profile_id = created["default_profile_id"]

    ensured = auth_client.post(f"/api/apps/{app_id}/ensure-profile")
    assert ensured.status_code == 200
    assert ensured.json()["id"] == first_profile_id
    assert ensured.json()["name"] == "Default"

    # Deleting the auto profile and calling ensure again recreates it.
    assert auth_client.delete(f"/api/profiles/{first_profile_id}").status_code == 200
    recreated = auth_client.post(f"/api/apps/{app_id}/ensure-profile")
    assert recreated.status_code == 200
    body = recreated.json()
    assert body["name"] == "Default"
    assert body["app_id"] == app_id
    assert body["enabled_sources"] == [source["source_id"]]
    assert body["options_initialized"] is True
    assert auth_client.get(f"/api/apps/{app_id}").json()["default_profile_id"] == body["id"]

    # An app that only has a user-made profile returns that profile as-is.
    assert auth_client.delete(f"/api/profiles/{body['id']}").status_code == 200
    manual = auth_client.post(
        "/api/profiles",
        json={"app_id": app_id, "name": "custom", "enabled_sources": [source["source_id"]]},
    )
    assert manual.status_code == 201
    again = auth_client.post(f"/api/apps/{app_id}/ensure-profile")
    assert again.status_code == 200
    assert again.json()["id"] == manual.json()["id"]
    assert again.json()["name"] == "custom"


# ---------------------------------------------------- source channel / branch
def test_source_dev_channel_uses_dev_branch(auth_client):
    github = auth_client.post(
        "/api/sources",
        json={"name": "piko-dev", "repo_url": "github.com/crimera/piko", "channel": "dev"},
    )
    assert github.status_code == 201, github.text
    assert github.json()["channel"] == "dev"
    assert github.json()["manifest_url"] == (
        "https://raw.githubusercontent.com/crimera/piko/dev/patches-bundle.json"
    )

    gitlab = auth_client.post(
        "/api/sources",
        json={"name": "gitlab-dev", "kind": "gitlab", "repo_url": "gitlab.com/owner/repo", "channel": "dev"},
    )
    assert gitlab.status_code == 201
    assert gitlab.json()["manifest_url"] == (
        "https://gitlab.com/owner/repo/-/raw/dev/patches-bundle.json"
    )

    codeberg = auth_client.post(
        "/api/sources",
        json={"name": "codeberg-dev", "repo_url": "codeberg.org/owner/repo", "channel": "dev"},
    )
    assert codeberg.status_code == 201
    assert codeberg.json()["manifest_url"] == (
        "https://codeberg.org/owner/repo/raw/branch/dev/patches-bundle.json"
    )

    # Deep links and manifest-less input follow the requested channel too.
    deep_link = auth_client.post(
        "/api/sources",
        json={
            "name": "deep-dev",
            "manifest_url": "https://patchforge.software/add-source?github=example/deep-repo",
            "channel": "dev",
        },
    )
    assert deep_link.status_code == 201
    assert deep_link.json()["manifest_url"].endswith("/example/deep-repo/dev/patches-bundle.json")


def test_patch_channel_switches_manifest_branch(auth_client):
    created = auth_client.post(
        "/api/sources",
        json={"name": "channel-switch", "repo_url": "github.com/crimera/piko"},
    ).json()
    source_id = created["id"]
    assert created["manifest_url"].endswith("/main/patches-bundle.json")
    assert created["channel"] == "stable"

    with session_scope() as session:
        row = session.get(PatchSource, source_id)
        row.last_version = "3.11.1"
        session.add(row)

    switched = auth_client.patch(f"/api/sources/{source_id}", json={"channel": "dev"})
    assert switched.status_code == 200
    body = switched.json()
    assert body["channel"] == "dev"
    assert body["manifest_url"] == (
        "https://raw.githubusercontent.com/crimera/piko/dev/patches-bundle.json"
    )
    assert body["last_version"] is None

    with session_scope() as session:
        row = session.get(PatchSource, source_id)
        row.last_version = "3.12.0-dev.7"
        session.add(row)

    back = auth_client.patch(f"/api/sources/{source_id}", json={"channel": "stable"})
    assert back.status_code == 200
    assert back.json()["channel"] == "stable"
    assert back.json()["manifest_url"].endswith("/main/patches-bundle.json")
    assert back.json()["last_version"] is None

    # An explicitly pinned manifest URL is never rewritten, but the version cache
    # is still cleared so the next refresh re-reads the new channel.
    with session_scope() as session:
        row = session.get(PatchSource, source_id)
        row.last_version = "3.11.1"
        session.add(row)
    pinned = auth_client.patch(
        f"/api/sources/{source_id}",
        json={"channel": "dev", "manifest_url": "https://example.org/custom/patches-bundle.json"},
    )
    assert pinned.status_code == 200
    assert pinned.json()["manifest_url"] == "https://example.org/custom/patches-bundle.json"
    assert pinned.json()["last_version"] is None


# ------------------------------------------------- startup keystore generation
def test_startup_ensures_app_keystore(monkeypatch):
    calls: list[object] = []

    async def ensure_app_keystore(settings):
        calls.append(settings)
        return {"created": True, "path": "data/keys/app.keystore"}

    def resolve(dotted):
        if dotted == "app.services.patcher.ensure_app_keystore":
            return ensure_app_keystore
        return None

    monkeypatch.setattr(bridge, "resolve", resolve)
    with TestClient(app) as startup_client:
        assert startup_client.get("/api/health").status_code == 200
    assert len(calls) == 1
    assert calls[0] is get_settings()


def test_startup_keystore_failure_does_not_block_startup(monkeypatch):
    def broken_ensure_app_keystore(settings):
        raise RuntimeError("keytool is not installed")

    def resolve(dotted):
        if dotted == "app.services.patcher.ensure_app_keystore":
            return broken_ensure_app_keystore
        return None

    monkeypatch.setattr(bridge, "resolve", resolve)
    with TestClient(app) as startup_client:
        assert startup_client.get("/api/health").status_code == 200
        assert startup_client.get("/api/settings").status_code == 200


# ---------------------------------------------------- repo fingerprint fallback
def test_repo_status_derives_fingerprint_from_keystore(monkeypatch, auth_client):
    from pydantic import SecretStr

    from app.core.bridge import ServiceCall
    from app.core.setting_keys import REPO_FINGERPRINT
    from app.core.settings_store import get_setting as read_setting

    keystore = SETTINGS.repo_keystore_path
    keystore.parent.mkdir(parents=True, exist_ok=True)
    keystore.write_bytes(b"pkcs12-placeholder")
    monkeypatch.setattr(SETTINGS, "repo_keystore_pass", SecretStr("store-secret"))

    digest = ":".join(["AB"] * 32)
    captured: dict = {}

    def fake_call(candidates, *args, **kwargs):
        captured.update(kwargs)
        return ServiceCall(
            ok=True,
            value=f"SHA256: {digest}",
            target="app.services.publisher.keytool_fingerprint",
        )

    monkeypatch.setattr("app.api.repo.call", fake_call)
    response = auth_client.get("/api/repo/status")
    assert response.status_code == 200
    body = response.json()
    expected = "ab" * 32
    assert body["fingerprint"] == expected
    assert body["signing_key_fingerprint"] == expected
    assert captured["keystore_path"] == str(keystore)
    assert captured["storepass"] == "store-secret"
    assert captured["alias"] == SETTINGS.repo_key_alias
    with session_scope() as session:
        assert read_setting(session, REPO_FINGERPRINT) == expected


def test_repo_status_keystore_fingerprint_failure_is_soft(monkeypatch, auth_client):
    from pydantic import SecretStr

    from app.core.bridge import ServiceCall

    keystore = SETTINGS.repo_keystore_path
    keystore.parent.mkdir(parents=True, exist_ok=True)
    keystore.write_bytes(b"pkcs12-placeholder")
    monkeypatch.setattr(SETTINGS, "repo_keystore_pass", SecretStr("store-secret"))
    monkeypatch.setattr(
        "app.api.repo.call",
        lambda candidates, *args, **kwargs: ServiceCall(
            ok=False,
            error="FileNotFoundError: keytool",
            target="app.services.publisher.keytool_fingerprint",
        ),
    )
    response = auth_client.get("/api/repo/status")
    assert response.status_code == 200
    assert response.json()["fingerprint"] is None
    assert response.json()["signing_key_fingerprint"] is None


def test_repo_status_keystore_details_follow_config_yml(monkeypatch, auth_client):
    from app.core.bridge import ServiceCall

    fdroid_dir = SETTINGS.fdroid_dir
    fdroid_dir.mkdir(parents=True, exist_ok=True)
    (fdroid_dir / "config.yml").write_text(
        "keystore: repo-keystore.p12\n"
        "repo_keyalias: custom\n"
        "keystorepass: '{env: PATCHBAY_REPO_KEYSTOREPASS}'\n",
        encoding="utf-8",
    )
    (fdroid_dir / "repo-keystore.p12").write_bytes(b"pkcs12-placeholder")
    monkeypatch.setenv("PATCHBAY_REPO_KEYSTOREPASS", "env-secret")
    captured: dict = {}

    def fake_call(candidates, *args, **kwargs):
        captured.update(kwargs)
        return ServiceCall(ok=True, value="AB" * 32, target="app.services.publisher.keytool_fingerprint")

    monkeypatch.setattr("app.api.repo.call", fake_call)
    body = auth_client.get("/api/repo/status").json()
    assert body["fingerprint"] == ("ab" * 32)
    assert captured["keystore_path"] == str(fdroid_dir / "repo-keystore.p12")
    assert captured["alias"] == "custom"
    assert captured["storepass"] == "env-secret"
