"""Run with python -m services.worker: claim queued jobs from PostgreSQL and run each in a process of its own."""

import multiprocessing
import signal
from threading import Event
from time import monotonic
from uuid import uuid4

from core.config import settings
from core.logger import logger
from db import repository
from db.pool import close_pool
from services import ingest

# Spawn, not fork: this process holds connection-pool threads, and a forked copy of a threaded process can deadlock.
SPAWN = multiprocessing.get_context("spawn")


def _run_job(claim: repository.Claim) -> None:
    """The job process: a fresh interpreter, so a stuck decoder can be killed and its memory goes back with it."""
    try:
        ingest.run(claim=claim)
    finally:
        close_pool()


def work_once() -> bool:
    """Recover expired attempts, then supervise one child until its claim deadline."""
    repository.recover_expired()
    claim = repository.claim_next(token=uuid4())
    if claim is None:
        return False
    process = SPAWN.Process(target=_run_job, kwargs={"claim": claim}, name=f"job-{claim.job_id}")
    process.start()
    process.join(timeout=max(0.0, claim.deadline - monotonic()))
    if process.is_alive():
        logger.error(f"Killing job {claim.job_id} after its {settings.job_timeout_seconds} s deadline")
        process.kill()
        process.join()
        # PostgreSQL may still be releasing the child's transaction. Recovery skips a locked row and
        # the next worker pass picks it up with the same recorded timeout.
        repository.recover_expired()
    elif process.exitcode != 0:
        error = f"Job process exited unexpectedly with code {process.exitcode}"
        logger.error(f"Job {claim.job_id}: {error}")
        repository.finish_failed_attempt(claim=claim, error=error, retryable=True)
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
