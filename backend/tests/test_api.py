"""End to end through the HTTP API against a real PostgreSQL.

Skipped unless TEST_DATABASE_URL is set: the test drops and recreates the tables in that database.
No Redis or worker: `submit` publishes the due outbox rows and runs each job in this process.
"""

import io
from uuid import uuid4

import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from core.config import settings
from core.errors import InvalidInput, LeaseLost
from db import dispatch, repository
from db.pool import pool
from main import app
from services import dicom, ingest
from tests.conftest import expire, make_due, needs_database, write_slice

pytestmark = needs_database


def submit(client, path, **kwargs):
    response = client.post(path, **kwargs)
    pending = []
    dispatch.publish_due(publish=pending.extend)
    for job_id in pending:
        ingest.run(job_id=job_id)
    return response


@pytest.fixture
def client(database):
    return TestClient(app)


def test_index_search_and_view_a_series(client, make_series):
    make_series("chest", n=5)
    submitted = submit(client, "/api/jobs", json={"path": "chest"}).json()
    [job] = client.get("/api/jobs").json()
    assert (job["id"], job["status"]) == (submitted["id"], "done")
    series_id = job["series_id"]

    assert [s["id"] for s in client.get("/api/series", params={"max_slice_thickness": 1.5}).json()] == [series_id]
    assert client.get("/api/series", params={"max_slice_thickness": 0.5}).json() == []
    assert len(client.get("/api/series", params={"description": "chest"}).json()) == 1

    series = client.get(f"/api/series/{series_id}").json()
    assert (series["num_slices"], series["z_min"], series["z_max"]) == (5, -100, -90)
    assert client.get(f"/api/series/{series_id}/locate", params={"z": -95.2}).json()["index"] == 2

    for url in (f"/api/series/{series_id}/axial/2", f"/api/series/{series_id}/sagittal?window=1500&level=-600"):
        response = client.get(url)
        assert response.status_code == 200
        assert response.headers["content-type"] == "image/png"
    assert client.get(f"/api/series/{series_id}/axial/9").status_code == 404
    assert client.get(f"/api/series/{series_id}/locate").status_code == 422


def test_study_description_search_can_return_one_row_per_study(client, make_series):
    for i in range(3):  # three series of one study ("CHEST"), each indexed by its own job
        make_series(f"s{i}", n=2, series_uid=f"1.2.826.0.1.1.{i}")
        submit(client, "/api/jobs", json={"path": f"s{i}"})
    every = client.get("/api/series", params={"study_description": "ches"}).json()
    assert len(every) == 3
    assert client.get("/api/series", params={"study_description": "axial"}).json() == []  # series text is not matched
    [study] = client.get("/api/series", params={"study_description": "ches", "per_study": True}).json()
    assert study["id"] == every[0]["id"]  # the newest series stands for its study
    # The cursor applies after the choice: the next page does not bring the study back through an older series.
    params = {"study_description": "ches", "per_study": True, "before_id": study["id"]}
    assert client.get("/api/series", params=params).json() == []


def test_a_single_folder_is_checked_when_submitted(client):
    for path, reason in (("missing", "Directory not found: missing"), ("../x", "../x is outside the data directory")):
        response = client.post("/api/jobs", json={"path": path})
        assert (response.status_code, response.json()["detail"]) == (400, reason)
    assert client.get("/api/jobs").json() == []


def test_batch_rows_fail_one_by_one_with_a_reason(client, make_series):
    make_series("good")
    csv = b"path\ngood\n\nmissing\n../outside\n"  # row 3 is blank: rows are numbered as a spreadsheet shows them
    created = submit(client, "/api/batches", files={"file": ("batch.csv", csv)}).json()
    batch_ids = {job["batch_id"] for job in created}
    assert len(created) == 3 and len(batch_ids) == 1
    assert [(job["csv_row"], job["path"]) for job in created] == [(2, "good"), (4, "missing"), (5, "../outside")]

    by_path = {job["path"]: job for job in client.get("/api/jobs", params={"batch_id": batch_ids.pop()}).json()}
    assert by_path["good"]["status"] == "done"
    # Data errors fail on the first attempt, with the reason as written (no "Gave up after 3 attempts").
    assert (by_path["missing"]["status"], by_path["missing"]["error"]) == ("failed", "Directory not found: missing")
    assert by_path["../outside"]["error"] == "../outside is outside the data directory"


def test_analysis_failure_preserves_searchable_metadata(client, make_series, monkeypatch):
    make_series("chest")

    def fail_analysis(**kwargs):  # dicom.sagittal reports undecodable pixels as InvalidInput
        raise InvalidInput("Corrupt pixel data")

    monkeypatch.setattr(dicom, "sagittal", fail_analysis)
    submit(client, "/api/jobs", json={"path": "chest"})
    [job] = client.get("/api/jobs").json()
    assert job["status"] == "failed"
    assert "Corrupt pixel data" in job["error"]
    [series] = client.get("/api/series", params={"max_slice_thickness": 1.5}).json()
    assert series["id"] == job["series_id"]
    assert series["analysis_available"] is False
    assert series["patient_id"] == "ANON01"
    for suffix in ("sagittal", "axial/0"):
        response = client.get(f"/api/series/{series['id']}/{suffix}")
        assert response.status_code == 422
        assert "Analysis is not available" in response.json()["detail"]


def test_tall_volume_serves_a_proportionally_scaled_sagittal(client, make_series, monkeypatch):
    make_series("tall", n=8, step=3.0)
    monkeypatch.setattr(settings, "max_render_side", 24)
    submit(client, "/api/jobs", json={"path": "tall"})
    [job] = client.get("/api/jobs").json()
    assert job["status"] == "done"
    for view, size in (("sagittal", (4, 24)), ("axial/0", (8, 8))):
        response = client.get(f"/api/series/{job['series_id']}/{view}")
        assert response.status_code == 200
        with Image.open(io.BytesIO(response.content)) as image:
            assert image.size == size


def test_a_retried_batch_upload_creates_its_jobs_once(client, make_series):
    make_series("good")
    batch_id = str(uuid4())
    upload = {"files": {"file": ("batch.csv", b"good\nmissing\n")}, "data": {"batch_id": batch_id}}
    first = submit(client, "/api/batches", **upload).json()
    again = submit(client, "/api/batches", **upload)  # e.g. the response was lost and the browser sent it again
    assert again.status_code == 201
    assert [job["id"] for job in again.json()] == [job["id"] for job in first]
    jobs = client.get("/api/jobs", params={"batch_id": batch_id}).json()
    # Not dispatched again by the retry: each job ran once.
    assert sorted((job["csv_row"], job["status"], job["attempt_count"]) for job in jobs) == [
        (1, "done", 1),
        (2, "failed", 1),
    ]


def test_expired_attempt_cannot_write_after_recovery(client, make_series):
    make_series("chest")
    job_id = client.post("/api/jobs", json={"path": "chest"}).json()["id"]
    stale = repository.claim_job(job_id=job_id, token=uuid4())
    expire(job_id)
    assert repository.renew_lease(claim=stale) is False
    assert dispatch.recover_expired() == 1
    make_due(job_id)
    current = repository.claim_job(job_id=job_id, token=uuid4())
    assert current is not None
    with pytest.raises(LeaseLost):
        repository.finish_failed_attempt(claim=stale, error="late failure", retryable=False)
    with pytest.raises(LeaseLost):
        repository.save_series_metadata(claim=stale, series={})
    with pytest.raises(LeaseLost):
        repository.save_analysis_and_finish_job(claim=stale, series={}, sagittal=b"bad", encoding="float32le")
    assert repository.renew_lease(claim=current) is True
    assert client.get("/api/jobs").json()[0]["status"] == "running"


def test_requests_for_a_replaced_version_get_409_instead_of_mixing_versions(client, make_series, tmp_path):
    make_series("chest", n=5)
    submit(client, "/api/jobs", json={"path": "chest"})
    [series] = client.get("/api/series").json()
    series_id, old = series["id"], series["updated_at"]
    urls = [
        (f"/api/series/{series_id}/locate", {"z": -95}),
        (f"/api/series/{series_id}/axial/2", {}),
        (f"/api/series/{series_id}/sagittal", {}),
    ]
    for url, params in urls:
        assert client.get(url, params={**params, "v": old}).status_code == 200

    # After the viewer read the metadata, a sixth slice arrives and the folder is indexed again.
    write_slice(tmp_path / "chest" / "000.dcm", z=-87.5, value=50)
    submit(client, "/api/jobs", json={"path": "chest"})
    current = client.get(f"/api/series/{series_id}").json()
    new = current["updated_at"]
    assert current["num_slices"] == 6
    assert new != old
    for url, params in urls:
        stale = client.get(url, params={**params, "v": old})
        assert stale.status_code == 409
        assert stale.headers["cache-control"] == "no-store"
        assert "indexed again" in stale.json()["detail"]
        assert client.get(url, params={**params, "v": new}).status_code == 200
        assert client.get(url, params=params).status_code == 200  # without v: the current version
    assert client.get("/api/series/999999/axial/0", params={"v": old}).status_code == 404
    assert client.get("/api/series/999999/locate", params={"z": 0, "v": old}).status_code == 404


def test_fractional_hu_survive_storage_and_match_the_axial_window(client, tmp_path):
    directory = tmp_path / "fractional"
    directory.mkdir()
    for z in range(3):  # stored 160 * 0.25 + 0.75 = 40.75 HU
        write_slice(directory / f"{z}.dcm", z=z, value=160, rescale=(0.25, 0.75))
    submit(client, "/api/jobs", json={"path": "fractional"})
    series_id = client.get("/api/jobs").json()[0]["series_id"]
    with pool().connection() as conn:
        row = conn.execute("SELECT sagittal, sagittal_encoding FROM series WHERE id = %s", (series_id,)).fetchone()
    assert row["sagittal_encoding"] == "float32le"
    assert set(np.frombuffer(row["sagittal"], dtype="<f4").tolist()) == {40.75}
    window = {"window": 1, "level": 40.5}  # 40 HU would be black; 40.75 HU is grey 191
    for url in (f"/api/series/{series_id}/axial/1", f"/api/series/{series_id}/sagittal"):
        pixels = np.array(Image.open(io.BytesIO(client.get(url, params=window).content)))
        assert set(pixels.ravel().tolist()) == {191}
