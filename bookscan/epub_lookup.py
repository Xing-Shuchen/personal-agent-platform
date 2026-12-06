"""Shared EPUB queries for Librarian's local and remote processing modes."""
from __future__ import annotations

import unicodedata
from pathlib import Path
from xml.etree import ElementTree as ET
from zipfile import ZipFile


def normalized(text: str) -> tuple[str, list[int]]:
    chars, mapping = [], []
    for offset, char in enumerate(text):
        for item in unicodedata.normalize("NFKC", char).casefold():
            if item.isalnum():
                chars.append(item)
                mapping.append(offset)
    return "".join(chars), mapping


def opf_metadata(path: Path) -> dict:
    values: dict[str, list[str]] = {}
    with ZipFile(path) as archive:
        for name in archive.namelist():
            if name.lower().endswith(".opf"):
                root = ET.fromstring(archive.read(name))
                for element in root.iter():
                    key = element.tag.split("}")[-1]
                    if key in {"title", "creator", "publisher", "date", "language"} and element.text:
                        values.setdefault(key, []).append(element.text.strip())
                break
    return values


def _position(index, text: str) -> tuple[int, float] | None:
    candidates = index.candidates(text, limit=5)
    if candidates:
        best = candidates[0]
        if best["similarity"] * best["query_coverage"] >= .55:
            return best["spine_index"], float(best["start"])
    return None


def lookup(path: Path, queries: list[dict]) -> list:
    """Use one index for all chapter and printed-boundary queries in the batch."""
    if not isinstance(queries, list):
        raise ValueError("EPUB queries must be a list")
    index = None
    results = []
    for query in queries:
        kind = query["kind"]
        if kind == "opf_metadata":
            results.append(opf_metadata(path))
            continue
        texts = query.get("texts")
        if kind not in {"chapter_layout", "printed_boundaries"} or not isinstance(texts, list) or not all(
                isinstance(text, str) for text in texts):
            raise ValueError("invalid EPUB lookup query")
        if index is None:
            from .epub import EpubIndex
            index = EpubIndex(path)
        if kind == "chapter_layout":
            titles = [[chapter["spine_index"], next(
                (line.strip() for line in chapter["text"].splitlines() if line.strip()),
                "章节待核对")] for chapter in index.chapters]
            results.append({"titles": titles, "positions": [_position(index, text) for text in texts]})
        else:
            results.append([any(candidate["similarity"] >= .95 and candidate["query_coverage"] >= .95
                                for candidate in index.candidates(text)) for text in texts])
    return results
