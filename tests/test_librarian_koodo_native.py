from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from agents.librarian.runtime.koodo_native import (
    BOOK_COLUMNS, NOTE_COLUMNS, pending_koodo_reconciliation,
    read_koodo_snapshot, reconcile_koodo_note, sync_koodo_sqlite,
)
from agents.librarian.runtime.pipeline import correct_trace, search
from agents.librarian.runtime.store import Library, LibrarianError


def _source_databases(root: Path) -> tuple[Path, Path]:
    books = root / "books.db"
    notes = root / "notes.db"
    with sqlite3.connect(books) as db:
        db.execute("CREATE TABLE books (key TEXT PRIMARY KEY," +
                   ",".join(f"{name} TEXT" for name in BOOK_COLUMNS[1:]) + ")")
        values = {name: "" for name in BOOK_COLUMNS}
        values.update(key="book-1", name="Synthetic Book", author="Synthetic Author",
                      format="EPUB")
        db.execute(f"INSERT INTO books VALUES({','.join('?' for _ in BOOK_COLUMNS)})",
                   tuple(values[name] for name in BOOK_COLUMNS))
    with sqlite3.connect(notes) as db:
        db.execute("CREATE TABLE notes (key TEXT PRIMARY KEY," +
                   ",".join(f"{name} TEXT" for name in NOTE_COLUMNS[1:]) + ")")
        for key, content in (("note-1", "First passage"), ("note-2", "Second passage")):
            values = {name: "" for name in NOTE_COLUMNS}
            values.update(key=key, bookKey="book-1", text=content,
                          chapter="Chapter One", chapterIndex="1",
                          cfi=json.dumps({"chapterHref": "chapter.xhtml", "xpath": "/p[1]"}),
                          date=json.dumps({"year": 2026, "month": 9, "day": 28}),
                          range=json.dumps({"characterRange": {}}), tag="[]")
            db.execute(f"INSERT INTO notes VALUES({','.join('?' for _ in NOTE_COLUMNS)})",
                       tuple(values[name] for name in NOTE_COLUMNS))
    return books, notes


def test_koodo_source_commit_survives_index_failure(tmp_path: Path,
                                                    monkeypatch) -> None:
    from agents.librarian.runtime import pipeline

    books, notes = _source_databases(tmp_path)
    real_index = pipeline._index_trace
    monkeypatch.setattr(pipeline, "_index_trace", lambda *_: (_ for _ in ()).throw(
        RuntimeError("index unavailable")))
    with Library(tmp_path / "librarian") as lib:
        counts = sync_koodo_sqlite(lib, "owner_a", "reader_1", books, notes)
        assert counts["created"] == 2
        assert lib.db.execute("SELECT COUNT(*) FROM records WHERE model='ReadingTrace'").fetchone()[0] == 2
        assert lib.db.execute("SELECT COUNT(*) FROM trace_index").fetchone()[0] == 0
    monkeypatch.setattr(pipeline, "_index_trace", real_index)
    with Library(tmp_path / "librarian") as lib:
        assert sync_koodo_sqlite(lib, "owner_a", "reader_1", books, notes)["unchanged"] == 2
        assert len(search(lib, "owner_a", "First passage")) == 1


def test_native_koodo_sync_replays_updates_deletes_and_reconciles_user_correction(tmp_path: Path):
    books, notes = _source_databases(tmp_path)
    assert len(read_koodo_snapshot(books, notes)) == 2
    with Library(tmp_path / "librarian") as lib:
        first = sync_koodo_sqlite(lib, "owner_a", "reader_1", books, notes)
        assert first == {"source_notes": 2, "created": 2, "updated": 0,
                         "deleted": 0, "unchanged": 0, "pending": 0}
        assert len(search(lib, "owner_a", "First")) == 1
        first_trace = search(lib, "owner_a", "First")[0]
        second_trace = search(lib, "owner_a", "Second")[0]
        assert first_trace["location"]["epub_cfi"] is None
        assert 'chapterHref' in first_trace["location"]["source_locator"]
        raw, mime = lib.read_trace_evidence("owner_a", first_trace["id"])
        assert mime == "application/json"
        assert json.loads(raw)["note"]["text"] == "First passage"
        assert sync_koodo_sqlite(lib, "owner_a", "reader_1", books, notes)["unchanged"] == 2
        assert len(lib.pending_events("owner_a")) == 2

        with sqlite3.connect(notes) as db:
            db.execute("UPDATE notes SET text='First passage revised' WHERE key='note-1'")
        changed = sync_koodo_sqlite(lib, "owner_a", "reader_1", books, notes)
        assert changed["updated"] == 1 and changed["unchanged"] == 1
        assert lib.get("owner_a", "ReadingTrace", first_trace["id"])["revision"] == 2
        assert search(lib, "owner_a", "First passage revised")[0]["id"] == first_trace["id"]

        corrected = correct_trace(lib, "owner_a", second_trace["id"], 1,
                                  printed_text="User checked second passage",
                                  reason="checked against book")
        with sqlite3.connect(notes) as db:
            db.execute("UPDATE notes SET text='Second passage revised' WHERE key='note-2'")
        conflict = sync_koodo_sqlite(lib, "owner_a", "reader_1", books, notes)
        assert conflict["pending"] == 1
        assert lib.get("owner_a", "ReadingTrace", second_trace["id"]) == corrected
        pending, = pending_koodo_reconciliation(lib, "owner_a")
        assert pending == {"source_id": "reader_1", "note_key": "note-2", "trace_id": second_trace["id"],
                           "trace_revision": 2, "pending_sha256": pending["pending_sha256"]}
        assert len(pending["pending_sha256"]) == 64
        assert pending_koodo_reconciliation(lib, "owner_b") == []
        with pytest.raises(LibrarianError) as denied:
            reconcile_koodo_note(lib, "owner_b", "reader_1", "note-2", 2,
                                 accept_source=False)
        assert denied.value.code == "UNAUTHORIZED"
        retained = reconcile_koodo_note(lib, "owner_a", "reader_1", "note-2", 2,
                                        accept_source=False, expected_pending_sha256=pending["pending_sha256"])
        assert retained["revision"] == 3
        assert retained["content"]["printed_text"]["text"] == "User checked second passage"
        assert json.loads(lib.read_trace_evidence("owner_a", second_trace["id"])[0])["note"]["text"] == "Second passage revised"
        assert pending_koodo_reconciliation(lib, "owner_a") == []

        with sqlite3.connect(notes) as db:
            db.execute("UPDATE notes SET text='Second passage final' WHERE key='note-2'")
        assert sync_koodo_sqlite(lib, "owner_a", "reader_1", books, notes)["pending"] == 1
        seen, = pending_koodo_reconciliation(lib, "owner_a")
        accepted = reconcile_koodo_note(lib, "owner_a", "reader_1", "note-2", 3,
                                        accept_source=True, expected_pending_sha256=seen["pending_sha256"])
        assert accepted["revision"] == 4
        assert accepted["content"]["printed_text"]["text"] == "Second passage final"
        assert pending_koodo_reconciliation(lib, "owner_a") == []

        with sqlite3.connect(notes) as db:
            db.execute("DELETE FROM notes WHERE key='note-1'")
        removed = sync_koodo_sqlite(lib, "owner_a", "reader_1", books, notes)
        assert removed["deleted"] == 1
        assert lib.get("owner_a", "ReadingTrace", first_trace["id"])["status"] == "superseded"
        assert search(lib, "owner_a", "First passage revised") == []
        assert sync_koodo_sqlite(lib, "owner_a", "reader_1", books, notes)["deleted"] == 0

        with sqlite3.connect(notes) as db:
            db.execute("DELETE FROM notes WHERE key='note-2'")
        with pytest.raises(LibrarianError) as empty:
            sync_koodo_sqlite(lib, "owner_a", "reader_1", books, notes)
        assert empty.value.code == "RECONCILIATION_REQUIRED"
        confirmed = sync_koodo_sqlite(lib, "owner_a", "reader_1", books, notes,
                                      allow_empty_source=True)
        assert confirmed["deleted"] == 1
        assert lib.get("owner_a", "ReadingTrace", second_trace["id"])["status"] == "superseded"


def test_native_koodo_rejects_missing_book_before_writing(tmp_path: Path):
    books, notes = _source_databases(tmp_path)
    with sqlite3.connect(notes) as db:
        db.execute("UPDATE notes SET bookKey='missing' WHERE key='note-2'")
    with Library(tmp_path / "librarian") as lib:
        with pytest.raises(LibrarianError) as error:
            sync_koodo_sqlite(lib, "owner_a", "reader_1", books, notes)
        assert error.value.code == "UPSTREAM_FORMAT_UNSUPPORTED"
        assert lib.db.execute("SELECT COUNT(*) FROM records").fetchone()[0] == 0


def test_native_koodo_source_cannot_be_reassigned_to_another_owner(tmp_path: Path):
    books, notes = _source_databases(tmp_path)
    root = tmp_path / "librarian"
    with Library(root) as lib:
        sync_koodo_sqlite(lib, "owner_a", "reader_1", books, notes)
        lib.db.execute("DROP TABLE digital_source_owners")  # pre-migration store
    with Library(root) as lib:
        binding = lib.db.execute("SELECT owner_id FROM digital_source_owners WHERE kind='koodo' "
                                 "AND source_id='reader_1'").fetchone()
        assert binding["owner_id"] == "owner_a"
        with pytest.raises(LibrarianError) as denied:
            sync_koodo_sqlite(lib, "owner_b", "reader_1", books, notes)
        assert denied.value.code == "UNAUTHORIZED"
        assert search(lib, "owner_b", "First passage") == []
        assert lib.db.execute("SELECT COUNT(*) FROM koodo_native_records "
                              "WHERE owner_id='owner_b'").fetchone()[0] == 0


@pytest.mark.parametrize("accept", [True, False])
def test_koodo_decision_rejects_a_newer_source_or_local_revision(tmp_path, accept):
    books, notes = _source_databases(tmp_path)
    with Library(tmp_path / "library") as lib:
        sync_koodo_sqlite(lib, "owner_a", "reader_1", books, notes)
        trace = search(lib, "owner_a", "First passage")[0]
        corrected = correct_trace(lib, "owner_a", trace["id"], 1, printed_text="Manual", reason="checked")

        def change(text):
            with sqlite3.connect(notes) as db:
                db.execute("UPDATE notes SET text=? WHERE key='note-1'", (text,))
            assert sync_koodo_sqlite(lib, "owner_a", "reader_1", books, notes)["pending"] == 1
            entry, = pending_koodo_reconciliation(lib, "owner_a")
            return entry

        first, second = change("Edit A"), change("Edit B")
        assert first["pending_sha256"] != second["pending_sha256"]
        for token, revision in ((None, 2), (first["pending_sha256"], 2), (second["pending_sha256"], 1)):
            with pytest.raises(LibrarianError) as exc:
                reconcile_koodo_note(lib, "owner_a", "reader_1", "note-1", revision,
                                     accept_source=accept, expected_pending_sha256=token)
            assert exc.value.code == "REVISION_CONFLICT"
            assert pending_koodo_reconciliation(lib, "owner_a") == [second]
            assert lib.get("owner_a", "ReadingTrace", trace["id"]) == corrected
        accepted = reconcile_koodo_note(lib, "owner_a", "reader_1", "note-1", second["trace_revision"],
                                        accept_source=accept, expected_pending_sha256=second["pending_sha256"])
        assert accepted["content"]["printed_text"]["text"] == ("Edit B" if accept else "Manual")


@pytest.mark.parametrize("accept", [True, False])
def test_koodo_deletion_replaces_held_edit_and_preserves_retained_text(tmp_path, accept):
    books, notes = _source_databases(tmp_path)
    with Library(tmp_path / "library") as lib:
        def sync():
            return sync_koodo_sqlite(lib, "owner_a", "reader_1", books, notes)

        sync()
        trace = search(lib, "owner_a", "First passage")[0]
        correct_trace(lib, "owner_a", trace["id"], 1, printed_text="Manual", reason="checked")
        with sqlite3.connect(notes) as db:
            db.execute("UPDATE notes SET text='Updated' WHERE key='note-1'")
        assert sync()["pending"] == 1
        edit, = pending_koodo_reconciliation(lib, "owner_a")
        with sqlite3.connect(notes) as db:
            db.execute("CREATE TABLE saved AS SELECT * FROM notes WHERE key='note-1'")
            db.execute("DELETE FROM notes WHERE key='note-1'")
            db.execute("UPDATE notes SET text='Next passage'")
        result = sync()
        assert result["pending"] == result["updated"] == 1
        removal, = pending_koodo_reconciliation(lib, "owner_a")
        assert removal["conflict_type"] == "deletion"
        assert sync()["pending"] == 1
        with pytest.raises(LibrarianError) as conflict:
            reconcile_koodo_note(lib, "owner_a", "reader_1", "note-1", 2,
                                 accept_source=accept, expected_pending_sha256=edit["pending_sha256"])
        assert conflict.value.code == "REVISION_CONFLICT"
        reviewed = reconcile_koodo_note(lib, "owner_a", "reader_1", "note-1", 2,
                                        accept_source=accept, expected_pending_sha256=removal["pending_sha256"])
        assert reviewed["status"] == ("superseded" if accept else "active")
        assert sync()["pending"] == 0
        with sqlite3.connect(notes) as db:
            db.execute("INSERT INTO notes SELECT * FROM saved")
        assert sync()["pending"] == int(not accept)
        assert bool(search(lib, "owner_a", "Manual")) is not accept
        assert bool(search(lib, "owner_a", "Updated")) is accept
