from __future__ import annotations

import json
from pathlib import Path

import pytest

from pap.cognition import Index, classify, main, parse_markdown, segments
from paplog import observe


def write(vault: Path, relative: str, body: str) -> Path:
    path = vault / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return path


def test_provenance_and_fts_are_conservative(tmp_path: Path):
    vault = tmp_path / "vault"
    write(vault, "Dairies/2026/day.md", "---\ncreated: 2026-01-02\n---\n# 对影成\nknown insight.\n")
    write(vault, "Clippings/web.md", "# Web\nexternal article content.\n")
    index = Index(vault / ".index/cognition/cognition.sqlite3")
    index.build(vault)
    own = index.search("insight")[0]; external = index.search("article")[0]
    assert index.get(own["evidence_id"])["already_synthesized"] == 1
    ext = index.get(external["evidence_id"])
    assert ext["voice"] == "external"
    assert ext["field_provenance"]["permissions"]["supports_user_belief"] == 0
    assert ext["requires_source_verification"] == 1
    index.close()


def test_incremental_rename_edit_delete_and_no_private_status_text(tmp_path: Path):
    vault = tmp_path / "vault"; old = write(vault, "1Project/a.md", "# A\nalpha\n")
    index = Index(vault / ".index/cognition/cognition.sqlite3")
    one = index.build(vault); first = index.search("alpha")[0]["evidence_id"]
    two = index.build(vault); assert two["skipped"] == 1
    new = vault / "1Project/b.md"; old.rename(new)
    index.build(vault); assert index.search("alpha")[0]["evidence_id"].split(":")[0] == first.split(":")[0]
    new.write_text("# A\nbeta\n", encoding="utf-8")
    index.build(vault); assert not index.search("alpha") and index.search("beta")
    new.unlink(); index.build(vault); assert not index.search("beta")
    assert "beta" not in json.dumps(index.status())
    index.close()


def test_missing_vault_preserves_existing_index(tmp_path: Path):
    vault = tmp_path / "vault"
    write(vault, "1Project/a.md", "# A\nalpha\n")
    index = Index(tmp_path / "cognition.sqlite3")
    index.build(vault)
    first = index.search("alpha")
    vault.rename(tmp_path / "moved-vault")

    with pytest.raises(FileNotFoundError, match="Vault directory unavailable"):
        index.build(vault)

    assert index.search("alpha") == first
    index.close()


def test_markdown_boundaries_and_conservative_source_classes():
    meta, body, base = parse_markdown("---\ntype: note\n---\n# One\n> quote\n\n```py\nx=1\n```\n\n|a|b|\n|-|-|\n# Two\n- item [[Target]]\n")
    units = list(segments(body, base))
    assert meta["type"] == "note" and len(units) == 2
    assert "```py" in units[0].text and "|a|b|" in units[0].text
    assert units[1].heading == "Two" and units[1].start < units[1].end
    assert classify("Clippings/a.md", {}, "")["voice"] == "external"
    assert classify("2Area/WeRead Notes/a.md", {}, "")["origin_type"] == "plugin_highlight"
    assert classify("印象笔记/notes/a.md", {"source": "yinxiang"}, "")["voice"] == "unknown"
    assert classify("2Area/41 新闻及事件/原文素材/a.md", {"type": "source-material"}, "")["requires_source_verification"] == 1


def test_typed_adapters_lineage_and_replayable_shadow_packs(tmp_path: Path):
    vault = tmp_path / "vault"
    write(vault, "Dairies/2026/day.md", "# 对影成\nshared mechanism\n# 大事记\nproject constraint\n")
    write(vault, "2Area/WeRead Notes/book.md", "# 高亮划线\nshared mechanism\n# 划线评论\nmy commentary\n")
    write(vault, "2Area/41 新闻及事件/thread.md", "---\nthread_id: thread-1\n---\n# 事件\nshared mechanism update\n# 开放问题\nproject constraint\n")
    index = Index(vault / ".index/cognition/cognition.sqlite3")
    index.build(vault)
    daily = index.search("shared", source_type="diary")[0]
    assert index.get(daily["evidence_id"])["already_synthesized"] == 1
    comment = index.search("commentary", source_type="weread")[0]
    assert index.get(comment["evidence_id"])["voice"] == "self"
    pack_a = index.shadow_pack("serendipity", "stable-run")
    pack_b = index.shadow_pack("serendipity", "stable-run")
    assert pack_a["pack_hash"] == pack_b["pack_hash"] and len(pack_a["candidates"]) <= 8
    intel = index.shadow_pack("intelligence", "stable-intelligence")
    assert intel["schema"] == "intelligence.context-pack.v1" and len(intel["world_deltas"]) <= 10
    index.close()


def test_shadow_pack_write_emits_content_free_artifact_event(tmp_path: Path, capsys):
    vault = tmp_path / "vault"
    write(vault, "Dairies/2026/day.md", "# Note\nshared mechanism\n")
    index = Index(vault / ".index/cognition/cognition.sqlite3")
    index.build(vault)
    index.close()
    observe.configure(tmp_path / "ledger")
    assert main(["--vault", str(vault), "shadow", "serendipity", "--run-id", "shadow-test"]) == 0
    capsys.readouterr()
    event = observe.get_ledger().query(event="pap.context_pack.created")[0]
    assert event["subject"]["id"] == "shadow-test"
    assert event["attributes"]["pack_hash"].startswith("sha256:")
    assert event["attributes"]["bytes"] > 0
    assert "candidates" not in event["attributes"]


def test_index_build_emits_operation_when_pap_runtime_is_explicit(tmp_path: Path, monkeypatch):
    vault = tmp_path / "vault"
    write(vault, "1Project/a.md", "# A\nalpha\n")
    ledger = observe.configure(tmp_path / "ledger")
    monkeypatch.setenv("PAP_RUN_ID", "run-index")
    index = Index(vault / ".index/cognition/cognition.sqlite3")
    index.build(vault)
    index.close()
    events = ledger.query(event="pap.cognition.index")
    assert [event["phase"] for event in events] == ["started", "completed"]
    assert all(event["execution"]["run_id"] == "run-index" for event in events)


def test_index_reads_emit_database_read_actions_when_pap_runtime_is_explicit(tmp_path: Path, monkeypatch):
    vault = tmp_path / "vault"
    write(vault, "1Project/a.md", "# A\nalpha\n")
    ledger = observe.configure(tmp_path / "ledger")
    monkeypatch.setenv("PAP_OBSERVABILITY_DIR", str(tmp_path / "ledger"))
    index = Index(vault / ".index/cognition/cognition.sqlite3")
    index.build(vault)
    index.search("alpha")
    index.close()
    events = ledger.query(event="pap.database.read")
    assert events and {event["phase"] for event in events} == {"started", "completed"}
    reads = ledger.query(event="pap.filesystem.read")
    assert reads and {event["phase"] for event in reads} == {"started", "completed"}


@pytest.mark.parametrize("destination", [
    "Clippings/b.md", "2Area/WeRead Notes/title.md", "Dairies/2026/entry.md",
    "印象笔记/scan.md", "other/moved.md", "1Project/README.md",
])
def test_move_rebuilds_permissions_and_matches_clean_index(tmp_path, monkeypatch, destination):
    monkeypatch.setenv("PAP_CANDIDATE_RETRIEVAL_EMBEDDINGS_ENABLED", "0")
    vault = tmp_path / "vault"
    source = write(vault, "1Project/a.md", "# 划线评论\nalpha example\n# 决策\nother text\n")
    idx = Index(tmp_path / "incremental.db")
    fresh = Index(tmp_path / "clean.db")
    try:
        idx.build(vault)
        initial = idx.get(idx.search("alpha")[0]["evidence_id"])
        target = vault / destination
        target.parent.mkdir(exist_ok=True, parents=True)
        source.rename(target)
        idx.build(vault)
        fresh.build(vault)
        hit = idx.get(idx.search("alpha")[0]["evidence_id"])
        assert hit["source_path"] == destination
        assert hit["document_id"] == initial["document_id"]
        assert hit["evidence_family_id"] == initial["evidence_family_id"]
        projection = (
            "SELECT source_path, source_type, voice, origin_type, assertion_kind, "
            "requires_source_verification, field_provenance_json FROM evidence_units ORDER BY block_anchor"
        )
        assert idx.db.execute(projection).fetchall() == fresh.db.execute(projection).fetchall()
        assert {r[0] for r in idx.db.execute("SELECT source_path FROM evidence_fts")} == {destination}
        assert idx.build(vault)["skipped"] == 1
    finally:
        idx.close()
        fresh.close()


def test_same_directory_rename_keeps_evidence_and_rule_change_invalidates_cache(tmp_path, monkeypatch):
    from pap import cognition

    monkeypatch.setenv("PAP_CANDIDATE_RETRIEVAL_EMBEDDINGS_ENABLED", "0")
    vault = tmp_path / "vault"
    original = write(vault, "1Project/original.md", "marker for search")
    idx = Index(tmp_path / "index.sqlite")
    try:
        idx.build(vault)
        initial = idx.search("marker")[0]["evidence_id"]
        original.rename(original.with_name("renamed.md"))
        idx.build(vault)
        assert idx.get(initial)["source_path"] == "1Project/renamed.md"
        assert idx.db.execute("SELECT source_path FROM evidence_fts").fetchone()[0] == "1Project/renamed.md"
        assert idx.search("renamed")[0]["evidence_id"] == initial
        assert not idx.search("original")
        for key in ("SCANNER_VERSION", "SEGMENTER_VERSION", "PROVENANCE_RULES_VERSION"):
            monkeypatch.setattr(cognition, key, "next")
            assert idx.build(vault)["skipped"] == 0
            assert idx.build(vault)["skipped"] == 1
        assert idx.get(initial) is None
        assert idx.status()["evidence_units"] == idx.status()["fts"] == 1
    finally:
        idx.close()


def test_first_build_repairs_a_legacy_move_already_cached_at_the_new_path(tmp_path, monkeypatch):
    monkeypatch.setenv("PAP_CANDIDATE_RETRIEVAL_EMBEDDINGS_ENABLED", "0")
    vault, db_path = tmp_path / "vault", tmp_path / "old.sqlite"
    source = write(vault, "1Project/a.md", "previously authored")
    idx = Index(db_path)
    idx.build(vault)
    before = idx.get(idx.search("authored")[0]["evidence_id"])
    (vault / "Clippings").mkdir()
    source.rename(vault / "Clippings/a.md")
    idx.db.execute("ALTER TABLE documents DROP COLUMN projection_version")
    idx.db.execute("UPDATE documents SET current_path='Clippings/a.md'")
    idx.db.commit()
    idx.close()
    idx = Index(db_path)
    try:
        assert idx.build(vault)["skipped"] == 0
        after = idx.get(idx.search("authored")[0]["evidence_id"])
        assert after["document_id"] == before["document_id"]
        assert after["voice"] == "external" and after["source_path"] == "Clippings/a.md"
        assert not after["field_provenance"]["permissions"]["supports_user_belief"]
        assert idx.build(vault)["skipped"] == 1
    finally:
        idx.close()


@pytest.mark.parametrize("ids", [
    ("", ""), ("quote_id: q1", "quote_id: q2"), ("source_id: s", "source_id: s"),
    ("quote_id: same", "quote_id: same"), ("id: repeated", "id: repeated"),
])
def test_quote_documents_never_collapse_on_shared_event_or_duplicate_ids(tmp_path, monkeypatch, ids):
    monkeypatch.setenv("PAP_CANDIDATE_RETRIEVAL_EMBEDDINGS_ENABLED", "0")
    vault = tmp_path / "vault"
    prefix = "2Area/41 新闻及事件/原文素材/"
    for name, field in zip(("first", "second"), ids):
        write(vault, prefix + name + ".md",
              f"---\ntype: source-material\nthread_id: t1\nevent_id: e1\n{field}\n---\n{name}text")
    idx = Index(tmp_path / "index.db")
    try:
        result = idx.build(vault)
        assert result["documents"] == result["evidence"] == 2
        assert result["identity_conflicts"] == int(bool(ids[0]) and ids[0] == ids[1])
        before = {r["current_path"]: r["document_id"] for r in idx.db.execute("SELECT * FROM documents")}
        assert len(set(before.values())) == 2
        assert idx.build(vault)["skipped"] == 2
        for name in ("first", "second"):
            hit, = idx.search(name + "text")
            assert hit["source_path"] == prefix + name + ".md"
            assert idx.get(hit["evidence_id"])["document_id"] == before[hit["source_path"]]
        (vault / prefix / "first.md").unlink()
        idx.build(vault)
        assert not idx.search("firsttext") and len(idx.search("secondtext")) == 1
    finally:
        idx.close()


def test_legacy_merged_quote_identity_recovers_both_paths_on_rebuild(tmp_path, monkeypatch):
    monkeypatch.setenv("PAP_CANDIDATE_RETRIEVAL_EMBEDDINGS_ENABLED", "0")
    vault = tmp_path / "vault"
    body = "---\ntype: source-material\nevent_id: shared\n---\n"
    one = write(vault, "quotes/1.md", body + "alphaquote")
    idx = Index(tmp_path / "index.db")
    try:
        idx.build(vault)
        first_id = idx.get(idx.search("alphaquote")[0]["evidence_id"])["document_id"]
        one.unlink()
        write(vault, "quotes/2.md", body + "betaquote")
        idx.db.execute("UPDATE documents SET current_path='quotes/2.md', intrinsic_id='event_id:shared'")
        idx.db.commit()
        idx.build(vault)
        write(vault, "quotes/1.md", body + "alphaquote")
        assert idx.build(vault)["documents"] == 2
        beta = idx.get(idx.search("betaquote")[0]["evidence_id"])
        alpha = idx.get(idx.search("alphaquote")[0]["evidence_id"])
        assert beta["document_id"] == first_id != alpha["document_id"]
        assert idx.build(vault)["skipped"] == 2
    finally:
        idx.close()


@pytest.mark.parametrize(("path", "text", "reason"), [
    ("Clippings/b.md", "External report awaiting verification. " * 5, "unverified_source"),
    ("other/b.md", "short note", "insufficient_body"),
    ("other/b.md", "A separate project note about loading data and recording changes. " * 4, "duplicate_content"),
])
def test_empty_qualified_set_stays_empty_and_reports_exclusion(tmp_path, monkeypatch, path, text, reason):
    monkeypatch.setenv("PAP_CANDIDATE_RETRIEVAL_EMBEDDINGS_ENABLED", "0")
    vault = tmp_path / "vault"
    write(vault, "1Project/a.md", "A separate project note about loading data and recording changes. " * 4)
    write(vault, path, text)
    idx = Index(tmp_path / "index.db")
    try:
        idx.build(vault)
        pack = idx.shadow_pack("serendipity", "empty")
        assert pack["excluded"][reason] == 1
        assert not pack["candidates"] and not pack["seeds"]
        summary = pack["retrieval_summary"]
        assert summary["silence_class"] == "HARD_FILTER_STARVATION"
        assert summary["dominant_exclusion"] == reason
        assert summary["hard_filtered_count"] == 1 and summary["llm_candidate_count"] == 0
        assert not json.loads(idx.db.execute("SELECT metadata_json FROM retrieval_runs").fetchone()[0])["candidate_records"]
    finally:
        idx.close()


@pytest.mark.parametrize("agent", ["serendipity", "intelligence"])
@pytest.mark.parametrize("block", ["cooldown", "delivered"])
def test_qualified_exploration_cannot_revive_a_blocked_pair(tmp_path, monkeypatch, agent, block):
    monkeypatch.setenv("PAP_CANDIDATE_RETRIEVAL_EMBEDDINGS_ENABLED", "0")
    vault = tmp_path / "vault"
    write(vault, "1Project/a.md", "greenhouse pollination airflow daylight cultivation " * 4)
    write(vault, "2Area/41 新闻及事件/b.md",
          "---\nthread_id: t\n---\n" + "railway hillside carriage telephone station " * 4)
    idx = Index(tmp_path / "index.db")
    try:
        idx.build(vault)
        key = "candidates" if agent == "serendipity" else "matches"
        current, = idx.shadow_pack(agent, "initial")[key]
        assert len(current["family_ids"]) == 2 and "explore" in current["retrieval"]["channels"]
        if block == "cooldown":
            for i in range(2):
                idx.record_rejection(
                    run_id=f"reject-{i}", agent=agent, candidate_id=current["candidate_id"],
                    evidence_ids=[current["left_evidence_id"], current["right_evidence_id"]],
                    family_ids=current["family_ids"], recall_channels=current["retrieval"]["channels"],
                    reason_code="OBVIOUS_CONNECTION",
                )
        else:
            idx.complete_retrieval(run_id="initial", agent=agent, decisions=[
                {"candidate_id": current["candidate_id"], "status": "delivered"}
            ])
        after = idx.shadow_pack(agent, "after")
        assert after[key] == []
        reason = "cooldown" if block == "cooldown" else "duplicate"
        assert after["excluded"][reason] == 1
        assert after["retrieval_summary"]["dominant_exclusion"] == reason
    finally:
        idx.close()


def test_exploration_reserve_uses_only_full_qualified_candidates(tmp_path, monkeypatch):
    from pap import cognition

    monkeypatch.setenv("PAP_CANDIDATE_RETRIEVAL_EMBEDDINGS_ENABLED", "1")
    monkeypatch.setattr(cognition, "embedding", lambda _: (cognition.TRANSFORMER_MODEL_ID, [1.0, 0.0]))
    vault = tmp_path / "vault"
    write(vault, "1Project/a.md", "greenhouse pollination airflow daylight cultivation " * 4)
    write(vault, "Clippings/raw.md", "unverified press clippings commercial vehicles " * 5)
    write(vault, "2Area/41 新闻及事件/b.md",
          "---\nthread_id: t\n---\n" + "railway hillside carriage telephone station " * 4)
    idx = Index(tmp_path / "index.db")
    try:
        idx.build(vault)
        result = idx.shadow_pack("serendipity", "mixed")
        assert result["excluded"]["unverified_source"] == 1
        candidate, = result["candidates"]
        assert candidate["strategy"] == "exploration"
        assert candidate["right"]["source_type"] == "world_historian_thread"
        assert len(candidate["family_ids"]) == 2
        assert {"explore", "semantic"} <= set(candidate["retrieval"]["channels"])
        match, = idx.shadow_pack("intelligence", "matched")["matches"]
        assert match["retrieval"]["features"]["semantic_similarity"] == pytest.approx(1)
    finally:
        idx.close()


def test_intelligence_ranks_before_truncation_and_tracks_only_selected_evidence(tmp_path, monkeypatch):
    from pap import cognition

    vault = tmp_path / "vault"
    write(vault, "1Project/plan.md", "Local planning needs evidence of a regional market disruption. " * 6)
    for n in range(12):
        write(vault, f"2Area/41 新闻及事件/{n:02d}.md",
              f"---\nthread_id: t{n}\n---\n" + f"External macroeconomic development number {n:02d} affects prices. " * 6)
    monkeypatch.setenv("PAP_CANDIDATE_RETRIEVAL_EMBEDDINGS_ENABLED", "1")
    def encode(text):
        if "11" in text or "planning" in text:
            return cognition.TRANSFORMER_MODEL_ID, [1.0, 0.0]
        return cognition.TRANSFORMER_MODEL_ID, [0.6, 0.8]
    monkeypatch.setattr(cognition, "embedding", encode)
    monkeypatch.setattr(cognition, "select_stratified",
                        lambda rows, **kw: sorted(rows, key=lambda r: r["source_path"]))
    idx = Index(tmp_path / "index.db")
    try:
        idx.build(vault)
        pack = idx.shadow_pack("intelligence", "ranked")
        matches = pack["matches"]
        assert len(matches) == 10
        assert idx.get(matches[0]["world_evidence_id"])["source_path"].endswith("/11.md")
        assert matches[0]["retrieval"]["fused_score"] > matches[-1]["retrieval"]["fused_score"]
        assert pack["world_deltas"] == [m["world_evidence_id"] for m in matches]
        assert pack["retrieval_summary"]["raw_pair_count"] == 12
        assert pack["retrieval_summary"]["embedding_state"] == "healthy"
        assert pack["comparison"]["after_context_pack"]["candidate_evidence_count"] == 11
    finally:
        idx.close()


@pytest.mark.parametrize("mode", ["disabled", "hash", "missing", "stale", "invalid", "mixed"])
def test_retrieval_distinguishes_disabled_fallback_and_incomplete_embeddings(tmp_path, monkeypatch, mode):
    from pap import cognition

    vault = tmp_path / "vault"
    write(vault, "1Project/plan.md", "Traffic signals and engineering decisions affect bicycle safety. " * 4)
    write(vault, "2Area/41 新闻及事件/world.md",
          "---\nthread_id: w\n---\n" + "Remote signals from the galaxy were recorded by astronomers. " * 5)
    monkeypatch.setenv("PAP_CANDIDATE_RETRIEVAL_EMBEDDINGS_ENABLED", "1")
    calls = []
    def encode(text):
        calls.append(text)
        fallback = mode == "hash" or (mode == "mixed" and "Traffic" in text)
        return ("pap-local-hash-v1" if fallback else cognition.TRANSFORMER_MODEL_ID), [1.0, 0.0]
    monkeypatch.setattr(cognition, "embedding", encode)
    idx = Index(tmp_path / "index.db")
    try:
        idx.build(vault)
        assert len(calls) == 2
        idx.build(vault)
        assert len(calls) == 2
        if mode == "disabled":
            monkeypatch.setenv("PAP_CANDIDATE_RETRIEVAL_EMBEDDINGS_ENABLED", "0")
        if mode in ("missing", "stale", "invalid"):
            statement = {"missing": "DELETE FROM evidence_embeddings",
                         "stale": "UPDATE evidence_embeddings SET text_hash='obsolete'",
                         "invalid": "UPDATE evidence_embeddings SET vector_json='oops'"}[mode]
            with idx.db:
                idx.db.execute(statement + " WHERE rowid=(SELECT min(rowid) FROM evidence_embeddings)")
        for kind in ("serendipity", "intelligence"):
            pack = idx.shadow_pack(kind, kind)
            summary = pack["retrieval_summary"]
            assert summary["embedding_state"] == ("disabled" if mode == "disabled" else "degraded")
            assert summary["embedding_degraded"] == (mode != "disabled")
            assert summary["embedding_missing"] == int(mode in ("missing", "stale", "invalid"))
            assert summary["embedding_fallback_reason"]
            pair, = pack.get("matches", pack.get("candidates"))
            assert "semantic" not in pair["retrieval"]["channels"]
            assert pair["retrieval"]["features"]["semantic_similarity"] == 0.0
    finally:
        idx.close()


def test_full_reencoding_does_not_erase_feedback_or_modify_a_dry_run(tmp_path, monkeypatch):
    from pap import cognition

    vault, path = tmp_path / "vault", tmp_path / "index.db"
    write(vault, "1Project/a.md", "Plans for a new field study in the coastal area. " * 3)
    monkeypatch.setenv("PAP_CANDIDATE_RETRIEVAL_EMBEDDINGS_ENABLED", "1")
    monkeypatch.setattr(cognition, "embedding", lambda _: ("pap-local-hash-v1", [1.0]))
    idx = Index(path)
    first = idx.build(vault)
    idx.record_rejection(run_id="old", agent="serendipity", candidate_id="one",
                         evidence_ids=[], family_ids=["one", "two"], recall_channels=["lexical"],
                         reason_code="OBVIOUS_CONNECTION")
    idx.close()
    monkeypatch.setattr(cognition, "embedding", lambda _: (cognition.TRANSFORMER_MODEL_ID, [1.0]))
    command = ["--vault", str(vault), "--db", str(path), "index", "--full"]
    assert main([*command, "--dry-run"]) == 0
    idx = Index(path)
    try:
        assert idx.complete_generation() == first["generation"]
        assert idx.shadow_pack("serendipity", "dry")["retrieval_summary"]["embedding_degraded"]
    finally:
        idx.close()
    assert main(command) == 0
    idx = Index(path)
    try:
        assert idx.shadow_pack("serendipity", "new")["retrieval_summary"]["embedding_state"] == "healthy"
        assert idx.rebuild_derived_state()["rejection_events"] == 1
    finally:
        idx.close()
