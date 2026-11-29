"""Worker heartbeat check (``docker healthcheck`` / cron use).

The worker rewrites ``data/worker-heartbeat.json`` every
``PATCHBAY_WORKER_HEARTBEAT_INTERVAL`` seconds.  This module reports whether the
file is fresh and whether the recorded PID is still alive, so a supervisor can
restart a wedged worker instead of silently shipping stale builds.

Usage::

    python -m app.worker.healthcheck --max-age 90 --data-dir /srv/patchforge/data
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from app.services.paths import Paths, default_paths


@dataclass
class HeartbeatStatus:
    ok: bool
    present: bool
    age_seconds: float | None
    pid: int | None = None
    pid_alive: bool | None = None
    status: str | None = None
    detail: str = ""

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "present": self.present,
            "age_seconds": None if self.age_seconds is None else round(self.age_seconds, 1),
            "pid": self.pid,
            "pid_alive": self.pid_alive,
            "status": self.status,
            "detail": self.detail,
        }


def heartbeat_path(
    *,
    paths: Paths | None = None,
    explicit: str | Path | None = None,
) -> Path:
    if explicit:
        return Path(explicit)
    return (paths or default_paths()).heartbeat_path


def read_heartbeat(path: str | Path) -> dict | None:
    target = Path(path)
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _parse_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def pid_is_alive(pid: int | None) -> bool | None:
    if not pid or pid <= 0:
        return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return None
    return True


def evaluate_heartbeat(
    payload: Mapping[str, Any] | None,
    *,
    max_age_seconds: float = 120.0,
    now: datetime | None = None,
    check_pid: bool = True,
) -> HeartbeatStatus:
    current = now or datetime.now(timezone.utc)
    if not payload:
        return HeartbeatStatus(
            ok=False,
            present=False,
            age_seconds=None,
            detail="heartbeat file missing or unreadable",
        )

    timestamp = _parse_timestamp(payload.get("updated_at"))
    if timestamp is None:
        return HeartbeatStatus(
            ok=False,
            present=True,
            age_seconds=None,
            pid=_safe_int(payload.get("pid")),
            status=payload.get("status"),
            detail="heartbeat has no valid updated_at",
        )

    age = (current - timestamp).total_seconds()
    pid = _safe_int(payload.get("pid"))
    alive = pid_is_alive(pid) if check_pid else None
    status_text = str(payload.get("status") or "")

    problems: list[str] = []
    if age > max_age_seconds:
        problems.append(f"stale heartbeat ({age:.0f}s > {max_age_seconds:.0f}s)")
    if alive is False:
        problems.append(f"worker pid {pid} is not running")
    if status_text in {"stopped", "error"}:
        problems.append(f"worker reported status={status_text}")

    return HeartbeatStatus(
        ok=not problems,
        present=True,
        age_seconds=age,
        pid=pid,
        pid_alive=alive,
        status=status_text or None,
        detail="; ".join(problems) or "heartbeat fresh",
    )


def _safe_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="check the build worker heartbeat")
    parser.add_argument("--data-dir", default=None)
    parser.add_argument("--heartbeat", default=None, help="explicit heartbeat file path")
    parser.add_argument("--max-age", type=float, default=float(
            os.environ.get("PATCHBAY_HEARTBEAT_MAX_AGE")
            or os.environ.get("PATCHFORGE_HEARTBEAT_MAX_AGE")
            or 120.0
        ))
    parser.add_argument("--no-pid-check", action="store_true")
    parser.add_argument("--json", action="store_true", help="print the status as JSON")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    paths = Paths(data=Path(args.data_dir).expanduser()) if args.data_dir else default_paths()
    target = heartbeat_path(paths=paths, explicit=args.heartbeat)
    status = evaluate_heartbeat(
        read_heartbeat(target),
        max_age_seconds=args.max_age,
        check_pid=not args.no_pid_check,
    )
    if args.json:
        print(json.dumps(status.to_dict(), ensure_ascii=False))
    else:
        print(
            f"{'OK' if status.ok else 'FAIL'}: {status.detail} "
            f"(file={target}, pid={status.pid}, age={status.age_seconds})"
        )
    return 0 if status.ok else 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
