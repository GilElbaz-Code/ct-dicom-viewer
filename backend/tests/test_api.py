"""End to end through the HTTP API on a real PostgreSQL. Jobs run in this process instead of a worker.

Skipped unless TEST_DATABASE_URL is set: the tests drop and recreate the tables in that database.
"""

from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from core.errors import InvalidInput
from db import repository
from main import app
from services import dicom, ingest
from tests.conftest import needs_database, write_slice

pytestmark = [needs_database, pytest.mark.usefixtures("database")]


@pytest.fixture
def client():
    return TestClient(app)


def run_jobs():
    """What the worker does, in this process: claim each due job and run it."""
    while True:
        claim = repository.claim_next(token=uuid4())
        if claim is None:  # a retried job waits for its backoff, so the loop ends
            return
        ingest.run(claim=claim)


def index(client, path):
    response = client.post("/api/jobs", json={"path": path})
    run_jobs()
    return response


def test_index_a_folder_then_search_and_view_it(client, make_series):
    """The main flow: index a series, find it by thickness and by study description, pick a slice, get both images."""
    make_series("chest", n=5)  # 1 mm slices of study "CHEST", z from -100 to -90
    assert client.get("/api/directories").json() == [{"name": "chest", "indexed": False}]
    assert index(client, "chest/").status_code == 201  # typed with a slash, still recognized as folder "chest"
    [job] = client.get("/api/jobs").json()
    assert job["status"] == "done"
    series_id = job["series_id"]
    assert client.get("/api/directories").json() == [{"name": "chest", "indexed": True}]  # the UI offers Re-index

    assert [s["id"] for s in client.get("/api/series", params={"max_slice_thickness": 1.5}).json()] == [series_id]
    assert client.get("/api/series", params={"max_slice_thickness": 0.5}).json() == []
    series = client.get(f"/api/series/{series_id}").json()
    assert (series["patient_id"], series["modality"], series["num_slices"]) == ("ANON01", "CT", 5)

    # "All studies with a given description": a second series of the same study is two series, but one study.
    make_series("chest_2", n=2, series_uid="1.2.826.0.1.2")
    index(client, "chest_2")
    every_series = client.get("/api/series", params={"study_description": "chest"}).json()
    one_per_study = client.get("/api/series", params={"study_description": "chest", "per_study": True}).json()
    assert (len(every_series), len(one_per_study)) == (2, 1)
    assert one_per_study[0]["id"] == every_series[0]["id"]  # the study's newest series stands for it

    assert client.get(f"/api/series/{series_id}/locate", params={"z": -95.2}).json()["index"] == 2
    for image in ("axial/2", "sagittal"):
        response = client.get(f"/api/series/{series_id}/{image}", params={"window": 400, "level": 40})
        assert (response.status_code, response.headers["content-type"]) == (200, "image/png")


def test_a_missing_folder_or_one_outside_the_library_is_refused(client):
    """An interactive submission is checked at once (400) and creates no job; '..' cannot leave the data folder."""
    for path, reason in [
        ("missing", "Directory not found: missing"),
        ("../etc", "../etc is outside the data directory"),
    ]:
        response = client.post("/api/jobs", json={"path": path})
        assert (response.status_code, response.json()["detail"]) == (400, reason)
    assert client.get("/api/jobs").json() == []


def test_each_csv_row_succeeds_or_fails_on_its_own_with_a_reason(client, make_series):
    """The brief: process every row of the CSV, and show which jobs failed and why."""
    make_series("good")
    created = client.post("/api/batches", files={"file": ("batch.csv", b"path\ngood\nmissing\n")}).json()
    run_jobs()
    by_path = {job["path"]: job for job in client.get("/api/jobs", params={"batch_id": created[0]["batch_id"]}).json()}
    assert (by_path["good"]["status"], by_path["good"]["csv_row"]) == ("done", 2)
    failed = by_path["missing"]
    assert (failed["status"], failed["csv_row"], failed["error"]) == ("failed", 3, "Directory not found: missing")


def test_sending_the_same_batch_twice_runs_it_once(client, make_series):
    """If the response is lost and the browser resends the CSV with the same batch_id, no job is created twice."""
    make_series("good")
    upload = {"files": {"file": ("batch.csv", b"good\n")}, "data": {"batch_id": str(uuid4())}}
    first = client.post("/api/batches", **upload).json()
    again = client.post("/api/batches", **upload).json()
    assert [job["id"] for job in again] == [job["id"] for job in first]
    run_jobs()
    assert [(job["status"], job["attempt_count"]) for job in client.get("/api/jobs").json()] == [("done", 1)]


def test_metadata_stays_searchable_when_analysis_fails(client, make_series, monkeypatch):
    """Headers are saved before pixels are decoded, so a series with broken pixels can still be found."""
    make_series("chest")

    def corrupt_pixels(**_):
        raise InvalidInput("Corrupt pixel data")

    monkeypatch.setattr(dicom, "sagittal", corrupt_pixels)
    index(client, "chest")
    [job] = client.get("/api/jobs").json()
    assert (job["status"], job["error"]) == ("failed", "Corrupt pixel data")
    [series] = client.get("/api/series", params={"max_slice_thickness": 1.5}).json()
    assert series["analysis_available"] is False


def test_a_failed_reindex_preserves_the_previous_viewer_version(client, make_series, monkeypatch):
    """A re-index that fails leaves the last good version whole, so the viewer never mixes old and new slices."""
    make_series("chest", n=5)
    index(client, "chest")
    [original] = client.get("/api/series").json()
    url = f"/api/series/{original['id']}"
    params = {"v": original["updated_at"]}
    plane = client.get(f"{url}/sagittal", params=params)
    assert plane.status_code == 200
    # Same SeriesInstanceUID in a different folder, with a different slice list.
    make_series("replacement", n=3)

    def bad_pixels(**_):
        raise InvalidInput("Corrupt replacement pixels")

    monkeypatch.setattr(dicom, "sagittal", bad_pixels)
    index(client, "replacement")
    latest = client.get("/api/jobs").json()[0]
    assert (latest["status"], latest["error"]) == ("failed", "Corrupt replacement pixels")
    assert client.get(url).json() == original
    assert client.get(f"{url}/sagittal", params=params).content == plane.content


def test_a_viewer_showing_an_old_version_gets_409_instead_of_mixed_images(client, make_series, tmp_path):
    """Indexing a folder again changes its slice list. A request naming the old version gets 409, so the viewer
    reloads instead of pairing an old slice list with a new image. So the browser may keep a versioned image for
    good, but not one without `v`."""
    make_series("chest", n=5)
    index(client, "chest")
    [series] = client.get("/api/series").json()
    write_slice(tmp_path / "chest" / "000.dcm", z=-87.5)  # a sixth slice arrives
    index(client, "chest")
    url = f"/api/series/{series['id']}/sagittal"
    assert client.get(url, params={"v": series["updated_at"]}).status_code == 409
    current = client.get(f"/api/series/{series['id']}").json()["updated_at"]
    response = client.get(url, params={"v": current})
    assert response.status_code == 200
    assert "immutable" in response.headers["cache-control"]
    assert "immutable" not in client.get(url).headers["cache-control"]
