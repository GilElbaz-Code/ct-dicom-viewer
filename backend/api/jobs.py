"""HTTP routes for submitting DICOM directories (one, or a CSV batch) and following the jobs."""

from http import HTTPStatus
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Form, HTTPException, UploadFile

from api.schemas import BAD_PATH, INVALID, BeforeId, Directory, Job, Limit, SubmitPath
from core.config import settings
from core.errors import InvalidInput
from core.types import DirectoryRecord, JobRecord
from services import jobs

router = APIRouter(prefix="/api", tags=["jobs"])


@router.get("/directories", status_code=HTTPStatus.OK, response_model=list[Directory])
def list_directories() -> list[DirectoryRecord]:
    """Folders in the data directory, offered in the UI, each marked if already indexed."""
    return jobs.library_directories()


@router.post("/jobs", status_code=HTTPStatus.CREATED, response_model=Job, responses={**BAD_PATH, **INVALID})
def submit_directory(body: SubmitPath) -> JobRecord:
    """Index one DICOM directory (interactive). A path outside the data directory or not found is refused (400)."""
    try:
        return jobs.submit(path=body.path)
    except InvalidInput as exc:  # 400, not 422: the body is well formed, the folder is what is wrong
        raise HTTPException(status_code=HTTPStatus.BAD_REQUEST, detail=str(exc)) from None


@router.post("/batches", status_code=HTTPStatus.CREATED, response_model=list[Job], responses=INVALID)
def submit_batch(
    file: UploadFile,
    batch_id: Annotated[
        UUID | None, Form(description="Chosen by the client: sending the same CSV again with it creates nothing new")
    ] = None,
) -> list[JobRecord]:
    """Index every directory listed in a CSV (batch). All its jobs share one batch_id; each fails on its own."""
    return jobs.submit_csv(content=file.file.read(settings.max_csv_bytes + 1), batch_id=batch_id)


@router.get("/jobs", status_code=HTTPStatus.OK, response_model=list[Job], responses=INVALID)
def list_jobs(batch_id: UUID | None = None, before_id: BeforeId = None, limit: Limit = 100) -> list[JobRecord]:
    """Jobs, newest first, one page at a time; with batch_id, only that CSV's jobs."""
    return jobs.list_jobs(batch_id=batch_id, before_id=before_id, limit=limit)
