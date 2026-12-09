"""Tenant/workspace/dataset catalog persistence boundary."""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import uuid
from typing import Any, Protocol

from mesa_storage.sqlite_engine import AsyncEngine

_TOMBSTONE_HMAC_SETTING_KEY = "_mesa_tombstone_hmac_key"
PURGED_EXTERNAL_ID_PREFIX = "purged:"


class CatalogIdentityNotFoundError(ValueError):
    """A public catalog identifier has no mapping in its tenant scope."""


class CatalogRepositoryPort(Protocol):
    """Stable catalog operations required by API admission and ingestion."""

    async def create_workspace(
        self,
        *,
        tenant_id: str,
        workspace_id: str,
        tenant_name: str | None = None,
        workspace_name: str | None = None,
    ) -> dict[str, Any]: ...

    async def list_workspaces(self, *, tenant_id: str) -> list[dict[str, Any]]: ...

    async def ensure_scope(
        self,
        *,
        tenant_id: str,
        workspace_id: str,
        dataset_id: str,
        tenant_name: str | None = None,
        workspace_name: str | None = None,
        dataset_name: str | None = None,
    ) -> bool: ...

    async def resolve_id_in_tx(
        self,
        db: Any,
        *,
        tenant_id: str,
        kind: str,
        external_id: str,
        create: bool = False,
    ) -> str: ...

    async def external_id_in_tx(
        self, db: Any, *, tenant_id: str, kind: str, physical_id: str
    ) -> str | None: ...


class CatalogRepository:
    """Own the atomic SQLite catalog hierarchy and collision checks."""

    __slots__ = ("_sql",)

    def __init__(self, sqlite_engine: AsyncEngine) -> None:
        self._sql = sqlite_engine

    @staticmethod
    async def get_tombstone_hmac_key_in_tx(db: Any) -> bytes | None:
        """Read the per-store tombstone HMAC key without writing (read-only safe)."""
        async with db.execute(
            "SELECT setting_value_json FROM control_plane_settings "
            "WHERE setting_key = ?",
            (_TOMBSTONE_HMAC_SETTING_KEY,),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None or not row[0]:
            return None
        try:
            raw = json.loads(str(row[0]))
        except (TypeError, ValueError):
            return None
        if not isinstance(raw, str) or not raw:
            return None
        try:
            return bytes.fromhex(raw)
        except ValueError:
            return None

    @classmethod
    async def get_or_create_tombstone_hmac_key_in_tx(cls, db: Any) -> bytes:
        """Return or initialize the per-store 256-bit key for purged-ID fencing."""
        existing = await cls.get_tombstone_hmac_key_in_tx(db)
        if existing is not None:
            return existing
        generated = secrets.token_hex(32)
        await db.execute(
            "INSERT OR IGNORE INTO control_plane_settings "
            "(setting_key, setting_value_json, updated_at, updated_by) "
            "VALUES (?, ?, CURRENT_TIMESTAMP, 'system')",
            (_TOMBSTONE_HMAC_SETTING_KEY, json.dumps(generated)),
        )
        key = await cls.get_tombstone_hmac_key_in_tx(db)
        if key is None:
            raise RuntimeError("failed to initialize tombstone HMAC key")
        return key

    @staticmethod
    def purged_document_external_id(
        key: bytes, *, tenant_id: str, external_id: str
    ) -> str:
        """Derive a non-reversible per-store fenced lookup key for a purged document."""
        if external_id.startswith(PURGED_EXTERNAL_ID_PREFIX):
            return external_id
        digest = hmac.new(
            key,
            f"doc:{tenant_id}:{external_id}".encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        return f"{PURGED_EXTERNAL_ID_PREFIX}{digest}"

    @staticmethod
    def purged_idempotency_key(
        key: bytes,
        *,
        tenant_id: str,
        agent_id: str,
        dataset_id: str,
        operation_type: str,
        idempotency_key: str,
    ) -> str:
        """Derive a non-reversible per-store fenced lookup key for a purged receipt."""
        if idempotency_key.startswith(PURGED_EXTERNAL_ID_PREFIX):
            return idempotency_key
        digest = hmac.new(
            key,
            (
                f"idem:{tenant_id}:{agent_id}:{dataset_id}:"
                f"{operation_type}:{idempotency_key}"
            ).encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        return f"{PURGED_EXTERNAL_ID_PREFIX}{digest}"

    async def resolve_id_in_tx(
        self,
        db: Any,
        *,
        tenant_id: str,
        kind: str,
        external_id: str,
        create: bool = False,
    ) -> str:
        """Resolve one tenant-scoped public ID to its opaque physical key."""
        async with db.execute(
            "SELECT physical_id FROM v4_catalog_identities "
            "WHERE tenant_id = ? AND kind = ? AND external_id = ?",
            (tenant_id, kind, external_id),
        ) as cursor:
            row = await cursor.fetchone()
        if row is not None:
            return str(row[0])
        if kind == "document":
            hmac_key = await self.get_tombstone_hmac_key_in_tx(db)
            if hmac_key is not None:
                fenced_id = self.purged_document_external_id(
                    hmac_key, tenant_id=tenant_id, external_id=external_id
                )
                async with db.execute(
                    "SELECT physical_id FROM v4_catalog_identities "
                    "WHERE tenant_id = ? AND kind = 'document' AND external_id = ?",
                    (tenant_id, fenced_id),
                ) as cursor:
                    fenced_row = await cursor.fetchone()
                if fenced_row is not None:
                    return str(fenced_row[0])
        if not create:
            raise CatalogIdentityNotFoundError(
                f"unknown {kind} external identifier in tenant scope"
            )
        if kind in {"document", "revision"}:
            physical_id = f"mesa-{kind}-{uuid.uuid4().hex}"
        else:
            physical_id = (
                f"mesa-{kind}-"
                f"{uuid.uuid5(uuid.NAMESPACE_URL, f'mesa:catalog:{tenant_id}:{kind}:{external_id}').hex}"
            )
        await db.execute(
            "INSERT INTO v4_catalog_identities "
            "(tenant_id, kind, external_id, physical_id) VALUES (?, ?, ?, ?)",
            (tenant_id, kind, external_id, physical_id),
        )
        return physical_id

    async def external_id_in_tx(
        self, db: Any, *, tenant_id: str, kind: str, physical_id: str
    ) -> str | None:
        async with db.execute(
            "SELECT external_id FROM v4_catalog_identities "
            "WHERE tenant_id = ? AND kind = ? AND physical_id = ?",
            (tenant_id, kind, physical_id),
        ) as cursor:
            row = await cursor.fetchone()
        # A missing mapping is an inconsistent internal row, never authority to
        # return its storage-private physical identifier on a public surface.
        return str(row[0]) if row is not None else None

    async def create_workspace(
        self,
        *,
        tenant_id: str,
        workspace_id: str,
        tenant_name: str | None = None,
        workspace_name: str | None = None,
    ) -> dict[str, Any]:
        """Create one workspace without allowing cross-tenant ID reuse."""
        if not tenant_id or not workspace_id:
            raise ValueError("tenant and workspace identifiers are required")
        external_workspace_id = workspace_id
        async with self._sql.transaction() as db:
            await db.execute(
                "INSERT OR IGNORE INTO tenants (tenant_id, display_name) VALUES (?, ?)",
                (tenant_id, tenant_name or tenant_id),
            )
            workspace_id = await self.resolve_id_in_tx(
                db,
                tenant_id=tenant_id,
                kind="workspace",
                external_id=external_workspace_id,
                create=True,
            )
            await db.execute(
                "INSERT OR IGNORE INTO workspaces "
                "(workspace_id, tenant_id, name) VALUES (?, ?, ?)",
                (
                    workspace_id,
                    tenant_id,
                    workspace_name or external_workspace_id,
                ),
            )
            async with db.execute(
                "SELECT * FROM workspaces WHERE workspace_id = ?",
                (workspace_id,),
            ) as cursor:
                row = await cursor.fetchone()
            if row is None or row["tenant_id"] != tenant_id:
                raise ValueError("workspace identity collides with another tenant")
            await db.commit()
        result = dict(row)
        result["workspace_id"] = external_workspace_id
        return result

    async def list_workspaces(self, *, tenant_id: str) -> list[dict[str, Any]]:
        async with self._sql.connection() as db:
            async with db.execute(
                "SELECT i.external_id AS workspace_id, w.tenant_id, w.name, "
                "w.status, w.created_at FROM workspaces w "
                "JOIN v4_catalog_identities i ON i.tenant_id = w.tenant_id "
                "AND i.kind = 'workspace' AND i.physical_id = w.workspace_id "
                "WHERE w.tenant_id = ? ORDER BY w.name, i.external_id",
                (tenant_id,),
            ) as cursor:
                return [dict(row) for row in await cursor.fetchall()]

    async def ensure_scope(
        self,
        *,
        tenant_id: str,
        workspace_id: str,
        dataset_id: str,
        tenant_name: str | None = None,
        workspace_name: str | None = None,
        dataset_name: str | None = None,
    ) -> bool:
        """Idempotently provision one tenant/workspace/dataset hierarchy.

        Returns ``True`` when the dataset row was newly created by this call,
        or ``False`` when the dataset already existed.
        """
        if not tenant_id or not workspace_id or not dataset_id:
            raise ValueError("tenant, workspace and dataset identifiers are required")
        external_workspace_id = workspace_id
        external_dataset_id = dataset_id
        async with self._sql.transaction() as db:
            await db.execute(
                "INSERT OR IGNORE INTO tenants (tenant_id, display_name) VALUES (?, ?)",
                (tenant_id, tenant_name or tenant_id),
            )
            workspace_id = await self.resolve_id_in_tx(
                db,
                tenant_id=tenant_id,
                kind="workspace",
                external_id=external_workspace_id,
                create=True,
            )
            dataset_id = await self.resolve_id_in_tx(
                db,
                tenant_id=tenant_id,
                kind="dataset",
                external_id=external_dataset_id,
                create=True,
            )
            await db.execute(
                "INSERT OR IGNORE INTO workspaces "
                "(workspace_id, tenant_id, name) VALUES (?, ?, ?)",
                (
                    workspace_id,
                    tenant_id,
                    workspace_name or external_workspace_id,
                ),
            )
            async with db.execute(
                "SELECT tenant_id FROM workspaces WHERE workspace_id = ?",
                (workspace_id,),
            ) as cursor:
                workspace = await cursor.fetchone()
            if workspace is None or workspace[0] != tenant_id:
                raise ValueError("workspace identity collides with another tenant")
            insert_cursor = await db.execute(
                "INSERT OR IGNORE INTO datasets "
                "(dataset_id, tenant_id, workspace_id, name) VALUES (?, ?, ?, ?)",
                (
                    dataset_id,
                    tenant_id,
                    workspace_id,
                    dataset_name or external_dataset_id,
                ),
            )
            dataset_created = bool(insert_cursor.rowcount == 1)
            async with db.execute(
                "SELECT tenant_id, workspace_id, status FROM datasets WHERE dataset_id = ?",
                (dataset_id,),
            ) as cursor:
                row = await cursor.fetchone()
            if row is None or row[0] != tenant_id or row[1] != workspace_id:
                raise ValueError("dataset identity collides with another catalog scope")
            if str(row[2]).upper() != "ACTIVE":
                raise ValueError(f"dataset is {str(row[2]).lower()}")
            await db.commit()
        return dataset_created
