"""Submitting work. Each DICOM directory becomes a row in `jobs` (what users see) plus a task in the RQ queue."""

import csv
import io
from functools import cache
from uuid import UUID, uuid4

from redis import Redis
from rq import Queue

from core.config import settings
from core.errors import InvalidInput
from core.types import JobRecord
from db import repository
from services import ingest


@cache
def queue() -> Queue:
    timeout = settings.redis_timeout_seconds  # a hung Redis fails the relay's pass quickly; the outbox retries it
    return Queue(
        connection=Redis.from_url(url=settings.redis_url, socket_connect_timeout=timeout, socket_timeout=timeout)
    )


def publish(job_ids: list[int]) -> None:
    """Called by the relay, two Redis round trips per batch. A job still waiting in the queue is not added twice
    (a second copy would only inflate the queue length); any other duplicate is harmless."""
    q = queue()
    rq_ids = [f"ingest-{job_id}" for job_id in job_ids]
    # RQ keeps the job record and queue list separately. Only a list entry can reach a worker.
    with q.connection.pipeline(transaction=False) as pipe:
        for rq_id in rq_ids:
            pipe.lpos(q.key, rq_id)
        positions = pipe.execute()
    batch = [
        Queue.prepare_data(
            ingest.run,
            (job_id,),
            job_id=rq_id,
            # A backstop only: Lease.check stops the attempt first, with a reason the user can read.
            timeout=settings.job_timeout_seconds + 60,
            result_ttl=0,
            failure_ttl=86400,
        )
        for job_id, rq_id, position in zip(job_ids, rq_ids, positions, strict=True)
        if position is None
    ]
    if batch:
        q.enqueue_many(batch)


def submit(path: str) -> JobRecord:
    """One folder, checked now: a typo or a path outside the data directory is answered at once, not as a failed job."""
    ingest.resolve_inside_data_dir(raw=path)
    return repository.create_jobs(paths=[path], batch_id=None)[0]


def submit_csv(content: bytes, batch_id: UUID | None = None) -> list[JobRecord]:
    """Rows are checked by their jobs, so one bad row fails alone. A client batch_id makes a retried upload safe."""
    rows = parse_csv_rows(content=content)
    return repository.create_jobs(
        paths=[path for _, path in rows], batch_id=batch_id or uuid4(), csv_rows=[row for row, _ in rows]
    )


def parse_csv(content: bytes) -> list[str]:
    """The paths alone, in order."""
    return [path for _, path in parse_csv_rows(content=content)]


def parse_csv_rows(content: bytes) -> list[tuple[int, str]]:
    """(row, path) per DICOM directory, in the first column. A 'path' header row and blank rows are skipped but
    counted: row is the 1-based row number a spreadsheet shows, so a failed job points at its line in the file.
    More than MAX_CSV_ROWS data rows reject the whole CSV, found while reading: the rest is never collected."""
    if len(content) > settings.max_csv_bytes:
        raise InvalidInput(f"The CSV is larger than {settings.max_csv_bytes / 1_000_000:g} MB")
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise InvalidInput("The CSV must be UTF-8 text") from None
    paths: list[tuple[int, str]] = []
    header_checked = False
    try:
        # A record, not reader.line_num: a quoted field with a line break is still one spreadsheet row.
        for number, row in enumerate(csv.reader(io.StringIO(text), strict=True), start=1):
            path = row[0].strip() if row else ""
            if not path:
                continue
            if not header_checked:  # only the first nonblank row can be the header
                header_checked = True
                if path.lower() == "path":
                    continue
            if len(paths) == settings.max_csv_rows:
                raise InvalidInput(
                    f"The CSV lists more than {settings.max_csv_rows:,} folders; split it into several files"
                )
            paths.append((number, path))
    except csv.Error as exc:
        raise InvalidInput(f"Invalid CSV: {exc}") from exc
    if not paths:
        raise InvalidInput("The CSV has no paths")
    return paths


def list_jobs(batch_id: UUID | None, before_id: int | None, limit: int) -> list[JobRecord]:
    return repository.list_jobs(batch_id=batch_id, before_id=before_id, limit=limit)


def library_directories() -> list[str]:
    """Folders directly under DATA_DIR: the directories the UI offers to index."""
    root = settings.data_dir
    if not root.is_dir():
        return []
    return sorted(p.name for p in root.iterdir() if p.is_dir() and not p.name.startswith("."))
