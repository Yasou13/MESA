"""Content-addressed storage for uploaded original document bytes (D127)."""

from __future__ import annotations

import hashlib
import os
import re
import sys
import uuid
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path, PurePath
from typing import BinaryIO

ORIGINALS_DIR_NAME = "originals"
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_CHUNK_SIZE = 64 * 1024

_EXTENSION_CONTENT_TYPES: dict[str, str] = {
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".udf": "application/zip",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".csv": "text/csv; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
    ".md": "text/markdown; charset=utf-8",
}


class OriginalTooLargeError(ValueError):
    """Raised when an uploaded original file exceeds MESA_ORIGINAL_MAX_MB."""


@dataclass(frozen=True)
class StoredOriginal:
    sha256: str
    size_bytes: int
    path: Path
    deduplicated: bool = False


def content_type_for_filename(filename: str) -> str:
    """Return a safe canonical Content-Type derived from the upload extension."""
    ext = PurePath(filename).suffix.lower()
    return _EXTENSION_CONTENT_TYPES.get(ext, "application/octet-stream")


def _validate_sha256(sha256: str) -> str:
    normalized = (sha256 or "").strip().lower()
    if not _SHA256_RE.fullmatch(normalized):
        raise ValueError("invalid original SHA-256 digest")
    return normalized


def original_path(storage_root: Path, sha256: str) -> Path:
    """Return the content-addressed path ``<storage_root>/originals/<aa>/<sha256>``."""
    digest = _validate_sha256(sha256)
    return Path(storage_root) / ORIGINALS_DIR_NAME / digest[:2] / digest


def _chmod_owner_only(path: Path, mode: int) -> None:
    if os.name == "nt":
        return
    with suppress(OSError):
        os.chmod(path, mode)


def _fsync_dir(path: Path) -> None:
    if sys.platform == "win32":
        return
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def store_original_stream(
    storage_root: Path,
    stream: BinaryIO,
    *,
    max_bytes: int,
) -> StoredOriginal:
    """Atomically store stream bytes by SHA-256 under ``<storage_root>/originals``."""
    if max_bytes <= 0:
        raise ValueError("max_bytes must be positive")
    root = Path(storage_root) / ORIGINALS_DIR_NAME
    root.mkdir(parents=True, exist_ok=True)
    _chmod_owner_only(root, 0o700)

    tmp_path = root / f".tmp-{uuid.uuid4().hex}"
    digest = hashlib.sha256()
    size_bytes = 0
    try:
        if hasattr(stream, "seek"):
            stream.seek(0)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_BINARY"):
            flags |= os.O_BINARY
        fd = os.open(tmp_path, flags, 0o600)
        try:
            with os.fdopen(fd, "wb") as out:
                while True:
                    chunk = stream.read(_CHUNK_SIZE)
                    if not chunk:
                        break
                    size_bytes += len(chunk)
                    if size_bytes > max_bytes:
                        raise OriginalTooLargeError(
                            f"original file exceeds size limit ({max_bytes} bytes)"
                        )
                    digest.update(chunk)
                    out.write(chunk)
                out.flush()
                os.fsync(out.fileno())
        except Exception:
            with suppress(OSError):
                tmp_path.unlink(missing_ok=True)
            raise

        _chmod_owner_only(tmp_path, 0o600)
        sha_hex = digest.hexdigest()
        shard_dir = root / sha_hex[:2]
        shard_dir.mkdir(parents=True, exist_ok=True)
        _chmod_owner_only(shard_dir, 0o700)
        target = shard_dir / sha_hex
        deduplicated = target.exists()
        if deduplicated:
            # Content-addressed deduplication: identical bytes already persisted.
            with suppress(OSError):
                tmp_path.unlink(missing_ok=True)
        else:
            os.replace(tmp_path, target)
            _chmod_owner_only(target, 0o600)
            _fsync_dir(shard_dir)
        return StoredOriginal(
            sha256=sha_hex,
            size_bytes=size_bytes,
            path=target,
            deduplicated=deduplicated,
        )
    except Exception:
        with suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise


def delete_original(storage_root: Path, sha256: str) -> bool:
    """Delete an unreferenced original blob and prune its shard directory if empty."""
    path = original_path(storage_root, sha256)
    if path.is_symlink():
        raise ValueError("original blob path must not be a symlink")
    if not path.exists():
        return False
    path.unlink(missing_ok=True)
    _fsync_dir(path.parent)
    with suppress(OSError):
        path.parent.rmdir()
    return True


def verify_original_blob(storage_root: Path, sha256: str) -> bool:
    """Return True iff the content-addressed original exists and matches its SHA-256."""
    digest = _validate_sha256(sha256)
    path = original_path(storage_root, digest)
    if path.is_symlink() or not path.is_file():
        return False
    computed = hashlib.sha256()
    with path.open("rb") as stream:
        while True:
            chunk = stream.read(_CHUNK_SIZE)
            if not chunk:
                break
            computed.update(chunk)
    return computed.hexdigest() == digest


def reconcile_orphan_originals_on_disk(
    storage_root: Path,
    referenced_sha256s: set[str],
) -> dict[str, int]:
    """Remove stranded temp files and unreferenced promoted original blobs (D130).

    Must be called under the storage writer fence so no concurrent writer is
    promoting a blob between disk inspection and SQLite reference lookup.
    """
    root = Path(storage_root) / ORIGINALS_DIR_NAME
    removed_temp_files = 0
    removed_orphan_blobs = 0
    failed_deletes = 0
    if not root.is_dir():
        return {
            "removed_temp_files": 0,
            "removed_orphan_blobs": 0,
            "failed_deletes": 0,
        }

    normalized_refs = {s.strip().lower() for s in referenced_sha256s if s}
    for entry in list(root.iterdir()):
        if entry.is_symlink():
            continue
        if entry.is_file() and entry.name.startswith(".tmp-"):
            try:
                entry.unlink(missing_ok=True)
                removed_temp_files += 1
            except OSError:
                failed_deletes += 1
            continue
        if not entry.is_dir():
            continue
        for blob in list(entry.iterdir()):
            if blob.is_symlink():
                continue
            if blob.is_file():
                name = blob.name.lower()
                if name.startswith(".tmp-"):
                    try:
                        blob.unlink(missing_ok=True)
                        removed_temp_files += 1
                    except OSError:
                        failed_deletes += 1
                elif _SHA256_RE.fullmatch(name) and name not in normalized_refs:
                    try:
                        blob.unlink(missing_ok=True)
                        removed_orphan_blobs += 1
                    except OSError:
                        failed_deletes += 1
        _fsync_dir(entry)
        with suppress(OSError):
            entry.rmdir()
    _fsync_dir(root)
    return {
        "removed_temp_files": removed_temp_files,
        "removed_orphan_blobs": removed_orphan_blobs,
        "failed_deletes": failed_deletes,
    }
