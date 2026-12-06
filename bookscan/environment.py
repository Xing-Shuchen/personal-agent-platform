"""Report installed distributions without importing OCR or EPUB libraries."""
from __future__ import annotations

import importlib.metadata

from . import __version__


def package_versions() -> dict[str, str]:
    versions = {}
    for name in ("bookscan", "paddleocr", "paddlepaddle", "paddlepaddle-gpu", "paddlex",
                 "opencv-contrib-python", "opencv-python", "numpy", "pillow", "rapidfuzz", "lxml"):
        try:
            versions[name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            continue
    versions.setdefault("bookscan", __version__)
    return versions
