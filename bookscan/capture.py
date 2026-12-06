"""Shared preparation for single-image Librarian runs."""
from __future__ import annotations

import io

SETTINGS = ("selection", "alignment", "page_numbers")
CAPTURE_OPERATIONS = ("exif_transpose",)


def default_manifest_entry() -> dict:
    return {"file": "capture.png", "annotation_regions": [], "bracket_regions": []}


def prepare_capture(original: bytes, reviewed_entry: dict | None) -> tuple[bytes, tuple[int, int], dict]:
    from PIL import Image, ImageOps

    with Image.open(io.BytesIO(original)) as image:
        entry = (reviewed_entry if image.getexif().get(274) in (None, 1) else None)
        oriented = ImageOps.exif_transpose(image).convert("RGB")
    derivative = io.BytesIO()
    oriented.save(derivative, format="PNG")
    return derivative.getvalue(), oriented.size, {**(entry or default_manifest_entry()),
                                                 "file": "capture.png"}
