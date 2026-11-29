"""SQLite engine / session helpers.

Pragmas required by SPEC §4: ``journal_mode=WAL``, ``synchronous=NORMAL``,
``busy_timeout=5000`` and ``foreign_keys=ON``.  They are applied on every new
DBAPI connection so the worker process gets the same guarantees as the API.

Transactions stay short: the build pipeline never holds one open while a
subprocess runs (SPEC §2.5).
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlmodel import Session, SQLModel, create_engine

from app.core.config import Settings, get_settings

_engine: Engine | None = None
_engine_url: str | None = None


def _apply_pragmas(dbapi_connection, _connection_record) -> None:  # noqa: ANN001
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.execute("PRAGMA foreign_keys=ON")
    finally:
        cursor.close()


def create_db_engine(settings: Settings | None = None, *, echo: bool = False) -> Engine:
    """Create a fresh engine (used by the worker and by tests)."""
    resolved = settings or get_settings()
    url = resolved.db_url
    if url.startswith("sqlite"):
        db_path = resolved.db_path
        db_path.parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(
        url,
        echo=echo,
        connect_args={"check_same_thread": False, "timeout": 5},
        pool_pre_ping=True,
    )
    event.listen(engine, "connect", _apply_pragmas)
    return engine


def get_engine() -> Engine:
    """Process-wide engine bound to the current settings."""
    global _engine, _engine_url
    if _engine is None:
        settings = get_settings()
        _engine = create_db_engine(settings)
        _engine_url = str(_engine.url)
    return _engine


def reset_engine() -> None:
    """Drop the cached engine (tests / ``reset_settings_cache``)."""
    global _engine, _engine_url
    if _engine is not None:
        _engine.dispose()
    _engine = None
    _engine_url = None


PATCH_CATALOG_MIGRATIONS: tuple[tuple[str, str], ...] = (
    ("description", "TEXT"),
    ("app_display_name", "VARCHAR(128)"),
)
"""Columns added after the first release (lightweight Alembic-free migrations)."""


def _sqlite_columns(connection, table: str) -> set[str]:  # noqa: ANN001
    rows = connection.exec_driver_sql(f"PRAGMA table_info({table})").fetchall()
    return {str(row[1]) for row in rows}


def _migrate_patch_catalog(engine: Engine) -> None:
    """``ALTER TABLE patch_catalog ADD COLUMN`` for DBs created before these fields.

    ``create_all`` never alters an existing table, so a server upgraded in place
    would otherwise crash on the missing columns.  Idempotent and SQLite-only.
    """
    if engine.dialect.name != "sqlite":
        return
    with engine.begin() as connection:
        existing = _sqlite_columns(connection, "patch_catalog")
        if not existing:
            return  # table will be created by metadata; nothing to migrate
        for column, ddl_type in PATCH_CATALOG_MIGRATIONS:
            if column in existing:
                continue
            try:
                connection.exec_driver_sql(
                    f"ALTER TABLE patch_catalog ADD COLUMN {column} {ddl_type}"
                )
            except Exception:  # noqa: BLE001 - concurrent start added it first
                # Re-check: only swallow the error when the column now exists.
                if column not in _sqlite_columns(connection, "patch_catalog"):
                    raise


def init_db(engine: Engine | None = None) -> Engine:
    """Create all tables (``SQLModel.metadata``), migrate, and return the engine."""
    resolved = engine or get_engine()
    # Importing the models module registers every table on SQLModel.metadata.
    from app import models  # noqa: F401

    SQLModel.metadata.create_all(resolved)
    _migrate_patch_catalog(resolved)
    return resolved


@contextmanager
def session_scope(engine: Engine | None = None) -> Iterator[Session]:
    """Short-lived session with commit/rollback handling."""
    resolved = engine or get_engine()
    session = Session(resolved, expire_on_commit=False)
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def get_session() -> Iterator[Session]:
    """FastAPI dependency: request-scoped session (routers commit explicitly)."""
    session = Session(get_engine(), expire_on_commit=False)
    try:
        yield session
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def db_file_size(settings: Settings | None = None) -> int:
    """Size of ``app.db`` plus ``-wal``/``-shm`` for the settings/status view."""
    resolved = settings or get_settings()
    base = Path(resolved.db_path)
    total = 0
    for candidate in (base, base.with_name(base.name + "-wal"), base.with_name(base.name + "-shm")):
        try:
            total += candidate.stat().st_size
        except OSError:
            continue
    return total
