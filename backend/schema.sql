-- Metadata index and job history.
-- Postgres runs this file once, when the database volume is first created
-- (docker-compose.yml mounts it into /docker-entrypoint-initdb.d).

CREATE TABLE series (
    id                      bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    series_uid              text NOT NULL UNIQUE,   -- SeriesInstanceUID: re-indexing updates the same row
    study_uid               text NOT NULL,          -- StudyInstanceUID: several series can share a study
    patient_id              text,                   -- already anonymized in the source data
    study_description       text,
    series_description      text,
    modality                text,
    pixel_spacing           float8[],               -- [row, column] spacing in mm
    slice_thickness         float8,
    spacing_between_slices  float8,                 -- header tag as written: often missing, sometimes wrong
    slice_spacing           float8 NOT NULL,        -- measured: median distance between slice positions
    rows                    int NOT NULL,
    columns                 int NOT NULL,
    z_positions             float8[] NOT NULL,      -- ImagePositionPatient z of every slice, ascending
    files                   text[] NOT NULL,        -- slice files, in the same order as z_positions
    sagittal                bytea,                  -- analysis output: mid-volume sagittal plane in HU
    sagittal_encoding       text,                   -- its byte format: float32le
    source_path             text NOT NULL,
    updated_at              timestamptz NOT NULL DEFAULT now(),  -- the version: image requests can name it
    -- A plane always carries its format, so bytes are never read in a format they were not written in.
    CONSTRAINT series_sagittal_encoding_check CHECK (
        (sagittal IS NULL) = (sagittal_encoding IS NULL) AND sagittal_encoding = 'float32le')
);

CREATE INDEX series_slice_thickness_idx ON series (slice_thickness);
CREATE INDEX series_study_uid_idx ON series (study_uid);
-- Description search is ILIKE '%text%': only trigram indexes serve a leading wildcard. A BitmapOr combines the two.
CREATE EXTENSION IF NOT EXISTS pg_trgm;
CREATE INDEX series_study_description_trgm_idx ON series USING gin (study_description gin_trgm_ops);
CREATE INDEX series_series_description_trgm_idx ON series USING gin (series_description gin_trgm_ops);

CREATE TABLE jobs (
    id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    path                text NOT NULL,              -- DICOM directory as the user submitted it
    batch_id            uuid,                       -- shared by all jobs created from one CSV
    csv_row             int,                        -- its row in that CSV as a spreadsheet numbers it (header = 1)
    status              text NOT NULL DEFAULT 'queued' CHECK (status IN ('queued', 'running', 'done', 'failed')),
    stage               text NOT NULL DEFAULT 'queued'  -- progress shown to the user; a retried job keeps its last
                        CHECK (stage IN ('queued', 'headers', 'analysis', 'complete')),
    error               text,                       -- why it failed, shown to the user
    series_id           bigint REFERENCES series (id) ON DELETE SET NULL,
    attempt_count       int NOT NULL DEFAULT 0,     -- attempts started; capped by MAX_ATTEMPTS
    attempt_token       uuid,                       -- fencing token: only the current attempt may write
    attempt_started_at  timestamptz,                -- the hard deadline counts from here
    lease_expires_at    timestamptz,                -- renewed by the worker's heartbeat; expiry means recovery
    created_at          timestamptz NOT NULL DEFAULT now(),
    finished_at         timestamptz,
    -- A retried CSV upload (same batch_id) finds its rows here instead of creating them twice.
    CONSTRAINT jobs_batch_row_key UNIQUE (batch_id, csv_row),
    -- Hold on every write: claim, renew, settle (retry or fail), recovery, done. attempt_started_at and error are
    -- left set after an attempt (the error stays visible while a retry waits), so they have no such rule.
    CONSTRAINT jobs_finished_check CHECK ((finished_at IS NOT NULL) = (status IN ('done', 'failed'))),
    CONSTRAINT jobs_attempt_check CHECK (
        (attempt_token IS NOT NULL) = (status = 'running') AND (lease_expires_at IS NOT NULL) = (status = 'running'))
);

CREATE INDEX jobs_batch_id_idx ON jobs (batch_id, id DESC);  -- one batch, newest first, page by page
CREATE INDEX jobs_series_id_idx ON jobs (series_id);  -- ON DELETE SET NULL from series, and per-series lookups
CREATE INDEX jobs_expired_lease_idx ON jobs (lease_expires_at) WHERE status = 'running';

-- Transactional outbox: a job and its dispatch commit together; the relay publishes due rows to Redis.
-- A row lives while its job can still run: it is deleted when the job is done or has finally failed.
CREATE TABLE job_outbox (
    job_id            bigint PRIMARY KEY REFERENCES jobs (id) ON DELETE CASCADE,
    next_dispatch_at  timestamptz NOT NULL DEFAULT now(),  -- publish (again) at or after this time
    published_at      timestamptz,                          -- NULL while waiting for a first publish or a retry
    last_error        text                                  -- why the last publish failed (e.g. Redis down)
);

CREATE INDEX job_outbox_due_idx ON job_outbox (next_dispatch_at);
