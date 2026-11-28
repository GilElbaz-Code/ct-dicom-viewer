"""Run with python -m services.worker: claim queued jobs from PostgreSQL and run each in a process of its own."""

import multiprocessing
import signal
from threading import Event
from uuid import uuid4

from core.config import settings
from core.logger import logger
from db import dispatch, repository
from db.pool import close_pool
from services import ingest

# Spawn, not fork: this process holds connection-pool threads, and a forked copy of a threaded process can deadlock.
SPAWN = multiprocessing.get_context("spawn")


def run_job(claim: repository.Claim) -> None:
    """The job process: a fresh interpreter, so a stuck decoder can be killed and its memory goes back with it."""
    try:
        ingest.run(claim=claim)
    finally:
        close_pool()


def work_once() -> bool:
    """Recover expired leases, then run the oldest due job. True when a job ran, so the worker looks again at once."""
    dispatch.recover_expired()
    claim = repository.claim_next(token=uuid4())
    if claim is None:
        return False
    process = SPAWN.Process(target=run_job, kwargs={"claim": claim}, name=f"job-{claim.job_id}")
    process.start()
    process.join(timeout=settings.job_timeout_seconds)
    if process.is_alive():  # stuck where Lease.check never runs, e.g. inside a decoder; its lease has expired by now
        logger.error("Killing job %s: still running after %s s", claim.job_id, settings.job_timeout_seconds)
        process.kill()
        process.join()
    elif process.exitcode != 0:  # e.g. killed for memory: its lease expires and recovery retries the attempt
        logger.error("Job %s process exited with code %s", claim.job_id, process.exitcode)
    return True


def main() -> None:
    stop = Event()

    def shutdown(*_: object) -> None:
        stop.set()  # the current job finishes first

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    try:
        while not stop.is_set():
            try:
                if work_once():
                    continue
            except Exception:
                logger.exception("Worker pass failed; retrying")
            stop.wait(timeout=settings.poll_seconds)
    finally:
        close_pool()


if __name__ == "__main__":  # also keeps spawned job processes, which import this module, from starting a loop
    main()
