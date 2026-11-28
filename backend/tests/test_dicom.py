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
    monkeypatch.setattr(settings, "data_dir", tmp_path)


def test_unreadable_subdirectory_cannot_shorten_a_volume(make_series, monkeypatch):
    directory = make_series(n=3)
    nested = directory / "last-slices"
    nested.mkdir()
    (directory / "001.dcm").rename(nested / "001.dcm")
    list_entries = Path.iterdir

    def list_readable(path):
        if path == nested:
            raise PermissionError("Cannot list last-slices")
        return list_entries(path)

    monkeypatch.setattr(Path, "iterdir", list_readable)
    with pytest.raises(PermissionError, match="last-slices"):
        dicom.read_series(directory)


def test_file_links_are_checked_during_indexing_and_pixel_reads(make_series, tmp_path, monkeypatch):
    directory = make_series(n=3)
    monkeypatch.setattr(settings, "data_dir", directory)
    target = directory / "001.dcm"
    link = directory / "linked.dcm"
    try:
        link.symlink_to(target)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip("Creating symbolic links requires Windows Developer Mode or the symlink privilege")
        raise
    assert np.array_equal(dicom.load_hu(str(link)), dicom.load_hu(str(target)))
    external = tmp_path / "external.dcm"
    target.rename(external)
    link.unlink()
    link.symlink_to(external)
    with pytest.raises(InvalidInput, match="outside the data directory"):
        dicom.read_series(directory)
    with pytest.raises(InvalidInput, match="outside the data directory"):
        dicom.load_hu(str(link))


def test_reads_headers_and_sorts_by_position_not_file_name(make_series):
    info = dicom.read_series(make_series(n=5, step=2.5))
    assert info.z_positions == [-100, -97.5, -95, -92.5, -90]
    assert [Path(f).name for f in info.files] == ["005.dcm", "004.dcm", "003.dcm", "002.dcm", "001.dcm"]
    assert info.slice_spacing == 2.5
    assert info.spacing_between_slices is None  # tag absent: the UI shows the measured spacing instead
    assert (info.slice_thickness, info.pixel_spacing, info.rows, info.modality) == (1.0, [0.5, 0.5], 8, "CT")


def test_sagittal_keeps_the_middle_column_of_each_slice_in_z_order(tmp_path):
    for i in range(3):  # file names run opposite to z; stored pixels are 100 * column + slice, so columns differ
        write_slice(tmp_path / f"{3 - i}.dcm", z=-100 + 2.5 * i, value=100 * np.arange(8) + i)
    info = dicom.read_series(tmp_path)
    plane = dicom.sagittal(info.files, info.rows, info.columns)
    assert plane.shape == (3, 8)
    # Column 8 // 2 = 4 of every slice, lowest z first: HU = 100 * 4 + i - 1024.
    assert plane.tolist() == [[-624 + i] * 8 for i in range(3)]


def test_window_maps_level_minus_and_plus_half_width_to_black_and_white():
    png = dicom.window_png(np.array([[-160.0, 40.0, 240.0, 1000.0]]), width=400, level=40)
    assert np.array(Image.open(io.BytesIO(png))).tolist() == [[0, 127, 255, 255]]


@pytest.mark.parametrize(
    ("keyword", "value", "rejected"),
    [
        ("PatientIdentityRemoved", "NO", True),
        ("BurnedInAnnotation", "YES", True),
        ("PatientIdentityRemoved", "YES", False),
        ("BurnedInAnnotation", "NO", False),
    ],
)
def test_rejects_files_that_say_they_hold_patient_details(make_series, keyword, value, rejected):
    directory = make_series(n=3)  # the tags are absent on every slice, which is accepted
    path = directory / "002.dcm"
    ds = pydicom.dcmread(path)
    setattr(ds, keyword, value)
    ds.save_as(path)
    if rejected:
        with pytest.raises(InvalidInput, match=keyword):
            dicom.read_series(directory)
    else:
        assert len(dicom.read_series(directory).files) == 3
