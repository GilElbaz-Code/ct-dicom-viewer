# CT DICOM Viewer

Home assignment for the Python Backend Engineer position, Samueli Integrative Cancer Pioneering Institute.

Index CT DICOM series (one folder at a time or a CSV batch), follow the jobs, query the metadata across studies,
and view any series as an axial slice at a chosen location next to a sagittal view with that location marked.

| Part | Where |
|---|---|
| 1. System design | [`docs/design.md`](docs/design.md) |
| 2. Implementation | [`backend/`](backend) (FastAPI, worker, [`schema.sql`](backend/schema.sql)), [`frontend/`](frontend) (React + Mantine), [`docker-compose.yml`](docker-compose.yml) |
| 3. Docker and DevOps | [`docs/devops.md`](docs/devops.md) |

![Viewer: axial slice, sagittal view with the slice marked, series details](docs/images/viewer.png)

## Run it from scratch

Needs Docker with Compose 2.24 or newer (any current Docker Desktop, or Docker Engine with the Compose plugin; check with `docker compose version`).

1. Clone the repository. Download the two sample series from the assignment's shared Google Drive folder
   ("Sample DICOM series for the exam") and extract them into `data/` so each series is its own top-level folder:

   ```
   data/
   ├── 0x23D38C868F3ED85E20/   *.dcm
   └── 0xE13CE7B52F313D3C82/   *.dcm
   ```

   A folder holding both series fails with `Expected one series per directory, found 2`; index each series folder instead.

2. Start the stack:

   ```bash
   docker compose up --build -d
   ```

3. Open **http://localhost:8080**. On **Jobs**, click **Index** next to each folder, or upload
   [`examples/sample_batch.csv`](examples/sample_batch.csv). Each series takes up to a minute.
   [`examples/batch_with_errors.csv`](examples/batch_with_errors.csv) shows how failed rows are reported.
4. On **Viewer**, pick a series and enter a location in mm or a slice index. Change the window with the presets
   or the width/level fields (default soft tissue, 400/40). **Search** runs queries across studies. The samples
   are 2.0 and 2.5 mm thick, so *thinner than 1.5 mm* correctly finds nothing; try `2.2` mm, or description `chest`.

Stop with `docker compose down` (add `-v` to also wipe the database). Two workers run by default; scale with `docker compose up -d --scale worker=6`.

## Why PostgreSQL

Several processes write concurrently (the API queues jobs, workers save metadata and results) while researchers
query. PostgreSQL handles concurrent writers natively—unlike SQLite, which serializes writes, and DuckDB, which
restricts writes to one process. It also provides native arrays (`z_positions`, `files`), `bytea` (the sagittal
plane), trigram indexes (`pg_trgm`) for substring search, and `FOR UPDATE SKIP LOCKED` so `jobs` serves as both job
history and durable queue in a single store without dual-write gaps. The schema lives in
[`backend/schema.sql`](backend/schema.sql) and is applied automatically when the database volume is first created.

**At a million series**, PostgreSQL still works well as the metadata index. What I would change:

* Move sagittal planes (~700 KB each, ~700 GB total) to object storage (S3/MinIO), keeping only the object key in the row.
* Keep the existing `pg_trgm` GIN indexes and keyset pagination; add OpenSearch/Elasticsearch only if search expands into full-text or multi-tag faceting.
* Normalize `studies` into its own table, store extra DICOM tags in an indexed `JSONB` column, and replace init-only `schema.sql` with versioned migrations (Alembic).
* Partition or archive `jobs` by month, put PgBouncer in front of PostgreSQL, and route search traffic to a read replica.
* Export metadata snapshots to Parquet nightly for population-scale analytics with DuckDB.

## How it works

`web` (nginx) serves the React SPA and proxies `/api` to `api` (FastAPI). Submitting a directory or CSV inserts
queued rows in `jobs`. Each `worker` claims the oldest due job with `FOR UPDATE SKIP LOCKED` and runs it in a
spawned child process under a fixed deadline and fencing token (`attempt_token`). The job validates that the folder
stays inside `data/` and holds one series, sorts slices by `ImagePositionPatient` z, and commits header metadata
before checking viewer geometry and decoding pixels—so series with unsupported geometry remain searchable even when
analysis fails. When analysis succeeds, headers, slice paths, z-positions, and the `float32` HU mid-volume sagittal
plane commit atomically with job completion. Data errors fail immediately with a user-visible reason; transient I/O
or database errors retry with exponential backoff. Axial slices are windowed to PNG on demand.

The backend is split into three strict layers (shared config, types, errors, and logging live in `backend/core/`):

| Layer | Folder | Responsibility |
|---|---|---|
| API | `backend/api/` | HTTP validation, route handlers, error-to-status mapping (`main.py` entry point) |
| Logic | `backend/services/` | DICOM reading/rendering, ingestion pipeline, worker supervision, path safety |
| Data | `backend/db/` | Connection pool and all SQL (`repository.py`); one transaction per call |

Reconstruction targets single-frame `MONOCHROME2` CT in standard axial orientation with consistent dimensions,
pixel spacing, aligned origins, and uniform z-spacing (non-square pixels are scaled to physical proportions;
common sidecar docs/images, dotfiles, and pixel-less DICOM objects like `DICOMDIR` are ignored).

## API

Interactive OpenAPI docs: **http://localhost:8080/api/docs**.

| Method and path | Purpose |
|---|---|
| `GET /api/directories` | Folders in `data/`, marked `indexed` once analyzed |
| `POST /api/jobs` `{"path": "…"}` | Queue one folder (returns `400` immediately if missing or outside `data/`) |
| `POST /api/batches` | Upload a CSV of folders (optional form `batch_id`); queues one independent job per row |
| `GET /api/jobs?batch_id=&before_id=&limit=` | Job history (newest first), including stage and failure reason |
| `GET /api/series?max_slice_thickness=&description=&study_description=&per_study=&before_id=&limit=` | Query series across studies |
| `GET /api/series/{id}` | Series metadata and z-range |
| `GET /api/series/{id}/locate?z=…` or `?index=…` (`&v=`) | Closest slice to a z-location (mm) or slice index |
| `GET /api/series/{id}/axial/{index}?window=400&level=40&v=` | Windowed axial slice as PNG |
| `GET /api/series/{id}/sagittal?window=400&level=40&v=` | Windowed mid-volume sagittal view as PNG |
| `GET /api/health` | Liveness check |

* **Slice ordering & spacing:** Index `0` is the most inferior slice (lowest `ImagePositionPatient` z; filenames are never used). Out-of-range `z` clamps to the nearest end slice and flags it. Measured z-spacing is shown alongside the header tag when the tag is missing or disagrees (the PET/CT sample reports `3.27 mm` in its header while slices are `2.5 mm` apart).
* **Search & paging:** Filters combine with `AND`; `per_study=true` returns one row per `StudyInstanceUID` (newest matching series). Lists use keyset pagination (`before_id`, `limit` up to 500).
* **CSV batches:** First column is a path relative to `data/` (optional `path` header and blank lines skipped; max 1 MB / 1,000 data rows per request). Bad rows fail individually with their 1-based spreadsheet row number; passing `batch_id` makes retries idempotent.
* **Versioned views (`v`):** Passing `updated_at` as `v` lets browsers cache versioned PNGs as `immutable` and returns `409 Conflict` if the series was re-indexed, prompting the UI to reload metadata instead of mixing versions.

## Development

```bash
cd backend
uv sync                                   # Python 3.13+ and dependencies into .venv
uv run pytest                             # unit tests (no database needed)
TEST_DATABASE_URL=postgresql://postgres:pw@localhost:5432/postgres uv run pytest   # + API and queue tests (drops tables!)
uv run ruff check . && uv run ruff format --check .
uv run uvicorn main:app --reload          # API on :8000 (needs DATABASE_URL, DATA_DIR)
uv run python -m services.worker          # worker process

cd ../frontend
npm ci && npm test                        # vitest + Testing Library
npm run lint                              # oxlint (with React hooks rules)
npm run dev                               # UI on http://localhost:5173, proxies /api to :8000
```

| Variable | Default | Meaning |
|---|---|---|
| `DATA_DIR` | `./data` | Host folder with DICOM series, mounted read-only at `/data` |
| `POSTGRES_PASSWORD` | `ctviewer` | Database password on first volume creation (see [`.env.example`](.env.example)) |
| `WEB_PORT` | `8080` | Localhost port for the web UI (`127.0.0.1:${WEB_PORT}`) |

Additional runtime tunables (job timeout, retries, DB pool timeouts, CSV/image limits) are documented in [`.env.example`](.env.example) and loaded via `backend/core/config.py`.

**Troubleshooting:** On Linux, containers run as UID `10001` and need read access to `data/` (`chmod -R a+rX data`). Because `schema.sql` runs only on an empty volume, recreate the volume after schema changes with `docker compose down -v` (DICOM files in `data/` are untouched). Follow logs with `docker compose logs -f api worker`.

## AI Tools Disclosure

As permitted by the assignment, I used Claude Code (Anthropic) to accelerate implementation, tests, and documentation, and Codex (OpenAI) for code review and regression test coverage. I drove the system architecture, database/queue design, three-layer backend structure, and scope boundaries (for example, keeping direct object-storage upload in the Part 1 design rather than over-building Part 2), and verified the full stack end-to-end in Docker Compose against the provided CT series.
