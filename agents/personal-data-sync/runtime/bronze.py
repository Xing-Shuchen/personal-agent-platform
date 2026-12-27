"""Shared source boundaries for ingestion and selective Bronze erasure."""

from __future__ import annotations

import csv
import email.parser
import hashlib
import io
import json
import os
import re
import sqlite3
import tempfile
from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from typing import NamedTuple


class Unit(NamedTuple):
    anchor: str
    start: int
    end: int
    digest: str
    occurrence: int = 0

    def anonymous_key(self, system: str, ref: str) -> str:
        # Moving another record must not change this key. Only count repeats
        # of the very same content, so genuine duplicate lines stay distinct.
        identity = (system, ref.rpartition("#")[0], self.digest, self.occurrence)
        return "sha256:" + hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def digest(text: str) -> str:
    # Text ingestors use universal newlines. Preserve the original bytes on disk.
    normalized = text.replace("\r\n", "\n").replace("\r", "\n").rstrip("\n")
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def jsonl_units(text: str) -> Iterator[Unit]:
    start = 0
    counts: Counter[str] = Counter()
    for n, line in enumerate(io.StringIO(text, newline=""), 1):
        end = start + len(line)
        fingerprint = digest(line)
        yield Unit(f"L{n}", start, end, fingerprint, counts[fingerprint])
        counts[fingerprint] += 1
        start = end


def csv_units(text: str, *, strict: bool = False) -> Iterator[Unit]:
    """Match DictReader's ordinal, skipping blank records and spanning quoted newlines."""
    stream = io.StringIO(text, newline="")
    rows = csv.reader(stream, strict=strict)
    if next(rows, None) is None:
        return
    start = stream.tell()
    header = text[:start].removeprefix("\ufeff")
    n = 1
    for row in rows:
        end = stream.tell()
        if row:
            n += 1
            yield Unit(f"L{n}", start, end, digest(header + text[start:end]))
        start = end


_EVENT_BOUNDARY = re.compile(r"^(BEGIN|END):VEVENT[ \t]*(?:\r?\n|\Z)", re.MULTILINE)


def calendar_units(text: str) -> Iterator[Unit]:
    """Keep nested VALARM, folded lines and all non-event components intact."""
    start = None
    n = 0
    counts: Counter[str] = Counter()
    for boundary in _EVENT_BOUNDARY.finditer(text):
        if boundary[1] == "BEGIN" and start is None:
            start = boundary.start()
        elif boundary[1] == "END" and start is not None:
            end = boundary.end()
            fingerprint = digest(text[start:end])
            yield Unit(f"vevent={n}", start, end, fingerprint, counts[fingerprint])
            counts[fingerprint] += 1
            start = None
            n += 1
        else:
            raise ValueError("invalid VEVENT boundaries in calendar source")
    if start is not None:
        raise ValueError("incomplete VEVENT in calendar source")


def event_fields(block: str) -> dict[str, str]:
    fields = {}
    depth = 0
    for line in re.sub(r"\r?\n[ \t]", "", block).splitlines():
        if ":" in line:
            key, value = line.split(":", 1)
            name = key.split(";")[0].strip().upper()
            if name == "BEGIN":
                depth += 1
            elif name == "END":
                depth -= 1
            elif depth == 1:
                fields[name] = value.strip()
    return fields


def event_native_id(uid: str, fields: dict[str, str]) -> str:
    return f"{uid}_{fields.get('RECURRENCE-ID', '')}".strip("_")


class MovedRecord(NamedTuple):
    ref: str
    digest: str | None


class FileEdit(NamedTuple):
    path: Path
    before: bytes
    after: bytes | None
    moved: dict[str, MovedRecord]
    legacy_keys: dict[str, str]
    bucket_refs: dict[str, str | None]


def _legacy_match(row: sqlite3.Row, path: Path, text: str, unit: Unit) -> bool:
    """Pre-migration records need an independent identity, never just an ordinal."""
    body = text[unit.start:unit.end]
    if path.suffix == ".ics":
        fields = event_fields(body)
        uid = fields.get("UID")
        native_id = event_native_id(uid, fields) if uid else None
    elif path.suffix == ".csv":
        header = next(csv.reader(io.StringIO(text.removeprefix("\ufeff"), newline="")))
        data = next(csv.DictReader(io.StringIO(body, newline=""), fieldnames=header))
        if row["entity_type"] == "ecommerce_order":
            system = data.get("platform")
            native_id = data.get("order_id")
        else:
            system = data.get("system") or data.get("source_system") or data.get("broker")
            native_id = data.get("native_id") or data.get("交易单号")
        if (system or path.stem).strip() != row["source_system"]:
            return False
    else:
        item = json.loads(body)
        if not isinstance(item, dict):
            return False
        default_system = "mobile_thought_capture" if row["entity_type"] == "fleeting_thought" else "health_connect"
        if (item.get("system") or default_system) != row["source_system"]:
            return False
        native_id = item.get("native_id")
        if not native_id and not row["source_native_id"] and row["entity_type"] == "fleeting_thought":
            # Older mobile exports may carry only a timestamp and the original text.
            return (item.get("occurred_at") == row["occurred_at"]
                    and (item.get("raw_text") or item.get("text")) == row["thought_text"])
    return bool(native_id) and str(native_id).strip() == row["source_native_id"]


def _edit_file(path: Path, rel: str, rows: list[sqlite3.Row], targets: set[str]) -> FileEdit:
    original = path.read_bytes()
    if path.suffix == ".eml" and len(rows) == 1:
        row = rows[0]
        if row["source_raw_ref"] == rel and row["source_channel"] == "imap_maildir":
            if row["digest"]:
                matches = row["digest"] == hashlib.sha256(original).hexdigest()
            else:
                header = email.parser.BytesHeaderParser().parsebytes(original)
                msg_id = (header.get("Message-ID") or "").strip("<> ")
                matches = bool(msg_id) and msg_id == row["source_native_id"]
            if matches:
                return FileEdit(path, original, None, {}, {}, {})
    channel = {".jsonl": "syncthing_jsonl", ".csv": "csv_drop", ".ics": "caldav_ics"}.get(path.suffix)
    if not channel:
        raise ValueError(f"cannot safely purge shared or unverified source: {rel}")

    text = original.decode("utf-8")
    if path.suffix == ".ics":
        units = list(calendar_units(text))
    elif path.suffix == ".csv":
        units = list(csv_units(text, strict=True))
    else:
        units = list(jsonl_units(text))

    by_anchor = {unit.anchor: unit for unit in units}
    remove = set()
    for row in rows:
        if row["record_id"] not in targets:
            continue
        anchor = row["source_raw_ref"].removeprefix(rel + "#")
        unit = by_anchor.get(anchor)
        if not unit or row["source_channel"] != channel or row["entity_type"] == "daily_health_summary":
            raise ValueError(f"missing or aggregate source unit: {rel}#{anchor}")
        matches = (row["digest"] == unit.digest if row["digest"]
                   else _legacy_match(row, path, text, unit))
        if not matches:
            raise ValueError(f"source changed or cannot be verified: {rel}#{anchor}")
        remove.add(anchor)

    # Apply all removals to the same snapshot. Keep bytes outside selected spans,
    # including BOM, blank lines, CSV quoting, other calendar components and CRLF.
    parts = []
    cursor = 0
    surviving = {}
    for unit in units:
        if unit.anchor in remove:
            parts.append(text[cursor:unit.start])
            cursor = unit.end
        else:
            surviving[unit.anchor] = units[len(surviving)].anchor
    parts.append(text[cursor:])
    moved = {}
    for row in rows:
        if row["record_id"] in targets:
            continue
        anchor = row["source_raw_ref"].removeprefix(rel + "#")
        if anchor not in surviving:
            raise ValueError(f"ambiguous or shared source unit: {rel}#{anchor}")
        if surviving[anchor] != anchor:
            unit = by_anchor[anchor]
            fingerprint = row["digest"]
            if fingerprint and fingerprint != unit.digest:
                raise ValueError(f"surviving source changed: {rel}#{anchor}")
            if not fingerprint and row["entity_type"] != "daily_health_summary":
                if not _legacy_match(row, path, text, unit):
                    raise ValueError(f"cannot verify surviving source: {rel}#{anchor}")
                fingerprint = unit.digest
            moved[row["record_id"]] = MovedRecord(f"{rel}#{surviving[anchor]}", fingerprint)
    # Upgrade positional keys only after independently verifying the old rows.
    # Both survivors and tombstones must recognize replays of earlier versions.
    legacy_keys = {}
    if path.suffix == ".jsonl":
        for row in rows:
            rid = row["record_id"]
            if not row["digest"] and not row["source_native_id"] and (rid in targets or rid in moved):
                ref = row["source_raw_ref"]
                unit = by_anchor[ref.removeprefix(rel + "#")]
                legacy_keys[rid] = unit.anonymous_key(row["source_system"], ref)
    # Most contributing step buckets have no individual Silver row. They
    # still move when a sleep session in the same file is erased.
    bucket_refs: dict[str, str | None] = {}
    if rel.startswith("bronze/health/") and path.suffix == ".jsonl":
        bucket_refs = {f"{rel}#{old}": f"{rel}#{new}" for old, new in surviving.items() if old != new}
        bucket_refs.update({f"{rel}#{anchor}": None for anchor in remove})
    return FileEdit(path, original, "".join(parts).encode("utf-8"), moved, legacy_keys, bucket_refs)


def rebase_step_sources(conn: sqlite3.Connection, edits: list[FileEdit]) -> None:
    mapping = {ref: new for edit in edits for ref, new in edit.bucket_refs.items()}
    if not mapping:
        return
    for row in conn.execute("SELECT record_id,payload_json FROM records WHERE entity_type='daily_health_summary'"):
        payload = json.loads(row["payload_json"])
        refs = payload.get("source_refs", [])
        rebased = [mapping.get(ref, ref) for ref in refs]
        if None in rebased:
            raise ValueError("cannot remove a source shared with a daily step summary")
        if rebased != refs:
            payload["source_refs"] = rebased
            conn.execute("UPDATE records SET payload_json=? WHERE record_id=?",
                         (json.dumps(payload, ensure_ascii=False), row["record_id"]))


def plan_purge(root: Path, conn: sqlite3.Connection, targets: dict[str, str]) -> list[FileEdit]:
    """Preflight the entire request, including references outside the selection."""
    root = root.resolve()
    if any(not ref.startswith("bronze/") for ref in targets.values()):
        raise ValueError("cannot purge a source outside the managed Bronze directory")
    files = {ref.partition("#")[0] for ref in targets.values()}
    edits = []
    ids = set(targets)
    for rel in sorted(files):
        path = root / rel
        if path.resolve() != path or not path.is_file():
            raise ValueError(f"missing or indirect source: {rel}")
        # The indexed range [rel + '#', rel + '$') covers exactly this file's
        # anchors, including hidden records, without scanning the entire store.
        rows = conn.execute(
            """SELECT r.record_id, r.source_raw_ref, r.source_channel, r.source_native_id,
                      r.source_system, r.entity_type, r.occurred_at, u.digest,
                      CASE WHEN u.digest IS NULL AND r.entity_type = 'fleeting_thought'
                           THEN json_extract(r.payload_json, '$.raw_text') END AS thought_text
               FROM records r LEFT JOIN bronze_units u USING(record_id)
               WHERE r.source_raw_ref = ? OR (r.source_raw_ref >= ? AND r.source_raw_ref < ?)""",
            (rel, rel + "#", rel + "$"),
        ).fetchall()
        edits.append(_edit_file(path, rel, rows, ids))
    return edits


def replace_source(path: Path, expected: bytes | None, replacement: bytes | None) -> None:
    """Publish a complete replacement, or restore the original during rollback."""
    def check_source() -> None:
        if path.is_symlink() or path.read_bytes() != expected:
            raise ValueError(f"source changed during purge: {path.name}")

    if replacement is None:
        check_source()
        path.unlink()
        return
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(replacement)
            f.flush()
            os.fsync(f.fileno())
        if expected is None:
            os.link(tmp, path)
        else:
            check_source()
            os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)
