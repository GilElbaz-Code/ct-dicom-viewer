"""Test data: tiny synthetic CT series written with pydicom (no real patient data needed, also in CI)."""

import os
from pathlib import Path
from typing import LiteralString, cast

import numpy as np
import pytest
from pydicom.dataset import Dataset, FileMetaDataset
from pydicom.uid import CTImageStorage, ExplicitVRLittleEndian, generate_uid

from core.config import settings
from db.pool import close_pool, pool

# The database tests drop and recreate the tables there: never point it at a database you want to keep.
DATABASE_URL = os.environ.get("TEST_DATABASE_URL")
needs_database = pytest.mark.skipif(
    not DATABASE_URL, reason="set TEST_DATABASE_URL to a disposable PostgreSQL database"
)


def write_slice(
    path,
    z,
    *,
    series_uid="1.2.826.0.1.1",
    value: int | np.ndarray = 0,
    size=8,
    orientation=(1, 0, 0, 0, 1, 0),
    pixel_spacing=(0.5, 0.5),
    rescale=(1, -1024),
):
    """One 8x8 CT slice at height z with stored pixels `value` (HU = slope * value + intercept)."""
    meta = FileMetaDataset()
    meta.MediaStorageSOPClassUID = CTImageStorage
    meta.MediaStorageSOPInstanceUID = generate_uid()
    meta.TransferSyntaxUID = ExplicitVRLittleEndian
    ds = Dataset()
    ds.file_meta = meta
    ds.SOPClassUID = CTImageStorage
    ds.SOPInstanceUID = meta.MediaStorageSOPInstanceUID
    ds.StudyInstanceUID = "1.2.826.0.1"
    ds.SeriesInstanceUID = series_uid
    ds.PatientID = "ANON01"
    ds.Modality = "CT"
    ds.StudyDescription = "CHEST"
    ds.SeriesDescription = "AXIAL 1MM"
    ds.ImagePositionPatient = [0, 0, z]
    ds.ImageOrientationPatient = list(orientation)
    ds.PixelSpacing = list(pixel_spacing)
    ds.SliceThickness = 1.0
    ds.Rows = ds.Columns = size
    ds.SamplesPerPixel = 1
    ds.PhotometricInterpretation = "MONOCHROME2"
    ds.BitsAllocated = ds.BitsStored = 16
    ds.HighBit = 15
    ds.PixelRepresentation = 1
    ds.RescaleSlope, ds.RescaleIntercept = rescale
    ds.PixelData = np.full((size, size), value, dtype=np.int16).tobytes()
    ds.save_as(path, enforce_file_format=True)


@pytest.fixture
def make_series(tmp_path):
    """make_series("name", n) -> directory with n slices from z = -100 upward; slice i has pixel value 10 * i."""

    def make(name="series", n=5, step=2.5, series_uid="1.2.826.0.1.1"):
        directory = tmp_path / name
        directory.mkdir()
        for i in range(n):
            # File names run opposite to z: reading in name order would give a reversed volume.
            write_slice(directory / f"{n - i:03}.dcm", z=-100 + i * step, value=10 * i, series_uid=series_uid)
        return directory

    return make


@pytest.fixture
def database(tmp_path, monkeypatch):
    """Empty tables from schema.sql in the TEST_DATABASE_URL database, with DATA_DIR in a temporary folder."""
    monkeypatch.setattr(settings, "database_url", DATABASE_URL)
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    close_pool()
    with pool().connection() as conn:
        conn.execute("DROP TABLE IF EXISTS jobs, series CASCADE")
        schema = (Path(__file__).parents[1] / "schema.sql").read_text()
        conn.execute(cast(LiteralString, schema))  # our own file, not user input
    yield
    close_pool()


def expire(job_id):
    with pool().connection() as conn:
        conn.execute("UPDATE jobs SET lease_expires_at = now() - interval '1 second' WHERE id = %s", (job_id,))


def make_due(job_id):
    with pool().connection() as conn:
        conn.execute("UPDATE jobs SET run_after = now() - interval '1 second' WHERE id = %s", (job_id,))
