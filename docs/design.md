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
    A -->|Jobs and outbox transaction| P[(PostgreSQL)]
    A -->|Search, series versions, job history| P
    R[Outbox relay and reconciler] <-->|Due rows, mark published, recover leases, expire uploads| P
    R -->|Publish job ID| Q[(Redis queue)]
    R -->|Delete expired upload objects| O
    Q --> K[RQ workers]
    K -->|Read pinned upload versions| O
    K -->|Read CSV directory| S[(Shared DICOM storage)]
    K -->|Leases, series versions, status| P
    A -->|Read axial slice| O
    A -->|Read axial slice| S
```

| Component | Responsibility |
|---|---|
| React and nginx | Directory upload, CSV submission, job history, search and viewer; one public entry point. nginx completes the OIDC login and forwards identity headers |
| Institutional OIDC provider | Researcher login (target design) |
| FastAPI | Submissions, upload verification, metadata/status queries and image rendering |
| PostgreSQL | Durable metadata, analyzed series versions, job history, upload sessions, processing leases and dispatch outbox |
| Outbox relay and reconciler | One process: publish committed jobs, recover expired leases; in the target design also expire incomplete upload sessions and delete their objects |
| Redis and RQ workers | Execute slow processing outside HTTP requests; read headers and pixels, build the sagittal plane |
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
   uploads never enter processing. Incomplete sessions expire after 24 hours; the reconciler deletes their
   unreferenced objects.
4. Completion (in the sealing fallback, the end of sealing) creates a job and outbox entry in one transaction.
   Repeated completion returns the same job. Acceptance is acknowledged only after commit. Closing the browser after acceptance cannot cancel processing.

### Shared directory and CSV

`POST /api/jobs` accepts a directory under the shared data root and resolves it before creating anything: a
missing directory or one outside the root gets 400 and no job. The Part 2 UI lists these directories.
`POST /api/batches` accepts a UTF-8 CSV: the first column is a path, an optional `path` header is skipped, and blank
rows are ignored. A CSV holds at most 1,000 data rows (header and blank rows not counted); a longer one is
rejected whole while it is read, before anything is written. That limit bounds one request, not the total queue.
Each nonblank data row creates an independent job and outbox entry, sharing a `batch_id` and storing its CSV row:
the 1-based row number a spreadsheet shows, header and blank rows counted (a quoted multi-line field is one row).
Rows are not checked at submission, so an invalid directory fails its own job while other rows continue. The
client may send its own `batch_id`; with `UNIQUE (batch_id, csv_row)`, resending the same CSV returns the
existing jobs and dispatches only rows not inserted before.

Relative paths resolve under the configured root; absolute paths must also resolve inside it. Paths on another
machine are not upload instructions. Both routes resolve to a source reference (shared directory or pinned object
versions) and invoke the same pipeline.

### Common pipeline

```mermaid
sequenceDiagram
    participant API
    participant DB as PostgreSQL
    participant R as Relay
    participant Q as Redis
    participant W as Worker
    participant S as Source storage
    API->>DB: Commit queued job and outbox entry
    R->>DB: Mark due outbox rows published and commit
    R->>Q: Publish job IDs outside the transaction
    Q->>W: Deliver job ID
    W->>DB: Claim queued job: lease and new attempt token
    W->>S: Read DICOM headers
    W->>DB: Link job to series, store metadata if the series has no analyzed version
    W->>S: Read pixels and build middle sagittal plane
    alt Analysis succeeds
        W->>DB: One transaction: replace series version (headers, files, z, plane) and mark job done
    else Analysis fails
        W->>DB: Record failed stage and reason using attempt token
    end
    Note over W,DB: Metadata stays searchable and an analyzed version stays whole
    Note over R,DB: Relay republishes still-queued jobs and recovers expired leases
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
  `done`, `failed`), stage (`queued`, `headers`, `analysis`, `complete`), attempt count, error reason, timestamps,
  lease expiry and attempt token. CHECK constraints keep `finished_at` set exactly for done or failed jobs, and the
  attempt token and lease set exactly while a job runs.
* `upload_sessions`: manifest, object prefix, pinned object versions, progress, expiry and accepted job link.
* `job_outbox`: publication requests committed with jobs; publication can safely repeat.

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

PostgreSQL is the source of truth and queue delivery is at least once. The full-service contract below requires
application recovery logic in addition to RQ:

* **Dispatch:** the relay (the same process is the reconciler) marks a batch of due outbox rows of queued jobs
  published, commits, then publishes the job IDs to Redis, so no database lock waits on Redis. Each publish sets
  the row's next dispatch `DISPATCH_INTERVAL_SECONDS` (60 s) later: a job still queued then is published again,
  which covers a lost queue message and a relay crash between commit and publication. A failed publish returns
  the batch (published mark cleared, error recorded) for a retry after `PUBLISH_RETRY_SECONDS` (5 s). Duplicates
  are dropped twice: publishing checks the Redis queue list for each pending ID, and a worker can claim only a queued job
  below the attempt limit whose outbox row is published or due.
* **Exclusive execution:** atomically acquire a renewable lease with a new attempt token. A live lease prevents
  another delivery from claiming that job. Every series and status write locks the job and checks the token and a
  live lease; stale workers cannot commit. The heartbeat retries a failed renewal (for example a pool timeout)
  only while the next try can still finish before the lease expires; when renewal is refused or can no longer beat
  expiry, the attempt stops at its next check. Lease expiry can briefly overlap physical execution, but only the
  current attempt may publish changes.
* **Retries:** permanent input errors fail immediately. Transient database errors, storage `OSError`s (other than
  missing, forbidden or wrong-type paths) and interrupted attempts retry with exponential backoff, up to three
  processing attempts, with a 30-minute deadline per attempt; the last error is then prefixed "Gave up after 3
  attempts". The cooperative deadline check stops processing shortly before that deadline and records a terminal
  timeout failure. If a blocked decoder or a killed process prevents that check, lease recovery treats the attempt
  as interrupted and may retry it within the same attempt budget. Waiting for queue availability consumes no
  attempt. PostgreSQL stores attempt counts; reconciliation owns retry dispatch so independent queue retries
  cannot reset the budget.
* **Worker interruption:** expired leases are retried or marked failed after the attempt budget. Completed jobs
  are skipped on redelivery. Separate submissions for the same immutable series may run independently; each
  successful analysis writes a complete version and the last to commit wins.
* **Database outage during failure reporting:** callbacks cannot persist while PostgreSQL is unavailable. Once it
  returns, reconciliation finds expired leases and retries or records an interruption failure. Preserve a specific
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
| Redis and RQ with durable dispatch | Correctness lives in PostgreSQL: the outbox, leases with attempt tokens, attempt counts, backoff and recovery. Redis carries only job IDs, so losing it loses nothing durable (only RQ's own failure records); the outbox republishes queued work. RQ gives each job its own forked work process and a hard timeout (`JOB_TIMEOUT_SECONDS` + 60 s) behind the cooperative deadline. At this scale (thousands of series a month), workers claiming jobs directly from PostgreSQL with `FOR UPDATE SKIP LOCKED` would be the natural simplification: it removes the outbox, the relay's publish step and Redis, while leases, tokens, counts, backoff and recovery stay. The design keeps RQ because that queue would need the per-job process and the hard kill written by hand. |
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

Monitoring covers API errors and latency, the oldest pending outbox entry, the oldest queued job, expired leases,
failures by stage, worker availability and storage capacity, with an alert when reconciliation stops making
progress. `/api/health` provides liveness; deployment readiness checks required dependencies. See
[devops.md](devops.md) for existing deployment notes; relay, lease and upload monitoring described here are target
additions.

## Requirement review and acceptance scenarios

| Requirement or scenario | Expected outcome in the full service |
|---|---|
| Upload 200–800 files, 100 MB–1 GB | Retain and verify files before accepting processing; incomplete uploads resume or expire |
| Interactive submission and CSV containing valid and invalid paths | Same pipeline; independent durable outcome per CSV data row, with its row number |
| Thickness below 1.5 mm or given study description | Query indexed metadata, per series or one row per study, including series whose later analysis failed |
| Close browser after acceptance and return | Processing continues; job history and analyzed series are retrievable |
| Pixel decoding fails after header extraction | Metadata remains searchable; job shows analysis failure and reason |
| Queue outage or API crash after submission commit | Durable dispatch eventually resumes without losing the accepted job |
| Worker interruption or duplicate delivery | Bounded recovery; stale attempts cannot commit and completed jobs stay completed |
| Database unavailable during failure reporting | Reconciliation retries or records an outcome; missing original cause is stated honestly |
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
| Dispatch/recovery | Implemented: `job_outbox` rows commit with jobs; `python -m services.relay` recovers expired leases (including attempts past the 30-minute deadline, at which the lease is capped), publishes due rows, and republishes jobs still queued 60 s after their last publish |
| Retries and duplicate protection | Implemented: workers claim a job with a new attempt token and a renewed lease; series and status writes check both. Transient database and storage errors back off up to three attempts; RQ retries are not used. The heartbeat retries transient renewal errors and gives up before the lease could expire |
| Analysis output | One analyzed version on the series row (headers, files relative to the data root, z positions, float32 plane); a successful analysis replaces it and finishes its job in one transaction (last commit wins) |
| Viewer | z/index, axial and sagittal views, marker, metadata and adjustable 400/40 windowing exist; geometry validation rejects unsupported orientations and irregular spacing |
| Database deliverables | `backend/schema.sql` creates the schema on a fresh volume, with CHECKs on job stage, `finished_at` and attempt token/lease consistency, `UNIQUE (batch_id, csv_row)` and an index on `jobs.series_id`. README contains the PostgreSQL rationale and million-series changes |
| Production operations | SSO, TLS, readiness checks, upload expiry and relay/lease/upload monitoring are design capabilities, not local-app features |

The remaining gaps (browser upload with verification and expiry; SSO, readiness checks and monitoring) do not
change the architecture; each is an addition to the existing tables, endpoints and processes.

### Automated tests

The backend suite uses synthetic series for image and storage checks and disposable services for integration tests.

| Level | What it checks |
|---|---|
| Unit (`test_dicom.py`, `test_services.py`) | Slices sorted by z, not file name; the sagittal plane takes the middle column of every slice in z order; window/level maps level ± width/2 to black and white; files declaring PatientIdentityRemoved = NO or BurnedInAnnotation = YES are rejected; nearest slice for a z (ties pick the lower index, ends clamp) or an index, and invalid requests rejected; CSV first column, optional header, blank rows and the 1,000-row limit; concurrent first requests build one connection pool; unexpected errors reach users only as the stage message; the heartbeat survives a failed renewal, gives up before the lease expires when renewal keeps failing, and stops at once when the token no longer holds the lease |
| API on a disposable PostgreSQL (`test_api.py`) | Index, search by thickness and description, locate, and both PNGs; study-description search with one row per study and its page cursor; a bad single path gets 400 and creates no job; each CSV row fails on its own with its reason and row number; a resent batch with the same `batch_id` creates and runs its jobs once; metadata stays searchable when analysis fails; a request naming a replaced version gets 409, not a mix of versions; fractional HU are stored as float32 and window like the axial slice; an expired attempt cannot write after recovery |
| Dispatch on a disposable PostgreSQL (`test_dispatch.py`) | A failed publish returns the rows to the outbox without using an attempt, and a delivery that slipped out cannot claim them; a second delivery cannot claim a running job; retryable failures end the job after the attempt limit with "Gave up after N attempts"; recovery requeues an attempt whose lease expired; the schema CHECKs refuse inconsistent jobs |

With `TEST_REDIS_URL` set, `test_queue.py` checks that a lost queue entry is restored even if the RQ job record survives.
The database tests use no Redis or worker: the API tests run each job in the test process, and the dispatch
tests call the transactions with a stub publisher. They skip unless `TEST_DATABASE_URL` is set, because they drop
and recreate the tables. Not covered by automated tests: a real Redis outage,
republishing after a relay crash between commit and publication, the RQ hard timeout or a killed work
process, the relay loop itself, and the browser's reload after a 409.
