"""Exercise the complete SSH stdio contract without a network or model install."""
from __future__ import annotations

import hashlib
import io
import json
import sys
import tarfile
from pathlib import Path
from zipfile import ZipFile

import pytest
from PIL import Image, ImageDraw

from agents.librarian.runtime import bookscan_adapter as adapter
from agents.librarian.runtime.bookscan_runner import BookscanRunner
from agents.librarian.runtime.bitable_handwriting import pending_notes
from agents.librarian.runtime.pipeline import process_capture
from agents.librarian.runtime.review_index import _bookscan_run_dir, build_index
from agents.librarian.runtime.store import Library
from bookscan import runner_protocol as protocol
from bookscan.remote_runner import worker_config

QUOTE = "This photographed quotation has enough words for alignment"
ISBN = "9780000000002"
STUB_OCR = r"""
import os
import sys
from bookscan import cli
from bookscan.vision import model_hash
from pathlib import Path

class StubOCR:
    def __init__(self, config):
        models = config["models"]
        self.det_name = models["detection_name"]
        self.rec_name = models["recognition_name"]
        if self.rec_name == "broken":
            raise ValueError("fixture model initialization error")
        self.device = models["device"]
        self.hashes = {name: model_hash(Path(models[f"{name}_dir"]))
                       for name in ("detection", "recognition")}
        os.write(1, b"native OCR log on stdout\n")

    def detect(self, image):
        return [{"bbox": [35, 48, 250, 78], "score": .99,
                 "polygon": [[35, 48], [250, 48], [250, 78], [35, 78]]}]

    def recognize(self, image):
        if self.rec_name == "partial":
            raise RuntimeError("fixture failed to recognize one line")
        return "This photographed quotation has enough words for alignment", .98

cli.OCR = StubOCR
"""


def make_epub(path: Path) -> Path:
    with ZipFile(path, "w") as book:
        book.writestr("META-INF/container.xml",
                      '<container><rootfiles><rootfile full-path="book.opf"/></rootfiles></container>')
        book.writestr("book.opf",
                      '<package><metadata><title>Fixture Book</title><creator>Fixture Author</creator></metadata>'
                      '<manifest><item id="chapter" href="chapter.xhtml" media-type="application/xhtml+xml"/>'
                      '</manifest><spine><itemref idref="chapter"/></spine></package>')
        book.writestr("chapter.xhtml", f"<html><body><h1>First chapter</h1><p>{QUOTE}.</p></body></html>")
    return path


def image_bytes(*, exif: int = 1) -> bytes:
    image = Image.new("RGB", (320, 280), "white")
    draw = ImageDraw.Draw(image)
    draw.line((43, 84, 245, 84), fill="black", width=3)
    draw.rectangle((46, 135, 65, 156), fill="black")
    metadata = image.getexif()
    metadata[274] = exif
    data = io.BytesIO()
    image.save(data, format="PNG", exif=metadata)
    return data.getvalue()


@pytest.fixture
def compute(tmp_path, monkeypatch):
    model_dirs = []
    for model in ("detection", "recognition"):
        directory = tmp_path / model
        directory.mkdir()
        for name in ("inference.json", "inference.yml", "inference.pdiparams"):
            (directory / name).write_text(model)
        model_dirs.append(str(directory))
    det, rec = model_dirs
    models = {"detection_name": "stub-det", "recognition_name": "stub-rec", "device": "gpu:0",
              "detection_dir": det, "recognition_dir": rec}
    worker_path = tmp_path / "worker.json"
    worker_path.write_text(json.dumps({"models": models}))
    installed = tmp_path / "paddlepaddle_gpu-3.2.2.dist-info"
    installed.mkdir()
    (installed / "METADATA").write_text("Name: paddlepaddle-gpu\nVersion: 3.2.2\n")
    peer = tmp_path / "peer.py"
    peer.write_text(STUB_OCR + "\nfrom bookscan.remote_runner import main\nmain()\n")
    cache = tmp_path / "cache"
    runner = {"mode": "ssh", "command": [sys.executable, str(peer), "--config", str(worker_path),
                                        "--cache-dir", str(cache)], "timeout": 10}
    samples = tmp_path / "samples"
    samples.mkdir()
    host_path = samples / "config.local.yaml"
    host_config = {"runner": runner, "models": {"device": "cpu"}, "manifest": "manifest.json",
                   "output_dir": "output", "selection": {"ink_threshold": 145},
                   "page_numbers": {"enabled": False}}
    host_path.write_text(json.dumps(host_config))
    monkeypatch.setenv("PYTHONPATH", str(adapter.REPO))
    monkeypatch.setattr(adapter, "LOCAL_CONFIG", host_path)
    monkeypatch.setattr(adapter, "SAMPLE_ROOT", samples)
    return host_path, worker_path, models, runner, cache


def reviewed_entry(samples: Path, original: bytes, bbox=None) -> dict:
    entry = {"file": "sample.png", "rotation": 0, "valid_page_roi": [0, 0, 320, 280],
             "annotation_regions": [{"bbox": bbox or [40, 125, 100, 175]}]}
    (samples / "manifest.json").write_text(json.dumps({"pages": [entry]}))
    (samples / "inputs.sha256").write_text(f"{hashlib.sha256(original).hexdigest()} sample.png\n")
    return {**entry, "file": "capture.png"}


def test_frame_round_trip_short_reads_and_truncation():
    class ShortReads(io.BytesIO):
        def read(self, size=-1):
            return super().read(min(size, 3))

    stream = io.BytesIO()
    protocol.write_frame(stream, {"operation": "测试"}, b"\0\nBOOKSCAN")
    protocol.write_frame(stream, {"done": True})
    encoded = stream.getvalue()
    stream = ShortReads(encoded)
    assert protocol.read_frame(stream) == ({"operation": "测试"}, b"\0\nBOOKSCAN")
    assert protocol.read_frame(stream) == ({"done": True}, b"")
    assert protocol.read_frame(stream) is None
    with pytest.raises(protocol.ProtocolError, match="truncated"):
        protocol.read_frame(io.BytesIO(encoded[:25]))
    with pytest.raises(protocol.ProtocolError, match="magic"):
        protocol.read_frame(io.BytesIO(b"x" + encoded[1:]))


def test_cache_miss_upload_hit_corruption_and_batched_lookups(tmp_path, compute):
    _, _, _, settings, cache_path = compute
    runner = BookscanRunner(settings)
    epub = make_epub(tmp_path / f"{ISBN}.epub")
    digest = protocol.file_sha256(epub)
    cached = cache_path / "epubs" / f"{digest}.epub"
    reply, _ = runner._call("ensure_epub", epub_sha256=digest)
    assert reply == {"cached": False}
    with pytest.raises(RuntimeError, match="SHA-256 mismatch"):
        runner._call("ensure_epub", epub_sha256=digest, payload=b"corrupt upload")
    assert not cached.exists()

    metadata = {"isbn13": ISBN, "title": "Fixture Book"}
    assert runner.ensure_epub(epub, metadata=metadata) == digest
    original = cached.stat()
    assert runner.ensure_epub(epub, metadata=metadata) == digest
    assert cached.stat().st_mtime_ns == original.st_mtime_ns
    assert json.loads(cached.with_suffix(f".{ISBN}.metadata.json").read_bytes()) == metadata
    assert (cached.parent.stat().st_mode & 0o777, cached.stat().st_mode & 0o777) == (0o700, 0o600)

    cached.write_bytes(b"cache damaged")
    with pytest.raises(RuntimeError, match="missing or corrupt"):
        runner._call("epub_lookup", epub_sha256=digest, queries=[{"kind": "opf_metadata"}])
    queries = [{"kind": "opf_metadata"}, {"kind": "chapter_layout", "texts": [QUOTE, "zzzzzz"]},
               {"kind": "printed_boundaries", "texts": [QUOTE, "totally different words"]}]
    bibliography, layout, verified = runner.epub_lookup(epub, queries)
    assert protocol.file_sha256(cached) == digest
    assert bibliography == {"title": ["Fixture Book"], "creator": ["Fixture Author"]}
    assert layout == {"titles": [[0, "First chapter"]], "positions": [[0, 14.0], None]}
    assert verified == [True, False]
    epub.unlink()
    assert runner.epub_lookup(epub, queries, expected_sha256=digest) == [bibliography, layout, verified]


def test_remote_describe_fingerprint_tracks_weights_and_ignores_transport(tmp_path, compute):
    host_path, worker_path, models, settings, _ = compute
    description = BookscanRunner(settings).describe()
    assert description["models"]["device"] == "gpu:0"
    assert description["packages"]["paddlepaddle-gpu"] == "3.2.2"
    assert description["code"]["cli.py"] == protocol.file_sha256(adapter.REPO / "bookscan" / "cli.py")
    first = adapter.processor_fingerprint()
    config = json.loads(host_path.read_bytes())
    config["runner"]["timeout"] = 23
    config["models"]["device"] = "cpu:0"
    host_path.write_text(json.dumps(config))
    assert adapter.processor_fingerprint() == first
    (Path(models["detection_dir"]) / "inference.pdiparams").write_text("updated weights")
    assert adapter.processor_fingerprint() != first
    work = tmp_path / "runs"
    with pytest.raises(protocol.ProtocolError, match="processor changed"):
        adapter.bookscan_extractor(None, work_root=work, expected_processor=first)(image_bytes())
    assert not list(work.iterdir())
    worker_path.write_text(json.dumps({"models": {**models, "remote_command": []}}))
    with pytest.raises(ValueError, match="models.remote_command"):
        worker_config(worker_path)


def test_actual_cli_output_matches_local_and_resolves_published_crops(tmp_path, compute):
    host_path, _, models, _, _ = compute
    epub = make_epub(tmp_path / f"{ISBN}.epub")
    metadata = {"isbn13": ISBN, "title": "Fixture Book", "authors": ["Fixture Author"],
                "source_url": "https://example.test/book"}
    epub.with_suffix(".metadata.json").write_text(json.dumps(metadata))
    original = image_bytes()
    manifest = reviewed_entry(host_path.parent, original)
    root = tmp_path / "librarian"
    work = root / "bookscan-runs" / "owner-hash"
    remote = adapter.bookscan_extractor(epub, work_root=work,
                                       expected_processor=adapter.processor_fingerprint())(original)
    report = json.loads(remote.raw)
    output = _bookscan_run_dir(root, report["run"])
    config = report["run"]["config"]
    assert config["root"] == str(output.parents[1])
    assert config["output_dir"] == str(output.parent)
    assert config["epub"] == str(epub)
    assert json.loads(Path(config["manifest"]).read_bytes()) == {"pages": [manifest]}
    assert report["run"]["environment"]["packages"]["paddlepaddle-gpu"] == "3.2.2"
    assert report["run"]["models"]["device"] == "gpu:0"
    review = (output / "review.html").read_text()
    assert "gpu:0" in review and metadata["title"] in review
    assert "../../capture.png" in review
    assert "gpu:0" in (output / "experiment-report.md").read_text()
    assert report["lines"] and report["groups"] and report["annotations"]
    assert not report["failures"]
    assert report["groups"][0]["text_effective"] == QUOTE + "."
    for record in report["annotations"] + report["groups"]:
        assert (output / record["evidence_crop"]).is_file()
    assert list(work.iterdir()) == [output.parents[1]]
    assert (output.parents[1] / "capture.png").read_bytes() == remote.derivative

    with Library(root) as lib:
        receipt = lib.ingest("owner", transport="gateway", account_id="bot", conversation_id="chat",
                             source_event_id="remote-fixture", idempotency_key="remote-fixture", attachments=[
                                 {"source_item_id": "scan", "mime_type": "image/png", "data": original}])
        process_capture(lib, "owner", receipt["capture_ids"][0], lambda _: remote,
                        extractor_version="bookscan-remote-fixture")
        notes = pending_notes(lib, root, "owner")
        assert [note["image"] for note in notes] == [output / report["annotations"][0]["evidence_crop"]]
    assert "review.html" in build_index(root, "owner").read_text()

    interpreter = tmp_path / "stub-python"
    interpreter.write_text(f"#!{sys.executable}\n" + STUB_OCR + "\nraise SystemExit(cli.main(sys.argv[3:]))\n")
    interpreter.chmod(0o700)
    config = json.loads(host_path.read_bytes())
    config.pop("runner")
    config["models"] = models
    host_path.write_text(json.dumps(config))
    local = adapter.bookscan_extractor(epub, python=interpreter)(original)
    assert local.derivative == remote.derivative
    assert local.observation == remote.observation
    local_report = json.loads(local.raw)
    for key in ("lines", "groups", "annotations", "failures"):
        assert local_report[key] == report[key]


def test_rotated_no_epub_ignores_reviewed_regions_and_preserves_partial_warning(tmp_path, compute):
    host_path, _, _, settings, _ = compute
    original = image_bytes(exif=6)
    reviewed = reviewed_entry(host_path.parent, original, bbox=[-100, 0, 500, 600])
    runner = BookscanRunner(settings)
    header, payload = runner._call("run_capture", payload=original, manifest_entry=reviewed,
                                   settings={"page_numbers": {"enabled": False}})
    assert header["exit_code"] == 1 and payload
    assert header["manifest_entry"]["annotation_regions"] == []
    result = adapter.bookscan_extractor(None)(original)
    assert (result.derivative_width, result.derivative_height) == (280, 320)
    assert result.operations == ("exif_transpose",)
    report = json.loads(result.raw)
    assert report["run"]["epub"] is None and report["run"]["config"]["epub"] is None
    assert "bookscan_partial_failure" in json.loads(result.observation)["warnings"]


@pytest.mark.parametrize("mode, message", [("broken", "exit code 2"), ("invalid_page", "exactly one page")])
def test_fatal_or_failed_page_leaves_no_publication(tmp_path, compute, mode, message):
    host_path, worker_path, models, _, _ = compute
    original = image_bytes()
    if mode == "broken":
        worker_path.write_text(json.dumps({"models": {**models, "recognition_name": "broken"}}))
    else:
        reviewed_entry(host_path.parent, original, bbox=[-1, 2, 100, 175])
    work = tmp_path / "runs"
    with pytest.raises((RuntimeError, protocol.ProtocolError), match=message):
        adapter.bookscan_extractor(None, work_root=work)(original)
    assert not work.exists() or not list(work.iterdir())


def test_timeout_transport_and_truncated_frame():
    for peer, timeout, error, message in (
        ("import time; time.sleep(30)", .1, TimeoutError, "timed out"),
        ("raise SystemExit(255)", 5, RuntimeError, "status 255"),
        ("import sys; sys.stdout.buffer.write(b'BOOKSCAN')", 5, protocol.ProtocolError, "truncated"),
    ):
        runner = BookscanRunner({"mode": "ssh", "command": [sys.executable, "-c", peer],
                                 "timeout": timeout})
        with pytest.raises(error, match=message):
            runner.describe()


@pytest.mark.parametrize("name, kind", [("../escape", tarfile.REGTYPE), ("/escape", tarfile.REGTYPE),
    ("a/../../escape", tarfile.REGTYPE), ("escape", tarfile.SYMTYPE), ("escape", tarfile.LNKTYPE),
    ("escape", tarfile.CHRTYPE), ("escape", tarfile.FIFOTYPE)])
def test_unsafe_tar_members_are_rejected(tmp_path, name, kind):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w", format=tarfile.USTAR_FORMAT) as tar:
        item = tarfile.TarInfo(name)
        item.type = kind
        if kind in (tarfile.SYMTYPE, tarfile.LNKTYPE):
            item.linkname = "other"
        tar.addfile(item)
    with pytest.raises(protocol.ProtocolError, match="unsafe"):
        protocol.unpack_bundle(stream.getvalue(), {name: hashlib.sha256(b"").hexdigest()}, tmp_path)
    assert not list(tmp_path.iterdir())


def test_tar_truncation_and_digest_mismatch(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    file = source / "capture.png"
    file.write_bytes(b"original")
    payload, files = protocol.pack_bundle(source, [file])
    dest = tmp_path / "stage"
    dest.mkdir()
    with pytest.raises(protocol.ProtocolError, match="digest mismatch"):
        protocol.unpack_bundle(payload, {"capture.png": "0" * 64}, dest)
    with pytest.raises(protocol.ProtocolError, match="trailer"):
        protocol.unpack_bundle(payload[:1536], files, dest)


def test_bundle_is_staged_until_report_is_accepted(tmp_path, compute):
    _, _, _, settings, _ = compute
    runner = BookscanRunner(settings)
    work = tmp_path / "runs"
    with pytest.raises(ValueError, match="reject report"):
        with runner.run_capture(image_bytes(), work_root=work, epub=None,
                                settings={"page_numbers": {"enabled": False}}, manifest_entry=None):
            assert not list(work.glob("run-*"))
            raise ValueError("reject report")
    assert not list(work.iterdir())


def test_record_only_import_avoids_vision_and_image_dependencies():
    import subprocess
    check = """
import sys
from bookscan.pagenum import interpolate
from agents.librarian.runtime import bookscan_adapter
interpolate([])
assert not {'cv2', 'paddleocr', 'bookscan.vision', 'bookscan.epub', 'PIL'} & sys.modules.keys()
"""
    subprocess.run([sys.executable, "-c", check], check=True)


def test_line_ocr_error_retains_processed_page_and_crops(tmp_path, compute):
    host_path, worker_path, models, _, _ = compute
    original = image_bytes()
    reviewed_entry(host_path.parent, original)
    worker_path.write_text(json.dumps({"models": {**models, "recognition_name": "partial"}}))
    result = adapter.bookscan_extractor(None, work_root=tmp_path / "runs")(original)
    report = json.loads(result.raw)
    assert report["pages"][0]["processing_status"] == "processed"
    assert report["failures"][0]["reason_code"] == "ocr_error"
    assert "bookscan_partial_failure" in json.loads(result.observation)["warnings"]
