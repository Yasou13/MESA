"""Crash-safe, manifest-backed backup and restore for an offline MESA storage root."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from mesa_storage.originals import verify_original_blob
from mesa_storage.writer_lock import StorageWriterLock, StorageWriterLockError

MANIFEST_NAME = "mesa-backup-manifest.json"
MANIFEST_VERSION = 1
CONSISTENCY_BOUNDARY = "sqlite-snapshot-plus-exclusive-derived-writer-lock"
_LEGACY_CONSISTENCY_BOUNDARY = "offline-stores-stopped"
_SQLITE_SUFFIXES = {".db", ".sqlite", ".sqlite3"}
_FORBIDDEN_NAMES = {".env", "id_rsa", "id_ed25519"}
_FORBIDDEN_SUFFIXES = {".key", ".pem", ".p12", ".pfx"}


class RecoveryError(RuntimeError):
    """An operator-correctable recovery safety failure."""


def _resolved_existing(path: Path) -> Path:
    if not path.exists():
        raise RecoveryError(f"path does not exist: {path}")
    return path.resolve(strict=True)


def _validate_path(path: Path, trusted_root: Path, *, must_exist: bool) -> Path:
    trusted = _resolved_existing(trusted_root)
    candidate = (
        _resolved_existing(path)
        if must_exist
        else path.absolute().resolve(strict=False)
    )
    if candidate == trusted or not candidate.is_relative_to(trusted):
        raise RecoveryError(
            f"path must be a child of trusted root {trusted}: {candidate}"
        )
    current = candidate
    while current != trusted:
        if current.exists() and current.is_symlink():
            raise RecoveryError(f"symlink is not allowed in recovery path: {current}")
        current = current.parent
    return candidate


def _reject_sensitive_name(relative: Path) -> None:
    for part in relative.parts:
        lowered = part.lower()
        if lowered in _FORBIDDEN_NAMES or lowered.startswith(".env"):
            raise RecoveryError(
                f"secret-bearing path is not allowed in backup: {relative}"
            )
        if Path(lowered).suffix in _FORBIDDEN_SUFFIXES:
            raise RecoveryError(f"key material is not allowed in backup: {relative}")


def _iter_files(root: Path) -> Iterable[Path]:
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root)
        _reject_sensitive_name(relative)
        if path.is_symlink():
            raise RecoveryError(
                f"symlink is not allowed in storage snapshot: {relative}"
            )
        if path.is_file() and path.name != MANIFEST_NAME:
            yield path


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _sqlite_ro_uri(path: Path) -> str:
    return f"{path.resolve().as_uri()}?mode=ro"


def _fsync_file(path: Path) -> None:
    mode = "r+b" if sys.platform == "win32" else "rb"
    with path.open(mode) as stream:
        os.fsync(stream.fileno())


def _fsync_dir(path: Path) -> None:
    if sys.platform == "win32":
        return
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _sqlite_integrity(path: Path) -> str:
    connection: sqlite3.Connection | None = None
    try:
        connection = sqlite3.connect(_sqlite_ro_uri(path), uri=True)
        result = str(connection.execute("PRAGMA integrity_check").fetchone()[0])
        return result
    except sqlite3.DatabaseError as exc:
        raise RecoveryError(
            f"SQLite integrity check failed for {path.name}: {type(exc).__name__}"
        ) from exc
    finally:
        if connection is not None:
            connection.close()


def _copy_sqlite(source: Path, destination: Path) -> None:
    source_connection = sqlite3.connect(_sqlite_ro_uri(source), uri=True)
    destination_connection = sqlite3.connect(destination)
    try:
        source_connection.backup(destination_connection)
        destination_connection.commit()
    except sqlite3.DatabaseError as exc:
        raise RecoveryError(
            f"SQLite snapshot failed for {source.name}: {type(exc).__name__}"
        ) from exc
    finally:
        destination_connection.close()
        source_connection.close()
    if _sqlite_integrity(destination) != "ok":
        raise RecoveryError(f"SQLite snapshot is corrupt: {source.name}")


def _copy_snapshot(source: Path, staging: Path) -> list[str]:
    sqlite_files: list[str] = []
    for source_file in _iter_files(source):
        relative = source_file.relative_to(source)
        if (
            source_file.name.endswith(("-wal", "-shm"))
            or source_file.name == ".mesa-single-writer.lock"
        ):
            continue
        destination = staging / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        if source_file.suffix.lower() in _SQLITE_SUFFIXES:
            _copy_sqlite(source_file, destination)
            sqlite_files.append(relative.as_posix())
        else:
            shutil.copyfile(source_file, destination)
        _fsync_file(destination)
        shutil.copystat(source_file, destination, follow_symlinks=False)
    return sqlite_files


def _alembic_version(path: Path) -> str | None:
    connection: sqlite3.Connection | None = None
    try:
        connection = sqlite3.connect(_sqlite_ro_uri(path), uri=True)
        row = connection.execute("SELECT version_num FROM alembic_version").fetchone()
        return str(row[0]) if row else None
    except sqlite3.DatabaseError:
        return None
    finally:
        if connection is not None:
            connection.close()


def _write_manifest(
    staging: Path, *, source: Path, sqlite_files: list[str]
) -> dict[str, Any]:
    files = [
        {
            "path": item.relative_to(staging).as_posix(),
            "sha256": _sha256(item),
            "size": item.stat().st_size,
        }
        for item in _iter_files(staging)
    ]
    sqlite = {
        relative: {
            "integrity_check": _sqlite_integrity(staging / relative),
            "alembic_version": _alembic_version(staging / relative),
        }
        for relative in sqlite_files
    }
    manifest: dict[str, Any] = {
        "format": "mesa-storage-backup",
        "manifest_version": MANIFEST_VERSION,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "consistency_boundary": CONSISTENCY_BOUNDARY,
        "canonical_truth": "sqlite",
        "sqlite_snapshot_atomicity": "per-database",
        "derived_projections": {
            "graph": "rebuildable",
            "vector": "rebuildable",
            "copy_boundary": "exclusive-storage-writer-lock",
        },
        "stores_stopped_input": "compatibility-precondition-not-authority",
        "source_basename": source.name,
        "files": files,
        "sqlite": sqlite,
    }
    manifest_path = staging / MANIFEST_NAME
    with manifest_path.open("x", encoding="utf-8") as stream:
        json.dump(manifest, stream, indent=2, sort_keys=True)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    _fsync_dir(staging)
    return manifest


def _load_manifest(snapshot: Path) -> dict[str, Any]:
    manifest_path = snapshot / MANIFEST_NAME
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RecoveryError("backup manifest is missing or invalid") from exc
    if (
        manifest.get("format") != "mesa-storage-backup"
        or manifest.get("manifest_version") != MANIFEST_VERSION
    ):
        raise RecoveryError("unsupported backup manifest")
    boundary = manifest.get("consistency_boundary")
    if boundary not in {CONSISTENCY_BOUNDARY, _LEGACY_CONSISTENCY_BOUNDARY}:
        raise RecoveryError("backup does not attest a supported consistency boundary")
    if boundary == CONSISTENCY_BOUNDARY and (
        manifest.get("canonical_truth") != "sqlite"
        or manifest.get("sqlite_snapshot_atomicity") != "per-database"
        or manifest.get("derived_projections")
        != {
            "graph": "rebuildable",
            "vector": "rebuildable",
            "copy_boundary": "exclusive-storage-writer-lock",
        }
        or manifest.get("stores_stopped_input")
        != "compatibility-precondition-not-authority"
    ):
        raise RecoveryError("backup consistency semantics are missing or invalid")
    from typing import cast

    return cast(dict[str, Any], manifest)


def _verify_hashes(snapshot: Path, manifest: dict[str, Any]) -> None:
    expected: dict[str, dict[str, Any]] = {}
    for record in manifest.get("files", []):
        relative = Path(str(record.get("path", "")))
        if relative.is_absolute() or ".." in relative.parts or not relative.parts:
            raise RecoveryError("manifest contains an unsafe path")
        if relative.as_posix() in expected:
            raise RecoveryError("manifest contains a duplicate path")
        expected[relative.as_posix()] = record
    actual = {
        item.relative_to(snapshot).as_posix(): item for item in _iter_files(snapshot)
    }
    if set(expected) != set(actual):
        raise RecoveryError("backup file set does not match manifest")
    for rel_str, path in actual.items():
        record = expected[rel_str]
        if (
            path.stat().st_size != int(record["size"])
            or _sha256(path) != record["sha256"]
        ):
            raise RecoveryError(f"backup hash mismatch: {rel_str}")


def _table_exists(connection: sqlite3.Connection, table: str) -> bool:
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name = ?", (table,)
    ).fetchone()
    return row is not None


def _state_counts(connection: sqlite3.Connection, table: str) -> dict[str, int]:
    if not _table_exists(connection, table):
        return {}
    return {
        str(state): int(count)
        for state, count in connection.execute(
            f'SELECT state, COUNT(*) FROM "{table}" GROUP BY state'
        ).fetchall()
    }


def _reconcile_v4_purged_documents(connection: sqlite3.Connection) -> dict[str, int]:
    if not _table_exists(connection, "documents"):
        return {"purged_documents": 0, "verified_documents": 0}
    purged_docs = [
        str(row[0])
        for row in connection.execute(
            "SELECT document_id FROM documents WHERE status = 'PURGED'"
        ).fetchall()
    ]
    has_assertions = _table_exists(connection, "v4_assertions")
    has_revisions = _table_exists(connection, "document_revisions")
    has_chunks = _table_exists(connection, "source_chunks")
    verified = 0
    for document_id in purged_docs:
        if has_assertions:
            active_assertions = connection.execute(
                "SELECT COUNT(*) FROM v4_assertions "
                "WHERE document_id = ? AND status != 'PURGED'",
                (document_id,),
            ).fetchone()[0]
            if int(active_assertions) > 0:
                raise RecoveryError(
                    f"purged document would be active after restore: {document_id}"
                )
        if has_revisions and has_chunks:
            non_empty_chunks = connection.execute(
                "SELECT COUNT(*) FROM source_chunks sc "
                "JOIN document_revisions dr ON dr.revision_id = sc.revision_id "
                "WHERE dr.document_id = ? AND sc.content_payload != ''",
                (document_id,),
            ).fetchone()[0]
            if int(non_empty_chunks) > 0:
                raise RecoveryError(
                    f"purged document retains source text after restore: {document_id}"
                )
        verified += 1
    return {"purged_documents": len(purged_docs), "verified_documents": verified}


def _reconcile_v4_originals(
    snapshot: Path, connection: sqlite3.Connection
) -> dict[str, int]:
    """Verify every referenced original blob exists and matches its SHA-256 (D127)."""
    if not _table_exists(connection, "document_revisions"):
        return {"originals_verified": 0}
    columns = {
        str(row[1])
        for row in connection.execute("PRAGMA table_info(document_revisions)").fetchall()
    }
    if "original_sha256" not in columns:
        return {"originals_verified": 0}
    purged_retained = int(
        connection.execute(
            "SELECT COUNT(*) FROM document_revisions "
            "WHERE UPPER(status) = 'PURGED' AND original_sha256 IS NOT NULL "
            "AND original_sha256 != ''"
        ).fetchone()[0]
    )
    if purged_retained > 0:
        raise RecoveryError(
            "purged document revision retains original file reference after restore"
        )
    referenced = [
        str(row[0])
        for row in connection.execute(
            "SELECT DISTINCT original_sha256 FROM document_revisions "
            "WHERE UPPER(status) != 'PURGED' AND original_sha256 IS NOT NULL "
            "AND original_sha256 != ''"
        ).fetchall()
    ]
    for sha256 in referenced:
        if not verify_original_blob(snapshot, sha256):
            raise RecoveryError(f"referenced original blob is missing or corrupt: {sha256}")
    return {"originals_verified": len(referenced)}


def validate_snapshot(snapshot: Path) -> dict[str, Any]:
    snapshot = snapshot.resolve(strict=True)
    manifest = _load_manifest(snapshot)
    _verify_hashes(snapshot, manifest)
    result: dict[str, Any] = {
        "valid": True,
        "files": len(manifest["files"]),
        "sqlite": {},
    }
    for relative in manifest.get("sqlite", {}):
        database = snapshot / relative
        if _sqlite_integrity(database) != "ok":
            raise RecoveryError(f"SQLite integrity check failed: {relative}")
        connection = sqlite3.connect(_sqlite_ro_uri(database), uri=True)
        try:
            result["sqlite"][relative] = {
                "integrity_check": "ok",
                "alembic_version": _alembic_version(database),
                "purge": _reconcile_v4_purged_documents(connection),
                "originals": _reconcile_v4_originals(snapshot, connection),
                "projection_states": _state_counts(connection, "projection_outbox"),
                "cleanup_states": _state_counts(
                    connection, "artifact_cleanup_outbox"
                ),
                "dispatch_states": _state_counts(connection, "dispatch_queue"),
                "finalization_states": _state_counts(
                    connection, "session_finalization_journal"
                ),
            }
        finally:
            connection.close()
    result["completion_receipt_files"] = sorted(
        item["path"]
        for item in manifest["files"]
        if item["path"].endswith(".receipts.jsonl")
    )
    return result


def create_backup(
    source: Path,
    destination: Path,
    trusted_root: Path,
    *,
    stores_stopped: bool = True,
    writer_lock: StorageWriterLock | None = None,
) -> dict[str, Any]:
    if not stores_stopped:
        raise RecoveryError(
            "backup requires an explicit stores-stopped consistency boundary"
        )
    source = _validate_path(source, trusted_root, must_exist=True)
    destination = _validate_path(destination, trusted_root, must_exist=False)
    if not source.is_dir():
        raise RecoveryError("source storage root must be a directory")
    if destination.exists():
        raise RecoveryError("backup destination already exists")

    acquired_lock: StorageWriterLock | None = None
    if writer_lock is not None:
        if not writer_lock.is_held_for(source):
            raise RecoveryError(
                "storage writer lock is not held for source storage root"
            )
    else:
        try:
            acquired_lock = StorageWriterLock.acquire(source, owner="mesa-backup")
        except StorageWriterLockError as exc:
            raise RecoveryError(
                f"storage root is not quiescent or has an active writer: {exc}"
            ) from exc

    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        staging = Path(
            tempfile.mkdtemp(
                prefix=f".{destination.name}.incomplete-", dir=destination.parent
            )
        )
        try:
            sqlite_files = _copy_snapshot(source, staging)
            if not sqlite_files:
                raise RecoveryError(
                    "storage root contains no canonical SQLite database"
                )
            _write_manifest(staging, source=source, sqlite_files=sqlite_files)
            validate_snapshot(staging)
            os.replace(staging, destination)
            _fsync_dir(destination.parent)
            return validate_snapshot(destination)
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
            raise
    finally:
        if acquired_lock is not None:
            acquired_lock.release()


def restore_backup(
    snapshot: Path, destination: Path, trusted_root: Path
) -> dict[str, Any]:
    snapshot = _validate_path(snapshot, trusted_root, must_exist=True)
    destination = _validate_path(destination, trusted_root, must_exist=False)
    validation = validate_snapshot(snapshot)
    if destination.exists():
        raise RecoveryError(
            "restore destination already exists; overwrite is forbidden"
        )
    destination.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(
        tempfile.mkdtemp(
            prefix=f".{destination.name}.incomplete-", dir=destination.parent
        )
    )
    try:
        for source_file in _iter_files(snapshot):
            relative = source_file.relative_to(snapshot)
            target = staging / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source_file, target)
            _fsync_file(target)
            shutil.copystat(source_file, target, follow_symlinks=False)
        manifest_source = snapshot / MANIFEST_NAME
        manifest_target = staging / MANIFEST_NAME
        shutil.copyfile(manifest_source, manifest_target)
        _fsync_file(manifest_target)
        _fsync_dir(staging)
        validate_snapshot(staging)
        os.replace(staging, destination)
        _fsync_dir(destination.parent)
        return {
            "restored": True,
            "validation": validation,
            "destination": str(destination),
        }
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="mesa-recovery")
    parser.add_argument("--trusted-root", type=Path, required=True)
    subparsers = parser.add_subparsers(dest="command", required=True)
    backup = subparsers.add_parser("backup")
    backup.add_argument("--source-root", type=Path, required=True)
    backup.add_argument("--backup-root", type=Path, required=True)
    backup.add_argument("--stores-stopped", action="store_true")
    restore = subparsers.add_parser("restore")
    restore.add_argument("--backup-root", type=Path, required=True)
    restore.add_argument("--restore-root", type=Path, required=True)
    validate = subparsers.add_parser("validate")
    validate.add_argument("--backup-root", type=Path, required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "backup":
            result = create_backup(
                args.source_root,
                args.backup_root,
                args.trusted_root,
                stores_stopped=args.stores_stopped,
            )
        elif args.command == "restore":
            result = restore_backup(
                args.backup_root, args.restore_root, args.trusted_root
            )
        else:
            snapshot = _validate_path(
                args.backup_root, args.trusted_root, must_exist=True
            )
            result = validate_snapshot(snapshot)
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0
    except RecoveryError as exc:
        print(f"mesa-recovery: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
