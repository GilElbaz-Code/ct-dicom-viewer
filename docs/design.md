# Part 1 · System design: CT processing service

Researchers upload a CT study, request processing, and return later to view images and query metadata.
This document describes the target production service; Part 2 implements a local slice of the same architecture (summarized in the final section).

## Assumptions

* **One series per directory:** Each directory holds 200–800 DICOM files (100 MB–1 GB) belonging to a single `SeriesInstanceUID`. Multiple directories may belong to the same `StudyInstanceUID`.
* **Upstream de-identification & trust model:** Studies are anonymized before upload. Initially, tens of researchers in one trusted research group share a catalog (~thousands of series/month). Ingestion still rejects files that explicitly declare `PatientIdentityRemoved = NO` or `BurnedInAnnotation = YES`.
* **Authentication:** Production uses institutional OpenID Connect (OIDC) over HTTPS; Part 2 runs locally on `127.0.0.1` without login.
* **Two input sources:** A web server cannot read paths on a researcher's laptop. Interactive uploads transfer local directories from the browser to object storage; CSV batches (and local directory picks) reference paths under an administrator-mounted shared storage root.
* **Source immutability & durability:** Accepted source files are immutable and retained alongside PostgreSQL backups until a series is explicitly deleted.
* **Supported CT geometry:** Viewer analysis targets single-frame `MONOCHROME2` axial CT with consistent dimensions, pixel spacing, aligned in-plane origins, and approximately uniform z-spacing. Series that fail geometry checks still have their header metadata indexed for search.
* **Concrete analysis:** Processing builds a mid-volume sagittal HU plane (`float32`), while keeping the job pipeline generic enough for future segmentation or radiomics stages.

## Architecture

```mermaid
flowchart LR
    B["Researcher's<br/>browser"] -->|HTTPS| W["nginx<br/>React UI · /api proxy"]
    W <-.->|login| I["Institutional<br/>OIDC provider"]
    W -->|/api| A["FastAPI<br/>submit · search · PNGs"]

    A -->|"queue jobs · search"| P[("PostgreSQL<br/>series · jobs = the queue")]
    A -->|read slices| S[("Shared DICOM<br/>storage, read-only")]
    A -.->|"verify · read slices"| O[("Object storage<br/>browser uploads")]
    B -.->|signed uploads| O

    P <-->|"claim · save · recover"| K["Workers × N<br/>one child process per job"]
    S -->|read series| K
    O -.->|pinned versions| K

    classDef built fill:#e7f5ff,stroke:#1971c2,stroke-width:1.5px,color:#0b1f33
    classDef queue fill:#fff4e6,stroke:#e8590c,stroke-width:2px,color:#3b1d06
    classDef target fill:#f8f9fa,stroke:#868e96,stroke-dasharray:5 4,color:#495057
    class B,W,A,K,S built
    class P queue
    class I,O target
```

Solid nodes and edges are implemented in Part 2; dashed ones (OIDC login, direct browser uploads to object storage) complete the full Part 1 service.

| Component | Responsibility |
|---|---|
| React + nginx | Single public entry point: directory upload, CSV batch submission, job monitor, metadata search, and viewer. Completes OIDC login in production |
| OIDC provider | Institutional researcher authentication (target design) |
| FastAPI | Job/batch creation, upload session verification, metadata queries, and server-side PNG rendering |
| PostgreSQL | Source of truth for series metadata, precomputed sagittal planes, upload sessions, job history, and the `SKIP LOCKED` job queue |
| Workers | Poll PostgreSQL, run one spawned child process per job (outside HTTP request lifecycles), enforce deadlines, and recover expired attempts |
| Shared / object storage | Retain immutable original DICOM files for worker ingestion and on-demand axial slice rendering |

## Submission and processing flows

### 1. Interactive upload (browser → object storage)

1. The researcher selects a local folder. `POST /api/uploads` records an `upload_sessions` row with the expected file manifest (relative names, byte sizes, checksums) and returns short-lived presigned URLs bound to each file's content length.
2. The browser uploads files directly to an isolated object-storage prefix with per-file retry/resume, avoiding streaming up to 1 GB through FastAPI.
3. `POST /api/uploads/{id}/complete` verifies stored object sizes and checksums against the manifest, pins verified object version IDs (or asynchronously copies to a sealed prefix if versioning is unavailable), and inserts a queued `jobs` row in one transaction. Incomplete sessions expire after 24 hours for background cleanup.
4. Once `/complete` commits (idempotent on repeat calls), closing the browser cannot interrupt processing.

### 2. Shared directory and CSV batch

* **Single directory (`POST /api/jobs`):** Resolves a path under the configured shared data root (rejecting missing paths or symlink escapes with `400` before creating a job) and inserts one queued job.
* **CSV batch (`POST /api/batches`):** Reads a UTF-8 CSV of paths relative to the shared root (optional `path` header and blank rows skipped; bounded at 1 MB / 1,000 data rows per request so oversized files fail fast with `422`). Every data row inserts an independent queued job sharing a `batch_id` and recording its 1-based spreadsheet `csv_row` (`UNIQUE (batch_id, csv_row)` makes retries with a client `batch_id` idempotent). Path validity is checked asynchronously per job so bad rows fail individually without blocking valid rows.

Both interactive and batch submissions produce a `jobs` row pointing to an immutable source reference and run the exact same worker pipeline.

### 3. Common worker pipeline

```mermaid
sequenceDiagram
    participant API
    participant DB as PostgreSQL
    participant W as Worker
    participant J as Job process
    participant S as Source storage
    API->>DB: Commit queued job
    W->>DB: Recover attempts past their deadline
    W->>DB: Claim oldest due job (SKIP LOCKED) with deadline and attempt token
    W->>J: Spawn isolated child process
    J->>S: Read and validate DICOM headers
    J->>DB: Link job to series, save metadata if series has no analyzed version
    J->>S: Validate geometry, decode pixels, build middle sagittal plane
    Note over J,DB: Writes lock the job row and verify attempt token and deadline
    alt Analysis succeeds
        J->>DB: One transaction: upsert series (headers, files, z, plane) and mark job done
    else Analysis fails
        J->>DB: Record failed stage and reason, or requeue with exponential backoff
    end
    W->>J: Kill child process if it exceeds job timeout
```

Header indexing and pixel analysis are intentionally split:
* **Unreadable headers or multiple series in one directory** fail at the `headers` stage with nothing indexed.
* **Valid single-series headers** commit immediately on new series before geometry validation and pixel decoding, so a series with oblique slices or corrupt pixel data still appears in metadata searches while its job reports an `analysis` failure.
* **Re-indexing an already-analyzed series** keeps the existing `{headers, files, z_positions, sagittal}` version intact until the new analysis succeeds and replaces all four together, preventing viewers from pairing new slice files with an old sagittal plane.

## Data model, queries, and viewer

* **`series`:** Unique `series_uid`, `study_uid`, anonymized `patient_id`, `study_description`, `series_description`, `modality`, `pixel_spacing`, `slice_thickness`, header `spacing_between_slices`, measured `slice_spacing`, `rows`, `columns`, `source_path`, `updated_at`, plus the analyzed volume state (`z_positions`, ordered `files`, and nullable `sagittal` `bytea` with `sagittal_encoding = 'float32le'`).
* **`jobs`:** Submitted `path` (or upload session ref), `batch_id`, `csv_row`, `series_id`, `status` (`queued` | `running` | `done` | `failed`), `stage` (`queued` | `headers` | `analysis` | `complete`), `error`, `run_after`, `attempt_count`, `attempt_token`, `lease_expires_at`, and timestamps, guarded by `CHECK` constraints on terminal timestamps and active attempt leases.
* **`upload_sessions` (target):** File manifest, object prefix, pinned object versions, expiry, and resulting `job_id`.

**Cross-study queries (`GET /api/series`):** Combines `max_slice_thickness` (`slice_thickness < X`), `description` (matches study or series description), and `study_description` with `AND`. B-tree indexes cover `slice_thickness` and `study_uid`; `pg_trgm` GIN indexes support case-insensitive substring matching (`ILIKE '%…%'`). Setting `per_study=true` returns one row per `StudyInstanceUID` (its newest matching series). Both `/api/series` and `/api/jobs` use keyset pagination (`id < before_id`) so history stays fast and stable as rows grow.

**Viewer rendering (`locate`, `axial`, `sagittal`):**
* Slices are sorted strictly by `ImagePositionPatient` z ascending (`0` = most inferior), never by filename or `InstanceNumber`.
* `locate` resolves a target `z` (mm, clamping out-of-range inputs with a notice) or `index` to the nearest slice.
* Axial requests read and window a single DICOM file into Hounsfield units (`RescaleSlope`/`Intercept`); sagittal requests window the precomputed middle column (`columns // 2`, stored as `float32` HU so window/level changes only re-window 2D arrays into PNGs, default 400/40, preserving physical aspect ratio).
* Passing `v = updated_at` enables immutable browser caching and returns `409 Conflict` if a re-index superseded the series.

## Durability and failure handling

* **Atomic queueing & fencing:** Because `jobs` is in PostgreSQL, job creation and queueing commit together. Workers claim due rows (`run_after <= now()`) with `FOR UPDATE SKIP LOCKED`, assigning a fresh `attempt_token` and fixed `lease_expires_at`. Every result or failure write re-verifies both under a `FOR UPDATE` row lock so a slow or zombie attempt can never overwrite a newer attempt.
* **Process isolation & timeouts:** Each job runs in a `spawn`ed child process. If a decoder hangs or exceeds `JOB_TIMEOUT_SECONDS` (default 30 min), the supervisor kills the process, reclaiming all memory, and settles the expired attempt.
* **Retries vs. permanent errors:** Data validation errors, missing directories, and unsupported geometry fail immediately (`retryable = false`). Transient database/storage errors, nonzero child exits, and expired leases (including a crashed worker recovered by another worker) retry with exponential backoff (`30 s`, `60 s`, up to `MAX_ATTEMPTS = 3`) before recording `Gave up after 3 attempts: …`.
* **Safe, actionable error messages:** Domain errors report clear causes (e.g., `Directory not found: …`, `Expected one series per directory, found 2`, `<file>: cannot decode the pixel data`). Unexpected exceptions log full tracebacks with the `job_id` internally while showing `Unexpected error while <stage>; see the worker log for job N` in the UI so internal paths and header fragments are not leaked.

## Choices and trade-offs

| Choice | Rationale and trade-off |
|---|---|
| **PostgreSQL** over SQLite / DuckDB | Handles concurrent API + multi-worker writes alongside search queries, with arrays, `bytea`, and `pg_trgm`. Heavier than embedded files, so Compose runs a dedicated DB container. |
| **PostgreSQL `SKIP LOCKED` queue** over Redis/RQ | Eliminates dual-write failure modes between DB commit and broker publish; job completion and series upsert share one transaction. Trade-off: custom claim/recovery SQL (~40 lines) and 2 s idle polling; lost workers wait until lease expiry for recovery. |
| **Presigned object uploads + shared paths** | Keeps 1 GB uploads off API memory/threads while avoiding copies for data already on institutional storage. Requires maintaining two storage readers and operational retention on shared mounts. |
| **Commit metadata before pixel analysis** | Series with unsupported geometry remain discoverable via metadata search. UI and API must explicitly represent `analysis_available = false`. |
| **Single latest version on `series`** | Keeps `files`, `z_positions`, and `sagittal` consistent in one row (`last commit wins`). Adding multiple analysis types later will introduce a child `series_analyses` table. |
| **Precomputed `float32` HU sagittal plane** | Reads all 200–800 slices once during background ingestion so interactive viewing and window/level changes are fast, trading ~700 KB of storage per series. |
| **Planes in `bytea` now, object storage at scale** | Commits plane and metadata atomically for thousands of series without a second store; at 1M series (~700 GB), planes move to S3/MinIO keys (see [README](../README.md#why-postgresql)). |
| **Server-rendered PNGs** | Works in any browser without downloading 100 MB–1 GB volumes to the client, at the cost of lightweight HTTP round-trips when scrubbing slices or changing window/level. |

Workers scale horizontally (`--scale worker=N`) independently of the API. Streaming one slice at a time while building the sagittal plane bounds per-worker memory to header summaries, one decoded frame, and the 2D output array.

## Security and operations

In production, nginx terminates TLS and completes institutional OIDC login, forwarding identity headers only across the internal network; multi-group deployments add row-level authorization on studies, jobs, and upload sessions. Presigned URLs scope uploads to one session and content length, `/complete` pins verified object versions, and shared paths resolve symlinks and re-verify containment inside the read-only data root on every file open. Containers run as non-root (`uid 10001`), and secrets come from a secret manager.

Logs and database/storage backups are treated as protected research data with tested restore drills. Production monitoring tracks API rate/latency/5xx, queue depth, oldest due job age, expired leases, and failure rates by stage, pairing `/api/health` liveness with a DB-backed readiness probe (see [`docs/devops.md`](devops.md)).

## Part 2 implementation boundary

| Capability | Implemented in Part 2 | Target-only (Part 1 design) |
|---|---|---|
| **Interactive & batch input** | Pick mounted folders under `data/` (`POST /api/jobs`) or upload CSV batches (`POST /api/batches`) with per-row jobs and idempotent `batch_id` | — |
| **Browser directory upload** | — | Presigned upload sessions, manifest checksum verification, object version pinning, 24h expiry |
| **Metadata catalog & search** | PostgreSQL `series` index with thickness, study/series `pg_trgm` filters, `per_study` mode, and keyset paging | Separate `studies` table and `JSONB` extra tags at 1M-series scale |
| **Two-stage pipeline & queue** | `SKIP LOCKED` claims, spawned child per job, deadline kill, fencing tokens, exponential retries, metadata saved before pixel analysis | — |
| **Viewer** | `ImagePositionPatient` z sorting, mm/index locate, server-rendered axial & mid-volume sagittal PNGs, slice marker, 10 metadata fields, 400/40 + custom windowing, `v` conflict check | Multi-planar / oblique resampling |
| **Auth & operations** | Non-root containers, read-only `/data` mount, `/api/health`, `pg_isready`, `.env` configuration | Institutional OIDC, TLS, DB readiness endpoint, centralized metrics/alerting |

Every target-only item layers onto the existing schema, API routes, and worker loop without changing the core architecture.
