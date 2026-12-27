"""Exact literary Properties are supplied before the model renders the summary."""

import importlib.util
import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml


@pytest.fixture
def weekly(tmp_path, monkeypatch):
    path = Path(__file__).parents[1] / "agents/personal-historian/runtime/historian.py"
    spec = importlib.util.spec_from_file_location("literary_adapter", path)
    adapter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(adapter)
    period_data = {
        "label": "2026-W42", "start": "2026-10-12T00:00:00+08:00",
        "end_exclusive": "2026-10-19T00:00:00+08:00", "timezone": "Asia/Shanghai",
    }
    summary = {"period": period_data, "status": "partial", "revision": 1, "content_hash": "synthetic"}
    monkeypatch.setattr(adapter, "resolve_period", lambda *args: SimpleNamespace(
        label="2026-W42", start=datetime.fromisoformat(period_data["start"]),
        to_dict=lambda: period_data), raising=False)
    monkeypatch.setattr(adapter, "_store", lambda: SimpleNamespace(
        latest=lambda key: summary, is_stale=lambda key: False))
    monkeypatch.setenv("PAP_AGENT_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("PERSONAL_HISTORIAN_OBSIDIAN_VAULT", str(tmp_path / "vault"))
    return adapter, summary


def test_literary_prompt_supplies_exact_required_properties(weekly):
    adapter, summary = weekly
    period_data = summary["period"]
    result = adapter._prepare_literary({"run_id": "literary1", "args": {"kind": "week"}})
    prompt = result["input_text"]
    assert "verbatim into the YAML Properties" in prompt
    properties = yaml.safe_load(prompt.split("```yaml\n", 1)[1].split("```", 1)[0])
    assert properties == {
        "schema_version": 1, "week": "2026-W42", "type": "ethnography-weekly", "status": "partial",
        "period_start": "2026-10-12", "period_end": "2026-10-18",
    }
    prepared = json.loads(adapter._prepared_path("literary1").read_text())
    assert prepared == {
        "kind": "literary", "summary_id": "summary:week:2026-W42", "summary_revision": 1,
        "summary_hash": "synthetic", "period": period_data,
    }


def _render(weekly, revision):
    adapter, summary = weekly
    summary.update(revision=revision, content_hash=f"hash{revision}")
    request = {"run_id": f"week{revision}", "args": {"kind": "week"}, "skill": "historian-literary-renderer"}
    result = adapter.prepare(request)
    assert result["status"] == "ready"
    props = yaml.safe_load(result["input_text"].split("```yaml\n")[1].split("```")[0])
    props.update({k: [] for k in ("people", "projects", "topics", "artifacts", "phrases", "scenes", "threads")})
    return adapter.complete(dict(request, model_reply=f"---\n{yaml.safe_dump(props)}---\n# Week revision {revision}\n"
                                  + "One paragraph about the week.\n" * 10))


def test_weekly_rerender_updates_owned_output_and_keeps_manual_corrections(weekly):
    result = _render(weekly, 1)
    assert result["status"] == "success"
    note = Path(result["metadata"]["obsidian_path"])
    state = Path(result["metadata"]["literary_path"])
    assert _render(weekly, 2)["status"] == "success"
    assert "Week revision 2" in note.read_text() == state.read_text()
    manual = note.read_bytes() + b"\nHandwritten correction\n"
    note.write_bytes(manual)
    conflict = _render(weekly, 3)
    assert note.read_bytes() == manual
    assert conflict["status"] == "error" and conflict["failure_kind"] == "projection_conflict"
    assert "Week revision 3" in Path(conflict["metadata"]["pending_path"]).read_text()
    assert json.loads(state.with_suffix(".json").read_text())["summary_revision"] == 2
    assert "Week revision 2" in state.read_text()
    note.rename(note.with_suffix(".manual.md"))
    assert _render(weekly, 3)["status"] == "success"
    assert "Week revision 3" in note.read_text()


def test_weekly_first_render_never_claims_an_existing_file(weekly):
    adapter, _ = weekly
    note = adapter._obsidian_literary_path(adapter.resolve_period("week"))
    note.parent.mkdir(parents=True)
    note.write_bytes(b"Handwritten original")
    result = _render(weekly, 1)
    assert note.read_bytes() == b"Handwritten original"
    assert result["failure_kind"] == "projection_conflict"
    assert Path(result["metadata"]["pending_path"]).is_file()
