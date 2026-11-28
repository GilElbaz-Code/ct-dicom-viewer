# Part 1 · System design: CT processing service

Researchers upload a CT study, request processing, and return later to view images and query metadata.
This document describes the full service. Part 2 implements a slice of it; the last section lists which parts.

## Assumptions

* Each directory contains exactly one series: 200–800 DICOM files totaling 100 MB–1 GB. Several directories
  may share a StudyInstanceUID.
* Data is anonymized upstream and used for research; the service checks only what files declare about it (see
  *Security and operations*). Initially, tens of researchers in one trusted research group share a catalog, with
  thousands of series submitted per month.
* The full service uses institutional OpenID Connect login and HTTPS. Part 2 runs locally without login.
* CSV paths refer to an administrator-configured shared data root readable by the service. A remote server
  cannot read arbitrary paths on a researcher's laptop; upload those directories or copy them to shared storage.
* Accepted sources are immutable and retained with their series until explicitly deleted. Shared-storage
  administrators must preserve indexed files. PostgreSQL and source storage use persistent storage and backups.
* The initial viewer targets conventional, consistently oriented axial, single-frame CT with matching dimensions
  and approximately uniform spacing. Arbitrary oblique reconstruction and enhanced multi-frame CT are outside
  this implementation slice. Readable metadata can still be indexed when viewer analysis is unsupported.
* The concrete analysis generates a sagittal plane through the middle of the volume. Other analysis tasks can
  later use the same submission and job lifecycle.

## Architecture

```mermaid
flowchart LR
    B[Browser] -->|HTTPS| W[nginx and React]
    W <-->|OIDC login| I[Institutional OIDC provider]
    W -->|API requests with identity headers| A[FastAPI]
    B -->|Signed file uploads| O[(Object storage)]
    A -->|Verify manifest, pin object versions| O
    A -->|Commit queued jobs, upload sessions| P[(PostgreSQL)]
    A -->|Search, series versions, job history| P
    K[Workers] <-->|Claim due jobs, leases, series versions, status, recover leases, expire uploads| P
    K -->|Read pinned upload versions, delete expired upload objects| O
    K -->|Read CSV directory| S[(Shared DICOM storage)]
    A -->|Read axial slice| O
    A -->|Read axial slice| S
```

| Component | Responsibility |
|---|---|
| React and nginx | Directory upload, CSV submission, job history, search and viewer; one public entry point. nginx completes the OIDC login and forwards identity headers |
| Institutional OIDC provider | Researcher login (target design) |
| FastAPI | Submissions, upload verification, metadata/status queries and image rendering |
| PostgreSQL | Durable metadata, analyzed series versions, job history, upload sessions and processing leases. The `jobs` table is also the queue |
| Workers | Claim due jobs from PostgreSQL and run each in a process of its own, outside HTTP requests: read headers and pixels, build the sagittal plane. Every worker also recovers expired leases; in the target design it also expires incomplete upload sessions and deletes their objects |
| Object/shared storage | Retain original DICOM files for workers and image endpoints |

## Submission and processing flows

### Interactive upload

1. The researcher selects a local directory. `POST /api/uploads` creates a durable upload session containing an
   expected file manifest (relative names, sizes and checksums), and returns short-lived signed upload URLs, each
   bound to its file's declared content length.
2. The browser uploads directly to an isolated object-storage prefix. Persisted per-file completion and multipart
   state support retries. Returning to an incomplete upload may require reselecting the local directory.
3. The researcher requests processing through `POST /api/uploads/{id}/complete`. The API checks every manifest
   entry against the size and checksum the store recorded and pins the verified object versions in the session;
   workers read only those versions. Nothing is copied inside the request. Where the store has no versioning,
   sealing copies the files into a worker-only prefix as an asynchronous stage before the job is queued. Partial
   uploads never enter processing. Incomplete sessions expire after 24 hours; a worker deletes their
   unreferenced objects.
4. Completion (in the sealing fallback, the end of sealing) creates a queued job in one transaction.
   Repeated completion returns the same job. Acceptance is acknowledged only after commit. Closing the browser after acceptance cannot cancel processing.

### Shared directory and CSV

`POST /api/jobs` accepts a directory under the shared data root and resolves it before creating anything: a
missing directory or one outside the root gets 400 and no job. The Part 2 UI lists these directories.
`POST /api/batches` accepts a UTF-8 CSV: the first column is a path, an optional `path` header is skipped, and blank
rows are ignored. A CSV holds at most 1,000 data rows (header and blank rows not counted); a longer one is
rejected whole while it is read, before anything is written. That limit bounds one request, not the total queue.
Each nonblank data row creates an independent queued job, sharing a `batch_id` and storing its CSV row:
the 1-based row number a spreadsheet shows, header and blank rows counted (a quoted multi-line field is one row).
Rows are not checked at submission, so an invalid directory fails its own job while other rows continue. The
client may send its own `batch_id`; with `UNIQUE (batch_id, csv_row)`, resending the same CSV returns the
existing jobs and queues only rows not inserted before.

Relative paths resolve under the configured root; absolute paths must also resolve inside it. Paths on another
machine are not upload instructions. Both routes resolve to a source reference (shared directory or pinned object
versions) and invoke the same pipeline.

### Common pipeline

```mermaid
sequenceDiagram
    participant API
    participant DB as PostgreSQL
    participant W as Worker
    participant J as Job process
    participant S as Source storage
    API->>DB: Commit queued job
    W->>DB: Requeue or fail jobs whose lease expired
    W->>DB: Claim the oldest due job (SKIP LOCKED): lease and new attempt token
    W->>J: Start a process for this job
    J->>S: Read DICOM headers
    J->>DB: Link job to series, store metadata if the series has no analyzed version
    J->>S: Read pixels and build middle sagittal plane
    Note over J,DB: A heartbeat renews the lease while the job runs, and stops the job if another attempt took over
    alt Analysis succeeds
        J->>DB: One transaction: replace series version (headers, files, z, plane) and mark job done
    else Analysis fails
        J->>DB: Using the attempt token: record the failed stage and reason, or requeue with a backoff
    end
    W->>J: Kill the process if it outlives the job timeout
    Note over J,DB: Metadata stays searchable and an analyzed version stays whole
```

Header extraction and viewer geometry validation are separate steps. The worker saves the metadata as soon as it
knows the folder holds a single series, before decoding any pixels, because a series with odd geometry is still
worth finding in a search. Missing optional tags are stored as null. Unreadable headers or mixed series are an
ingestion failure, since there is no reliable metadata to save. Unsupported geometry or corrupt pixels are an
analysis failure, and the series stays searchable.

## Data model and interfaces

* `series`: unique SeriesInstanceUID, StudyInstanceUID, anonymized patient ID, study and series descriptions,
  modality, pixel spacing, slice thickness, header spacing between slices, measured spacing, slice count, rows
  and columns, and its one analyzed version: ordered z positions, slice file references relative to the storage
  root, and the sagittal plane with its encoding. A series can exist without a plane (metadata only).
* `jobs`: source reference, batch ID, CSV row number (unique per batch), series link, status (`queued`, `running`,
  `done`, `failed`), when a queued job may run (`run_after`: queue order and retry backoff), stage (`queued`, `headers`, `analysis`, `complete`), attempt count, error reason, timestamps,
  lease expiry and attempt token. CHECK constraints keep `finished_at` set exactly for done or failed jobs, and the
  attempt token and lease set exactly while a job runs.
* `upload_sessions`: manifest, object prefix, pinned object versions, progress, expiry and accepted job link.

Headers commit before analysis only while the series has no plane. A successful analysis replaces headers, slice
files, z positions and plane, and marks its job done, in one transaction, so a job is never done without its
output. When several analyses of one series succeed, the last to commit wins; a failed analysis leaves an analyzed
version untouched. Jobs link to their series. Because accepted sources are immutable, re-analyzing the same source
reproduces its result, so a copy per job would add storage, not information. Two sources can still carry one
SeriesInstanceUID with different files (a copy at another path, a subset). Per-job result rows next to a shared,
upserted `series.files`/`z_positions` would then be unsafe: an axial image read from one submission's file set
could be shown beside a sagittal plane built from another's, and the `v = updated_at` check would not notice,
because both belong to the same series row version.

Study fields initially live on the series row. One series per directory does not imply one series per study.
`GET /api/series` filters by `max_slice_thickness` (`slice_thickness < 1.5`, excluding unknown values),
`description` (study or series description) and `study_description` (study description only), combined with AND;
`per_study=true` returns one row per StudyInstanceUID, its newest matching series. Thickness, study UID and both
descriptions (trigram) are indexed, and the catalog and job history are paged so old entries remain reachable.

The full service keeps the Part 2 API: `POST /api/jobs`, `POST /api/batches`, `GET /api/jobs`, `GET /api/series`,
`GET /api/series/{id}`, and the series `/locate`, `/axial/{index}` and `/sagittal` endpoints. Upload sessions are
the only new resource; study-level search is a mode of `GET /api/series`. Series responses expose analysis
availability; image endpoints read the series' current version or report that analysis is unavailable. The browser
polls pending work and reloads durable history on return.

## Part 2 viewer behavior

* Slices are sorted by ImagePositionPatient z, never by file name, because file names and InstanceNumber are not
  guaranteed to follow anatomy. Index 0 is the lowest z.
* The user gives either z in millimetres or a zero-based index. The nearest z wins, and a tie picks the lower
  index. A z outside the scan shows the nearest end slice and says so; an invalid index is rejected.
* The axial slice is decoded and converted to Hounsfield units (the modality transform) before windowing. The
  sagittal plane is the middle column (`columns // 2`) of every slice, which is exact under the geometry
  assumptions above.
* Superior slices are at the top of the sagittal image, and a horizontal line through the selected slice's row
  marks it, labelled with the actual z. Proportions follow the physical spacing. Irregular geometry would need
  resampling, so it is rejected with a reason instead of being drawn distorted.
* The metadata table shows all ten required entries: patient ID, study description, series description,
  modality, pixel spacing, slice thickness, spacing between slices, number of slices, rows and columns. Spacing
  measured from the positions is shown next to the header value when the tag is missing or disagrees.
* The window defaults to width 400 and level 40, the width must be positive, and a change applies to both views.
  The analysis stores Hounsfield values as float32 (`sagittal_encoding = float32le`), keeping fractional values
  from RescaleSlope/Intercept as the axial view does, not a windowed image, so changing the window only
  re-renders PNGs.
* Location and image requests name the metadata version they were built from (`v` = `updated_at`). After a
  re-index, a stale request gets 409 and the viewer reloads the series instead of mixing versions.
* Each decoded slice is limited to 2048 × 2048 pixels in total. Before analysis completes, the worker checks
  both render sizes. Large views are scaled proportionally to fit within 4096 pixels per side. An aspect ratio
  that would leave a side smaller than one pixel fails analysis with a reason.

Part 2 validates standard axial orientation, matching dimensions and pixel spacing, aligned in-plane origins, and
approximately uniform z spacing before analysis. It does not perform general DICOM reconstruction or resample
irregular positions.

## Durability and failures

PostgreSQL is the source of truth and also the queue, so an accepted job cannot be lost between two systems:

* **Queue:** the transaction that creates a job also queues it. A worker claims the oldest due job with one
  `UPDATE … WHERE id = (SELECT … FOR UPDATE SKIP LOCKED LIMIT 1)`: a row another worker is claiming is skipped,
  not waited for, so no job is claimed twice and workers never block each other. An idle worker looks again every
  `POLL_SECONDS` (2 s). With no second system, there is nothing to re-publish and no outbox to keep in step.
* **Exclusive execution:** atomically acquire a renewable lease with a new attempt token. A running job cannot
  be claimed again. Every series and status write locks the job and checks the token and a
  live lease; stale workers cannot commit. The heartbeat retries a failed renewal (for example a pool timeout)
  only while the next try can still finish before the lease expires; when renewal is refused or can no longer beat
  expiry, the attempt stops at its next check. Lease expiry can briefly overlap physical execution, but only the
  current attempt may publish changes.
* **Retries:** permanent input errors fail immediately. Transient database errors, storage `OSError`s (other than
  missing, forbidden or wrong-type paths) and interrupted attempts retry with exponential backoff, up to three
  processing attempts, with a 30-minute deadline per attempt; the last error is then prefixed "Gave up after 3
  attempts". A retry waits by moving the job's `run_after` later. The cooperative deadline check stops processing
  at `DEADLINE_SHARE` (95 %) of that deadline and records a terminal timeout failure. If a blocked decoder prevents
  that check, the worker kills the job's process at the deadline, and lease recovery treats the attempt as
  interrupted and may retry it within the same attempt budget. Attempt counts and backoff live only in PostgreSQL.
* **Worker interruption:** before each claim, a worker requeues jobs whose lease expired, or fails them after the
  attempt budget, so the other workers recover a dead worker's job. Only a queued job can be claimed, so a
  completed job never runs again. Separate submissions for the same immutable series may run independently; each
  successful analysis writes a complete version and the last to commit wins.
* **Database outage during failure reporting:** callbacks cannot persist while PostgreSQL is unavailable. Once it
  returns, recovery finds expired leases and retries or records an interruption failure. Preserve a specific
  cause if available; otherwise state that the worker stopped and the original cause was not recorded.
* **Visible errors:** the job stores the failed stage and a readable reason, such as `Directory not found: x`,
  `Expected one series per directory, found 2`, or `<file>: cannot decode the pixel data (…)`. Data errors name
  the submitted path or a file's base name, not a resolved path. Any other exception is shown as `Unexpected
  error while <stage>; see the worker log for job N`; its stack trace goes only to the worker log, tagged with
  the job ID, because it can contain paths and header values. A missing slice file gets a 404 without its path,
  which is logged. Terminal outcomes remain visible after browser closure and service restart.

## Choices and trade-offs

| Choice | Rationale and cost |
|---|---|
| PostgreSQL | API and workers write concurrently while researchers query. Transactions, indexes, arrays and binary values fit the workload. SQLite simplifies local deployment but serializes writes; DuckDB suits analytics better than this multi-process transactional service. |
| PostgreSQL as the job queue | A job, its status and its place in the queue are one row, written by the transaction that accepts it, so no job is lost between two systems and nothing needs re-publishing. Workers claim with `FOR UPDATE SKIP LOCKED`; leases with attempt tokens, attempt counts, backoff and recovery are columns of the same row. Each job runs in a process of its own, so the worker can kill a decoder stuck in C code at the deadline. The cost is polling (one indexed query per idle worker every 2 s) and queue load on the main database, both negligible at thousands of jobs a month. An external broker (Redis with RQ, or RabbitMQ) would add a second store that must be kept in step with the database through a transactional outbox and a relay, and its acknowledgements would still not stop a stale attempt from writing. A broker pays off with fan-out to several consuming services or throughput far beyond this workload. |
| Direct uploads plus shared paths | Uploads support laptop directories without routing up to 1 GB through the API. Shared paths avoid copying existing institutional data. Two source adapters are needed, and shared-file retention is an operational dependency. |
| Metadata commit before analysis | Failed analysis remains searchable and retryable. Schema and UI must represent metadata without images. |
| One analyzed version per series | Every image request reads one consistent set of files, positions and plane. Earlier outputs are not kept; a second analysis type or algorithm version would add a result table keyed by series and analysis version, carrying its own file list. |
| Precompute sagittal values | Reads the series once per job and makes viewing cheaper, at the cost of stored output and initial processing time. |
| Planes in PostgreSQL `bytea` | Plane, series version and job completion commit atomically. At scale planes move to object storage: each version gets a new object key, swapped in the same transaction, with cleanup of unreferenced objects. |
| Server-rendered PNG | Avoids sending the entire volume to the browser. Window changes require requests and server work; latency must be measured. |

Workers scale independently of the API, and each runs one job at a time, which bounds disk bandwidth and memory
per worker. The sagittal algorithm retains headers, one decoded slice and the output plane rather than the entire
volume; actual memory depends on image dimensions and decoder buffers. API replicas share persistent storage and
PostgreSQL.

At a million series, planes would move to object storage (substring searches already have trigram indexes), and
job history would be archived or partitioned (pagination is already keyset). Studies would get their own table,
which also lets per-study pages use a keyset instead of re-running `DISTINCT ON` over all matches. The schema is
created from `backend/schema.sql` on a fresh database volume, so a schema change today needs a fresh volume; at
that scale it would need versioned migrations. Replicas or a search service would come only after measurements
show the need. The [README](../README.md#why-postgresql) contains the database rationale and scaling discussion
required by Part 2.

## Security and operations

The full service uses institutional OIDC login at nginx, and FastAPI accepts identity headers only from that
trusted proxy. The initial group shares access; separate groups would require authorization on metadata, jobs,
sources and series. Signed URLs are scoped to one upload session and bind each file's declared content length.
Completion pins the verified object versions and workers read only those, so an overwrite after verification
cannot change the accepted source. Manifest paths are validated, and file counts and total bytes are bounded.

De-identification is an upstream responsibility. The service stores only a fixed set of header fields, and
ingestion rejects a file that explicitly declares PatientIdentityRemoved = NO or BurnedInAnnotation = YES; absent
tags are accepted, and private tags, dates and burned-in text are not otherwise verified.

Shared paths are resolved, symlinks included, and must stay inside the data root, which is mounted read-only.
An unreadable subtree fails the scan. The worker and the viewer check each file whenever they open headers or pixels.
In production, containers would run as non-root, secrets would come from a secret manager, and traffic would use
TLS. Application logs should avoid patient metadata and pixels; exception traces can still contain paths or
header values, so access and retention must be restricted. Logs and backups are protected as research data.
Restores of both PostgreSQL and the source files are tested, since a backup that was never restored is not known
to work.

Monitoring covers API errors and latency, the oldest due queued job, expired leases, failures by stage, worker
availability and storage capacity, with an alert when no worker is claiming jobs or recovering expired leases. `/api/health` provides liveness; deployment readiness checks required dependencies. See
[devops.md](devops.md) for existing deployment notes; lease and upload monitoring described here are target
additions.

## Requirement review and acceptance scenarios

| Requirement or scenario | Expected outcome in the full service |
|---|---|
| Upload 200–800 files, 100 MB–1 GB | Retain and verify files before accepting processing; incomplete uploads resume or expire |
| Interactive submission and CSV containing valid and invalid paths | Same pipeline; independent durable outcome per CSV data row, with its row number |
| Thickness below 1.5 mm or given study description | Query indexed metadata, per series or one row per study, including series whose later analysis failed |
| Close browser after acceptance and return | Processing continues; job history and analyzed series are retrievable |
| Pixel decoding fails after header extraction | Metadata remains searchable; job shows analysis failure and reason |
| API crash after submission commit | The accepted job is a committed queued row; a worker claims it |
| Worker interruption, or several workers claiming at once | Bounded recovery; no job is claimed twice, stale attempts cannot commit and completed jobs stay completed |
| Database unavailable during failure reporting | Recovery retries or records an outcome; missing original cause is stated honestly |
| Select z/index and adjust window/level | Nearest axial image, matching sagittal marker, required metadata, default 400/40 and adjustable windowing |

## Current Part 2 implementation boundary

This inventory describes the current implementation. Part 2 reads series from the mounted data folder only.

| Capability | Current implementation and remaining work |
|---|---|
| Interactive and CSV submission | Mounted folders under `data/`. `POST /api/jobs` checks the path at once (400); CSV rows fail individually. CSV jobs share a batch ID and store their spreadsheet row number; a client `batch_id` makes a resent upload idempotent |
| Browser upload | Not implemented: the Part 2 brief only needs a chosen DICOM directory, which the app takes from the mounted `data/` folder. Direct upload to object storage, verification, version pinning and expiry stay in the target design |
| Metadata queries | Thickness, combined description and study-description filters; `per_study=true` returns one row per study. Paged newest first by id (up to 500 per page) |
| Metadata before analysis | Implemented for new series: headers commit before geometry validation and analysis; the plane is nullable and the UI displays metadata-only entries. An analyzed series keeps its previous version until a re-analysis succeeds |
| Job history and errors | Stored in PostgreSQL with stage, attempt count and CSV row; paged newest first and filterable by CSV batch, so every row's outcome stays reachable. Unexpected errors show only the stage and job ID; details stay in the worker log |
| Queue and recovery | Implemented: jobs are queued rows in PostgreSQL. `python -m services.worker` recovers expired leases (including attempts past the 30-minute deadline, at which the lease is capped), claims the oldest due job with `SKIP LOCKED`, and runs it in a process of its own that it kills at the deadline |
| Retries and duplicate protection | Implemented: workers claim a job with a new attempt token and a renewed lease; series and status writes check both. Transient database and storage errors back off up to three attempts. The heartbeat retries transient renewal errors and gives up before the lease could expire |
| Analysis output | One analyzed version on the series row (headers, files relative to the data root, z positions, float32 plane); a successful analysis replaces it and finishes its job in one transaction (last commit wins) |
| Viewer | z/index, axial and sagittal views, marker, metadata and adjustable 400/40 windowing exist; geometry validation rejects unsupported orientations and irregular spacing |
| Database deliverables | `backend/schema.sql` creates the schema on a fresh volume, with CHECKs on job stage, `finished_at` and attempt token/lease consistency, `UNIQUE (batch_id, csv_row)` and an index on `jobs.series_id`. README contains the PostgreSQL rationale and million-series changes |
| Production operations | SSO, TLS, readiness checks, upload expiry and lease/upload monitoring are design capabilities, not local-app features |

The remaining gaps (browser upload with verification and expiry; SSO, readiness checks and monitoring) do not
change the architecture; each is an addition to the existing tables, endpoints and processes.

### Automated tests

20 backend tests, each named after the requirement or failure it guards. They use small synthetic series.

| File | What it checks |
|---|---|
| `test_dicom.py` (no database) | Slices are ordered by position, not file name; the sagittal view is the middle column of every slice; window/level turns HU into grey; a file that says it was not de-identified is rejected |
| `test_services.py` (no database) | A location in mm finds the nearest slice (a tie picks the lower index, beyond the scan gives the end slice); bad locations and indexes are rejected; CSV rows keep their spreadsheet row numbers, up to 1,000 rows; unexpected errors are not shown to users; a job stops when its lease belongs to another attempt; the worker kills a job process that runs past its deadline |
| `test_queue.py` (PostgreSQL) | Two workers never claim the same job; a failed attempt is retried after a backoff; a job gives up after its last attempt; a dead worker's job is recovered and the old attempt cannot write |
| `test_api.py` (PostgreSQL) | Index a folder, then search it by thickness and by study description (every series, and one row per study) and view it; a missing folder or one outside the library gets 400 and no job; each CSV row succeeds or fails on its own, with its reason and row number; sending the same batch twice runs it once; metadata stays searchable when analysis fails; a viewer showing an old version gets 409 instead of mixed images |

The database tests skip unless `TEST_DATABASE_URL` is set, because they drop and recreate the tables. The API
tests run each job in the test process instead of a worker process. Not covered by automated tests: killing a
real job process (the worker test uses a stand-in), a database outage, the worker loop itself, and the browser's
reload after a 409.
