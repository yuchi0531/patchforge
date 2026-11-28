"""Shared FastAPI dependencies for the API routers."""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends, HTTPException
from sqlmodel import Session

from app.core.config import Settings, get_settings
from app.core.db import get_session

SettingsDep = Annotated[Settings, Depends(get_settings)]
SessionDep = Annotated[Session, Depends(get_session)]


def http_error(status_code: int, detail: str) -> HTTPException:
    return HTTPException(status_code=status_code, detail=detail)


def not_found(what: str, ident: object) -> HTTPException:
    return HTTPException(status_code=404, detail=f"{what} {ident!r} was not found")


def conflict(detail: str) -> HTTPException:
    return HTTPException(status_code=409, detail=detail)


def bad_request(detail: str) -> HTTPException:
    return HTTPException(status_code=400, detail=detail)


def commit(session: Session) -> None:
    session.commit()


def refresh_row(session: Session, row):  # noqa: ANN001, ANN201
    session.add(row)
    session.commit()
    session.refresh(row)
    return row
