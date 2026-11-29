"""The job queue in PostgreSQL: claiming, retries and recovery.

Skipped unless TEST_DATABASE_URL is set: the tests drop and recreate the tables in that database.
"""

from multiprocessing import active_children
from uuid import uuid4

import pytest

from core.config import settings
from core.errors import StaleAttempt
from db import repository
from db.pool import pool
from services import worker
from tests.conftest import DATABASE_URL, expire, make_due, needs_database

pytestmark = [needs_database, pytest.mark.usefixtures("database")]


def new_job():
    [job] = repository.create_jobs(paths=["chest"], batch_id=None)
    return job["id"]


def claim():
    return repository.claim_next(token=uuid4())


def job(job_id):
    with pool().connection() as conn:
        row = conn.execute(
            "SELECT status, attempt_count, error, run_after > now() AS waiting FROM jobs WHERE id = %s", (job_id,)
        ).fetchone()
    assert row is not None
    return row


def test_two_workers_never_claim_the_same_job():
    """SKIP LOCKED: a worker passes over a job another worker is claiming, instead of waiting or taking it too."""
    first, second = new_job(), new_job()
    with pool().connection() as other_worker:
        other_worker.execute("SELECT id FROM jobs WHERE id = %s FOR UPDATE", (first,))  # in the middle of a claim
        mine = claim()
        assert mine is not None and mine.job_id == second
    theirs = claim()
    assert theirs is not None and theirs.job_id == first
    assert claim() is None  # both jobs are running now


def test_a_failed_attempt_is_retried_after_a_backoff():
    """A database or storage hiccup is retried, but not at once: the job waits RETRY_DELAY_SECONDS first."""
    job_id = new_job()
    attempt = claim()
    assert attempt is not None
    repository.finish_failed_attempt(claim=attempt, error="OSError: stale file handle", retryable=True)
    row = job(job_id)
    assert (row["status"], row["attempt_count"], row["waiting"]) == ("queued", 1, True)
    assert claim() is None  # not due yet
    make_due(job_id)
    assert claim() is not None


def test_a_job_gives_up_after_its_last_attempt():
    """Retries are bounded (MAX_ATTEMPTS), and the user sees why the job finally failed."""
    job_id = new_job()
    for _ in range(settings.max_attempts):
        make_due(job_id)
        attempt = claim()
        assert attempt is not None
        repository.finish_failed_attempt(claim=attempt, error="OperationalError: database restarting", retryable=True)
    row = job(job_id)
    reason = f"Gave up after {settings.max_attempts} attempts: OperationalError: database restarting"
    assert (row["status"], row["error"]) == ("failed", reason)


def test_a_dead_workers_job_is_recovered_and_the_old_attempt_cannot_write():
    """An expired or replaced attempt cannot publish headers, pixels, or a late failure."""
    job_id = new_job()
    stale = claim()
    assert stale is not None
    expire(job_id)
    with pytest.raises(StaleAttempt):
        repository.save_series_metadata(claim=stale, series={})
    assert repository.recover_expired() == 1
    assert repository.recover_expired() == 0
    assert job(job_id)["status"] == "queued"
    make_due(job_id)
    current = claim()
    assert current is not None
    with pytest.raises(StaleAttempt):
        repository.save_analysis_and_finish_job(claim=stale, series={}, sagittal=b"", encoding="float32le")
    repository.finish_failed_attempt(claim=stale, error="Late error", retryable=False)
    assert job(job_id)["status"] == "running"


def test_a_queued_retry_can_finish_after_lowering_max_attempts(monkeypatch):
    monkeypatch.setattr(settings, "max_attempts", 3)
    job_id = new_job()
    first = claim()
    assert first is not None
    repository.finish_failed_attempt(claim=first, error="Storage unavailable", retryable=True)
    monkeypatch.setattr(settings, "max_attempts", 1)
    make_due(job_id)
    retry = claim()
    assert retry is not None and retry.job_id == job_id
    repository.finish_failed_attempt(claim=retry, error="Storage unavailable", retryable=True)
    assert job(job_id)["status"] == "failed"
    assert claim() is None


def test_worker_kills_a_blocked_process_and_the_retry_publishes_the_series(make_series, monkeypatch):
    make_series("chest")
    # Spawn starts a fresh interpreter. Point the child at the same test database and library.
    monkeypatch.setenv("DATABASE_URL", DATABASE_URL)
    monkeypatch.setenv("DATA_DIR", str(settings.data_dir))
    monkeypatch.setenv("LOCK_TIMEOUT_MS", "60000")
    monkeypatch.setenv("STATEMENT_TIMEOUT_MS", "60000")
    job_id = new_job()
    with pool().connection() as blocker, monkeypatch.context() as attempt:
        blocker.execute("LOCK TABLE series IN ACCESS EXCLUSIVE MODE")
        attempt.setattr(settings, "job_timeout_seconds", 3)
        assert worker.work_once()
        assert all(child.name != f"job-{job_id}" for child in active_children())
    # A backend waiting on the table lock can still hold the job row after the child has died.
    # Once the blocker releases it, the next recovery pass can settle the abandoned transaction.
    with pool().connection() as conn:
        conn.execute("SELECT id FROM jobs WHERE id = %s FOR UPDATE", (job_id,))
    repository.recover_expired()
    row = job(job_id)
    assert (row["status"], row["attempt_count"]) == ("queued", 1)
    assert "timed out" in row["error"]
    make_due(job_id)
    assert worker.work_once()
    with pool().connection() as conn:
        result = conn.execute(
            "SELECT j.status, j.attempt_count, s.sagittal IS NOT NULL AS has_plane "
            "FROM jobs j JOIN series s ON s.id = j.series_id WHERE j.id = %s",
            (job_id,),
        ).fetchone()
    assert result == {"status": "done", "attempt_count": 2, "has_plane": True}
