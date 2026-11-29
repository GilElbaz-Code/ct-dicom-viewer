"""Every SQL statement of the app. Each function is one transaction: `with pool().connection()` commits on exit."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, LiteralString, cast
from uuid import UUID

from psycopg import Connection
from psycopg.rows import DictRow

from core.config import settings
from core.errors import LeaseLost
from core.types import AxialRecord, JobRecord, PositionRecord, SagittalRecord, SeriesRecord
from db.pool import pool

JOB_COLUMNS = "id, path, batch_id, csv_row, status, error, series_id, created_at, finished_at, attempt_count, stage"

# Everything the API shows about a series. The big columns (files, sagittal) are only read where needed.
SERIES_COLUMNS = """
    id, series_uid, study_uid, patient_id, study_description, series_description, modality, pixel_spacing,
    slice_thickness, spacing_between_slices, slice_spacing, rows, columns, source_path, updated_at,
    sagittal IS NOT NULL AS analysis_available,
    cardinality(z_positions) AS num_slices, z_positions[1] AS z_min, z_positions[cardinality(z_positions)] AS z_max
"""


# --- jobs ---------------------------------------------------------------------------------------


def create_jobs(paths: list[str], batch_id: UUID | None, csv_rows: list[int] | None = None) -> list[JobRecord]:
    """A committed job is queued: workers claim it from this table. A batch is idempotent: sending the same batch_id
    again creates only the rows it does not have yet (UNIQUE (batch_id, csv_row)) and returns the whole batch."""
    with pool().connection() as conn:
        created = conn.execute(
            "INSERT INTO jobs (path, batch_id, csv_row) SELECT t.path, %s::uuid, t.csv_row "
            "FROM unnest(%s::text[], %s::int[]) WITH ORDINALITY AS t(path, csv_row, n) "
            f"ORDER BY t.n ON CONFLICT (batch_id, csv_row) DO NOTHING RETURNING {JOB_COLUMNS}",  # ids in CSV order
            (batch_id, paths, csv_rows),  # NULL rows: unnest pads them, so a single job has csv_row NULL
        ).fetchall()
        if batch_id is None:
            return cast(list[JobRecord], created)
        rows = conn.execute(
            f"SELECT {JOB_COLUMNS} FROM jobs WHERE batch_id = %s ORDER BY csv_row", (batch_id,)
        ).fetchall()
        return cast(list[JobRecord], rows)


def list_jobs(batch_id: UUID | None, before_id: int | None, limit: int) -> list[JobRecord]:
    """Newest first. Keyset pagination: the next page starts below the last id seen, so rows never shift."""
    filters: dict[LiteralString, object] = {"batch_id = %(batch)s": batch_id, "id < %(before)s": before_id}
    with pool().connection() as conn:
        rows = conn.execute(
            f"SELECT {JOB_COLUMNS} FROM jobs WHERE {where(filters)} ORDER BY id DESC LIMIT %(limit)s",
            {"batch": batch_id, "before": before_id, "limit": limit},
        ).fetchall()
        return cast(list[JobRecord], rows)


def where(filters: Mapping[LiteralString, object]) -> LiteralString:
    """AND the constant SQL conditions whose value is given. Each query plan then fits the filters actually used,
    where `(%s IS NULL OR col = %s)` would leave psycopg's prepared (generic) plan unable to use the indexes."""
    return " AND ".join(condition for condition, value in filters.items() if value is not None) or "TRUE"


@dataclass(frozen=True, slots=True)
class Claim:
    job_id: int
    token: UUID
    path: str


def claim_next(*, token: UUID) -> Claim | None:
    """Start the oldest due queued job. SKIP LOCKED: workers never wait for each other or take the same job.
    Recovery, not claiming, requeues expired attempts."""
    with pool().connection() as conn:
        row = conn.execute(
            "UPDATE jobs SET status = 'running', stage = 'headers', attempt_count = attempt_count + 1, "
            "attempt_token = %(token)s, attempt_started_at = clock_timestamp(), "
            # The lease never outlives the hard deadline, so an expired lease alone signals every interrupted attempt.
            "lease_expires_at = clock_timestamp() + least(%(lease)s, %(timeout)s) * interval '1 second', error = NULL "
            "WHERE id = (SELECT id FROM jobs WHERE status = 'queued' AND run_after <= clock_timestamp() "
            "AND attempt_count < %(max)s ORDER BY run_after, id LIMIT 1 FOR UPDATE SKIP LOCKED) RETURNING id, path",
            {
                "token": token,
                "lease": settings.lease_seconds,
                "timeout": settings.job_timeout_seconds,
                "max": settings.max_attempts,
            },
        ).fetchone()
    return Claim(job_id=row["id"], token=token, path=row["path"]) if row else None


def require_lease(*, conn: Connection[DictRow], claim: Claim) -> None:
    """Lock the job before writes so a stale attempt cannot race recovery or completion."""
    row = conn.execute(
        "SELECT id FROM jobs WHERE id = %s AND status = 'running' AND attempt_token = %s "
        "AND lease_expires_at > clock_timestamp() FOR UPDATE",
        (claim.job_id, claim.token),
    ).fetchone()
    if row is None:
        raise LeaseLost("The processing lease expired or belongs to another attempt")


def renew_lease(*, claim: Claim) -> bool:
    """Extend a live lease, but never past the attempt's hard deadline: there the next renewal fails."""
    with pool().connection() as conn:
        return (
            conn.execute(
                "UPDATE jobs SET lease_expires_at = least(clock_timestamp() + %(lease)s * interval '1 second', "
                "attempt_started_at + %(timeout)s * interval '1 second') "
                "WHERE id = %(id)s AND attempt_token = %(token)s AND status = 'running' "
                "AND lease_expires_at > clock_timestamp() RETURNING id",
                {
                    "id": claim.job_id,
                    "token": claim.token,
                    "lease": settings.lease_seconds,
                    "timeout": settings.job_timeout_seconds,
                },
            ).fetchone()
            is not None
        )


def finish_failed_attempt(*, claim: Claim, error: str, retryable: bool) -> None:
    with pool().connection() as conn:
        require_lease(conn=conn, claim=claim)
        settle_attempts(conn=conn, job_ids=[claim.job_id], error=error, retryable=retryable)


def settle_attempts(*, conn: Connection[DictRow], job_ids: list[int], error: str, retryable: bool) -> None:
    """End failed attempts in one statement: a retryable failure is requeued with exponential backoff until
    MAX_ATTEMPTS, anything else fails the job."""
    conn.execute(
        """
        WITH target AS (
            SELECT id, attempt_count, %(retryable)s AND attempt_count < %(max)s AS retry
            FROM jobs WHERE id = ANY(%(ids)s)
        )
        UPDATE jobs j SET
            status = CASE WHEN t.retry THEN 'queued' ELSE 'failed' END,
            error = CASE WHEN %(retryable)s AND NOT t.retry
                         THEN format('Gave up after %%s attempts: %%s', t.attempt_count, %(error)s::text)
                         ELSE %(error)s::text END,
            attempt_token = NULL, lease_expires_at = NULL,
            finished_at = CASE WHEN t.retry THEN NULL ELSE clock_timestamp() END,
            run_after = CASE WHEN t.retry
                             THEN clock_timestamp() + %(delay)s * power(2, t.attempt_count - 1) * interval '1 second'
                             ELSE j.run_after END
        FROM target t WHERE j.id = t.id
        """,
        {
            "ids": job_ids,
            "error": error,
            "retryable": retryable,
            "max": settings.max_attempts,
            "delay": settings.retry_delay_seconds,
        },
    )


# Every header column of a series row, in schema order. Constants, so building SQL from them is safe.
SERIES_FIELDS = (
    "series_uid", "study_uid", "patient_id", "study_description", "series_description", "modality", "pixel_spacing",
    "slice_thickness", "spacing_between_slices", "slice_spacing", "rows", "columns", "z_positions", "files",
    "source_path", "sagittal", "sagittal_encoding",
)  # fmt: skip


def upsert_series(*, conn: Connection[DictRow], series: dict[str, Any], replace_analyzed: bool) -> int:
    """Write one complete version of a series: headers, slice files and plane always come from the same read."""
    updates = ", ".join(f"{field} = EXCLUDED.{field}" for field in SERIES_FIELDS[1:])
    row = conn.execute(
        f"INSERT INTO series ({', '.join(SERIES_FIELDS)}) VALUES ({', '.join(f'%({f})s' for f in SERIES_FIELDS)}) "
        f"ON CONFLICT (series_uid) DO UPDATE SET {updates}, updated_at = now() "
        f"{'' if replace_analyzed else 'WHERE series.sagittal IS NULL'} RETURNING id",
        series,
    ).fetchone()
    if row is None:  # an analyzed version stays whole until a successful analysis replaces it
        row = conn.execute("SELECT id FROM series WHERE series_uid = %s", (series["series_uid"],)).fetchone()
    assert row is not None  # the conflicting row exists, and series rows are never deleted
    return row["id"]


def save_series_metadata(*, claim: Claim, series: dict[str, Any]) -> int:
    """Make a new series searchable before analysis. An analyzed series keeps its current version meanwhile."""
    with pool().connection() as conn:
        require_lease(conn=conn, claim=claim)
        series_id = upsert_series(
            conn=conn, series={**series, "sagittal": None, "sagittal_encoding": None}, replace_analyzed=False
        )
        conn.execute(
            "UPDATE jobs SET series_id = %s, stage = 'analysis' WHERE id = %s",
            (series_id, claim.job_id),
        )
        return series_id


def save_analysis_and_finish_job(*, claim: Claim, series: dict[str, Any], sagittal: bytes, encoding: str) -> None:
    """Swap in the whole new version (headers, files, plane and its encoding) and mark the job done, atomically.

    Concurrent jobs for one SeriesInstanceUID each write a complete version; the last to finish wins.
    """
    with pool().connection() as conn:
        require_lease(conn=conn, claim=claim)
        series_id = upsert_series(
            conn=conn, series={**series, "sagittal": sagittal, "sagittal_encoding": encoding}, replace_analyzed=True
        )
        conn.execute(
            "UPDATE jobs SET status = 'done', stage = 'complete', error = NULL, finished_at = now(), series_id = %s, "
            "attempt_token = NULL, lease_expires_at = NULL WHERE id = %s",
            (series_id, claim.job_id),
        )


# --- series -------------------------------------------------------------------------------------


def search_series(
    max_slice_thickness: float | None,
    description: str | None,
    study_description: str | None,
    per_study: bool,
    before_id: int | None,
    limit: int,
) -> list[SeriesRecord]:
    """E.g. every series thinner than 1.5 mm, or every study whose description contains a word. Newest first.

    per_study: one row per study, its newest matching series. The page cursor (before_id) applies after that
    choice, so a later page never shows a study again through an older series of it."""
    filters: dict[LiteralString, object] = {
        "slice_thickness < %(thickness)s": max_slice_thickness,
        "(study_description ILIKE %(pattern)s OR series_description ILIKE %(pattern)s)": description,
        "study_description ILIKE %(study_pattern)s": study_description,
    }
    matches = f"SELECT {SERIES_COLUMNS} FROM series WHERE {where(filters)}"
    if per_study:
        matches = f"SELECT DISTINCT ON (study_uid) * FROM ({matches}) m ORDER BY study_uid, id DESC"
    # Without DISTINCT ON the planner flattens the subquery, so the cursor still reaches the primary key index.
    with pool().connection() as conn:
        rows = conn.execute(
            f"SELECT * FROM ({matches}) s WHERE {where({'id < %(before)s': before_id})} "
            "ORDER BY id DESC LIMIT %(limit)s",
            {
                "thickness": max_slice_thickness,
                "pattern": f"%{like_literal(description)}%",
                "study_pattern": f"%{like_literal(study_description)}%",
                "before": before_id,
                "limit": limit,
            },
        ).fetchall()
        return cast(list[SeriesRecord], rows)


def like_literal(text: str | None) -> str:
    """Escape LIKE's wildcards (backslash is PostgreSQL's default escape character)."""
    return (text or "").replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def analyzed_folders(folders: list[str]) -> set[str]:
    """The folders (paths relative to DATA_DIR) whose series has a saved analysis."""
    with pool().connection() as conn:
        rows = conn.execute(
            "SELECT source_path FROM series WHERE source_path = ANY(%s) AND sagittal IS NOT NULL", (folders,)
        ).fetchall()
    return {row["source_path"] for row in rows}


def get_series(series_id: int) -> SeriesRecord | None:
    with pool().connection() as conn:
        return cast(
            SeriesRecord | None,
            conn.execute(f"SELECT {SERIES_COLUMNS} FROM series WHERE id = %s", (series_id,)).fetchone(),
        )


# The version check is part of each image or location query, so the data and its version come from one snapshot.
# Without a version (a client that does not send one) every row is current.
CURRENT = "coalesce(updated_at = %(version)s::timestamptz, true) AS current"


def get_positions(series_id: int, version: datetime | None) -> PositionRecord | None:
    with pool().connection() as conn:
        row = conn.execute(
            f"SELECT z_positions, slice_spacing, {CURRENT} FROM series WHERE id = %(id)s",
            {"id": series_id, "version": version},
        ).fetchone()
        return cast(PositionRecord | None, row)


def get_axial(series_id: int, index: int, version: datetime | None) -> AxialRecord | None:
    """Everything one axial image needs, in one query. Postgres arrays start at 1; out of range gives file NULL."""
    with pool().connection() as conn:
        row = conn.execute(
            "SELECT sagittal IS NOT NULL AS analysis_available, pixel_spacing, rows, columns, "
            f"files[%(subscript)s] AS file, {CURRENT} FROM series WHERE id = %(id)s",
            {"subscript": index + 1, "id": series_id, "version": version},
        ).fetchone()
        return cast(AxialRecord | None, row)


def get_sagittal(series_id: int, version: datetime | None) -> SagittalRecord | None:
    with pool().connection() as conn:
        row = conn.execute(
            "SELECT sagittal, sagittal_encoding, cardinality(z_positions) AS num_slices, rows, pixel_spacing, "
            f"slice_spacing, {CURRENT} FROM series WHERE id = %(id)s",
            {"id": series_id, "version": version},
        ).fetchone()
        return cast(SagittalRecord | None, row)
