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
