"""Reading DICOM and drawing images, on small synthetic slices. No database."""

import io
from pathlib import Path

import numpy as np
import pydicom
import pytest
from PIL import Image

from core.config import settings
from core.errors import InvalidInput
from services import dicom
from tests.conftest import write_slice


@pytest.fixture(autouse=True)
def library(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)  # reads must stay inside the data directory


def test_slices_are_ordered_by_position_not_by_file_name(make_series):
    """File names need not follow the anatomy; the z of ImagePositionPatient does."""
    info = dicom.read_series(directory=make_series(n=3, step=2.5))  # files are named in the opposite order
    assert info.z_positions == [-100, -97.5, -95]
    assert [Path(f).name for f in info.files] == ["003.dcm", "002.dcm", "001.dcm"]
    assert info.slice_spacing == 2.5  # measured from the positions
    assert (info.slice_thickness, info.pixel_spacing, info.rows, info.modality) == (1.0, [0.5, 0.5], 8, "CT")


def test_sagittal_view_is_the_middle_column_of_every_slice(tmp_path):
    """The brief asks for a sagittal image through the middle of the volume."""
    for i in range(3):  # stored value = 100 * column + slice number, so every column is recognisable
        write_slice(tmp_path / f"{i}.dcm", z=2.5 * i, value=100 * np.arange(8) + i)
    info = dicom.read_series(directory=tmp_path)
    plane = dicom.sagittal(files=info.files, rows=info.rows, columns=info.columns)
    # Column 8 // 2 = 4 of each slice, lowest z first, in HU (stored value - 1024).
    assert plane.tolist() == [[400 + i - 1024] * 8 for i in range(3)]


def test_window_and_level_turn_hounsfield_units_into_grey():
    """Width 400, level 40: -160 HU is black, 240 HU is white, and anything brighter is clipped to white."""
    png = dicom.window_png(hu=np.array([[-160.0, 40.0, 240.0, 1000.0]]), width=400, level=40)
    assert np.array(Image.open(io.BytesIO(png))).tolist() == [[0, 127, 255, 255]]


def test_a_file_that_says_it_was_not_de_identified_is_rejected(make_series):
    """De-identification happens upstream, but a file declaring PatientIdentityRemoved = NO must not get in."""
    directory = make_series(n=3)
    ds = pydicom.dcmread(directory / "002.dcm")
    ds.PatientIdentityRemoved = "NO"
    ds.save_as(directory / "002.dcm")
    with pytest.raises(InvalidInput, match="PatientIdentityRemoved"):
        dicom.read_series(directory=directory)
