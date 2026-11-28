"""The job queue in PostgreSQL: claiming, retries and recovery.

Skipped unless TEST_DATABASE_URL is set: the tests drop and recreate the tables in that database.
"""

from uuid import uuid4

import pytest

from core.config import settings
from core.errors import LeaseLost
from db import dispatch, repository
from db.pool import pool
from tests.conftest import expire, make_due, needs_database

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
    """A dead worker stops renewing its lease, so recovery requeues the job. If the old attempt wakes up later,
    its token no longer matches, so it cannot overwrite the new attempt's work."""
    job_id = new_job()
    stale = claim()
    assert stale is not None
    expire(job_id)  # nobody renewed the lease
    assert dispatch.recover_expired() == 1
    assert job(job_id)["status"] == "queued"
    make_due(job_id)
    current = claim()
    assert current is not None
    with pytest.raises(LeaseLost):
        repository.save_analysis_and_finish_job(claim=stale, series={}, sagittal=b"", encoding="float32le")
    assert repository.renew_lease(claim=current) is True
