"""Install and retire individual files previously managed by PAP."""

from __future__ import annotations

import fcntl
import hashlib
import os
import re
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .state import load_json, save_json

RECEIPT = ".pap-skills.json"
Fingerprint = dict[str, str | int]


@dataclass(frozen=True)
class Change:
    name: str
    action: str
    reason: str = ""


def _fingerprint(path: Path) -> Fingerprint | None:
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(mode):
        raise ValueError(f"expected a regular file: {path}")
    return {"sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "mode": mode & 0o777}


def _installed(workspace: Path) -> dict[str, Fingerprint]:
    receipt = workspace / RECEIPT
    if receipt.is_symlink() or (receipt.exists() and not receipt.is_file()):
        raise ValueError(f"invalid receipt: {receipt}")
    if not receipt.exists():
        return {}
    record = load_json(receipt)
    files = record.get("files")
    if type(record.get("version")) is not int or record["version"] != 1 or not isinstance(files, dict):
        raise ValueError(f"invalid receipt: {receipt}")
    for name, fingerprint in files.items():
        path = Path(name)
        if (path.is_absolute() or ".." in path.parts or len(path.parts) < 2
                or path.as_posix() != name or "\x00" in name
                or not isinstance(fingerprint, dict) or set(fingerprint) != {"sha256", "mode"}
                or not isinstance(fingerprint["sha256"], str)
                or not re.fullmatch("[0-9a-f]{64}", fingerprint["sha256"])
                or type(fingerprint["mode"]) is not int or not 0 <= fingerprint["mode"] <= 0o777):
            raise ValueError(f"invalid file entry in {receipt}")
    return files


def _sources(root: Path) -> dict[str, Fingerprint]:
    files = {}

    def visit(directory: Path) -> None:
        for path in directory.iterdir():
            if path.name in {".git", ".pytest_cache", "__pycache__"} or path.suffix in {".pyc", ".pyo"}:
                continue
            if path.is_symlink():
                raise ValueError(f"linked skill source: {path}")
            if path.is_dir():
                if directory != root or (path / "SKILL.md").is_file():
                    visit(path)
            elif directory != root:
                info = _fingerprint(path)
                if info is None:
                    raise ValueError(f"source disappeared: {path}")
                files[path.relative_to(root).as_posix()] = info

    if root.is_symlink():
        raise ValueError(f"linked skill root: {root}")
    if root.exists():
        visit(root)
    return files


def _current(workspace: Path, name: str) -> Fingerprint | None:
    path = workspace / "skills" / name
    parent = workspace
    for part in ("skills", *Path(name).parts[:-1]):
        parent = parent / part
        if parent.is_symlink() or (parent.exists() and not parent.is_dir()):
            raise ValueError(f"unexpected parent: {parent}")
    return _fingerprint(path)


def _compare(workspace: Path, previous: dict[str, Fingerprint],
             desired: dict[str, Fingerprint]) -> list[Change]:
    changes = []
    for name in sorted(previous.keys() | desired.keys()):
        old, new = previous.get(name), desired.get(name)
        try:
            actual = _current(workspace, name)
        except ValueError as exc:
            changes.append(Change(name, "conflict", str(exc)))
            continue
        if actual == new:
            if old != new:
                # Covers identical legacy installs and a previous interruption
                # between publishing a file and publishing the receipt.
                changes.append(Change(name, "adopt" if new else "forget"))
        elif actual != old:
            reason = "unmanaged" if old is None else "locally deleted" if actual is None else "locally modified"
            changes.append(Change(name, "conflict", reason))
        else:
            changes.append(Change(name, "add" if old is None else "remove" if new is None else "update"))
    return changes


def _publish(source: Path, destination: Path, info: Fingerprint, *, replace: bool) -> None:
    if source.is_symlink() or not source.is_file():
        raise ValueError(f"unexpected source: {source}")
    data = source.read_bytes()
    if hashlib.sha256(data).hexdigest() != info["sha256"]:
        raise ValueError(f"source changed during installation: {source}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=destination.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            os.fchmod(stream.fileno(), int(info["mode"]))
            stream.flush()
            os.fsync(stream.fileno())
        if replace:
            os.replace(tmp, destination)
        else:
            os.link(tmp, destination)  # never replace a newly created local file
    finally:
        Path(tmp).unlink(missing_ok=True)


def sync_skills(source: Path, workspace: Path, *, apply: bool) -> list[Change]:
    """Preview or apply a workspace upgrade. Any conflict blocks that workspace."""
    if workspace.is_symlink():
        raise ValueError(f"linked workspace: {workspace}")
    if not apply:
        return _compare(workspace, _installed(workspace), _sources(source))

    directory = os.open(workspace, os.O_DIRECTORY | os.O_RDONLY)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        previous, desired = _installed(workspace), _sources(source)
        changes = _compare(workspace, previous, desired)
        if not changes or any(item.action == "conflict" for item in changes):
            return changes
        for item in changes:
            name = item.name
            if item.action in {"adopt", "forget"}:
                continue
            if _current(workspace, name) != previous.get(name):
                raise ValueError(f"destination changed during installation: {name}")
            destination = workspace / "skills" / name
            if item.action == "remove":
                destination.unlink()
            else:
                _publish(source / name, destination, desired[name], replace=item.action == "update")
        save_json(workspace / RECEIPT, {"version": 1, "files": desired}, durable=True)
        return changes
    finally:
        os.close(directory)
