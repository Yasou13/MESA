"""Explicit physical reclaim of purged storage artifacts (D130 b)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from mesa_storage.recovery import MANIFEST_NAME
from mesa_storage.writer_lock import StorageWriterLock

if TYPE_CHECKING:
    from mesa_storage.dao import MemoryDAO

logger = logging.getLogger("MESA_Reclaim")

_SAFE_OPERATION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_TERMINAL_REBUILD_STATES = frozenset({"COMPLETED", "FINAL_FAILED", "CANCELLED"})


def _safe_child_path(root: Path, relative_path: str) -> Path | None:
    """Resolve a non-symlink path strictly contained inside ``root``."""
    resolved_root = root.resolve()
    if not relative_path or relative_path.startswith("/") or "\\" in relative_path:
        return None
    candidate = root / relative_path
    if candidate.is_symlink():
        return None
    try:
        resolved = candidate.resolve()
        resolved.relative_to(resolved_root)
    except (OSError, ValueError):
        return None
    if resolved == resolved_root:
        return None
    return resolved


def _is_mesa_rebuild_backup(path: Path) -> bool:
    """Return True iff ``path`` is a MESA recovery backup directory."""
    if not path.is_dir() or path.is_symlink():
        return False
    manifest = path / MANIFEST_NAME
    if not manifest.is_file() or manifest.is_symlink():
        return False
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(data, dict) and isinstance(data.get("files"), list)


def _remove_path(path: Path) -> bool:
    if path.is_symlink():
        raise ValueError("refusing to remove symlink during reclaim")
    if not path.exists():
        return False
    if path.is_dir():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)
    return True


def _reclaim_rebuild_backups_on_disk(
    storage_root: Path,
    extra_work_roots: Sequence[Path],
    *,
    terminal_operation_ids: frozenset[str] = frozenset(),
    active_operation_ids: frozenset[str] = frozenset(),
) -> tuple[list[str], list[dict[str, str]]]:
    """Delete MESA-made rebuild backup snapshots under safe rebuild directories."""
    removed: list[str] = []
    not_removed: list[dict[str, str]] = []
    candidate_roots: list[tuple[Path, str]] = []
    resolved_storage = storage_root.resolve()
    for name in ("rebuild-work", "rebuild_work", "rebuild_backups", "rebuild"):
        sub = resolved_storage / name
        if sub.is_dir() and not sub.is_symlink():
            candidate_roots.append((sub, name))

    env_work = os.environ.get("MESA_REBUILD_WORK_ROOT", "").strip()
    seen_roots = {r for r, _ in candidate_roots}
    for raw_root in (*extra_work_roots, *([Path(env_work)] if env_work else [])):
        try:
            resolved = Path(raw_root)
            if resolved.is_symlink():
                continue
            resolved = resolved.resolve()
        except OSError:
            continue
        if resolved.is_dir() and resolved not in seen_roots:
            seen_roots.add(resolved)
            candidate_roots.append((resolved, resolved.name))

    seen_backup_dirs: set[Path] = set()
    for work_root, label in candidate_roots:
        for child in sorted(work_root.iterdir()):
            if child.is_symlink():
                continue
            backup_dirs: list[Path] = []
            if _is_mesa_rebuild_backup(child):
                backup_dirs.append(child)
            elif child.is_dir():
                nested_backup = child / "backup"
                if _is_mesa_rebuild_backup(nested_backup):
                    backup_dirs.append(nested_backup)
            for bdir in backup_dirs:
                seen_backup_dirs.add(bdir.resolve())
                rel = f"{label}/{bdir.relative_to(work_root).as_posix()}"
                if child.name in active_operation_ids:
                    not_removed.append(
                        {
                            "component": "rebuild_backup",
                            "target": rel,
                            "reason": "active_rebuild_operation",
                        }
                    )
                    continue
                try:
                    if _remove_path(bdir):
                        removed.append(rel)
                except Exception as exc:
                    not_removed.append(
                        {
                            "component": "rebuild_backup",
                            "target": rel,
                            "reason": type(exc).__name__,
                        }
                    )

    # Rebuild preparation forbids work_root inside storage_root; the runbook places
    # --work-root as a sibling under trusted_root (e.g. <trusted_root>/rebuild-work/<op_id>/backup).
    # Only touch directories matching operation_ids recorded in THIS store's system_operations.
    known_op_ids = sorted(
        op_id
        for op_id in (terminal_operation_ids | active_operation_ids)
        if _SAFE_OPERATION_ID_RE.fullmatch(op_id)
    )
    trusted_parent = resolved_storage.parent
    if known_op_ids and trusted_parent != resolved_storage:
        for sibling_name in ("rebuild-work", "rebuild_work", "rebuild_backups", "work"):
            sibling_root = trusted_parent / sibling_name
            if not sibling_root.is_dir() or sibling_root.is_symlink():
                continue
            resolved_sibling = sibling_root.resolve()
            if resolved_sibling in seen_roots:
                continue
            for op_id in known_op_ids:
                op_dir = sibling_root / op_id
                if not op_dir.is_dir() or op_dir.is_symlink():
                    continue
                nested_backup = op_dir / "backup"
                if not _is_mesa_rebuild_backup(nested_backup):
                    continue
                resolved_bdir = nested_backup.resolve()
                if resolved_bdir in seen_backup_dirs:
                    continue
                seen_backup_dirs.add(resolved_bdir)
                rel = f"{sibling_name}/{op_id}/backup"
                if op_id in active_operation_ids:
                    not_removed.append(
                        {
                            "component": "rebuild_backup",
                            "target": rel,
                            "reason": "active_rebuild_operation",
                        }
                    )
                    continue
                try:
                    if _remove_path(nested_backup):
                        removed.append(rel)
                except Exception as exc:
                    not_removed.append(
                        {
                            "component": "rebuild_backup",
                            "target": rel,
                            "reason": type(exc).__name__,
                        }
                    )
    return removed, not_removed


def _remove_kuzu_leftovers(
    storage_root: Path,
) -> tuple[list[str], list[dict[str, str]]]:
    """Remove leftover legacy ``kuzu_db`` files/directories under ``storage_root``."""
    removed: list[str] = []
    not_removed: list[dict[str, str]] = []
    resolved_root = storage_root.resolve()
    candidates: list[Path] = []
    for entry in sorted(resolved_root.iterdir()):
        if entry.is_symlink():
            continue
        if entry.name == "kuzu_db" or entry.name.startswith("kuzu_db."):
            candidates.append(entry)
    projections_dir = resolved_root / "projections"
    if projections_dir.is_dir() and not projections_dir.is_symlink():
        for entry in sorted(projections_dir.rglob("kuzu_db*")):
            if not entry.is_symlink():
                candidates.append(entry)

    seen: set[Path] = set()
    for target in candidates:
        if target in seen or not target.exists():
            continue
        seen.add(target)
        rel = target.relative_to(resolved_root).as_posix()
        try:
            if _remove_path(target):
                removed.append(rel)
        except Exception as exc:
            not_removed.append(
                {
                    "component": "kuzu_db",
                    "target": rel,
                    "reason": type(exc).__name__,
                }
            )
    return removed, not_removed


async def run_physical_reclaim(
    dao: MemoryDAO,
    *,
    storage_root: Path | None = None,
    rebuild_work_roots: Sequence[Path] = (),
    acquire_writer_lock: bool = False,
) -> dict[str, Any]:
    """Run exclusive physical reclaim and verify purged data is unreadable (D130 b)."""
    root = (storage_root or dao.storage_root).resolve()
    writer_lock: StorageWriterLock | None = None
    if acquire_writer_lock:
        writer_lock = StorageWriterLock.acquire(root, owner="physical-reclaim")

    try:
        async with dao.reclaim_lock:
            not_removed: list[dict[str, str]] = []

            # 1. Drain any pending original-blob unlinks and reconcile orphans.
            orig_drain = await dao.process_pending_original_deletes()
            orig_orphans = await dao.reconcile_orphan_originals()

            # 2. Collect purged artifact IDs and pending cleanup state from SQLite.
            async with dao._sql.connection() as db:
                async with db.execute(
                    "SELECT DISTINCT physical_artifact_id FROM artifact_registry "
                    "WHERE store_name = 'VECTOR' AND state IN ('DELETED', 'TOMBSTONED') "
                    "AND physical_artifact_id NOT IN ("
                    "  SELECT physical_artifact_id FROM artifact_registry "
                    "  WHERE store_name = 'VECTOR' AND state = 'ACTIVE'"
                    ")"
                ) as cursor:
                    purged_vector_ids = {
                        str(row[0]) for row in await cursor.fetchall() if row[0]
                    }
                async with db.execute(
                    "SELECT DISTINCT physical_artifact_id FROM artifact_registry "
                    "WHERE store_name = 'SQL' AND artifact_kind = 'ASSERTION' "
                    "AND state IN ('DELETED', 'TOMBSTONED') "
                    "AND physical_artifact_id NOT IN ("
                    "  SELECT physical_artifact_id FROM artifact_registry "
                    "  WHERE store_name = 'SQL' AND artifact_kind = 'ASSERTION' "
                    "  AND state = 'ACTIVE'"
                    ")"
                ) as cursor:
                    purged_sql_assertion_ids = {
                        str(row[0]) for row in await cursor.fetchall() if row[0]
                    }
                async with db.execute(
                    "SELECT COUNT(*) FROM artifact_cleanup_outbox WHERE state != 'COMPLETED'"
                ) as cursor:
                    pending_cleanup_count = int((await cursor.fetchone())[0])
                async with db.execute(
                    "SELECT COUNT(*) FROM pending_original_deletes"
                ) as cursor:
                    pending_original_deletes = int((await cursor.fetchone())[0])
                async with db.execute(
                    "SELECT operation_id, state FROM system_operations "
                    "WHERE operation_kind = 'PROJECTION_REBUILD'"
                ) as cursor:
                    rebuild_ops = [
                        (str(row[0]), str(row[1]).upper())
                        for row in await cursor.fetchall()
                        if row[0]
                    ]
                terminal_rebuild_op_ids = frozenset(
                    op_id
                    for op_id, state in rebuild_ops
                    if state in _TERMINAL_REBUILD_STATES
                )
                active_rebuild_op_ids = frozenset(
                    op_id
                    for op_id, state in rebuild_ops
                    if state not in _TERMINAL_REBUILD_STATES
                )

            # 3. Compact LanceDB, drop old table versions, and verify purged IDs in all remaining versions.
            vec_reclaim_fn = getattr(dao._vec, "reclaim_versions", None)
            if callable(vec_reclaim_fn):
                vec_report = await vec_reclaim_fn(purged_node_ids=purged_vector_ids)
            else:
                vec_report = {
                    "tables_checked": 0,
                    "tables_compacted": 0,
                    "versions_removed": 0,
                    "remaining_versions_by_table": {},
                    "surviving_purged_vector_ids": [],
                    "errors": [],
                }
            for err in vec_report.get("errors", []):
                not_removed.append(
                    {"component": "lancedb", "target": str(err), "reason": "vector_reclaim_error"}
                )
            surviving_vector_ids = list(vec_report.get("surviving_purged_vector_ids", []))
            if surviving_vector_ids:
                not_removed.append(
                    {
                        "component": "lancedb",
                        "target": f"{len(surviving_vector_ids)} vector id(s)",
                        "reason": "purged_vector_still_readable",
                    }
                )

            # 4. Delete superseded rebuild generations under storage_root.
            removed_generations: list[str] = []
            async with dao._sql.transaction() as db:
                async with db.execute(
                    "SELECT active_generation_id, previous_generation_id "
                    "FROM projection_runtime WHERE runtime_id = 1"
                ) as cursor:
                    rt_row = await cursor.fetchone()
                active_gen_id = str(rt_row[0]) if rt_row is not None else None
                active_vector_rel: str | None = None
                if active_gen_id is not None:
                    async with db.execute(
                        "SELECT vector_relative_path FROM projection_generations "
                        "WHERE generation_id = ?",
                        (active_gen_id,),
                    ) as cursor:
                        act_row = await cursor.fetchone()
                    if act_row is not None:
                        active_vector_rel = str(act_row[0])

                async with db.execute(
                    "SELECT generation_id, vector_relative_path, graph_relative_path "
                    "FROM projection_generations "
                    "WHERE lifecycle_state IN ('RETAINED', 'FAILED') "
                    "AND generation_id IS NOT ?",
                    (active_gen_id,),
                ) as cursor:
                    superseded = [dict(row) for row in await cursor.fetchall()]

                for gen in superseded:
                    gen_id = str(gen["generation_id"])
                    removed_any_disk = False
                    for rel_key in ("vector_relative_path", "graph_relative_path"):
                        rel_val = str(gen.get(rel_key) or "")
                        if not rel_val or rel_val == active_vector_rel:
                            continue
                        target = _safe_child_path(root, rel_val)
                        if target is None:
                            continue
                        try:
                            if await asyncio.to_thread(_remove_path, target):
                                removed_any_disk = True
                        except Exception as exc:
                            not_removed.append(
                                {
                                    "component": "superseded_generation",
                                    "target": gen_id,
                                    "reason": type(exc).__name__,
                                }
                            )
                    # Clear previous_generation_id pointer so the retired generation is unaddressable.
                    await db.execute(
                        "UPDATE projection_runtime SET previous_generation_id = NULL, "
                        "updated_at = CURRENT_TIMESTAMP "
                        "WHERE runtime_id = 1 AND previous_generation_id = ?",
                        (gen_id,),
                    )
                    # Delete generation row when not pinned by an audit system_operations FK.
                    async with db.execute(
                        "SELECT 1 FROM system_operations "
                        "WHERE source_generation_id = ? OR target_generation_id = ? LIMIT 1",
                        (gen_id, gen_id),
                    ) as cursor:
                        has_op_ref = await cursor.fetchone() is not None
                    if not has_op_ref:
                        await db.execute(
                            "DELETE FROM projection_generations WHERE generation_id = ?",
                            (gen_id,),
                        )
                        removed_generations.append(gen_id)
                    elif removed_any_disk:
                        removed_generations.append(gen_id)
                await db.commit()

            # 5. Delete MESA-made rebuild backups and leftover kuzu_db files.
            removed_backups, backup_errors = await asyncio.to_thread(
                lambda: _reclaim_rebuild_backups_on_disk(
                    root,
                    tuple(rebuild_work_roots),
                    terminal_operation_ids=terminal_rebuild_op_ids,
                    active_operation_ids=active_rebuild_op_ids,
                )
            )
            not_removed.extend(backup_errors)

            removed_kuzu, kuzu_errors = await asyncio.to_thread(
                _remove_kuzu_leftovers, root
            )
            not_removed.extend(kuzu_errors)

            # 6. Close retained search connection & checkpoint(TRUNCATE) the SQLite WAL; report busy!
            await dao.invalidate_search_scope_cache()
            ckpt = await dao._sql.checkpoint("TRUNCATE")
            wal_busy = bool(int(ckpt.get("busy", -1)) != 0)
            wal_path = Path(str(dao._sql.db_path) + "-wal")
            wal_bytes_remaining = (
                wal_path.stat().st_size if wal_path.exists() else 0
            )
            if wal_busy:
                not_removed.append(
                    {
                        "component": "sqlite_wal",
                        "target": "mesa.db-wal",
                        "reason": "busy_reader",
                    }
                )

            # 7. Verify by ID that no purged SQL assertion rows remain readable.
            surviving_sql_assertions: list[str] = []
            async with dao._sql.connection() as db:
                if purged_sql_assertion_ids:
                    id_list = sorted(purged_sql_assertion_ids)
                    for i in range(0, len(id_list), 500):
                        chunk = id_list[i : i + 500]
                        marks = ",".join("?" for _ in chunk)
                        async with db.execute(
                            f"SELECT assertion_id FROM v4_assertions "
                            f"WHERE assertion_id IN ({marks})",
                            chunk,
                        ) as cursor:
                            surviving_sql_assertions.extend(
                                str(r[0]) for r in await cursor.fetchall()
                            )
            if surviving_sql_assertions:
                not_removed.append(
                    {
                        "component": "sqlite_assertions",
                        "target": f"{len(surviving_sql_assertions)} assertion id(s)",
                        "reason": "purged_assertion_still_present",
                    }
                )
            if pending_cleanup_count > 0:
                not_removed.append(
                    {
                        "component": "artifact_cleanup_outbox",
                        "target": f"{pending_cleanup_count} pending item(s)",
                        "reason": "cleanup_drain_incomplete",
                    }
                )
            if pending_original_deletes > 0:
                not_removed.append(
                    {
                        "component": "originals",
                        "target": f"{pending_original_deletes} pending blob(s)",
                        "reason": "original_unlink_pending",
                    }
                )

            verified = not not_removed
            return {
                "status": "completed" if verified else "incomplete",
                "verified": verified,
                "removed": {
                    "vector_tables_compacted": int(
                        vec_report.get("tables_compacted", 0)
                    ),
                    "vector_versions_removed": int(
                        vec_report.get("versions_removed", 0)
                    ),
                    "superseded_generations": removed_generations,
                    "rebuild_backups": removed_backups,
                    "kuzu_paths": removed_kuzu,
                    "original_blobs_deleted": int(orig_drain.get("deleted", 0)),
                    "orphan_original_temp_files": int(
                        orig_orphans.get("removed_temp_files", 0)
                    ),
                    "orphan_original_blobs": int(
                        orig_orphans.get("removed_orphan_blobs", 0)
                    ),
                },
                "wal_checkpoint": {
                    "mode": "TRUNCATE",
                    "busy": wal_busy,
                    "log_pages": int(ckpt.get("log_pages", -1)),
                    "checkpointed_pages": int(ckpt.get("checkpointed_pages", -1)),
                    "wal_bytes_remaining": int(wal_bytes_remaining),
                },
                "verification": {
                    "vector_tables_checked": int(vec_report.get("tables_checked", 0)),
                    "remaining_vector_versions": dict(
                        vec_report.get("remaining_versions_by_table", {})
                    ),
                    "surviving_purged_vector_ids": surviving_vector_ids,
                    "surviving_purged_sql_assertion_ids": sorted(
                        surviving_sql_assertions
                    ),
                    "pending_cleanup_count": pending_cleanup_count,
                    "pending_original_deletes": pending_original_deletes,
                },
                "not_removed": not_removed,
            }
    finally:
        if writer_lock is not None:
            writer_lock.release()
