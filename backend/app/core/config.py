"""Application configuration (pydantic-settings).

Configuration precedence: explicit environment variables (``PATCHBAY_*`` /
``MORPHE_*`` aliases) -> ``.env`` -> ``/run/secrets/<field>`` secret files ->
defaults.  Every secret is a :class:`pydantic.SecretStr`, so it can never leak
through logs or API payloads.

The ``MORPHE_`` prefixed names from SPEC §10 are accepted as aliases for the
fields that ops actually sets in Compose (data dir, keystore passwords, CLI jar).
Existing ``PATCHBAY_*`` names keep working.  There is no authentication: the
server is LAN-only (see the access model block below).
"""

from __future__ import annotations

import warnings
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

from pydantic import AliasChoices, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT_DIR = Path(__file__).resolve().parents[3]
"""Repository root (``.../morphe-server``)."""

SECRETS_DIR = "/run/secrets"
"""Compose secrets mount point (SPEC §10)."""


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="PATCHBAY_",
        env_file=str(ROOT_DIR / ".env"),
        env_file_encoding="utf-8",
        secrets_dir=SECRETS_DIR,
        extra="ignore",
        case_sensitive=False,
    )

    # --- identity ---------------------------------------------------------
    app_name: str = "PatchForge"
    app_version: str = "0.1.0"
    environment: Literal["production", "development", "test"] = "production"
    api_title: str = "PatchForge API"
    public_base_url: str = Field(
        default="https://patchforge.lan",
        validation_alias=AliasChoices("PATCHBAY_PUBLIC_BASE_URL", "MORPHE_PUBLIC_BASE_URL"),
    )
    cors_origins: list[str] = Field(default_factory=list)

    # --- storage ----------------------------------------------------------
    data_dir: Path = Field(
        default=ROOT_DIR / "data",
        validation_alias=AliasChoices("PATCHBAY_DATA_DIR", "MORPHE_DATA_DIR", "MORPHE_DATA_DIR"),
    )
    frontend_dist: Path = ROOT_DIR / "frontend" / "dist"
    frontend_enabled: bool = True
    cli_jar: Path = Field(
        default=ROOT_DIR / "bin" / "morphe-desktop-all.jar",
        validation_alias=AliasChoices("PATCHBAY_MORPHE_CLI_JAR", "MORPHE_CLI_JAR"),
    )
    db_filename: str = "app.db"
    database_url: str | None = None
    auto_create_db: bool = True

    # --- external binaries ------------------------------------------------
    java_bin: str = Field(
        default="java", validation_alias=AliasChoices("PATCHBAY_JAVA", "MORPHE_JAVA")
    )
    justapk_bin: str = Field(
        default="justapk", validation_alias=AliasChoices("PATCHBAY_JUSTAPK_BIN", "JUSTAPK_BIN")
    )
    fdroid_bin: str = Field(
        default="fdroid", validation_alias=AliasChoices("PATCHBAY_FDROID_BIN", "FDROID_BIN")
    )
    apksigner_bin: str | None = Field(
        default=None, validation_alias=AliasChoices("PATCHBAY_APKSIGNER", "APKSIGNER_BIN")
    )
    keytool_bin: str = "keytool"
    gpg_bin: str = "gpg"
    unzip_bin: str = "unzip"

    # --- access model -----------------------------------------------------
    # LAN-only deployment: there is intentionally **no authentication** (no
    # login, no session cookie, no CSRF token).  Trust comes from the network
    # boundary plus TLS; key material keeps its 0600/0700 protections.

    # --- keystore ---------------------------------------------------------
    keystore_pass: SecretStr | None = Field(
        default=None,
        validation_alias=AliasChoices("MORPHE_KEYSTORE_STORE_PASSWORD", "PATCHBAY_KEYSTORE_PASS"),
    )
    key_pass: SecretStr | None = Field(
        default=None,
        validation_alias=AliasChoices("MORPHE_KEYSTORE_KEY_PASSWORD", "PATCHBAY_KEY_PASS"),
    )
    key_alias: str = "server"
    key_dname: str = "CN=PatchForge Server,O=PatchForge,C=JP"
    repo_keystore_pass: SecretStr | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "PATCHBAY_REPO_KEYSTOREPASS",
            "PATCHFORGE_REPO_KEYSTOREPASS",
            "MORPHE_REPO_KEYSTOREPASS",
        ),
    )

    # --- fdroid repo ------------------------------------------------------
    repo_url: str = Field(
        default="https://patchforge.lan/repo",
        validation_alias=AliasChoices("PATCHBAY_REPO_URL", "MORPHE_REPO_URL"),
    )
    repo_name: str = "PatchForge"
    repo_description: str = "PatchForge LAN patch repository (unofficial builds)"
    repo_key_alias: str = "repo"
    repo_key_dname: str = "CN=PatchForge Repository,O=PatchForge,C=JP"
    repo_update_timeout_seconds: int = 900

    # --- build / scheduler ------------------------------------------------
    default_check_interval_minutes: int = 360
    scheduler_interval_minutes: int = 360
    build_timeout_seconds: int = 3600
    cli_timeout_seconds: int = 900
    download_timeout_seconds: int = 3600
    worker_poll_seconds: float = 1.5
    scheduler_tick_seconds: int = 30
    network_timeout_seconds: int = 60
    verify_tls: bool = True
    max_log_rows: int = 5000
    max_upload_mb: int = 512
    chunk_size: int = 1024 * 1024

    # --- validators --------------------------------------------------------
    @field_validator("data_dir", "frontend_dist", "cli_jar", mode="after")
    @classmethod
    def _absolute_path(cls, value: Path) -> Path:
        return value if value.is_absolute() else (ROOT_DIR / value).resolve()

    @field_validator("default_check_interval_minutes", "scheduler_interval_minutes", mode="after")
    @classmethod
    def _positive_interval(cls, value: int) -> int:
        if value < 1:
            raise ValueError("interval minutes must be >= 1")
        return value

    @field_validator("max_upload_mb", mode="after")
    @classmethod
    def _positive_upload_limit(cls, value: int) -> int:
        if value < 1:
            raise ValueError("max_upload_mb must be >= 1")
        return value

    # --- derived paths ----------------------------------------------------
    @property
    def db_path(self) -> Path:
        return self.data_dir / self.db_filename

    @property
    def db_url(self) -> str:
        return self.database_url or f"sqlite:///{self.db_path}"

    @property
    def keys_dir(self) -> Path:
        return self.data_dir / "keys"

    @property
    def originals_dir(self) -> Path:
        return self.data_dir / "originals"

    @property
    def bundles_dir(self) -> Path:
        return self.data_dir / "bundles"

    @property
    def builds_dir(self) -> Path:
        return self.data_dir / "builds"

    @property
    def profiles_dir(self) -> Path:
        return self.data_dir / "profiles"

    @property
    def uploads_dir(self) -> Path:
        return self.data_dir / "uploads"

    @property
    def fdroid_dir(self) -> Path:
        return self.data_dir / "fdroid"

    @property
    def repo_dir(self) -> Path:
        return self.fdroid_dir / "repo"

    @property
    def metadata_dir(self) -> Path:
        return self.fdroid_dir / "metadata"

    @property
    def cli_cache_dir(self) -> Path:
        return self.data_dir / "cli-cache"

    @property
    def morphe_data_dir(self) -> Path:
        """Value exported as ``MORPHE_DATA_DIR`` for the Morphe CLI (SPEC §6)."""
        return self.data_dir / "morphe-data"

    @property
    def keystore_path(self) -> Path:
        return self.keys_dir / "app.keystore"

    @property
    def repo_keystore_path(self) -> Path:
        return self.keys_dir / "repo.keystore"

    @property
    def fdroid_config_path(self) -> Path:
        return self.fdroid_dir / "config.yml"

    # --- helpers ----------------------------------------------------------
    def ensure_dirs(self) -> None:
        for path in (
            self.data_dir,
            self.keys_dir,
            self.originals_dir,
            self.bundles_dir,
            self.builds_dir,
            self.profiles_dir,
            self.uploads_dir,
            self.fdroid_dir,
            self.repo_dir,
            self.metadata_dir,
            self.cli_cache_dir,
        ):
            path.mkdir(parents=True, exist_ok=True)
        # Everything under data/ is private (keys, originals, builds, repo).
        for private in (
            self.data_dir,
            self.keys_dir,
            self.originals_dir,
            self.bundles_dir,
            self.builds_dir,
            self.profiles_dir,
            self.uploads_dir,
            self.fdroid_dir,
            self.metadata_dir,
        ):
            try:
                private.chmod(0o700)
            except OSError:  # pragma: no cover - exotic filesystems
                pass

    def secret_flags(self) -> dict[str, bool]:
        """Which secrets are configured (never the values)."""
        return {
            "keystore": self.keystore_path.is_file(),
            "keystore_store_password": self.keystore_pass is not None,
            "keystore_key_password": self.key_pass is not None,
            "repo_keystore": self.repo_keystore_path.is_file(),
            "repo_keystore_pass": self.repo_keystore_pass is not None,
            "morphe_jar": self.cli_jar.is_file(),
            "fdroid_config": self.fdroid_config_path.is_file(),
            "secrets_dir": Path(SECRETS_DIR).is_dir(),
        }

    def public_dict(self) -> dict[str, Any]:
        """Settings that are safe to return from ``GET /api/settings``."""
        return {
            "app_name": self.app_name,
            "app_version": self.app_version,
            "environment": self.environment,
            "auth_mode": "none",
            "scheduler_interval_minutes": self.scheduler_interval_minutes,
            "default_check_interval_minutes": self.default_check_interval_minutes,
            "max_upload_mb": self.max_upload_mb,
            "repo_name": self.repo_name,
            "repo_description": self.repo_description,
            "repo_url": self.repo_url,
            "build_timeout_seconds": self.build_timeout_seconds,
        }

    def redacted_dump(self) -> dict[str, Any]:
        return {
            "data_dir": str(self.data_dir),
            "db_path": str(self.db_path),
            "repo_dir": str(self.repo_dir),
            "keys_dir": str(self.keys_dir),
            "frontend_dist": str(self.frontend_dist),
            "secrets": self.secret_flags(),
        }


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    with warnings.catch_warnings():
        # Missing /run/secrets is fine outside Docker.
        warnings.filterwarnings("ignore", message='directory "/run/secrets" does not exist')
        return Settings()


def reset_settings_cache() -> None:
    get_settings.cache_clear()


settings = get_settings()
"""Module-level settings singleton (import-time snapshot)."""
