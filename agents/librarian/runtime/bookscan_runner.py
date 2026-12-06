"""Host transport and atomic publication for full remote Bookscan runs."""
from __future__ import annotations

import hashlib
import json
import math
import re
import struct
import subprocess
import tempfile
import uuid
from contextlib import contextmanager
from pathlib import Path

from bookscan.capture import CAPTURE_OPERATIONS
from bookscan.runner_protocol import (MAX_PAYLOAD, ProtocolError, file_sha256, read_frame,
                                      unpack_bundle, write_frame)


class BookscanRunner:
    def __init__(self, settings: dict):
        if not isinstance(settings, dict) or settings.get("mode") != "ssh":
            raise ValueError("runner.mode must be ssh")
        command = settings.get("command")
        if not isinstance(command, list) or not command or not all(
                isinstance(arg, str) and arg for arg in command):
            raise ValueError("runner.command must be a nonempty argument list")
        timeout = settings.get("timeout", 900)
        if (type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0):
            raise ValueError("runner.timeout must be a positive number of seconds")
        self.command = command
        self.timeout = timeout

    def _call(self, operation: str, *, payload: bytes = b"", **fields) -> tuple[dict, bytes]:
        with (tempfile.TemporaryFile() as request, tempfile.TemporaryFile() as response,
              tempfile.TemporaryFile() as log):
            write_frame(request, {"operation": operation, **fields}, payload)
            request.seek(0)
            try:
                result = subprocess.run(self.command, stdin=request, stdout=response, stderr=log,
                                        timeout=self.timeout, check=False)
            except subprocess.TimeoutExpired as error:
                raise TimeoutError(f"remote Bookscan {operation} timed out") from error
            log.seek(max(0, log.tell() - 1500))
            diagnostic = log.read().decode(errors="replace").strip()
            if result.returncode:
                raise RuntimeError(f"remote Bookscan {operation} transport exited "
                                   f"with status {result.returncode}: {diagnostic}")
            response.seek(0)
            frame = read_frame(response)
            if frame is None or response.read(1):
                raise ProtocolError("expected exactly one remote Bookscan response")
        header, data = frame
        if "error" in header:
            raise RuntimeError(f"remote Bookscan {operation}: {header['error']}")
        if data and operation != "run_capture":
            raise ProtocolError("unexpected remote Bookscan response payload")
        if operation == "run_capture" and header.get("exit_code") == 2:
            raise RuntimeError(f"remote Bookscan failed with exit code 2: {diagnostic}")
        return header, data

    def describe(self) -> dict:
        description, _ = self._call("describe")
        if not all(isinstance(description.get(key), dict) and description[key]
                   for key in ("code", "models", "packages")):
            raise ProtocolError("incomplete remote Bookscan identity")
        return description

    def ensure_epub(self, path: Path, *, metadata: dict | None = None,
                    expected_sha256: str | None = None) -> str:
        if not 0 < path.stat().st_size <= MAX_PAYLOAD:
            raise ValueError("EPUB size outside Bookscan protocol limits")
        digest = file_sha256(path)
        if expected_sha256 is not None and digest != expected_sha256:
            raise ValueError("EPUB SHA-256 has changed")
        fields = {"epub_sha256": digest, "isbn_metadata": metadata}
        reply, _ = self._call("ensure_epub", **fields)
        if reply.get("cached") is False:
            reply, _ = self._call("ensure_epub", payload=path.read_bytes(), **fields)
        if reply.get("cached") is not True:
            raise ProtocolError("remote Bookscan did not verify EPUB cache")
        return digest

    def epub_lookup(self, epub: Path, queries: list[dict], *, expected_sha256: str | None = None) -> list:
        try:
            digest = self.ensure_epub(epub, expected_sha256=expected_sha256)
        except FileNotFoundError:
            if expected_sha256 is None:
                raise
            digest = expected_sha256
        reply, _ = self._call("epub_lookup", epub_sha256=digest, queries=queries)
        results = reply.get("results")
        if not isinstance(results, list) or len(results) != len(queries):
            raise ProtocolError("invalid remote Bookscan EPUB lookup results")
        return results

    @contextmanager
    def run_capture(self, original: bytes, *, work_root: Path | None, epub: Path | None,
                    settings: dict, manifest_entry: dict | None, isbn_metadata: dict | None = None,
                    expected_epub_sha256: str | None = None):
        digest = (self.ensure_epub(epub, metadata=isbn_metadata, expected_sha256=expected_epub_sha256)
                  if epub else None)
        header, payload = self._call("run_capture", payload=original, epub_sha256=digest,
                                     isbn=isbn_metadata["isbn13"] if isbn_metadata else None,
                                     settings=settings, manifest_entry=manifest_entry)
        status, run_id = header.get("exit_code"), header.get("run_id")
        if type(status) is not int or status not in (0, 1):
            raise RuntimeError(f"remote Bookscan failed with exit code {status}")
        if not isinstance(run_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", run_id):
            raise ProtocolError("invalid remote Bookscan run ID")
        if hashlib.sha256(payload).hexdigest() != header.get("bundle_sha256"):
            raise ProtocolError("remote Bookscan bundle SHA-256 mismatch")
        capture = header.get("capture")
        entry = header.get("manifest_entry")
        if not isinstance(capture, dict) or capture.get("operations") != list(CAPTURE_OPERATIONS):
            raise ProtocolError("invalid remote Bookscan capture metadata")
        if not isinstance(entry, dict) or entry.get("file") != "capture.png":
            raise ProtocolError("invalid remote Bookscan manifest entry")
        width, height = capture.get("width"), capture.get("height")
        if any(type(size) is not int or not 0 < size < 2**31 for size in (width, height)):
            raise ProtocolError("invalid remote Bookscan raster dimensions")
        run_prefix = f"output/{run_id}/"
        files = header.get("files")
        if not isinstance(files, dict) or any(
                name != "capture.png" and not name.startswith(run_prefix) for name in files):
            raise ProtocolError("unexpected files in remote Bookscan bundle")
        if work_root is not None:
            work_root = work_root.resolve()
            work_root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".bookscan-stage-", dir=work_root) as temporary:
            stage = Path(temporary)
            unpack_bundle(payload, files, stage)
            derivative = (stage / "capture.png").read_bytes()
            if (derivative[:16] != b"\x89PNG\r\n\x1a\n\x00\x00\x00\x0dIHDR" or
                    derivative[16:24] != struct.pack("!II", width, height) or
                    files.get("capture.png") != capture.get("sha256")):
                raise ProtocolError("remote Bookscan capture does not match its metadata")
            output = stage / run_prefix
            if any(not (output / file).is_file() for file in
                   ("review.html", "experiment-report.md", "manifest.resolved.json", "epub-index.json")):
                raise ProtocolError("incomplete remote Bookscan report")
            manifest = stage / "manifest.json"
            manifest.write_text(json.dumps({"pages": [entry]}, ensure_ascii=False), encoding="utf-8")
            run_file = output / "run.json"
            run = json.loads(run_file.read_bytes())
            epub_info = run.get("epub")
            if (run.get("run_id") != run_id or
                    (epub_info and epub_info["epub_sha256"]) != digest):
                raise ProtocolError("remote Bookscan report run ID or EPUB SHA-256 mismatch")
            destination = stage if work_root is None else work_root / f"run-{uuid.uuid4().hex}"
            run["config"].update(root=str(destination), output_dir=str(destination / "output"),
                                 manifest=str(destination / "manifest.json"),
                                 epub=str(epub.resolve()) if epub else None)
            run_file.write_text(json.dumps(run, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            # The adapter loads and validates the report before we publish the tree.
            yield output, derivative, width, height, header.get("identity")
            if work_root is not None:
                stage.rename(destination)
