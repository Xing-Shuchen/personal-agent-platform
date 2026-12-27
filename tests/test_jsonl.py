"""Every physical JSONL line is decoded independently."""

import json
import logging

import pytest

from pap import artifact, gate, run
from pap.state import append_jsonl, read_jsonl


@pytest.mark.parametrize("separators", ["\u2028", "\u2029", "\u0085", "\u2028\u2029"])
def test_jsonl_keeps_unicode_paragraphs_in_every_reader(tmp_path, separators):
    body = separators.join(["中文长段落" * 200, "pasted text", "last"])
    log = tmp_path / "audit.jsonl"
    records = [{"agent": "sample", "run_id": "first", "response": body}, {"run_id": "second"}]
    for row in records:
        append_jsonl(log, row)
    assert read_jsonl(log) == run.runs(log) == gate.history(log_path=log) == records
    path = tmp_path / "artifacts.jsonl"
    artifact.append("sample.note", "demo", {"text": body}, log_path=path)
    assert artifact.artifacts(path)[0]["payload"] == {"text": body}


def test_unreadable_lines_are_counted_without_disclosing_or_mutating_bytes(tmp_path, caplog):
    path = tmp_path / "runs.jsonl"
    original = (b'{"ok":1}\r\n{"private":"\xff"}\n[]\n\n{"ok":2}\n{"private":"' +
                "截".encode()[:2])
    path.write_bytes(original)
    with caplog.at_level(logging.WARNING, logger="pap.state"):
        assert read_jsonl(path) == [{"ok": 1}, {"ok": 2}]
    assert "3 invalid" in caplog.text and "private" not in caplog.text
    assert path.read_bytes() == original
    append_jsonl(path, {"ok": 3})
    assert path.read_bytes().startswith(original + b"\n")
    assert read_jsonl(path) == [{"ok": 1}, {"ok": 2}, {"ok": 3}]


def test_valid_unterminated_object_survives_next_append(tmp_path):
    path = tmp_path / "events.jsonl"
    path.write_bytes(json.dumps({"id": 1}).encode())
    append_jsonl(path, {"id": 2})
    assert read_jsonl(path) == [{"id": 1}, {"id": 2}]
