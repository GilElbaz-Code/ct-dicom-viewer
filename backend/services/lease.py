"""Heartbeat a database lease independently of long-running pixel decoding."""

import time
from threading import Event, Thread
from types import TracebackType

from core.config import settings
from core.errors import InvalidInput, LeaseLost
from core.logger import logger
from db import repository

HEARTBEAT_JOIN_SECONDS = 5  # how long leaving the lease waits for a renewal in flight
DEADLINE_SHARE = 0.95  # stop at 95% of JOB_TIMEOUT_SECONDS, so the timeout is still recorded under a valid lease


class Lease:
    def __init__(self, *, claim: repository.Claim) -> None:
        self.claim = claim
        self.stopped = Event()
        self.lost = Event()
        self.deadline = time.monotonic() + settings.job_timeout_seconds * DEADLINE_SHARE
        self.thread = Thread(target=self._heartbeat, name=f"lease-{claim.job_id}", daemon=True)

    def __enter__(self) -> "Lease":
        self.thread.start()
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, traceback: TracebackType | None
    ) -> None:
        self.stopped.set()
        self.thread.join(timeout=HEARTBEAT_JOIN_SECONDS)

    def check(self) -> None:
        if self.lost.is_set():
            raise LeaseLost("Lease renewal failed; this attempt has stopped")
        if time.monotonic() > self.deadline:  # a deterministic cost, so not retried: another attempt would time out too
            raise InvalidInput(f"Processing took longer than the {settings.job_timeout_seconds} s limit")

    def _heartbeat(self) -> None:
        interval = min(settings.heartbeat_seconds, settings.lease_seconds / 3)
        renewed = time.monotonic()  # the claim just set the lease
        while not self.stopped.wait(timeout=interval):
            started = time.monotonic()  # the database extends the lease from about now, not from when the call returns
            try:
                if repository.renew_lease(claim=self.claim):
                    renewed = started
                    continue
                # False: another attempt holds the lease now, so stop at once.
            except Exception:  # e.g. a pool timeout: the lease is still ours until it expires, so try again
                logger.exception("Lease renewal failed for job %s", self.claim.job_id)
                # Retry only if the next try, taking as long as this one did, still ends before the lease expires.
                now = time.monotonic()
                if now - renewed + interval + (now - started) < settings.lease_seconds:
                    continue
            self.lost.set()
            return
