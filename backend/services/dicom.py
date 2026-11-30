"""DICOM reading and image rendering: plain functions on files and numpy arrays. No database, no HTTP."""

import io
from dataclasses import dataclass, field
from math import isfinite
from pathlib import Path
from typing import Any

import numpy as np
import pydicom
from PIL import Image
from pydicom.dataset import Dataset
from pydicom.errors import InvalidDicomError
from pydicom.multival import MultiValue
from pydicom.pixels.processing import apply_modality_lut
from pydicom.valuerep import DSfloat

from core.config import settings
from core.errors import InvalidInput
from services.storage import open_slice, series_files

# Every image file must carry the geometry the viewer needs; one without it is reported, not skipped.
REQUIRED_TAGS = ("SeriesInstanceUID", "ImagePositionPatient", "ImageOrientationPatient", "Rows", "Columns")

# The only non-DICOM files a series folder may contain; any other unreadable file fails the series.
ANCILLARY_SUFFIXES = frozenset(
    {".txt", ".md", ".pdf", ".csv", ".json", ".xml", ".html", ".htm", ".jpg", ".jpeg", ".png", ".gif", ".bmp", ".log"}
)

# The byte format of a stored sagittal plane, kept next to it in series.sagittal_encoding (the only one schema allows).
SAGITTAL_ENCODING = "float32le"
SAGITTAL_DTYPE = np.dtype("<f4")  # keeps fractional HU from RescaleSlope/Intercept


@dataclass(frozen=True, slots=True)
class SliceHeader:
    """The per-file tags validate_geometry checks, kept from the one header read (values as pydicom gives them)."""

    position: MultiValue[DSfloat]  # ImagePositionPatient: x, y, z of the first pixel, in mm
    orientation: MultiValue[DSfloat]  # ImageOrientationPatient: row and column direction cosines
    modality: str | None
    frames: int  # NumberOfFrames; 1 when absent or empty
    photometric: str | None
    rows: int
    columns: int
    pixel_spacing: Any  # [] when absent


@dataclass(frozen=True, slots=True)
class SeriesInfo:
    series_uid: str
    study_uid: str
    patient_id: str | None
    study_description: str | None
    series_description: str | None
    modality: str | None
    pixel_spacing: list[float] | None  # [row, column] mm
    slice_thickness: float | None
    spacing_between_slices: float | None  # the header tag, as written
    slice_spacing: float  # measured: median distance between slice positions
    rows: int
    columns: int
    z_positions: list[float]  # ascending: index 0 is the most inferior slice
    files: list[str]  # same order as z_positions
    headers: list[SliceHeader] = field(default_factory=list, repr=False)  # same order; not stored in the database


def read_series(directory: Path) -> SeriesInfo:
    """Extract headers. validate_geometry runs separately, after ingestion commits them, so they stay searchable."""
    slices: list[tuple[float, Path, SliceHeader]] = []
    first: Dataset | None = None  # series-level tags come from the first image file in name order
    series_uids: set[str] = set()
    for path in sorted(series_files(directory=directory)):  # for reproducible order, not filesystem order
        parsed = _read_slice(path=path)
        if parsed is None:
            continue
        ds, header = parsed
        if first is None:
            first = ds
        series_uids.add(ds.SeriesInstanceUID)
        slices.append((float(ds.ImagePositionPatient[2]), path, header))

    if first is None:
        raise InvalidInput(f"No DICOM images with position data in {directory.name}")
    if len(series_uids) > 1:
        raise InvalidInput(f"Expected one series per directory, found {len(series_uids)}")
    if len(slices) < 2:
        raise InvalidInput("A volume needs at least 2 slices")

    # Volume order comes from the patient position, never from file names or InstanceNumber.
    slices.sort(key=lambda item: item[0])
    z = [position for position, _, _ in slices]
    steps = np.diff(z)

    return SeriesInfo(
        series_uid=str(first.SeriesInstanceUID),
        study_uid=str(first.get("StudyInstanceUID", "")),
        patient_id=first.get("PatientID") or None,
        study_description=first.get("StudyDescription") or None,
        series_description=first.get("SeriesDescription") or None,
        modality=first.get("Modality") or None,
        pixel_spacing=[float(v) for v in first.PixelSpacing] if "PixelSpacing" in first else None,
        slice_thickness=_optional_float(ds=first, keyword="SliceThickness"),
        spacing_between_slices=_optional_float(ds=first, keyword="SpacingBetweenSlices"),
        slice_spacing=float(np.median(steps)),
        rows=int(first.Rows),
        columns=int(first.Columns),
        z_positions=z,
        files=[str(path) for _, path, _ in slices],
        headers=[header for _, _, header in slices],
    )


def _read_slice(*, path: Path) -> tuple[Dataset, SliceHeader] | None:
    """Read one slice header, returning None for non-image or allowed ancillary files."""
    try:
        with open_slice(path=path) as stream:
            ds = pydicom.dcmread(fp=stream, stop_before_pixels=True)
    except InvalidDicomError:
        if _is_ancillary(path=path):
            return None
        # DICOM files often have no extension, so any other unreadable file may be a slice cut short.
        raise InvalidInput(
            f"{path.name} is not a readable DICOM file (empty or truncated?). "
            f"Besides DICOM, a series folder may hold only {', '.join(sorted(ANCILLARY_SUFFIXES))} files"
        ) from None
    except (InvalidInput, OSError, MemoryError):
        raise  # storage or memory trouble, not bad data: the job decides whether to retry
    except Exception as exc:
        raise InvalidInput(f"{path.name}: unreadable DICOM header ({type(exc).__name__}: {exc})") from None
    _check_deidentified(ds=ds, name=path.name)
    if not _is_image(ds=ds):
        return None  # a DICOM object without pixels: a DICOMDIR, a structured report, ...
    # pydicom returns a truncated file's header without complaint: a dropped end slice would still look regular.
    missing = [tag for tag in REQUIRED_TAGS if tag not in ds]
    if missing:
        raise InvalidInput(f"{path.name} is missing {', '.join(missing)} (truncated or incomplete image?)")
    header = SliceHeader(
        position=ds.ImagePositionPatient,
        orientation=ds.ImageOrientationPatient,
        modality=ds.get("Modality"),
        frames=_frame_count(ds=ds),
        photometric=ds.get("PhotometricInterpretation"),
        rows=int(ds.Rows),
        columns=int(ds.Columns),
        pixel_spacing=ds.get("PixelSpacing", []),
    )
    return ds, header


def _optional_float(*, ds: Dataset, keyword: str) -> float | None:
    """Return a numeric DICOM tag as float, or None when absent or empty."""
    value = ds.get(keyword)
    return float(value) if value not in (None, "") else None


def _is_ancillary(*, path: Path) -> bool:
    """A document, picture or dotfile (such as .DS_Store) filed next to the slices."""
    return path.suffix.lower() in ANCILLARY_SUFFIXES or path.name.startswith(".")


def _check_deidentified(*, ds: Dataset, name: str) -> None:
    """Upstream anonymization is assumed, so absent tags pass; only a file that says it still holds PHI is refused."""
    if str(ds.get("PatientIdentityRemoved", "")).strip().upper() == "NO":
        raise InvalidInput(f"{name} is not de-identified (PatientIdentityRemoved is NO); anonymize the series first")
    if str(ds.get("BurnedInAnnotation", "")).strip().upper() == "YES":
        raise InvalidInput(
            f"{name} has patient details burned into the pixels (BurnedInAnnotation is YES); anonymize it first"
        )


def _frame_count(*, ds: Dataset) -> int:
    """NumberOfFrames, or 1 when the tag is absent or empty. Not `or 1`: a stated 0 must stay 0 and be rejected."""
    value = ds.get("NumberOfFrames")
    return 1 if value in (None, "") else int(value)


def _is_image(*, ds: Dataset) -> bool:
    """Image instances must be complete slices. A file whose SOP class is unreadable counts as a broken image."""
    sop_class = ds.get("SOPClassUID") or ds.file_meta.get("MediaStorageSOPClassUID")
    return "Rows" in ds or sop_class is None or "Image" in sop_class.name


def validate_geometry(*, info: SeriesInfo) -> None:
    """Reject geometry that a middle-column reconstruction cannot represent accurately."""
    _validate_z_positions(positions=np.asarray(info.z_positions, dtype=float), slice_spacing=info.slice_spacing)
    spacing = np.asarray(info.pixel_spacing, dtype=float)
    if spacing.shape != (2,) or not np.all(np.isfinite(spacing)) or np.any(spacing <= 0):
        raise InvalidInput("Pixel spacing must contain two positive finite values")
    _check_frame_size(rows=info.rows, columns=info.columns)  # every slice is checked to match below
    row_mm, column_mm = spacing.tolist()
    axial_size(rows=info.rows, columns=info.columns, row_mm=row_mm, column_mm=column_mm)
    sagittal_size(rows=info.rows, slices=len(info.z_positions), slice_mm=info.slice_spacing, row_mm=row_mm)
    if not info.headers:
        return
    origin = np.asarray(info.headers[0].position[:2], dtype=float)
    for header in info.headers:
        _validate_slice_header(header=header, rows=info.rows, columns=info.columns, spacing=spacing, origin=origin)


def _validate_z_positions(*, positions: np.ndarray, slice_spacing: float) -> None:
    """Ensure slice z positions are finite, distinct, and evenly spaced."""
    steps = np.diff(positions)
    if not np.all(np.isfinite(positions)):
        raise InvalidInput("Slice positions must be finite")
    if np.any(steps < 1e-3):
        raise InvalidInput("Several slices share one z position (more than one acquisition in the directory?)")
    if not np.allclose(steps, slice_spacing, rtol=0.01, atol=0.01):
        raise InvalidInput("Irregular slice spacing requires resampling, which this viewer does not support")


def _validate_slice_header(
    *, header: SliceHeader, rows: int, columns: int, spacing: np.ndarray, origin: np.ndarray
) -> None:
    """Ensure every slice shares the supported axial CT orientation, format, size, spacing, and origin."""
    orientation = np.asarray(header.orientation, dtype=float)
    if orientation.shape != (6,) or not np.allclose(orientation, [1, 0, 0, 0, 1, 0], atol=1e-4, rtol=0):
        raise InvalidInput(
            "The series is not axial in the supported orientation; oblique or flipped data needs resampling"
        )
    if header.modality != "CT" or header.frames != 1:
        raise InvalidInput("The viewer supports single-frame CT images only")
    if header.photometric != "MONOCHROME2":
        raise InvalidInput("The viewer supports MONOCHROME2 images only")
    if (header.rows, header.columns) != (rows, columns):
        raise InvalidInput("Slices have inconsistent image dimensions")
    current_spacing = np.asarray(header.pixel_spacing, dtype=float)
    if current_spacing.shape != (2,) or not np.allclose(current_spacing, spacing):
        raise InvalidInput("Slices have inconsistent pixel spacing")
    xy = np.asarray(header.position[:2], dtype=float)
    if not np.all(np.isfinite(xy)) or not np.allclose(xy, origin, atol=0.01, rtol=0):
        raise InvalidInput("Slice origins are shifted; this volume requires resampling")


def _check_frame_size(rows: int, columns: int) -> None:
    # Each side is bounded too: a 65535 x 64 slice fits the pixel count but could never be drawn.
    if not (
        0 < rows <= settings.max_render_side
        and 0 < columns <= settings.max_render_side
        and rows * columns <= settings.max_frame_pixels
    ):
        raise InvalidInput(
            f"Images of {rows} x {columns} pixels are not supported "
            f"(at most {settings.max_frame_pixels:,} pixels per slice and {settings.max_render_side} per side)"
        )


def load_hu(path: str) -> np.ndarray:
    """One slice in Hounsfield units (RescaleSlope and RescaleIntercept applied)."""
    with open_slice(path=Path(path)) as stream:
        ds = pydicom.dcmread(fp=stream)
    _check_frame_size(rows=int(ds.Rows), columns=int(ds.Columns))
    if _frame_count(ds=ds) != 1:
        raise InvalidInput("The viewer supports single-frame CT images only")
    return apply_modality_lut(arr=ds.pixel_array, ds=ds)


def sagittal(files: list[str], rows: int, columns: int) -> np.ndarray:
    """The analysis: one pass over the pixels, keeping the middle column of every slice -> (num_slices, rows).

    Stored as SAGITTAL_ENCODING (float32): fractional HU stay as they are, as in the axial view."""
    plane = np.empty((len(files), rows), dtype=SAGITTAL_DTYPE)
    for i, path in enumerate(files):
        try:
            hu = load_hu(path=path)
        except (OSError, MemoryError, InvalidInput):
            raise  # storage or memory trouble is for the job to retry; InvalidInput already has its reason
        except Exception as exc:  # e.g. pixel data cut short, which a header-only read cannot notice
            raise InvalidInput(
                f"{Path(path).name}: cannot decode the pixel data ({type(exc).__name__}: {exc})"
            ) from None
        if hu.shape != (rows, columns):
            raise InvalidInput(f"{Path(path).name} has a different image size than the first slice")
        plane[i] = hu[:, columns // 2]
    return plane


def decode_plane(data: bytes, encoding: str | None, num_slices: int, rows: int) -> np.ndarray:
    """A stored sagittal plane, read in the format recorded next to it."""
    if encoding != SAGITTAL_ENCODING or len(data) != num_slices * rows * SAGITTAL_DTYPE.itemsize:
        raise InvalidInput("The stored sagittal plane is unreadable; index the series again")
    return np.frombuffer(data, dtype=SAGITTAL_DTYPE).reshape(num_slices, rows)


def axial_size(*, rows: int, columns: int, row_mm: float, column_mm: float) -> tuple[int, int]:
    return _render_size(width=columns * column_mm / row_mm, height=rows)


def sagittal_size(*, rows: int, slices: int, slice_mm: float, row_mm: float) -> tuple[int, int]:
    return _render_size(width=rows, height=slices * slice_mm / row_mm)


def _render_size(width: float, height: float) -> tuple[int, int]:
    """Fit both dimensions to the PNG limit with one scale factor, preserving physical proportions."""
    if not (isfinite(width) and isfinite(height) and width > 0 and height > 0):
        raise InvalidInput("The pixel or slice spacing gives the image no finite positive size")
    scale = min(1.0, settings.max_render_side / max(width, height))
    size = (round(width * scale), round(height * scale))
    if min(size) < 1:
        raise InvalidInput("The physical aspect ratio gives the image a side smaller than one pixel")
    return size


def window_png(hu: np.ndarray, width: float, level: float, size: tuple[int, int] | None = None) -> bytes:
    """Window/level to 8-bit grey (level - width/2 is black, level + width/2 is white), optionally resized, as PNG."""
    if not isfinite(width) or width <= 0 or not isfinite(level):
        raise InvalidInput("Window width must be positive and finite; level must be finite")
    grey = hu.astype(np.float32)  # one working copy, then in place; float32 holds int16 HU and float32 planes
    grey -= level - width / 2
    grey *= 255
    grey /= width  # after the multiply, so level + width/2 lands on exactly 255
    np.clip(grey, 0, 255, out=grey)
    image = Image.fromarray(grey.astype(np.uint8))
    if size and size != image.size:
        image = image.resize(size=size, resample=Image.Resampling.BILINEAR)
    buffer = io.BytesIO()
    image.save(fp=buffer, format="PNG")
    return buffer.getvalue()
