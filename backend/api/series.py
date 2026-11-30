"""HTTP routes for querying series and serving the viewer images."""

from datetime import datetime
from http import HTTPStatus
from typing import Annotated

from fastapi import APIRouter, Path, Query, Response

from api.schemas import CONFLICT, INVALID, NOT_FOUND, PNG, BeforeId, Limit, Located, Series
from core.config import settings
from core.types import LocatedRecord, SeriesRecord
from services import viewer

router = APIRouter(prefix="/api/series", tags=["series"])

Width = Annotated[float, Query(gt=0, le=10000, description="Window width (HU)")]
Level = Annotated[float, Query(ge=-2000, le=5000, description="Window level, the centre (HU)")]
SeriesId = Annotated[int, Path(ge=1, le=2**63 - 1)]  # bigint
SliceIndex = Annotated[int, Path(ge=0, lt=2**31 - 1)]  # PostgreSQL array subscripts are int4
Version = Annotated[
    datetime | None,
    Query(description="The series' updated_at as last read; if it was indexed again since, the answer is 409"),
]


def _image_cache(version: datetime | None) -> dict[str, str]:
    """A URL with `v` names one version, whose image never changes; without `v` it shows whatever is current."""
    # shortcut: a renderer change (window_png, MAX_RENDER_SIDE) reaches browsers holding a versioned image only after
    # a re-index; add a render version to the URL if rendering changes while people use the viewer.
    if version is None:
        return {"Cache-Control": f"private, max-age={settings.image_cache_seconds}"}
    return {"Cache-Control": f"private, max-age={settings.versioned_image_cache_seconds}, immutable"}


@router.get("", status_code=HTTPStatus.OK, response_model=list[Series], responses=INVALID)
def search(
    max_slice_thickness: Annotated[float | None, Query(gt=0, description="Only series thinner than this (mm)")] = None,
    description: Annotated[str | None, Query(description="Text in the study or series description")] = None,
    study_description: Annotated[str | None, Query(description="Text in the study description only")] = None,
    per_study: Annotated[bool, Query(description="One row per study: its newest matching series")] = False,
    before_id: BeforeId = None,
    limit: Limit = 100,
) -> list[SeriesRecord]:
    return viewer.search(
        max_slice_thickness=max_slice_thickness,
        description=description,
        study_description=study_description,
        per_study=per_study,
        before_id=before_id,
        limit=limit,
    )


@router.get("/{series_id}", status_code=HTTPStatus.OK, response_model=Series, responses={**NOT_FOUND, **INVALID})
def get_series(series_id: SeriesId) -> SeriesRecord:
    return viewer.get_series(series_id=series_id)


@router.get(
    "/{series_id}/locate",
    status_code=HTTPStatus.OK,
    response_model=Located,
    responses={**NOT_FOUND, **CONFLICT, **INVALID},
)
def locate(
    series_id: SeriesId,
    z: Annotated[float | None, Query(allow_inf_nan=False, description="Location in mm (IPP z)")] = None,
    index: Annotated[int | None, Query(description="Slice index, 0 = most inferior")] = None,
    v: Version = None,
) -> LocatedRecord:
    return viewer.locate_in_series(series_id=series_id, z=z, index=index, version=v)


@router.get(
    "/{series_id}/axial/{index}",
    status_code=HTTPStatus.OK,
    response_class=Response,
    responses={**PNG, **NOT_FOUND, **CONFLICT, **INVALID},
)
def axial(
    series_id: SeriesId, index: SliceIndex, window: Width = 400, level: Level = 40, v: Version = None
) -> Response:
    return Response(
        content=viewer.axial_png(series_id=series_id, index=index, width=window, level=level, version=v),
        media_type="image/png",
        headers=_image_cache(version=v),
    )


@router.get(
    "/{series_id}/sagittal",
    status_code=HTTPStatus.OK,
    response_class=Response,
    responses={**PNG, **NOT_FOUND, **CONFLICT, **INVALID},
)
def sagittal(series_id: SeriesId, window: Width = 400, level: Level = 40, v: Version = None) -> Response:
    return Response(
        content=viewer.sagittal_png(series_id=series_id, width=window, level=level, version=v),
        media_type="image/png",
        headers=_image_cache(version=v),
    )
