"""The PAP side of the v0.1.0 revision journal contract runs in a clean checkout."""
from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[1]
JOURNAL = REPO / "tests/fixtures/historian/revisions.jsonl"


@pytest.fixture
def adapter(tmp_path, monkeypatch):
    monkeypatch.setenv("PERSONAL_HISTORIAN_ROOT", str(tmp_path / "no-handoff"))
    monkeypatch.setenv("PERSONAL_HISTORIAN_COLLECTION_ROOT", str(tmp_path / "no-collections"))
    monkeypatch.setenv("PERSONAL_HISTORIAN_REVISIONS", str(JOURNAL.parent))
    monkeypatch.setenv("PERSONAL_HISTORIAN_DOMAIN", "personal")
    monkeypatch.setenv("PAP_AGENT_STATE_DIR", str(tmp_path / "state"))
    path = REPO / "agents/personal-historian/runtime/historian.py"
    spec = importlib.util.spec_from_file_location("journal_adapter", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_revision_envelopes_supply_the_reconstruction_watermark(adapter):
    records, watermarks = adapter._discover_collection_state()
    assert not records
    assert watermarks["reconstruction"].isoformat() == "2026-10-03T00:00:00+00:00"


def test_revision_envelopes_bind_only_the_current_event_to_the_prepared_card(adapter, monkeypatch):
    # The optional handoff suite replays this very file through RevisionStore.
    current = {}
    for line in JOURNAL.read_text(encoding="utf-8").splitlines():
        envelope = json.loads(line)
        record = envelope["record"]
        raw = json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
        assert envelope["store_schema_version"] == "0.1.0"
        assert hashlib.sha256(raw).hexdigest() == envelope["record_digest"]
        current[record["revision_id"]] = record
    events = [record for record in current.values() if record["revision"]["status"] == "current"]
    assert len(events) == 1

    def revisions(root, *, domain):
        assert root == JOURNAL.parent and domain == "personal"
        return SimpleNamespace(get_current_revisions=lambda: events)

    monkeypatch.setattr(adapter, "RevisionStore", revisions, raising=False)
    monkeypatch.setattr(adapter, "_store", lambda: SimpleNamespace(latest=lambda key: None))
    result = adapter.prepare({"skill": "historian-event-card", "run_id": "fixture", "args": {}})
    assert result["status"] == "ready"
    assert result["metadata"]["event_cards_pending"] == 1
    prepared = json.loads(adapter._prepared_path("fixture").read_text())
    fixed, = prepared["cards"]
    assert fixed == {
        "event_card_id": "event-card:fixture-week", "revision": 1,
        "event_ref": {"artifact_id": "event:fixture-week", "revision": 2,
                      "content_hash": envelope["record_digest"]},
    }
    assert "合成测试记录 2" in result["input_text"]
    assert "合成测试记录 1" not in result["input_text"]
