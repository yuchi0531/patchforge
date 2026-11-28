"""Setting table helpers (JSON values, DB-backed runtime overrides)."""

from __future__ import annotations

import json
from typing import Any

from sqlmodel import Session, select

from app.models import Setting


def get_setting(session: Session, key: str, default: Any = None) -> Any:
    row = session.get(Setting, key)
    if row is None:
        return default
    try:
        return json.loads(row.value_json)
    except (TypeError, ValueError):
        return default


def set_setting(session: Session, key: str, value: Any) -> None:
    payload = json.dumps(value)
    row = session.get(Setting, key)
    if row is None:
        row = Setting(key=key, value_json=payload)
        session.add(row)
    else:
        row.value_json = payload
        session.add(row)


def delete_setting(session: Session, key: str) -> None:
    row = session.get(Setting, key)
    if row is not None:
        session.delete(row)
