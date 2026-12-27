"""Transactional storage for already exported rows. The caller holds the state lock."""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
from collections.abc import Iterable
from contextlib import contextmanager
from pathlib import Path


_SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    seq INTEGER PRIMARY KEY, source_id TEXT NOT NULL, table_name TEXT NOT NULL,
    local_id INTEGER NOT NULL, payload TEXT NOT NULL,
    UNIQUE (source_id, table_name, local_id)
);
CREATE TABLE IF NOT EXISTS watermarks (
    source_id TEXT NOT NULL, table_name TEXT NOT NULL, last_id INTEGER NOT NULL,
    PRIMARY KEY (source_id, table_name)
);
CREATE TRIGGER IF NOT EXISTS advance_watermark AFTER INSERT ON messages
BEGIN
    INSERT INTO watermarks VALUES (NEW.source_id, NEW.table_name, NEW.local_id)
    ON CONFLICT(source_id, table_name) DO UPDATE SET last_id = MAX(last_id, excluded.last_id);
END;
CREATE TABLE IF NOT EXISTS projection (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    last_seq INTEGER NOT NULL, byte_count INTEGER NOT NULL, file_tag TEXT
);
"""


@contextmanager
def _replace_file(path: Path):
    """A torn export never replaces a usable view."""
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}-", delete=False) as stream:
        staged = Path(stream.name)
        try:
            yield stream
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(staged, path)
            directory = os.open(path.parent, os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            staged.unlink(missing_ok=True)


class Archive:
    def __init__(self, directory: Path, source_id: str):
        self.source_id = source_id
        self.messages = directory / "messages.jsonl"
        self.checkpoint = directory / "checkpoint.json"
        path = directory / "archive.sqlite"
        os.close(os.open(path, os.O_WRONLY | os.O_CREAT, 0o600))
        self.db = sqlite3.connect(path)
        try:
            self.db.execute("PRAGMA synchronous=FULL")
            self.db.executescript(_SCHEMA)
            if self.db.execute("SELECT 1 FROM projection").fetchone() is None:
                self._adopt_legacy()
            # Replay an interrupted projection before the next input is read.
            self.publish()
        except BaseException:
            self.db.close()
            raise

    def close(self) -> None:
        self.db.close()

    def _insert(self, record: dict, *, legacy: bool = False) -> int:
        source = record.get("archive_source_id", self.source_id) if legacy else self.source_id
        table, local_id = record["table"], record["local_id"]
        if not (isinstance(source, str) and source and isinstance(table, str) and table
                and type(local_id) is int):
            raise ValueError("invalid archive row identity")
        item = dict(record, archive_source_id=source)
        payload = json.dumps(item, ensure_ascii=False, allow_nan=False)
        added = self.db.execute(
            "INSERT INTO messages(source_id, table_name, local_id, payload) VALUES(?,?,?,?) "
            "ON CONFLICT(source_id, table_name, local_id) DO NOTHING",
            (source, table, local_id, payload)).rowcount
        if legacy and not added:
            stored = json.loads(self.db.execute(
                "SELECT payload FROM messages WHERE source_id=? AND table_name=? AND local_id=?",
                (source, table, local_id)).fetchone()[0])
            for value in (stored, item):
                value.pop("captured_at", None)
            if stored != item:
                raise ValueError("conflicting legacy archive rows share an identity")
        return added

    def _adopt_legacy(self) -> None:
        # A legacy cursor can lag or lead the archive. Use only rows actually
        # present, including any written immediately before a previous crash.
        with self.db:
            self.db.execute("INSERT INTO projection VALUES(1, 0, -1, NULL)")
            if self.messages.exists():
                with self.messages.open("rb") as stream:
                    for number, line in enumerate(stream, 1):
                        try:
                            self._insert(json.loads(line), legacy=True)
                        except (ValueError, KeyError, TypeError, AttributeError) as exc:
                            raise ValueError(f"cannot adopt legacy archive row {number}") from exc

    def watermarks(self) -> dict[str, int]:
        return dict(self.db.execute(
            "SELECT table_name,last_id FROM watermarks WHERE source_id=? ORDER BY table_name",
            (self.source_id,)))

    def commit(self, records: Iterable[dict]) -> int:
        with self.db:
            count = sum(self._insert(record) for record in records)
        self.publish()
        return count

    def _write_rows(self, stream, after: int) -> int:
        for seq, payload in self.db.execute("SELECT seq,payload FROM messages WHERE seq>? ORDER BY seq", (after,)):
            stream.write((payload + "\n").encode())
            after = seq
        return after

    def _file_tag(self) -> str:
        st = self.messages.stat()
        return f"{st.st_dev}:{st.st_ino}:{st.st_size}:{st.st_mtime_ns}"

    def _verify_prefix(self) -> None:
        """Recover a torn append but never discard independent local edits."""
        with self.messages.open("rb") as stream:
            for (payload,) in self.db.execute("SELECT payload FROM messages ORDER BY seq"):
                expected = (payload + "\n").encode()
                part = stream.read(len(expected))
                if not expected.startswith(part):
                    raise ValueError("archive changed outside the exporter")
                if len(part) < len(expected):
                    return
            if stream.read(1):
                raise ValueError("unexpected data after the committed archive")

    def _mark_published(self, seq: int, size: int) -> None:
        with self.db:
            self.db.execute("UPDATE projection SET last_seq=?, byte_count=?, file_tag=?",
                            (seq, size, self._file_tag()))

    def publish(self) -> None:
        seq, size, tag = self.db.execute("SELECT last_seq,byte_count,file_tag FROM projection").fetchone()
        if not self.messages.is_file() or self._file_tag() != tag:
            if size >= 0 and self.messages.exists():
                self._verify_prefix()
            # A partial or unacknowledged append cannot be repeated safely.
            # Rebuild once from committed rows. Normal appends keep the inode
            # stable for downstream byte-offset readers.
            with _replace_file(self.messages) as stream:
                seq = self._write_rows(stream, 0)
                size = stream.tell()
            self._mark_published(seq, size)
        elif self.db.execute("SELECT 1 FROM messages WHERE seq>? LIMIT 1", (seq,)).fetchone():
            with self.messages.open("ab") as stream:
                seq = self._write_rows(stream, seq)
                stream.flush()
                os.fsync(stream.fileno())
                size = stream.tell()
            self._mark_published(seq, size)
        encoded = (json.dumps(self.watermarks(), ensure_ascii=False, indent=2) + "\n").encode()
        if not self.checkpoint.exists() or self.checkpoint.read_bytes() != encoded:
            with _replace_file(self.checkpoint) as stream:
                stream.write(encoded)
