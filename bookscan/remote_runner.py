"""Execute complete Bookscan runs over a private stdio connection."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
from contextlib import redirect_stdout
from pathlib import Path
from typing import BinaryIO

from .capture import CAPTURE_OPERATIONS, SETTINGS, prepare_capture
from .runner_protocol import (ProtocolError, file_sha256, pack_bundle, read_frame,
                              write_frame)


def worker_config(path: Path) -> dict:
    import yaml

    config = yaml.safe_load(path.read_text(encoding="utf-8"))
    models = config.get("models") if isinstance(config, dict) else None
    if not isinstance(models, dict) or "remote_command" in models:
        raise ValueError("worker config must supply local models without models.remote_command")
    models = {**models}
    for name in ("detection", "recognition"):
        key = f"{name}_dir"
        directory = Path(models[key]).expanduser()
        models[key] = str((path.resolve().parent / directory).resolve())
    models.setdefault("device", "cpu")
    return models


def _identity(models: dict, packages: dict) -> dict:
    return {
        "code": {path.name: file_sha256(path) for path in sorted(Path(__file__).parent.glob("*.py"))
                 if path.name not in {"review.py", "evaluate.py"}},
        "models": models,
        "packages": packages,
    }


def describe(models: dict) -> dict:
    from .environment import package_versions
    from .vision import model_hash, require_model

    hashes = {}
    for name in ("detection", "recognition"):
        directory = Path(models[f"{name}_dir"])
        require_model(directory)
        hashes[name] = model_hash(directory)
    return _identity({"detection_name": models["detection_name"],
                      "recognition_name": models["recognition_name"],
                      "hashes": hashes, "device": models["device"]}, package_versions())


def _atomic_store(path: Path, payload: bytes, *, sha256: str | None = None) -> None:
    fd, name = tempfile.mkstemp(prefix=".upload-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
        if sha256 is not None and file_sha256(Path(name)) != sha256:
            raise ProtocolError("EPUB upload SHA-256 mismatch")
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


class EpubCache:
    def __init__(self, root: Path):
        root.mkdir(parents=True, mode=0o700, exist_ok=True)
        self.root = root / "epubs"
        self.root.mkdir(mode=0o700, exist_ok=True)
        if self.root.is_symlink():
            raise ValueError("invalid EPUB cache directory")
        self.root.chmod(0o700)

    def path(self, digest: str) -> Path:
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ProtocolError("invalid EPUB SHA-256")
        return self.root / f"{digest}.epub"

    def find(self, digest: str) -> Path | None:
        path = self.path(digest)
        if not path.is_symlink() and path.is_file() and file_sha256(path) == digest:
            return path
        return None

    def _metadata_path(self, digest: str, isbn: str) -> Path:
        if not isinstance(isbn, str) or not re.fullmatch(r"[0-9]{13}", isbn):
            raise ProtocolError("invalid ISBN")
        return self.path(digest).with_suffix(f".{isbn}.metadata.json")

    def ensure(self, digest: str, payload: bytes, metadata: dict | None) -> bool:
        path = self.path(digest)
        if metadata is not None and not isinstance(metadata, dict):
            raise ProtocolError("invalid ISBN metadata")
        sidecar = self._metadata_path(digest, metadata.get("isbn13")) if metadata is not None else None
        if payload:
            _atomic_store(path, payload, sha256=digest)
        elif self.find(digest) is None:
            return False
        if sidecar is not None:
            encoded = json.dumps(metadata, ensure_ascii=False).encode()
            current = sidecar.read_bytes() if not sidecar.is_symlink() and sidecar.is_file() else None
            if current != encoded:
                _atomic_store(sidecar, encoded)
        return True

    def require(self, digest: str) -> Path:
        path = self.find(digest)
        if path is None:
            raise ProtocolError("EPUB missing or corrupt in worker cache")
        return path

    def metadata(self, digest: str, isbn: str) -> dict | None:
        path = self._metadata_path(digest, isbn)
        if not path.is_symlink() and path.is_file():
            return json.loads(path.read_bytes())
        return None


def run_capture(request: dict, original: bytes, models: dict, cache: EpubCache) -> tuple[dict, bytes]:
    from . import cli

    settings = request.get("settings", {})
    reviewed = request.get("manifest_entry")
    if (not isinstance(settings, dict) or any(key not in SETTINGS or not isinstance(value, dict)
                                             for key, value in settings.items()) or
            (reviewed is not None and not isinstance(reviewed, dict))):
        raise ProtocolError("invalid Bookscan capture settings")
    derivative, (width, height), entry = prepare_capture(original, reviewed)
    digest = request.get("epub_sha256")
    epub = cache.require(digest) if digest is not None else None
    isbn = request.get("isbn")
    with tempfile.TemporaryDirectory(prefix="bookscan-capture-") as name:
        root = Path(name)
        capture = root / "capture.png"
        capture.write_bytes(derivative)
        manifest = root / "manifest.json"
        cli.write_json(manifest, {"pages": [entry]})
        config = {**settings, "root": str(root), "epub": str(epub) if epub else None,
                  "manifest": str(manifest), "output_dir": str(root / "output"), "models": models}
        if epub and isbn is not None:
            config["isbn_metadata"] = cache.metadata(digest, isbn)
        config_path = root / "config.yaml"
        cli.write_json(config_path, config)
        status = cli.main(["run", "--config", str(config_path)])
        if status not in (0, 1):
            return {"exit_code": status, "run_id": None}, b""
        output, = (root / "output").iterdir()
        payload, checksums = pack_bundle(root, [capture, *output.rglob("*")])
        run = json.loads((output / "run.json").read_bytes())
        return {"exit_code": status, "run_id": output.name, "files": checksums,
                "identity": _identity(run["models"], run["environment"]["packages"]),
                "bundle_sha256": hashlib.sha256(payload).hexdigest(),
                "manifest_entry": entry, "capture": {"width": width, "height": height,
                    "operations": CAPTURE_OPERATIONS,
                    "sha256": hashlib.sha256(derivative).hexdigest()}}, payload


def serve(models: dict, cache: EpubCache, source: BinaryIO, sink: BinaryIO) -> None:
    with redirect_stdout(sys.stderr):
        while (frame := read_frame(source)) is not None:
            request, payload = frame
            try:
                operation = request.get("operation")
                if payload and operation not in {"ensure_epub", "run_capture"}:
                    raise ProtocolError("unexpected Bookscan request payload")
                if operation == "describe":
                    response, data = describe(models), b""
                elif operation == "ensure_epub":
                    hit = cache.ensure(request["epub_sha256"], payload, request.get("isbn_metadata"))
                    response, data = {"cached": hit}, b""
                elif operation == "run_capture":
                    response, data = run_capture(request, payload, models, cache)
                elif operation == "epub_lookup":
                    from .epub_lookup import lookup
                    results = lookup(cache.require(request["epub_sha256"]), request["queries"])
                    response, data = {"results": results}, b""
                else:
                    raise ProtocolError("unknown Bookscan worker operation")
                write_frame(sink, response, data)
            except Exception as error:
                write_frame(sink, {"error": f"{type(error).__name__}: {error}"})


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--cache-dir", type=Path, required=True)
    args = parser.parse_args()
    # Native libraries can also write to fd 1. Keep those logs off the wire.
    with os.fdopen(os.dup(sys.stdout.fileno()), "wb") as sink:
        os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
        serve(worker_config(args.config), EpubCache(args.cache_dir), sys.stdin.buffer, sink)


if __name__ == "__main__":
    main()
