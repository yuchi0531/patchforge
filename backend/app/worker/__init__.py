"""Worker package: DB-queue consumer, scheduler loop and heartbeat checks.

Submodules are imported lazily (PEP 562) so that ``python -m app.worker.main``
does not double-import the module through the package namespace.
"""

from __future__ import annotations

from typing import Any

_EXPORTS: dict[str, tuple[str, str]] = {
    # app.worker.main
    "BuildExecutor": ("main", "BuildExecutor"),
    "BuildFailure": ("main", "BuildFailure"),
    "WorkerSettings": ("main", "WorkerSettings"),
    "claim_next_build": ("main", "claim_next_build"),
    "create_engine_for": ("main", "create_engine_for"),
    "enqueue": ("main", "enqueue"),
    "notify": ("main", "notify"),
    "recover_stale_builds": ("main", "recover_stale_builds"),
    "register_notify_hook": ("main", "register_notify_hook"),
    "run_scheduler": ("main", "run_scheduler"),
    "write_heartbeat": ("main", "write_heartbeat"),
    "run_main": ("main", "main"),
    # app.worker.healthcheck
    "HeartbeatStatus": ("healthcheck", "HeartbeatStatus"),
    "evaluate_heartbeat": ("healthcheck", "evaluate_heartbeat"),
    "heartbeat_path": ("healthcheck", "heartbeat_path"),
    "pid_is_alive": ("healthcheck", "pid_is_alive"),
    "read_heartbeat": ("healthcheck", "read_heartbeat"),
}

__all__ = sorted(_EXPORTS)


def __getattr__(name: str) -> Any:
    target = _EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    import importlib

    module = importlib.import_module(f"{__name__}.{target[0]}")
    return getattr(module, target[1])


def __dir__() -> list[str]:
    return sorted(__all__)
