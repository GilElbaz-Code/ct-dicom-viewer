"""Exercise RQ publication on a disposable Redis database without a worker."""

import os
from uuid import uuid4

import pytest
from redis import Redis
from rq import Queue
from rq.job import JobStatus

from services import jobs


@pytest.mark.skipif(not os.environ.get("TEST_REDIS_URL"), reason="set TEST_REDIS_URL to a disposable Redis database")
def test_relay_restores_a_missing_queue_entry(monkeypatch):
    with Redis.from_url(os.environ["TEST_REDIS_URL"]) as connection:
        queue = Queue(name=f"test-{uuid4()}", connection=connection)
        monkeypatch.setattr(jobs, "queue", lambda: queue)
        job_id = uuid4().int >> 65
        rq_id = f"ingest-{job_id}"
        try:
            jobs.publish([job_id])
            assert connection.lpop(queue.key) == rq_id.encode()
            assert queue.fetch_job(rq_id).get_status() == JobStatus.QUEUED
            jobs.publish([job_id])
            jobs.publish([job_id])
            assert queue.job_ids == [rq_id]
        finally:
            queue.delete(delete_jobs=True)
