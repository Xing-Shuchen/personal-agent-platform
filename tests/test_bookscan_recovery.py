"""Synthetic, offline fault injection for bookscan page publication."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from PIL import Image

from bookscan import cli


@pytest.fixture
def scans(tmp_path, monkeypatch):
    Image.new("RGB", (120, 160), "white").save(tmp_path / "sample.png")
    manifest = tmp_path / "manifest.json"
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"root": str(tmp_path), "manifest": str(manifest), "models": {}}))
    model = SimpleNamespace(hashes={"detection": "mock", "recognition": "mock"},
                            det_name="mock", rec_name="mock", detect=lambda image: [],
                            recognize=lambda image: ("sample", 1.0))
    monkeypatch.setattr(cli, "OCR", lambda options: model)
    monkeypatch.setattr(cli, "package_versions", lambda: {})

    def run(*entries, indices=None):
        manifest.write_text(json.dumps([{"file": "sample.png", **item}
                                        for item in entries or [{"rotation": 0}]]))
        output = tmp_path / "output"
        before = set(output.glob("*"))
        code = cli.run(config, scan_indices=indices)
        folder, = set(output.iterdir()) - before
        return code, folder

    return run


def test_number_retry_reuses_geometry_and_never_caches_transient_errors(scans, tmp_path, monkeypatch):
    attempts = []

    def number(*args):
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError("temporary page number failure")
        return dict(cli._empty_page_number(), observed_value=7, resolved_value=7, status="observed")

    monkeypatch.setattr(cli, "detect_page_number", number)
    _, failed = scans()
    assert "page_number_error" in cli.read_jsonl(failed / "pages.jsonl")[0]["issues"]
    cache = tmp_path / ".cache" / "bookscan-v0.1"
    assert not list((cache / "page-number").glob("*.json"))
    geometry, = (cache / "visual").glob("*.json")
    legacy = json.loads(geometry.read_text())
    assert "page_number_issue" not in legacy
    legacy.update(page_number=cli._empty_page_number(), page_number_issue="stale failure")
    geometry.write_text(json.dumps(legacy))
    for _ in range(2):
        _, recovered = scans()
        record, = cli.read_jsonl(recovered / "pages.jsonl")
        assert record["page_number"]["resolved_value"] == 7
        assert "page_number_error" not in record["issues"]
        assert json.loads((recovered / "run.json").read_text())["cache_hits"]["visual_pages"] == 1
    assert len(attempts) == 2


@pytest.mark.parametrize(("operation", "stage"), [
    ("source_image", "input"), ("infer_page_roi", "automatic_crop"),
    ("infer_page_rotation", "automatic_rotation"), ("working_image", "transform"),
])
def test_preprocessing_failure_is_page_local_and_retryable(scans, monkeypatch, operation, stage):
    original = getattr(cli, operation)
    calls = []

    def fail_once(*args):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("interrupted")
        return original(*args)

    monkeypatch.setattr(cli, operation, fail_once)
    entries = [{}, {"rotation": 0}]
    code, folder = scans(*entries)
    assert code == 1
    pages = cli.read_jsonl(folder / "pages.jsonl")
    assert [p["processing_status"] for p in pages] == ["failed", "processed"]
    failure = cli.read_jsonl(folder / "failures.jsonl")[0]
    assert failure["stage"] == stage and failure["scan_index"] == 0
    assert "--scan-index 0" in (folder / "review.html").read_text()
    assert (folder / "pages" / f"{pages[1]['page_id']}.jpg").is_file()
    monkeypatch.setattr(cli, "infer_page_rotation", lambda *a: 90)
    _, retried = scans(*entries, indices=[0])
    page, = cli.read_jsonl(retried / "pages.jsonl")
    assert page["processing_status"] == "processed"
    assert page["rotation"] == page["transform"]["rotation_clockwise"] == 90


def test_broken_image_still_produces_review_and_the_next_page(scans, tmp_path):
    (tmp_path / "bad.png").write_bytes(b"not an image")
    code, folder = scans({"file": "bad.png"}, {"rotation": 0})
    assert code == 1
    assert [p["processing_status"] for p in cli.read_jsonl(folder / "pages.jsonl")] == ["failed", "processed"]
    assert cli.read_jsonl(folder / "failures.jsonl")[0]["reason_code"] == "unsupported_input"
    assert (folder / "review.html").is_file()


@pytest.mark.parametrize("stage", [
    "to_source_line", "group_adjacent", "collect_annotations",
    "collect_brackets", "_overlay", "bad_group", "missing_crop",
])
def test_page_failure_publishes_no_dangling_evidence(scans, monkeypatch, stage):
    selected = {"reading_order": 1, "bbox": [10, 12, 90, 26],
                "underlines": [{"bbox": [14, 27, 87, 30]}]}
    candidate = {"reason": "ambiguous", "candidate_lines": [0],
                 "mark": {"bbox": [32, 40, 98, 44]}}
    monkeypatch.setattr(cli, "text_lines", lambda *a: ([selected], []))
    monkeypatch.setattr(cli, "associate", lambda *a: ([selected], [candidate]))
    operation = "group_adjacent" if stage in {"bad_group", "missing_crop"} else stage
    original = getattr(cli, operation)
    attempts = []

    def interrupt(*args):
        result = original(*args)
        attempts.append(1)
        if len(attempts) == 1:
            if stage == "bad_group":
                result[0]["line_ids"].append("unknown")
            elif stage == "missing_crop":
                result[0]["evidence_crop"] = "crops/missing.png"
            else:
                raise RuntimeError("interrupted")
        return result

    monkeypatch.setattr(cli, operation, interrupt)
    entry = {"rotation": 0, "annotation_regions": [{"bbox": [14, 45, 84, 93]}],
             "bracket_regions": [{"bbox": [4, 8, 105, 47], "start": [13, 9], "end": [89, 39]}]}
    code, folder = scans(entry, entry)
    assert code == 1
    failed, done = cli.read_jsonl(folder / "pages.jsonl")
    assert failed["processing_status"] == "failed" and failed["selected_line_count"] == 0
    assert done["processing_status"] == "processed"
    failures = cli.read_jsonl(folder / "failures.jsonl")
    assert failures[0]["page_id"] == failed["page_id"]
    assert not any("line_id" in item for item in failures)
    assert not list(folder.rglob(f"{failed['page_id']}*"))
    assert not list(folder.glob(".page-*"))
    for name in ("lines", "groups", "annotations", "brackets", "review_candidates"):
        records = cli.read_jsonl(folder / f"{name}.jsonl")
        assert records and {r["page_id"] for r in records} == {done["page_id"]}
        for row in records:
            if "evidence_crop" in row:
                assert (folder / row["evidence_crop"]).is_file()
    line_ids = {line["line_id"] for line in cli.read_jsonl(folder / "lines.jsonl")}
    assert line_ids == {line for group in cli.read_jsonl(folder / "groups.jsonl")
                        for line in group["line_ids"]}
