"""Logic without a database: finding a slice, reading a CSV, error messages, the lease and the worker."""

from types import SimpleNamespace
from uuid import uuid4

import pytest

from core.config import settings
from core.errors import InvalidInput, LeaseLost
from db import dispatch, repository
from services import ingest, jobs, viewer, worker
from services.lease import Lease

Z = [-10.0, -7.5, -5.0, -2.5, 0.0]  # slice positions in mm, 2.5 mm apart
CLAIM = repository.Claim(job_id=7, token=uuid4(), path="chest")


def nearest(z):
    return viewer.locate(z_positions=Z, slice_spacing=2.5, z=z, index=None)


def test_a_location_in_mm_finds_the_nearest_slice():
    """The brief: show the axial slice closest to the location the user typed."""
    assert nearest(-5.0)["index"] == 2  # exactly on a slice
    assert nearest(-6.0)["index"] == 2  # nearer to -5.0 than to -7.5
    assert nearest(-8.75)["index"] == 0  # halfway: the lower index wins
    beyond = nearest(100.0)
    assert (beyond["index"], beyond["outside"]) == (4, True)  # past the scan: the end slice, flagged for the UI


def test_a_bad_location_or_index_is_rejected():
    """Bad input gets a clear error (422), never a wrong slice."""
    for z, index in [(None, 5), (None, -1), (None, None), (1.0, 1), (float("nan"), None)]:
        with pytest.raises(InvalidInput):
            viewer.locate(z_positions=Z, slice_spacing=2.5, z=z, index=index)


def test_a_csv_row_keeps_the_row_number_a_spreadsheet_shows():
    """The path is the first column; a header and blank rows are skipped but counted, so a failure names its row."""
    csv = b"path,comment\nseries_1,ok\n\n  series_2 \n"
    assert jobs.parse_csv_rows(content=csv) == [(2, "series_1"), (4, "series_2")]
    with pytest.raises(InvalidInput, match="more than 1,000"):  # one request stays a bounded transaction
        jobs.parse_csv_rows(content="\n".join(f"s{i}" for i in range(1001)).encode())


def test_unexpected_errors_are_not_shown_to_users():
    """An unexpected exception can hold paths or header values: users see only the stage, the log gets the rest."""
    leaky = ValueError("bad value in /data/patient/IM0001")
    assert ingest.describe(exc=leaky, stage="decoding pixels", job_id=7) == (
        "Unexpected error while decoding pixels; see the worker log for job 7"
    )
    ours = InvalidInput("A volume needs at least 2 slices")  # our own errors are written for users
    assert ingest.describe(exc=ours, stage="reading headers", job_id=7) == "A volume needs at least 2 slices"


def test_a_job_stops_when_its_lease_belongs_to_another_attempt(monkeypatch):
    """After recovery hands the job to a new attempt, the old one must stop working on it."""
    monkeypatch.setattr(settings, "heartbeat_seconds", 0.1)
    monkeypatch.setattr(repository, "renew_lease", lambda **_: False)  # the database refuses the renewal
    with Lease(claim=CLAIM) as lease:
        assert lease.lost.wait(timeout=2)
        with pytest.raises(LeaseLost):
            lease.check()


def test_the_worker_kills_a_job_that_runs_past_its_deadline(monkeypatch):
    """A decoder stuck in C code never reaches a Python check, so the worker kills the job's process."""

    class StuckProcess:
        exitcode = None

        def __init__(self):
            self.killed = False
            self.waited = []

        def start(self):
            pass

        def join(self, timeout=None):
            self.waited.append(timeout)

        def is_alive(self):
            return not self.killed

        def kill(self):
            self.killed = True

    process = StuckProcess()
    monkeypatch.setattr(dispatch, "recover_expired", lambda: 0)
    monkeypatch.setattr(repository, "claim_next", lambda **_: CLAIM)
    monkeypatch.setattr(worker, "SPAWN", SimpleNamespace(Process=lambda **_: process))
    assert worker.work_once() is True
    assert process.killed
    assert process.waited[0] == settings.job_timeout_seconds
