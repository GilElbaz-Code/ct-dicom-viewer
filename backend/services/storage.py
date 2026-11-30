"""Read series files from the configured DICOM library."""

import os
import stat
import sys
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO

from core.config import settings
from core.errors import InvalidInput


def library_path(path: Path) -> Path:
    root = settings.data_dir.resolve()
    resolved = (root / path).resolve()
    if not resolved.is_relative_to(root):
        raise InvalidInput(f"{path.name} is outside the data directory")
    return resolved


def series_files(directory: Path, ancestors: tuple[Path, ...] = ()) -> Iterator[Path]:
    """Surface listing and stat errors, including when only one subtree is unreadable."""
    directory = library_path(path=directory)
    if directory in ancestors:
        raise InvalidInput(f"Directory cycle at {directory.name}")
    for entry in directory.iterdir():
        target = library_path(path=entry)
        mode = target.stat().st_mode
        if stat.S_ISDIR(mode):
            yield from series_files(directory=target, ancestors=(*ancestors, directory))
        elif stat.S_ISREG(mode):
            yield entry
        else:
            raise InvalidInput(f"{entry.name} is not a regular file")


@contextmanager
def open_slice(path: Path) -> Generator[BinaryIO]:
    """Recheck containment at every header or pixel read, including reads of older stored paths."""
    with library_path(path=path).open("rb") as stream:
        # On the Linux deployment this also checks the opened file if a host path changed during open.
        if sys.platform == "linux":
            target = Path(os.readlink(f"/proc/self/fd/{stream.fileno()}"))
            if not target.is_relative_to(settings.data_dir.resolve()):
                raise InvalidInput(f"{path.name} is outside the data directory")
        yield stream
