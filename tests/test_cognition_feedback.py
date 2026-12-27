"""Replay, correction and transport acknowledgements for candidate feedback."""

from datetime import datetime, timedelta, timezone
import json
import sqlite3

import pytest

from pap import cognition
from pap.retrieval import pair_family_key


@pytest.fixture
def index(tmp_path, monkeypatch):
    monkeypatch.setenv("PAP_CANDIDATE_RETRIEVAL_EMBEDDINGS_ENABLED", "0")
    idx = cognition.Index(tmp_path / "index.db")
    try:
        yield idx
    finally:
        idx.close()


def _state(index):
    return [tuple(r) for r in index.db.execute("SELECT * FROM cooldown_state ORDER BY 1,2,3")]


def _reject(index, rid, other="b"):
    index.record_rejection(run_id=rid, agent="test", candidate_id="c", evidence_ids=["one", "two"],
                           family_ids=["a", other], recall_channels=["lexical"], anchor_refs=["shared"],
                           reason_code="LEXICAL_COLLISION")


def test_rebuild_uses_historical_windows_and_replays_positive_in_same_second(index, monkeypatch):
    base = datetime(2020, 1, 1, tzinfo=timezone.utc)
    for n, (day, other) in enumerate([(0, "b"), (10, "d"), (11, "b"), (12, "e"), (12, "b")]):
        at = base + timedelta(days=day)
        monkeypatch.setattr(cognition, "now", lambda: at.isoformat())
        _reject(index, str(n), other)
        if n == 2:
            assert not any(row[4] for row in _state(index))
    before = _state(index)
    assert any(r[0] == "anchor" and r[4] for r in before)
    assert any(r[0] == "pair_family" and r[4] for r in before)
    assert not any(cognition.cooldown_active(r[4]) for r in before)
    index.record_positive(pair_key=pair_family_key("a", "b", "lexical"))
    expected = _state(index)
    assert all(not r[4] and r[7] == at.isoformat() for r in expected if r[1] == pair_family_key("a", "b", "lexical"))
    for _ in range(2):
        assert index.rebuild_derived_state()["rejection_events"] == 5
        assert _state(index) == expected


def test_rebuild_does_not_commit_a_partial_projection(index):
    _reject(index, "first")
    _reject(index, "second", "other")
    prior = _state(index)
    index.db.execute("""CREATE TRIGGER stop BEFORE INSERT ON cooldown_state WHEN
                         (SELECT count(*) FROM cooldown_state)>0
                         BEGIN SELECT RAISE(ABORT, 'stop'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        index.rebuild_derived_state()
    assert not index.db.in_transaction and _state(index) == prior


def _start(index):
    candidates = [dict(candidate_id=c, family_ids=["a", c], pair_key=pair_family_key("a", c, "lexical"),
                       retrieval={"channels": ["lexical"]}) for c in ("b", "c")]
    with index.db:
        index.db.execute("INSERT INTO retrieval_runs VALUES('run',1,?,?)", (
            json.dumps(dict(kind="serendipity", candidate_records=candidates)), cognition.now()))

    def complete(*decisions):
        return index.complete_retrieval(run_id="run", agent="serendipity", decisions=decisions)
    return complete


def _counts(index):
    return {r[0]: tuple(r[1:]) for r in index.db.execute(
        "SELECT family_id,llm_seen_count,accepted_count,delivered_count FROM evidence_family_state")}


def test_partial_feedback_replay_correction_and_delivery_have_distinct_effects(index):
    complete = _start(index)
    accept = dict(candidate_id="b", status="accepted")
    reject = dict(candidate_id="c", status="rejected", reason_code="OBVIOUS_CONNECTION")
    assert complete(accept, accept)["seen"] == 1
    assert not index.db.execute("SELECT * FROM delivered_connections").fetchall()
    complete(accept, reject)
    complete(reject)
    assert _counts(index) == {"a": (2, 1, 0), "b": (1, 1, 0), "c": (1, 0, 0)}
    assert len(_state(index)) == 1
    complete(dict(reject, status="accepted", decision_version=2))
    complete(reject)  # late retry of the old version
    assert not _state(index)
    delivered = dict(accept, status="delivered")
    complete(delivered)
    complete(delivered, reject)
    assert _counts(index) == {"a": (2, 2, 1), "b": (1, 1, 1), "c": (1, 1, 0)}
    assert index.db.execute("SELECT count(*) FROM delivered_connections").fetchone()[0] == 1
    meta = json.loads(index.db.execute("SELECT metadata_json FROM retrieval_runs").fetchone()[0])
    assert (meta["model_seen_count"], meta["model_accepted_count"], meta["model_rejected_count"]) == (2, 2, 0)
    index.rebuild_derived_state()
    assert not _state(index)


def test_feedback_failure_rolls_back_the_whole_batch(index):
    complete = _start(index)
    index.db.execute("""CREATE TRIGGER stop BEFORE UPDATE ON retrieval_runs
                         BEGIN SELECT RAISE(ABORT, 'stop'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        complete(dict(candidate_id="b", status="delivered"), dict(candidate_id="c", status="rejected"))
    assert not index.db.in_transaction and not _counts(index)
    assert not index.db.execute("SELECT 1 FROM delivered_connections").fetchone()
    assert not index.db.execute("SELECT 1 FROM candidate_rejections").fetchone()


@pytest.mark.parametrize("kind,key", [("serendipity", "candidates"), ("intelligence", "matches")])
def test_normal_match_stays_eligible_until_confirmed_delivery(index, tmp_path, kind, key):
    vault = tmp_path / "vault"
    for path, body in [
        ("1Project/a.md", "A weather event affects future local plans and supplies. " * 6),
        ("2Area/41 新闻及事件/world.md",
         "---\nthread_id: w\n---\n" + "A weather event was recorded in the mountain foothills. " * 6),
    ]:
        note = vault / path
        note.parent.mkdir(parents=True, exist_ok=True)
        note.write_text(body)
    index.build(vault)
    row, = index.shadow_pack(kind, "first")[key]
    for status in ("accepted", "delivered", "delivered"):
        index.complete_retrieval(run_id="first", agent=kind, decisions=[
            {"candidate_id": row["candidate_id"], "status": status}])
        if status == "accepted":
            again, = index.shadow_pack(kind, "after-judgment")[key]
            assert again["pair_key"] == row["pair_key"]
    assert not index.shadow_pack(kind, "after-receipt")[key]
    assert set(_counts(index).values()) == {(1, 1, 1)}


def test_delivery_survives_semantic_fallback_and_a_prior_negative(index, tmp_path, monkeypatch):
    vault = tmp_path / "vault"
    for path, body in [
        ("1Project/plan.md", "greenhouse pollination airflow daylight cultivation " * 5),
        ("2Area/41 新闻及事件/news.md", "---\nthread_id: t\n---\n" + "railway hillside carriage station " * 5),
    ]:
        note = vault / path
        note.parent.mkdir(parents=True, exist_ok=True)
        note.write_text(body)
    monkeypatch.setenv("PAP_CANDIDATE_RETRIEVAL_EMBEDDINGS_ENABLED", "1")
    monkeypatch.setattr(cognition, "embedding", lambda _: (cognition.TRANSFORMER_MODEL_ID, [1.0, 0.0]))
    index.build(vault)
    row, = index.shadow_pack("intelligence", "first")["matches"]
    assert row["retrieval"]["channels"][0] == "semantic"
    candidate = row["candidate_id"]
    index.complete_retrieval(run_id="first", agent="intelligence", decisions=[
        {"candidate_id": candidate, "status": "rejected", "reason_code": "LEXICAL_COLLISION",
         "decision_version": 3}])
    for _ in range(2):
        index.complete_retrieval(run_id="first", agent="intelligence", decisions=[
            {"candidate_id": candidate, "status": "delivered"}])
    assert set(_counts(index).values()) == {(1, 1, 1)}
    assert not _state(index)
    monkeypatch.setenv("PAP_CANDIDATE_RETRIEVAL_EMBEDDINGS_ENABLED", "0")
    fallback = index.shadow_pack("intelligence", "fallback")
    assert fallback["matches"] == []
    assert fallback["excluded"]["duplicate"] == 1
