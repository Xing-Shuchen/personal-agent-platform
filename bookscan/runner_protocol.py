"""Versioned stdio frames and checksummed, uncompressed Bookscan bundles."""
from __future__ import annotations

import hashlib
import io
import json
import stat
import struct
import tarfile
from pathlib import Path, PurePosixPath
from typing import BinaryIO

_MAGIC = b"BOOKSCAN-RUNNER\x01"
_FRAME = struct.Struct("!IQ")
MAX_HEADER = 16 * 1024 * 1024
MAX_PAYLOAD = 512 * 1024 * 1024
_BLOCK = tarfile.BLOCKSIZE


class ProtocolError(ValueError):
    """Invalid worker protocol or bundle data."""


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _read_exact(stream: BinaryIO, size: int, *, allow_eof: bool = False) -> bytes:
    data = stream.read(size)
    if len(data) == size or (allow_eof and not data):
        return data
    result = bytearray(data)
    while len(result) < size:
        data = stream.read(size - len(result))
        if not data:
            raise ProtocolError("truncated Bookscan frame")
        result.extend(data)
    return bytes(result)


def read_frame(stream: BinaryIO) -> tuple[dict, bytes] | None:
    magic = _read_exact(stream, len(_MAGIC), allow_eof=True)
    if not magic:
        return None
    if magic != _MAGIC:
        raise ProtocolError("invalid Bookscan frame magic")
    header_size, payload_size = _FRAME.unpack(_read_exact(stream, _FRAME.size))
    if not 0 < header_size <= MAX_HEADER or payload_size > MAX_PAYLOAD:
        raise ProtocolError("invalid Bookscan frame size")
    try:
        header = json.loads(_read_exact(stream, header_size))
    except (UnicodeError, json.JSONDecodeError) as error:
        raise ProtocolError("invalid Bookscan JSON header") from error
    if not isinstance(header, dict):
        raise ProtocolError("Bookscan header must be a JSON object")
    return header, _read_exact(stream, payload_size)


def write_frame(stream: BinaryIO, header: dict, payload: bytes = b"") -> None:
    if not isinstance(header, dict):
        raise ProtocolError("Bookscan header must be a JSON object")
    encoded = json.dumps(header, ensure_ascii=False, allow_nan=False).encode()
    if len(encoded) > MAX_HEADER or len(payload) > MAX_PAYLOAD:
        raise ProtocolError("Bookscan frame exceeds size limit")
    stream.write(_MAGIC + _FRAME.pack(len(encoded), len(payload)))
    stream.write(encoded)
    stream.write(payload)
    stream.flush()


def _safe_name(name: str) -> PurePosixPath:
    path = PurePosixPath(name)
    if (not path.parts or path.is_absolute() or ".." in path.parts or
            path.as_posix() != name or "\\" in name or
            any(ord(char) < 32 or ord(char) == 127 for char in name)):
        raise ProtocolError(f"unsafe Bookscan bundle path: {name!r}")
    return path


def pack_bundle(root: Path, paths: list[Path]) -> tuple[bytes, dict[str, str]]:
    """Pack regular files under root using USTAR and return their SHA-256s."""
    bundle = io.BytesIO()
    checksums: dict[str, str] = {}
    with tarfile.open(fileobj=bundle, mode="w", format=tarfile.USTAR_FORMAT) as archive:
        for path in sorted(paths):
            name = path.relative_to(root).as_posix()
            _safe_name(name)
            if path.resolve() != root.resolve() / name:
                raise ProtocolError(f"unsafe Bookscan bundle member: {name}")
            info = path.lstat()
            if stat.S_ISDIR(info.st_mode):
                continue
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or name in checksums:
                raise ProtocolError(f"unsafe Bookscan bundle member: {name}")
            if bundle.tell() + info.st_size > MAX_PAYLOAD:
                raise ProtocolError("Bookscan bundle exceeds size limit")
            data = path.read_bytes()
            checksums[name] = hashlib.sha256(data).hexdigest()
            member = tarfile.TarInfo(name)
            member.size = len(data)
            member.mode = 0o600
            archive.addfile(member, io.BytesIO(data))
    payload = bundle.getvalue()
    if len(payload) > MAX_PAYLOAD:
        raise ProtocolError("Bookscan bundle exceeds size limit")
    return payload, checksums


def unpack_bundle(payload: bytes, checksums: dict[str, str], destination: Path) -> None:
    """Validate each member before writing it into a fresh private staging dir."""
    if (not isinstance(checksums, dict) or not checksums or destination.is_symlink()
            or not destination.is_dir() or any(destination.iterdir())):
        raise ProtocolError("invalid Bookscan bundle manifest or staging directory")
    if len(payload) > MAX_PAYLOAD or len(payload) % _BLOCK:
        raise ProtocolError("invalid Bookscan tar size")
    seen: set[str] = set()
    files: set[str] = set()
    offset = 0
    while offset + 2 * _BLOCK <= len(payload):
        header = payload[offset:offset + _BLOCK]
        if header == bytes(_BLOCK):
            tail = memoryview(payload)[offset:]
            if any(tail) or files != checksums.keys():
                raise ProtocolError("Bookscan bundle manifest or tar trailer mismatch")
            return
        try:
            member = tarfile.TarInfo.frombuf(header, "utf-8", "strict")
        except (tarfile.HeaderError, UnicodeError) as error:
            raise ProtocolError("invalid Bookscan tar header") from error
        name = _safe_name(member.name).as_posix()
        if name in seen or member.type not in (tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.DIRTYPE):
            raise ProtocolError(f"unsafe or duplicate Bookscan bundle member: {name}")
        seen.add(name)
        target = destination / name
        if member.isdir():
            if member.size:
                raise ProtocolError("invalid Bookscan tar directory")
            target.mkdir(parents=True, exist_ok=True)
        else:
            start = offset + _BLOCK
            end = start + member.size
            if member.size < 0 or end > len(payload):
                raise ProtocolError("truncated Bookscan tar member")
            data = memoryview(payload)[start:end]
            if hashlib.sha256(data).hexdigest() != checksums.get(name):
                raise ProtocolError(f"Bookscan bundle digest mismatch: {name}")
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as stream:
                stream.write(data)
            files.add(name)
        offset += _BLOCK + ((member.size + _BLOCK - 1) // _BLOCK) * _BLOCK
    raise ProtocolError("missing Bookscan tar trailer")
