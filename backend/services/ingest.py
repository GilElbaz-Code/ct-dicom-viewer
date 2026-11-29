"""The background job, run by the worker in a process of its own: read a DICOM directory, analyze it, save the results.

Problems with the data fail the job at once: another attempt would fail the same way. Database and storage
outages are retryable; PostgreSQL counts attempts and schedules the retry, or a worker recovers the expired lease.
"""

from dataclasses import fields
from pathlib import Path

from psycopg import InterfaceError, OperationalError
from psycopg_pool import PoolTimeout

from core.config import settings
from core.errors import InvalidInput, LeaseLost
from core.logger import logger
from db import repository
from services import dicom
from services.lease import Lease


def run(claim: repository.Claim) -> None:
    job_id = claim.job_id
    with Lease(claim=claim) as lease:
        stage = "reading headers"
        try:
            directory = resolve_inside_data_dir(raw=claim.path)
            info = dicom.read_series(directory=directory, validate=False)
            lease.check()
            series = {f.name: getattr(info, f.name) for f in fields(info) if f.name != "headers"}
            # Stored relative to DATA_DIR, so the library can be mounted elsewhere without re-indexing.
            series["files"] = [Path(f).relative_to(settings.data_dir.resolve()).as_posix() for f in info.files]
            # Resolved, so "x", "x/" and "./x" all record folder "x": the folder list matches it to mark it indexed.
            series["source_path"] = directory.relative_to(settings.data_dir.resolve()).as_posix()
            stage = "saving the series"
            repository.save_series_metadata(claim=claim, series=series)
            stage = "decoding pixels"
            dicom.validate_geometry(info=info)
            plane = dicom.sagittal(files=info.files, rows=info.rows, columns=info.columns, check=lease.check)
            lease.check()
            stage = "saving the analysis"
            repository.save_analysis_and_finish_job(
                claim=claim, series=series, sagittal=plane.tobytes(), encoding=dicom.SAGITTAL_ENCODING
            )
        except LeaseLost:
            logger.warning("Discarding stale attempt for job %s", job_id)
        except Exception as exc:
            logger.exception("Processing failed for job %s while %s", job_id, stage)
            retryable = is_transient(exc=exc)
            try:
                error = describe(exc=exc, stage=stage, job_id=job_id)
                repository.finish_failed_attempt(claim=claim, error=error, retryable=retryable)
            except LeaseLost:
                logger.warning("Failure from stale attempt ignored for job %s", job_id)
            # If PostgreSQL is unavailable, let the exception propagate. A worker recovers the lease later.


# Missing or forbidden files stay missing on the next attempt; other OS errors (EIO, a stale NFS handle) may pass.
PERMANENT_OS_ERRORS = (FileNotFoundError, PermissionError, IsADirectoryError, NotADirectoryError)


def is_transient(exc: BaseException) -> bool:
    """Database and storage outages are retried; problems with the data are not."""
    if isinstance(exc, (OperationalError, InterfaceError, PoolTimeout)):
        return True
    return isinstance(exc, OSError) and not isinstance(exc, PERMANENT_OS_ERRORS)


def describe(exc: BaseException, stage: str, job_id: int) -> str:
    """Our own errors are written for users; anything else may hold paths or header values, so it stays in the log."""
    if isinstance(exc, InvalidInput):
        return str(exc)
    if isinstance(exc, PermissionError):
        name = Path(exc.filename).name if exc.filename else "the series directory"
        return f"Permission denied while {stage}: {name}"
    return f"Unexpected error while {stage}; see the worker log for job {job_id}"


def resolve_inside_data_dir(raw: str) -> Path:
    """Relative paths start at DATA_DIR. '..' and symlinks are resolved first, so nothing outside it can be read."""
    root = settings.data_dir.resolve()
    path = (root / raw.strip()).resolve()
    if not path.is_relative_to(root):
        raise InvalidInput(f"{raw} is outside the data directory")
    if path == root:
        raise InvalidInput("Choose a series folder inside the data directory, not the data directory itself")
    if not path.is_dir():
        raise InvalidInput(f"Directory not found: {raw}")
    return path
