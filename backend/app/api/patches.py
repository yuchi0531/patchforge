"""Patch catalogue queries (SPEC §8).

The response is grouped per source because the UI mirrors Morphe's expert mode:
one tab per bundle, all of them selectable together.

    GET /api/patches?source_id=&package=
    -> {"sources": [{"source_id", "source_name", "bundle_id",
                     "bundle_version", "patches": [...]}]}
"""

from __future__ import annotations

from fastapi import APIRouter, Query
from sqlmodel import Session, select

from app.api.deps import SessionDep
from app.models.schemas import PatchCatalogResponse, PatchRead, PatchSourceGroup
from app.models.tables import PatchBundle, PatchCatalog, PatchSource

router = APIRouter(prefix="/api/patches", tags=["patches"])


def catalog_rows(
    session: Session,
    *,
    source_id: int | None = None,
    package: str | None = None,
    bundle_id: int | None = None,
    enabled_only: bool = True,
    include_universal: bool = True,
) -> list[tuple[PatchSource, PatchBundle, PatchCatalog]]:
    statement = (
        select(PatchSource, PatchBundle, PatchCatalog)
        .join(PatchBundle, PatchBundle.source_id == PatchSource.id)  # type: ignore[arg-type]
        .join(PatchCatalog, PatchCatalog.bundle_id == PatchBundle.id)  # type: ignore[arg-type]
        .order_by(PatchSource.id, PatchBundle.id.desc(), PatchCatalog.patch_name)  # type: ignore[arg-type]
    )
    if source_id is not None:
        statement = statement.where(PatchSource.id == source_id)
    elif enabled_only:
        statement = statement.where(PatchSource.enabled == True)  # noqa: E712
    if package:
        package_names = [package]
        if include_universal and package != "*":
            package_names.append("*")
        statement = statement.where(PatchCatalog.package_name.in_(package_names))
    if bundle_id is not None:
        statement = statement.where(PatchBundle.id == bundle_id)
    return list(session.exec(statement).all())


@router.get("", response_model=PatchCatalogResponse)
def list_patches(
    session: SessionDep,
    source_id: int | None = Query(default=None),
    package: str | None = Query(default=None, alias="package"),
    bundle_id: int | None = Query(default=None),
    enabled_only: bool = Query(default=True),
    include_disabled: bool = Query(default=False),
    include_universal: bool = Query(default=True),
) -> PatchCatalogResponse:
    rows = catalog_rows(
        session,
        source_id=source_id,
        package=package,
        bundle_id=bundle_id,
        enabled_only=enabled_only and not include_disabled,
        include_universal=include_universal,
    )
    groups: dict[int, PatchSourceGroup] = {}
    for source, bundle, catalog in rows:
        group = groups.get(source.id)
        if group is None:
            group = PatchSourceGroup(
                source_id=source.id,
                source_name=source.name,
                bundle_id=bundle.id,
                bundle_version=bundle.version,
                patches=[],
            )
            groups[source.id] = group
        patch = PatchRead.from_row(catalog)
        patch.source_id = source.id
        group.patches.append(patch)

    # Deterministic output: source order, patches alphabetically.
    ordered: list[PatchSourceGroup] = []
    for source_id_key in sorted(groups):
        group = groups[source_id_key]
        group.patches.sort(key=lambda item: item.name.lower())
        ordered.append(group)
    return PatchCatalogResponse(sources=ordered)


@router.get("/packages", response_model=list[str])
def list_packages(session: SessionDep, source_id: int | None = Query(default=None)) -> list[str]:
    """Distinct packages present in the catalogue (UI convenience)."""
    statement = select(PatchCatalog.package_name).distinct().order_by(PatchCatalog.package_name)  # type: ignore[arg-type]
    if source_id is not None:
        statement = (
            statement.join(PatchBundle, PatchBundle.id == PatchCatalog.bundle_id)  # type: ignore[arg-type]
            .where(PatchBundle.source_id == source_id)
        )
    return [str(row) for row in session.exec(statement).all()]
