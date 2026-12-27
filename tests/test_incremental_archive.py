"""Offline archive recovery tests with synthetic local rows only."""
from __future__ import annotations

import importlib.util
import json
import os
from contextlib import closing
from pathlib import Path

import pytest

MODULE = Path(__file__).parents[1] / "agents/wechat-archivist/runtime/archive_store.py"
spec = importlib.util.spec_from_file_location("archive_store", MODULE)
archive_store = importlib.util.module_from_spec(spec)
spec.loader.exec_module(archive_store)
Archive = archive_store.Archive


def row(local_id=1, table="sample"):
    return {"local_id": local_id, "table": table, "value": "合成记录", "captured_at": "first"}


def exported(root):
    return [json.loads(raw) for raw in (root / "messages.jsonl").read_bytes().splitlines()]


@pytest.mark.parametrize("failure", ["append", "after_fsync", "staged", "replaced"])
def test_archive_projection_recovers_after_each_interruption(tmp_path, monkeypatch, failure):
    with closing(Archive(tmp_path, "source-a")) as archive:
        assert archive.commit([row()]) == 1
        before = archive.messages.stat().st_ino
        replace = os.replace

        def interrupt(*args):
            raise OSError("interrupted")

        def partial(stream, after):
            encoded = json.dumps(row(2), ensure_ascii=False).encode()
            # Stop partway through the first multibyte character.
            stream.write(encoded[:encoded.index("合".encode()) + 1])
            interrupt()

        def replace_checkpoint(source, target):
            assert Path(target) == archive.checkpoint
            assert json.loads(Path(source).read_bytes()) == {"sample": 2}
            if failure == "replaced":
                replace(source, target)
            interrupt()

        with monkeypatch.context() as patch:
            if failure == "append":
                patch.setattr(archive, "_write_rows", partial)
            elif failure == "after_fsync":
                patch.setattr(archive, "_mark_published", interrupt)
            else:
                patch.setattr(archive_store.os, "replace", replace_checkpoint)
            with pytest.raises(OSError, match="interrupted"):
                archive.commit([row(2)])
        assert archive.watermarks() == {"sample": 2}
        assert archive.messages.stat().st_ino == before

    with closing(Archive(tmp_path, "source-a")) as resumed:
        assert [item["local_id"] for item in exported(tmp_path)] == [1, 2]
        assert json.loads(resumed.checkpoint.read_bytes()) == resumed.watermarks() == {"sample": 2}
        inode = resumed.messages.stat().st_ino
        assert resumed.commit([row(1), row(2), row(3)]) == 1
        assert resumed.messages.stat().st_ino == inode
        assert [item["local_id"] for item in exported(tmp_path)] == [1, 2, 3]
        assert resumed.watermarks() == {"sample": 3}


def test_rows_and_watermarks_roll_back_together(tmp_path):
    def interrupted_batch():
        yield row(9)
        raise RuntimeError("interrupted")

    with closing(Archive(tmp_path, "source")) as archive:
        with pytest.raises(RuntimeError):
            archive.commit(interrupted_batch())
        assert archive.watermarks() == {}
        assert archive.commit([row(1)]) == 1
        assert archive.watermarks() == {"sample": 1}
        assert [item["local_id"] for item in exported(tmp_path)] == [1]


def test_watermarks_are_monotonic_and_scoped_by_source_and_table(tmp_path):
    with closing(Archive(tmp_path, "source-a")) as archive:
        assert archive.commit([row(8), row(2), row(8, "other"), row(8)]) == 3
        assert archive.watermarks() == {"sample": 8, "other": 8}
    with closing(Archive(tmp_path, "source-b")) as archive:
        assert archive.watermarks() == {}
        assert archive.commit([row(8)]) == 1
    (tmp_path / "messages.jsonl").unlink()
    (tmp_path / "checkpoint.json").write_bytes(b"invalid")
    with closing(Archive(tmp_path, "source-a")) as archive:
        assert json.loads(archive.checkpoint.read_text()) == {"sample": 8, "other": 8}
        assert [item["archive_source_id"] for item in exported(tmp_path)] == ["source-a"] * 3 + ["source-b"]


def test_legacy_archive_with_a_lagging_checkpoint_and_replay_is_adopted_once(tmp_path):
    rows = [row(1), row(2), dict(row(2), captured_at="later")]
    (tmp_path / "messages.jsonl").write_text("".join(json.dumps(item) + "\n" for item in rows))
    (tmp_path / "checkpoint.json").write_text('{"sample": 1}')
    with closing(Archive(tmp_path, "source")) as archive:
        assert archive.watermarks() == {"sample": 2}
        assert archive.commit([row(2), row(3)]) == 1
        assert [item["local_id"] for item in exported(tmp_path)] == [1, 2, 3]


@pytest.mark.parametrize("suffix", [b"broken", json.dumps(dict(row(), value="different")).encode()])
def test_bad_or_ambiguous_legacy_rows_do_not_partially_migrate(tmp_path, suffix):
    original = json.dumps(row()).encode() + b"\n" + suffix
    path = tmp_path / "messages.jsonl"
    path.write_bytes(original)
    with pytest.raises(ValueError, match="row 2"):
        Archive(tmp_path, "source")
    assert path.read_bytes() == original
    path.write_text(json.dumps(row(3)))
    with closing(Archive(tmp_path, "source")) as archive:
        assert archive.watermarks() == {"sample": 3}
        assert [item["local_id"] for item in exported(tmp_path)] == [3]


def test_external_archive_changes_are_preserved_for_manual_review(tmp_path):
    with closing(Archive(tmp_path, "source")) as archive:
        archive.commit([row()])
        assert (tmp_path / "archive.sqlite").stat().st_mode & 0o077 == 0
    path = tmp_path / "messages.jsonl"
    edited = path.read_bytes() + b'{"unmanaged":true}\n'
    path.write_bytes(edited)
    with pytest.raises(ValueError, match="unexpected data"):
        Archive(tmp_path, "source")
    assert path.read_bytes() == edited


def test_abrupt_exit_after_archive_fsync_replays_from_sqlite_only_once(tmp_path):
    import subprocess
    import sys

    program = """
from archive_store import Archive
from pathlib import Path
import os, sys
store = Archive(Path(sys.argv[1]), "example")
store._mark_published = lambda *args: os._exit(17)
store.commit([{"table": "events", "local_id": 7, "value": "example"}])
"""
    child = subprocess.run([sys.executable, "-c", program, str(tmp_path)],
                            cwd=MODULE.parent, timeout=15, check=False)
    assert child.returncode == 17
    assert json.loads((tmp_path / "checkpoint.json").read_bytes()) == {}
    with closing(Archive(tmp_path, "example")) as archive:
        assert archive.watermarks() == {"events": 7}
        assert json.loads(archive.checkpoint.read_bytes()) == {"events": 7}
        assert archive.commit([{"table": "events", "local_id": 7, "value": "example"}]) == 0
        assert len(exported(tmp_path)) == 1
