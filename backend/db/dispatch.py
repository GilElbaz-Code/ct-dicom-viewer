"""Recovery of interrupted attempts. Every worker runs it; SKIP LOCKED keeps them from settling a job twice."""

from db.pool import pool
from db.repository import settle_attempts


def recover_expired() -> int:
    """Recover interrupted attempts, including failure callbacks lost during a database outage."""
    with pool().connection() as conn:
        # The lease is capped at the hard deadline (claim_next, renew_lease), so this covers timeouts too.
        # No LIMIT: there are never more expired leases than running jobs, at most one per worker.
        job_ids = [
            row["id"]
            for row in conn.execute(
                "SELECT id FROM jobs WHERE status = 'running' AND lease_expires_at <= clock_timestamp() "
                "ORDER BY lease_expires_at FOR UPDATE SKIP LOCKED"
            )
        ]
        if job_ids:
            settle_attempts(
                conn=conn,
                job_ids=job_ids,
                error="Worker stopped or lost its lease; the original cause was not recorded",
                retryable=True,
            )
    return len(job_ids)
