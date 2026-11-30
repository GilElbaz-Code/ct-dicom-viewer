# Part 3 · Docker and DevOps

## 1. Docker Images

**Implemented**

* [`backend/Dockerfile`](../backend/Dockerfile): one image for both API and worker; [`docker-compose.yml`](../docker-compose.yml) `command` picks
  the role. Based on `python:3.13-slim`; `uv sync --frozen --no-dev` installs exactly what `uv.lock` pins.
  Dependencies install before the code is copied, so code edits reuse the cached layer. Runs as non-root.
  The API runs two uvicorn processes; compose starts two worker replicas (`--scale worker=N` for more).
* [`frontend/Dockerfile`](../frontend/Dockerfile): `node:24-alpine` builds the React app, then only the static
  files are copied into `nginx:1.29-alpine`. No Node or source code at runtime.

**Proposed:** pin base images by digest.

## 2. Data Persistence

**Implemented**

* **DICOM files:** host folder `./data` (`DATA_DIR`), bind-mounted read-only at `/data` in `api` and `worker`.
* **PostgreSQL:** named volume `pgdata`, holding series metadata, analysis results and the job queue. It survives
  container recreation and `docker compose down`; only `down -v` deletes it. `schema.sql` runs once, on an empty
  volume (no migrations).
* `api`, `worker` and `web` are stateless. If a worker dies mid-job, another worker can retry after the stored
  attempt deadline passes (up to 30 minutes by default). PostgreSQL keeps the attempt count and user-visible status.

**Proposed:** managed PostgreSQL with backups; DICOM on a network share or object storage.

## 3. Service Networking

**Implemented**

* All services share the compose network and reach each other by service name.
* Only `web` publishes a port, `127.0.0.1:8080`, because the app has no login.
* nginx serves the UI and proxies `/api/*` to `http://api:8000`: one origin, no CORS.
* `api` and `worker` connect to `db:5432` via `DATABASE_URL`. Workers poll PostgreSQL for jobs.
* Healthchecks set start order: `db` before `api` and `worker`, `api` before `web`.

## 4. CI Pipeline and Secrets

**Implemented:** no CI workflow yet. The only secret, `POSTGRES_PASSWORD`, comes from a git-ignored `.env`; without
one, compose falls back to a dev default (`ctviewer`). Images contain no secrets.

**Proposed:** GitHub Actions on every push and pull request:

1. **Backend:** `ruff check`, `ruff format --check`, `pytest` against a PostgreSQL service container.
2. **Frontend:** `npm run lint`, `npm test`, `npm run build`.
3. **Images:** Mount a small synthetic CT series and run `docker compose up --build --wait`. Through nginx, submit the series and poll its job until `done`. Fail the check on `failed` or timeout. Fetch an axial slice and verify a `200` response with a decodable PNG.
4. **On `main`:** push images to a registry, tagged with the commit SHA.

Registry credentials live in GitHub encrypted secrets; production secrets come from a secret manager, with no fallback.

## 5. Production Health

**Implemented:** `GET /api/health` (liveness only, no database query) and `pg_isready` healthchecks;
`restart: unless-stopped`; all services log to stdout, and worker errors include the job id.

**Proposed**

* A readiness check that queries PostgreSQL.
* Queue and worker health from the `jobs` table: queued count, oldest due job, expired attempts, failures per hour.
* API request rate, p95 latency and 5xx rate from nginx logs.
* Central logs, with alerts on queue wait over a few minutes, failure spikes, 5xx errors and low disk.
