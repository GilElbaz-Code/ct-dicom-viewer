"""The dispatch and attempt transactions against a real PostgreSQL, without Redis or a worker.

Skipped unless TEST_DATABASE_URL is set: the tests drop and recreate the tables in that database.
The jobs CHECK constraints (schema.sql) are checked on every write below, so each path also proves they hold.
"""

from uuid import uuid4

import psycopg
import pytest

from core.config import settings
from db import dispatch, repository
from db.pool import pool
from tests.conftest import expire, make_due, needs_database

pytestmark = needs_database


def job_row(job_id):
    with pool().connection() as conn:
        return conn.execute(
            "SELECT j.status, j.attempt_count, j.attempt_token, j.finished_at, j.error, "
            "o.job_id IS NOT NULL AS in_outbox, o.published_at, o.last_error, o.next_dispatch_at > now() AS waiting "
            "FROM jobs j LEFT JOIN job_outbox o ON o.job_id = j.id WHERE j.id = %s",
            (job_id,),
        ).fetchone()


def new_job():
    [job] = repository.create_jobs(paths=["chest"], batch_id=None)
    return job["id"]


def test_a_failed_publish_returns_the_rows_to_the_outbox_without_using_an_attempt(database):
    job_id = new_job()

    def redis_down(job_ids):
        raise ConnectionError("Redis is down")

    assert dispatch.publish_due(publish=redis_down) == 0
    row = job_row(job_id)
    assert (row["status"], row["attempt_count"], row["published_at"]) == ("queued", 0, None)
    assert row["last_error"] == "ConnectionError: Redis is down"
    assert row["waiting"]  # retried after PUBLISH_RETRY_SECONDS
    assert repository.claim_job(job_id=job_id, token=uuid4()) is None  # a delivery that slipped out cannot start it
    make_due(job_id)
    assert dispatch.publish_due(publish=lambda job_ids: None) == 1
    assert job_row(job_id)["last_error"] is None


def test_a_second_delivery_of_a_job_cannot_claim_it_again(database):
    job_id = new_job()
    assert dispatch.publish_due(publish=lambda job_ids: None) == 1
    first = repository.claim_job(job_id=job_id, token=uuid4())
    assert first is not None
    assert repository.claim_job(job_id=job_id, token=uuid4()) is None
    row = job_row(job_id)
    assert (row["status"], row["attempt_count"], row["attempt_token"]) == ("running", 1, first.token)
    assert repository.renew_lease(claim=first) is True


def test_retryable_failures_end_the_job_after_max_attempts(database):
    job_id = new_job()
    for attempt in range(1, settings.max_attempts + 1):
        make_due(job_id)  # skip the backoff
        claim = repository.claim_job(job_id=job_id, token=uuid4())
        assert claim is not None
        repository.finish_failed_attempt(claim=claim, error="OperationalError: database restarting", retryable=True)
        row = job_row(job_id)
        if attempt < settings.max_attempts:  # requeued with backoff; the last error stays visible meanwhile
            assert (row["status"], row["attempt_token"], row["finished_at"], row["in_outbox"]) == (
                "queued", None, None, True
            )  # fmt: skip
            assert row["waiting"]
    row = job_row(job_id)
    assert (row["status"], row["attempt_count"], row["in_outbox"]) == ("failed", settings.max_attempts, False)
    assert row["finished_at"] is not None
    assert row["error"] == f"Gave up after {settings.max_attempts} attempts: OperationalError: database restarting"
    assert repository.claim_job(job_id=job_id, token=uuid4()) is None


def test_recovery_requeues_an_attempt_whose_lease_expired(database):
    job_id = new_job()
    claim = repository.claim_job(job_id=job_id, token=uuid4())
    assert claim is not None
    expire(job_id)
    assert dispatch.recover_expired() == 1
    row = job_row(job_id)
    assert (row["status"], row["attempt_token"], row["published_at"], row["in_outbox"]) == ("queued", None, None, True)
    assert row["error"] == "Worker stopped or lost its lease; the original cause was not recorded"
    assert row["waiting"]  # dispatched again after the retry delay
    assert repository.renew_lease(claim=claim) is False
    assert dispatch.recover_expired() == 0  # nothing left running


@pytest.mark.parametrize(
    "update",
    [
        "status = 'done'",  # done without finished_at
        "finished_at = now()",  # queued but finished
        "status = 'running'",  # running without an attempt token or lease
        "attempt_token = gen_random_uuid()",  # queued with a token
        "stage = 'thinking'",
    ],
)
def test_the_schema_refuses_an_inconsistent_job(database, update):
    job_id = new_job()
    with pytest.raises(psycopg.errors.CheckViolation), pool().connection() as conn:
        conn.execute(f"UPDATE jobs SET {update} WHERE id = %s", (job_id,))
