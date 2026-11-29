# CT DICOM Viewer

Home assignment for the Python Backend Engineer position, Samueli Integrative Cancer Pioneering Institute.

Index CT DICOM series (one folder at a time or a CSV batch), follow the jobs, query the metadata across studies,
and view any series as an axial slice at a chosen location next to a sagittal view with that location marked.

| Part | Where |
|---|---|
| 1. System design | [`docs/design.md`](docs/design.md) |
| 2. Implementation | [`backend/`](backend) (FastAPI, worker, `schema.sql`), [`frontend/`](frontend) (React + Mantine), [`docker-compose.yml`](docker-compose.yml) |
| 3. Docker and DevOps | [`docs/devops.md`](docs/devops.md) |

![Viewer: axial slice, sagittal view with the slice marked, series details](docs/images/viewer.png)

## Run it from scratch

Needs only Docker with Compose 2.24 or newer (any current Docker Desktop, or Docker Engine with the Compose plugin).
Check with `docker compose version`: older versions cannot read the optional `.env` entry in `docker-compose.yml`.

1. Clone the repository. Download the two sample series (the assignment's shared Google Drive folder,
   "Sample DICOM series for the exam") and extract them into `data/` so that each series is its own top-level
   folder:

   ```
   data/
   ├── 0x23D38C868F3ED85E20/   *.dcm
   └── 0xE13CE7B52F313D3C82/   *.dcm
   ```

   A folder holding both series fails with "Expected one series per directory, found 2"; index each series
   folder instead.

2. Start everything:

   ```bash
   docker compose up --build -d
   ```

3. Open **http://localhost:8080**. On **Jobs**, click **Index** next to each folder, or upload
   [`examples/sample_batch.csv`](examples/sample_batch.csv). Each series takes a few seconds.
   [`examples/batch_with_errors.csv`](examples/batch_with_errors.csv) shows how failed rows are reported.
4. On **Viewer**, pick a series and enter a location in mm or a slice index. Change the window with the presets
   or the width/level fields (default soft tissue, 400/40). **Search** runs queries across studies. The samples
   are 2.0 and 2.5 mm thick, so *thinner than 1.5 mm* correctly finds nothing; try 2.2 mm, or the description
   `chest` (a case-insensitive match on the study or series description).

Stop with `docker compose down`. Add `-v` to also delete the database.
Two workers run by default; more process more series at once: `docker compose up -d --scale worker=6`.

## Why PostgreSQL

Several processes write at the same time (the API creates jobs, every worker saves results), while researchers
query. PostgreSQL handles concurrent writers natively; SQLite serializes all writes and DuckDB allows one writing
process. It also gives arrays (slice positions), `bytea` (the analysis output) and transactions that save a
series and mark its job done together. It is also the job queue (`FOR UPDATE SKIP LOCKED`), so a job and its
place in the queue commit together and no second store is needed. The schema is
[`backend/schema.sql`](backend/schema.sql), loaded by Postgres when its volume is first created.

**At a million series**, PostgreSQL remains a reasonable metadata index, but stored planes and file arrays
make storage and query measurements essential. What I would change:

* Move the sagittal planes (float32 HU, ~700 KB each, ~700 GB in total) out of the database into object storage (S3/MinIO),
  keeping only the key in the row.
* "Description contains" searches already use `pg_trgm` GIN indexes, and the lists are paged by id (keyset), so
  deep pages avoid scanning and discarding an increasing OFFSET. Filter selectivity still affects latency.
  Elasticsearch/OpenSearch only if search
  grows into free text or facets over many header fields.
* Split studies into their own table and keep extra header fields in an indexed JSONB column, so new query fields
  need no schema change. Today a schema change needs a fresh database volume; at that scale it needs versioned
  migrations (for example Alembic).
* Partition or archive the `jobs` table by month; put PgBouncer in front and a read replica behind the search page.
* For population-level analytics, export to Parquet nightly and query it with DuckDB.

## How it works

`web` (nginx) serves the React app and forwards `/api` to `api` (FastAPI). Submitting a folder, or each row of a
CSV, inserts a queued row in `jobs`. That table is also the queue: a `worker` claims the oldest due job with
`FOR UPDATE SKIP LOCKED` and starts a child process with a fixed deadline. The child reads the DICOM
headers, checks the folder holds one series, and sorts the slices by position. It commits the header metadata
before validating viewer geometry and reading pixels to build the sagittal plane
(the "analysis"). A successful analysis saves the headers, the slice file list and the sagittal plane as one
version, together with the job's status. If analysis fails, a new series stays searchable and the viewer shows
that analysis is unavailable. A series that was already analyzed keeps its previous version whole until a
re-analysis succeeds, so a failed or concurrent re-index never pairs new slice files with an old plane. A
problem with the data fails the job at once, with the reason: documents, pictures and dotfiles next to the
slices are skipped, but any other unreadable file, or an image missing its position tags, fails the series and
is named. The worker kills a child that runs past its deadline and records a timeout. Transient I/O failures
and interrupted attempts get up to two retries by default. If the entire worker disappears, another worker can
recover its job once the original deadline passes (up to 30 minutes by default, plus retry backoff and pickup).
Each result write checks the attempt token in the same transaction. The viewer reads one DICOM
file per axial image and windows it into a PNG on the server.

The backend has three layers, and each only calls the one below it:

| Layer | Folder | Rule |
|---|---|---|
| API | `backend/api/` | HTTP only: validate input, call one service, return a model or a PNG |
| Logic | `backend/services/` | What the app does; no FastAPI, no SQL |
| Data | `backend/db/` | Every SQL statement; each function is one transaction |

`backend/main.py` is the FastAPI entry point. Shared settings, errors, data types, and logging live in `backend/core/`.

### Code reading order

| File | What it does |
|---|---|
| `backend/schema.sql` | `series` stores metadata, slice positions and analysis. `jobs` stores the queue, attempt deadlines and status. |
| `backend/services/dicom.py` | Read and validate a folder's headers; HU conversion; sagittal; window/level to PNG |
| `backend/services/ingest.py` | The background job, given its claim: path check → headers → sagittal → save |
| `backend/services/jobs.py` | Submit folders or a CSV: each becomes a queued job |
| `backend/services/worker.py` | Supervise one process per attempt and stop it at its deadline |
| `backend/services/storage.py` | List and open series files, rechecking that each stays inside the data directory |
| `backend/db/repository.py` | All SQL |
| `backend/services/viewer.py` | Closest slice to a location; axial and sagittal PNGs |
| `backend/api/*.py`, `backend/main.py` | Routes, response models, error → HTTP status (`api/errors.py`) |
| `docker-compose.yml` | db, api, worker, web |
| `frontend/src/api.ts` | Typed calls to the API |
| `frontend/src/pages/Viewer.tsx`, `Jobs.tsx`, `Search.tsx` | The three screens |

## API

Interactive documentation: **http://localhost:8080/api/docs**.

| Method and path | Purpose |
|---|---|
| `GET /api/directories` | Folders in the data directory, each marked `indexed` once its series is analyzed |
| `POST /api/jobs` `{"path": "…"}` | Index one folder; a folder outside `data/` or not found gets 400 and no job |
| `POST /api/batches` (CSV upload, optional form field `batch_id`) | Index every folder listed in a CSV; one job per row |
| `GET /api/jobs?batch_id=&before_id=&limit=` | Jobs, newest first, with the reason for each failure |
| `GET /api/series?max_slice_thickness=1.5&description=chest&study_description=&per_study=&before_id=&limit=` | Query across studies, newest first |
| `GET /api/series/{id}` | Series metadata |
| `GET /api/series/{id}/locate?z=…` or `?index=…`, optional `&v=` | Closest slice to a location in mm, or the slice at an index |
| `GET /api/series/{id}/axial/{index}?window=400&level=40&v=` | Axial slice as PNG |
| `GET /api/series/{id}/sagittal?window=400&level=40&v=` | Mid-volume sagittal as PNG |
| `GET /api/health` | Liveness |

Slice index 0 is the most inferior slice (lowest z). Slices are always ordered by `ImagePositionPatient` z,
never by file name. A location outside the scan shows the nearest slice and says so. *Spacing between slices*
adds the spacing measured from the positions when the header tag is missing or disagrees. Many series leave the tag out, and the
PET/CT sample writes 3.27 mm while its slices are 2.5 mm apart.

**Busy server:** a request that waits more than `POOL_WAIT_SECONDS` (default 5) for a database connection gets
**503** with `Retry-After: 2` instead of hanging.

**Paging:** both lists return `limit` rows (default 100, at most 500). A shorter page is the last one; otherwise
pass the last row's `id` as `before_id` for the next page. The UI's *Load older* buttons do this.

**Search:** filters combine with AND. `description` matches the study or the series description,
`study_description` the study description only (both case-insensitive substrings). `per_study=true` returns one
row per study, its newest matching series; the UI's *One row per study* box sends it with `study_description`.

**CSV format:** one folder per row in the first column, relative to `data/`; a first row reading `path` is
skipped. A CSV may hold at most 1 MB and 1,000 data rows (blank rows and the header are not counted). A longer
one is rejected whole with a 422 before any job is created; split it into several files. The limit is per
request: it bounds one transaction and response, not the total number of jobs that many requests can queue.
Rows are checked by their jobs, so a bad row fails alone. Each job's `csv_row` is its row number as a spreadsheet
shows it (1-based, header and blank rows counted). A client may send its own `batch_id` (a UUID); sending the same
CSV again with it returns the jobs already created instead of creating them twice. The UI picks one per file.

**Versions (`v`):** `locate`, `axial` and `sagittal` take an optional `v`, the series' `updated_at` as read from
`GET /api/series/{id}`. Indexing a series again changes `updated_at`. A request whose `v` is no longer the
current version gets **409 Conflict** (`Cache-Control: no-store`) instead of data from the newer version, so a
viewer never pairs an old slice list with a new image. The version is compared in the same query that reads the
data. Without `v` the current version is served. The UI sends `v` with every request, and on a 409 it reloads
the series metadata and redraws the viewer for the new version. An image URL with `v` therefore always shows the
same image, so browsers may keep it (`immutable`, one year). Without `v`, images are cached for five minutes.

**Image limits:** a slice may have at most 2048 × 2048 pixels (env `MAX_FRAME_PIXELS`) and 4096 per side, checked from the header before
any pixels are decoded. Both views preserve physical proportions and scale down to fit `MAX_RENDER_SIDE`.
The worker checks both PNG sizes before marking analysis complete. The job records a reason if either
view would have a side smaller than one pixel. Both sample series are 512 × 512, and their sagittal views are 512 × 830 and 512 × 878.

## Development

```bash
cd backend
uv sync                                   # Python 3.13+ and dependencies into .venv
uv run pytest                             # unit tests
TEST_DATABASE_URL=postgresql://postgres:pw@localhost:5432/postgres uv run pytest   # + API and queue tests (drops tables!)
uv run ruff check . && uv run ruff format --check .
uv run uvicorn main:app --reload          # API on :8000 (needs DATABASE_URL, DATA_DIR)
uv run python -m services.worker          # worker: without it jobs stay queued

cd ../frontend
npm ci && npm test                        # slice-location and page regressions (vitest, jsdom)
npm run lint                              # oxlint, with the React hooks rules as errors
npm run dev                               # UI on http://localhost:5173, forwards /api to :8000
```

| Variable | Default | Meaning |
|---|---|---|
| `DATA_DIR` | `./data` | Host folder with the DICOM series, mounted read-only at `/data` |
| `POSTGRES_PASSWORD` | `ctviewer` | Set it in `.env` before the first start (see `.env.example`) |
| `WEB_PORT` | `8080` | Port of the web app, bound to localhost (the app has no login) |

The backend's limits and timeouts (job deadline, retries, pool size, CSV and image limits, …) are environment
variables too, read by `backend/core/config.py`. `.env.example` lists each one with its default; set them in `.env`.

**Troubleshooting.** On Linux the containers run as uid 10001 and need read access to the data
(`chmod -R a+rX data`). `schema.sql` runs only on an empty database volume, and there are no migrations: after
it changes, recreate the volume with `docker compose down -v`. This deletes every indexed series and the job
history (not your DICOM files); index the folders again afterwards.
Logs: `docker compose logs -f api worker`.


### Backend conventions and supported data

Use explicit keyword arguments for application function calls, such as `get_series(series_id=series_id)`.
Keep positional arguments where Python or a third-party API requires them.
Services use typed records, the HTTP layer uses Pydantic response models, and SQL stays in the repository.
Ruff checks imports, common errors and application function annotations; `ruff format` maintains formatting.
Database and storage I/O failures are retried from PostgreSQL attempt counts; data problems fail the job at once with a readable error.
The API closes its database pool on shutdown.

The current reconstruction supports single-frame MONOCHROME2 CT in standard axial orientation, matching image
sizes and pixel spacing, aligned in-plane origins, and approximately uniform z spacing. It rejects unsupported
geometry with a reason rather than displaying a distorted sagittal reconstruction. Metadata remains searchable.
Non-square pixels are drawn to scale in both views.

Limits to know: indexed files are treated as immutable. The axial view reads them when it is shown, so if files
are replaced in place, re-index the folder (DICOM gives changed instances new UIDs, so this is rare). The sagittal
view is the middle column only, and one analyzed version is kept per series (the last success to commit). Besides DICOM,
a series folder may hold only documents and pictures (`.txt`, `.md`, `.pdf`, `.csv`, `.json`, `.xml`, `.html`,
`.htm`, `.jpg`, `.jpeg`, `.png`, `.gif`, `.bmp`, `.log`) and dotfiles such as `.DS_Store`; DICOM objects
without pixels, such as a DICOMDIR or a report, are skipped too. Any other file that cannot be read fails the
series, because DICOM slices often have no extension and a truncated one must not shorten the volume silently.
See `docs/design.md` for which parts of the full-service design are implemented.

## How AI was used

I used Claude Code (Anthropic) for planning and implementation, and Codex (OpenAI) for review,
fixes, regression tests and verification, as the brief allows.

* **Planning:** I worked out the design with it: the Part 1 architecture, the database choice and how Part 2 would
  implement a slice of that design.
* **Implementation:** It wrote most of the code, tests, Dockerfiles and docs from that plan.
* **My direction:** I set the structure and the standards: a three-layer backend (`api/` for HTTP, `services/`
  for the logic, `db/` for all SQL), typed records and Pydantic models at the boundaries, keyword arguments, and
  Ruff for linting and formatting. I also made the scope calls. For example, I removed a working MinIO browser
  upload after checking it against the brief, because Part 2 does not ask for it. It stays in the Part 1 design.
* **Checking:** The backend tests use a disposable PostgreSQL instance. The API tests run jobs in the test
  process, and the queue tests check claiming, retries and recovery against the real database.
  A fresh Compose environment indexed both samples from `examples/sample_batch.csv`, reported the failed rows
  of `examples/batch_with_errors.csv` with their reasons, answered the thickness query and served both image views.
  A headless Edge check switched between millimetres and index at a midpoint and changed the window preset.
