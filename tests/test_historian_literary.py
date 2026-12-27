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
    monkeypatch.setenv("PERSONAL_HISTORIAN_ROOT", str(tmp_path / "no-handoff"))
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


def _prepare_reply(weekly, body="# 本周\n\n周五，我们终于完成了讨论。"):
    adapter, summary = weekly
    request = {"run_id": "preview", "skill": "historian-literary-renderer", "args": {"kind": "week"}}
    ready = adapter.prepare(request)
    assert ready["status"] == "ready"
    props = yaml.safe_load(ready["input_text"].split("```yaml\n")[1].split("```")[0])
    props.update({k: [] for k in ("people", "projects", "topics", "artifacts", "phrases", "scenes", "threads")})
    return dict(request, model_reply=f"---\n{yaml.safe_dump(props)}---\n{body}")


@pytest.mark.parametrize("body", ["", "  \n", "# Week 42", "# Week 42\n\n ## Second heading",
                                  "# 本周\n\n<!-- 只有注释 -->", "# 本周\n\n---\n...", "# 本周\n- 项目"])
def test_properties_and_headings_are_not_a_weekly_narrative(weekly, body):
    adapter, _ = weekly
    result = adapter.complete(_prepare_reply(weekly, body))
    assert result["status"] == "error" and result["failure_kind"] == "model_output"
    assert not list(adapter._state_dir().rglob("*.md"))


def test_short_weekly_narrative_is_valid(weekly):
    adapter, _ = weekly
    result = adapter.complete(_prepare_reply(weekly))
    assert result["status"] == "success"
    assert "周五" in Path(result["metadata"]["literary_path"]).read_text()


@pytest.mark.parametrize("change", ["stale", "revision", "hash", "missing"])
def test_literary_commit_checks_freshness_under_the_canonical_lock(weekly, monkeypatch, change):
    from contextlib import contextmanager

    adapter, summary = weekly
    request = _prepare_reply(weekly)
    locked = False

    @contextmanager
    def transaction():
        nonlocal locked
        locked = True
        try:
            yield
        finally:
            locked = False

    def latest(key):
        if locked and change == "revision":
            return dict(summary, revision=2)
        if locked and change == "hash":
            return dict(summary, content_hash="changed")
        if locked and change == "missing":
            return None
        return summary

    store = SimpleNamespace(latest=latest, is_stale=lambda key: locked and change == "stale", _lock=transaction)
    monkeypatch.setattr(adapter, "_store", lambda: store)
    assert adapter.complete(request)["status"] == "not_ready"
    assert not locked
    assert not list(adapter._state_dir().rglob("*.md"))
    assert not list((adapter._state_dir() / "literary").glob("*.json"))


def test_missing_projection_requires_explicit_repair_without_a_model(weekly, monkeypatch, capsys):
    import sys

    adapter, summary = weekly
    req = _prepare_reply(weekly)
    result = adapter.complete(req)
    note = Path(result["metadata"]["obsidian_path"])
    state = Path(result["metadata"]["literary_path"])
    expected = state.read_bytes()
    note.unlink()
    for action in (adapter.prepare, adapter.complete):
        skipped = action(req)
        assert skipped["status"] == "not_ready" and "missing" in skipped["reason"]
        assert not note.exists()
    monkeypatch.setattr(adapter, "_HANDOFF_ERROR", None)
    monkeypatch.setattr(sys, "argv", ["historian.py", "repair-literary", "--period", "2026-W42"])
    assert adapter.main() == 0
    assert json.loads(capsys.readouterr().out)["metadata"]["projection_status"] == "restored"
    assert expected == state.read_bytes() == note.read_bytes()
    assert adapter.main() == 0
    assert json.loads(capsys.readouterr().out)["metadata"]["projection_status"] == "current"
    note.write_text("Manual correction")
    assert adapter.main() == 1
    assert json.loads(capsys.readouterr().out)["failure_kind"] == "projection_conflict"
    assert note.read_text() == "Manual correction"


@pytest.mark.parametrize("legacy", [False, True])
def test_first_vault_configuration_can_project_an_existing_render(weekly, tmp_path, monkeypatch, legacy):
    adapter, summary = weekly
    monkeypatch.delenv("PERSONAL_HISTORIAN_OBSIDIAN_VAULT")
    monkeypatch.setenv("PERSONAL_HISTORIAN_ROOT", str(tmp_path / "empty"))
    req = _prepare_reply(weekly)
    result = adapter.complete(req)
    assert result["metadata"]["obsidian_path"] is None
    state = Path(result["metadata"]["literary_path"])
    if legacy:
        receipt = state.with_suffix(".json")
        fields = json.loads(receipt.read_bytes())
        fields.pop("literary_sha256")
        receipt.write_text(json.dumps(fields))
    monkeypatch.setenv("PERSONAL_HISTORIAN_OBSIDIAN_VAULT", str(tmp_path / "new"))
    assert adapter.prepare(req)["metadata"]["projection_status"] == "missing"
    assert adapter.repair_literary("2026-W42", "Asia/Shanghai")["status"] == "success"
    note = adapter._obsidian_literary_path(adapter.resolve_period("week"))
    assert note.read_bytes() == state.read_bytes()
    assert _render(weekly, 2)["status"] == "success"
    assert "Week revision 2" in note.read_text()


@pytest.mark.parametrize("problem", ["stale", "changed", "missing", "modified"])
def test_repair_does_not_publish_stale_or_unverified_state(weekly, monkeypatch, problem):
    adapter, summary = weekly
    result = _render(weekly, 1)
    note = Path(result["metadata"]["obsidian_path"])
    state = Path(result["metadata"]["literary_path"])
    note.unlink()
    if problem == "stale":
        monkeypatch.setattr(adapter, "_store", lambda: SimpleNamespace(
            latest=lambda key: summary, is_stale=lambda key: True))
    elif problem == "changed":
        summary["revision"] += 1
    elif problem == "missing":
        state.unlink()
    else:
        state.write_text(state.read_text() + "manual edit")
    assert adapter.repair_literary("2026-W42", "Asia/Shanghai")["status"] != "success"
    assert not note.exists()
