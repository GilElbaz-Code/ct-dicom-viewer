"""Settings. Each field is read from the environment variable of the same name in capitals (e.g. MAX_CSV_ROWS)."""

from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    database_url: str = "postgresql://ctviewer:ctviewer@localhost:5432/ctviewer"
    data_dir: Path = Path("/data")  # the DICOM library; every submitted path must be inside it
    lease_seconds: int = Field(default=120, ge=10)
    heartbeat_seconds: int = Field(default=20, ge=1)
    heartbeat_join_seconds: float = Field(default=5, gt=0)  # leaving a lease waits this long for a renewal in flight
    job_timeout_seconds: int = Field(default=1800, ge=1)
    # The job stops itself at this share of JOB_TIMEOUT_SECONDS, so the timeout is recorded under a valid lease.
    deadline_share: float = Field(default=0.95, gt=0, lt=1)
    max_attempts: int = Field(default=3, ge=1)
    retry_delay_seconds: int = Field(default=30, ge=1)
    poll_seconds: float = Field(default=2, gt=0)  # how often an idle worker looks for a due job

    # Database pool
    pool_size: int = Field(default=10, ge=1)
    pool_wait_seconds: float = Field(default=5, gt=0)  # a request waiting longer for a connection gets 503
    # No statement may hang a pooled connection: the slowest is a series upsert with its plane, well under a second.
    statement_timeout_ms: int = Field(default=10000, ge=1)
    lock_timeout_ms: int = Field(default=3000, ge=1)

    # CSV batches. Rows (one job each) bound one request's transaction, response and queue additions; they do not
    # limit how many jobs several requests can queue in total.
    max_csv_bytes: int = Field(default=1_000_000, ge=1)
    max_csv_rows: int = Field(default=1_000, ge=1)

    # Allocation limits. A header can claim any size, so sizes are checked before pixels are decoded or drawn.
    max_frame_pixels: int = Field(default=2048 * 2048, ge=1)  # one decoded slice, Rows x Columns (CT: 512 x 512)
    max_render_side: int = Field(default=4096, ge=1)  # either side of a PNG after stretching to physical proportions

    # Browser cache for images. Without `v`, re-indexing can change the image behind a URL, so the cache is short.
    image_cache_seconds: int = Field(default=300, ge=0)
    # With `v` (the UI always sends it), the URL names one version: its image never changes, so it is `immutable`.
    versioned_image_cache_seconds: int = Field(default=31_536_000, ge=0)


settings = Settings()
