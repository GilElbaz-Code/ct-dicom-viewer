"""Submitting work. Each DICOM directory becomes a queued row in `jobs`: what users see and what workers claim."""

import csv
import io
from uuid import UUID, uuid4

from core.config import settings
from core.errors import InvalidInput
from core.types import DirectoryRecord, JobRecord
from db import repository
from services import ingest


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


def library_directories() -> list[DirectoryRecord]:
    """Folders directly under DATA_DIR: the directories the UI offers to index, each marked if already indexed."""
    root = settings.data_dir
    if not root.is_dir():
        return []
    names = sorted(p.name for p in root.iterdir() if p.is_dir() and not p.name.startswith("."))
    indexed = repository.analyzed_folders(folders=names)
    return [{"name": name, "indexed": name in indexed} for name in names]
