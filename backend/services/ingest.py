"""The background job, run by the worker in a process of its own: read a DICOM directory, analyze it, save the results.

Problems with the data fail the job at once: another attempt would fail the same way. Database and storage
outages are retryable. PostgreSQL counts attempts and stores when a retry is due.
"""

from dataclasses import fields
from pathlib import Path

from psycopg import InterfaceError, OperationalError
from psycopg_pool import PoolTimeout

from core.config import settings
from core.errors import InvalidInput, StaleAttempt
from core.logger import logger
from db import repository
from services import dicom

# Missing or forbidden files stay missing on the next attempt; other OS errors (EIO, a stale NFS handle) may pass.
PERMANENT_OS_ERRORS = (FileNotFoundError, PermissionError, IsADirectoryError, NotADirectoryError)


def run(claim: repository.Claim) -> None:
    job_id = claim.job_id
    stage = "reading headers"
    try:
        directory = resolve_inside_data_dir(raw_path=claim.path)
        info = dicom.read_series(directory=directory)
        series = {f.name: getattr(info, f.name) for f in fields(info) if f.name != "headers"}
        root = settings.data_dir.resolve()
        series["files"] = [Path(f).relative_to(root).as_posix() for f in info.files]
        series["source_path"] = directory.relative_to(root).as_posix()
        stage = "saving the series"
        repository.save_series_metadata(claim=claim, series=series)
        stage = "decoding pixels"
        dicom.validate_geometry(info=info)
        plane = dicom.sagittal(files=info.files, rows=info.rows, columns=info.columns)
        stage = "saving the analysis"
        repository.save_analysis_and_finish_job(
            claim=claim, series=series, sagittal=plane.tobytes(), encoding=dicom.SAGITTAL_ENCODING
        )
    except StaleAttempt:
        logger.warning(f"Discarding stale attempt for job {job_id}")
    except Exception as exc:
        logger.exception(f"Processing failed for job {job_id} while {stage}")
        repository.finish_failed_attempt(
            claim=claim, error=describe(exc=exc, stage=stage, job_id=job_id), retryable=_is_transient(exc=exc)
        )


def _is_transient(exc: BaseException) -> bool:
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


def resolve_inside_data_dir(raw_path: str) -> Path:
    """Relative paths start at DATA_DIR. '..' and symlinks are resolved first, so nothing outside it can be read."""
    root = settings.data_dir.resolve()
    path = (root / raw_path.strip()).resolve()
    if not path.is_relative_to(root):
        raise InvalidInput(f"{raw_path} is outside the data directory")
    if path == root:
        raise InvalidInput("Choose a series folder inside the data directory, not the data directory itself")
    if not path.is_dir():
        raise InvalidInput(f"Directory not found: {raw_path}")
    return path
