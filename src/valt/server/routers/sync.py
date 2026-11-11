from __future__ import annotations

import hashlib
import json
import logging
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from valt.server.database import get_db
from valt.server.middleware.auth import AuthContext, get_api_key_auth
from valt.server.models import SyncIdempotency
from valt.server.schemas import (
    SyncEntryOut,
    SyncPullResponse,
    SyncPushRequest,
    SyncPushResponse,
    SyncStatusResponse,
)
from valt.server.services.plan_limits import check_push_limits
from valt.server.services.tenant_schema import get_tenant_schema

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/sync", tags=["sync"])

# Max entries per push batch
MAX_BATCH_SIZE = 1000

# Max content size per entry (1 MB)
MAX_CONTENT_SIZE = 1_048_576


def _advisory_lock_id(tenant_id: str) -> int:
    """Derive a deterministic int64 advisory lock ID from tenant UUID."""
    digest = hashlib.sha256(str(tenant_id).encode()).hexdigest()
    return int(digest[:16], 16) % (2**63)


def _same_metadata(incoming: dict[str, object] | None, stored: object) -> bool:
    """True when pushed metadata equals what is stored (None and {} are the same).

    Stored metadata is JSONB; drivers hand it back decoded, but accept JSON text too.
    """
    if isinstance(stored, str):
        try:
            stored = json.loads(stored)
        except json.JSONDecodeError:
            return False
    return (incoming or None) == (stored or None)


def _content_hash(content: str) -> str:
    """Compute SHA-256 hash of entry content."""
    return hashlib.sha256(content.encode()).hexdigest()


def _request_hash(body: SyncPushRequest) -> str:
    """Compute a deterministic SHA-256 hash of the push request body."""
    canonical = json.dumps(
        [e.model_dump(mode="json") for e in body.entries],
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


# ---------------------------------------------------------------------------
# POST /push
# ---------------------------------------------------------------------------


@router.post("/push", response_model=SyncPushResponse)
async def sync_push(
    body: SyncPushRequest,
    auth: AuthContext = Depends(get_api_key_auth),
    db: AsyncSession = Depends(get_db),
) -> SyncPushResponse:
    """Push a batch of entries to the tenant's data store.

    All entries are applied atomically within a single transaction.
    Duplicates (same producer + source_id with matching content_hash) are skipped.
    """
    entries = body.entries

    # --- Validate batch size ---
    if len(entries) > MAX_BATCH_SIZE:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Batch too large: {len(entries)} entries (max {MAX_BATCH_SIZE})",
        )

    if len(entries) == 0:
        return SyncPushResponse(created=0, updated=0, skipped=0, deleted=0)

    # --- Validate individual entries ---
    seen_pairs: set[tuple[str, str]] = set()
    for i, entry in enumerate(entries):
        if not entry.producer or not entry.source_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Entry {i}: producer and source_id are required",
            )

        if len(entry.content) > MAX_CONTENT_SIZE:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Entry {i}: content exceeds max size ({MAX_CONTENT_SIZE} bytes)",
            )

        pair = (entry.producer, entry.source_id)
        if pair in seen_pairs:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Entry {i}: duplicate (producer, source_id) pair in batch",
            )
        seen_pairs.add(pair)

    # --- Resolve tenant schema ---
    schema = await get_tenant_schema(db, auth.tenant_id)

    # --- Acquire advisory lock for this tenant ---
    # Everything that reads state a concurrent push can change (idempotency
    # rows, usage counters) happens after this point. Checked before the lock,
    # two concurrent retries with one idempotency key both miss, both apply,
    # and the second dies on the uq_sync_idempotency constraint; two
    # concurrent pushes can also both pass the plan limits.
    lock_id = _advisory_lock_id(auth.tenant_id)
    await db.execute(text("SELECT pg_advisory_xact_lock(:lock_id)"), {"lock_id": lock_id})

    # --- Idempotency check ---
    req_hash: str | None = None
    if body.idempotency_key:
        req_hash = _request_hash(body)
        existing_idem = await db.execute(
            select(SyncIdempotency).where(
                SyncIdempotency.tenant_id == auth.tenant_id,
                SyncIdempotency.key_id == auth.key_id,
                SyncIdempotency.idempotency_key == body.idempotency_key,
            )
        )
        idem_row = existing_idem.scalar_one_or_none()
        if idem_row is not None:
            if idem_row.request_hash == req_hash:
                # Replay: return the stored response
                stored = idem_row.response_json or {}
                return SyncPushResponse(
                    created=stored.get("created", 0),
                    updated=stored.get("updated", 0),
                    skipped=stored.get("skipped", 0),
                    deleted=stored.get("deleted", 0),
                )
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Idempotency key reused with different request body",
            )

    # --- Check plan limits ---
    batch_producers = {e.producer for e in entries}
    live = [e for e in entries if not e.is_deleted]
    await check_push_limits(
        db,
        auth.tenant_id,
        schema,
        len(live),
        batch_producers,
        incoming_bytes=sum(len(e.content.encode()) for e in live),
        live_pairs=[(e.producer, e.source_id) for e in live],
    )

    # --- Process entries ---
    created = 0
    updated = 0
    skipped = 0
    deleted = 0

    for entry in entries:
        entry_hash = _content_hash(entry.content)

        # Check if entry already exists
        existing = await db.execute(
            text(
                f"SELECT id, content_hash, is_deleted, version, metadata, schema_version "
                f"FROM {schema}.entries "
                f"WHERE producer = :producer AND source_id = :source_id"
            ),
            {"producer": entry.producer, "source_id": entry.source_id},
        )
        row = existing.mappings().first()

        if row is not None:
            # Entry exists
            if entry.is_deleted and row["is_deleted"]:
                # Already deleted, no-op (idempotent tombstone retry)
                skipped += 1
            elif entry.is_deleted and not row["is_deleted"]:
                # Soft-delete: update content_hash so retries are idempotent
                await db.execute(
                    text(
                        f"UPDATE {schema}.entries SET "
                        f"is_deleted = true, "
                        f"content_hash = :content_hash, "
                        f"deleted_at = :deleted_at, "
                        f"change_seq = nextval('{schema}.change_seq'), "
                        f"updated_at = :updated_at "
                        f"WHERE id = :id"
                    ),
                    {
                        "content_hash": entry_hash,
                        "deleted_at": datetime.now(UTC),
                        "updated_at": datetime.now(UTC),
                        "id": row["id"],
                    },
                )
                deleted += 1
            elif (
                entry_hash == row["content_hash"]
                and not row["is_deleted"]
                and _same_metadata(entry.metadata, row["metadata"])
                and entry.schema_version == row["schema_version"]
            ):
                # Nothing the client sent differs from what is stored: skip
                skipped += 1
            else:
                # Content, metadata or schema_version changed, or a tombstoned
                # entry is being pushed live again: update
                new_version = row["version"] + 1
                await db.execute(
                    text(
                        f"UPDATE {schema}.entries SET "
                        f"content = :content, "
                        f"metadata = :metadata, "
                        f"content_hash = :content_hash, "
                        f"version = :version, "
                        f"schema_version = :schema_version, "
                        f"change_seq = nextval('{schema}.change_seq'), "
                        f"updated_at = :updated_at, "
                        f"is_deleted = false, "
                        f"deleted_at = null "
                        f"WHERE id = :id"
                    ),
                    {
                        "content": entry.content,
                        "metadata": json.dumps(entry.metadata) if entry.metadata else None,
                        "content_hash": entry_hash,
                        "version": new_version,
                        "schema_version": entry.schema_version,
                        "updated_at": datetime.now(UTC),
                        "id": row["id"],
                    },
                )
                updated += 1
        else:
            # New entry
            await db.execute(
                text(
                    f"INSERT INTO {schema}.entries "
                    f"(producer, kind, source_id, content, metadata, content_hash, "
                    f"schema_version, is_deleted, change_seq) "
                    f"VALUES (:producer, :kind, :source_id, :content, :metadata, "
                    f":content_hash, :schema_version, :is_deleted, "
                    f"nextval('{schema}.change_seq'))"
                ),
                {
                    "producer": entry.producer,
                    "kind": entry.kind,
                    "source_id": entry.source_id,
                    "content": entry.content,
                    "metadata": json.dumps(entry.metadata) if entry.metadata else None,
                    "content_hash": entry_hash,
                    "schema_version": entry.schema_version,
                    "is_deleted": entry.is_deleted,
                },
            )
            if entry.is_deleted:
                deleted += 1
            else:
                created += 1

    # Update tenant usage counters
    usage_result = await db.execute(
        text(
            f'SELECT COUNT(*) AS entry_count, '
            f'COALESCE(SUM(octet_length(content)), 0) AS storage_bytes '
            f'FROM "{schema}".entries WHERE is_deleted = false'
        )
    )
    usage = usage_result.mappings().one()
    await db.execute(
        text(
            "UPDATE tenants SET entry_count = :entry_count, storage_bytes = :storage_bytes "
            "WHERE id = :tenant_id"
        ),
        {
            "tenant_id": auth.tenant_id,
            "entry_count": usage["entry_count"],
            "storage_bytes": usage["storage_bytes"],
        },
    )

    # --- Record idempotency key before commit ---
    response_data = {
        "created": created,
        "updated": updated,
        "skipped": skipped,
        "deleted": deleted,
    }
    if body.idempotency_key and req_hash:
        db.add(SyncIdempotency(
            tenant_id=auth.tenant_id,
            key_id=auth.key_id,
            idempotency_key=body.idempotency_key,
            request_hash=req_hash,
            response_json=response_data,
        ))

    await db.commit()

    logger.info(
        "Sync push: tenant=%s created=%d updated=%d skipped=%d deleted=%d",
        auth.tenant_id,
        created,
        updated,
        skipped,
        deleted,
    )

    return SyncPushResponse(**response_data)


# ---------------------------------------------------------------------------
# GET /pull
# ---------------------------------------------------------------------------


@router.get("/pull", response_model=SyncPullResponse)
async def sync_pull(
    auth: AuthContext = Depends(get_api_key_auth),
    db: AsyncSession = Depends(get_db),
    cursor: int = Query(default=0, ge=0, description="Pull entries after this change_seq"),
    producers: str | None = Query(default=None, description="Comma-separated producer filter"),
    kinds: str | None = Query(default=None, description="Comma-separated kind filter"),
    limit: int = Query(default=100, ge=1, le=1000, description="Max entries to return"),
) -> SyncPullResponse:
    """Pull entries from the tenant's data store, ordered by change sequence."""
    schema = await get_tenant_schema(db, auth.tenant_id)

    # Build query with optional filters
    conditions = ["change_seq > :cursor"]
    params: dict = {"cursor": cursor, "limit": limit + 1}

    if producers:
        producer_list = [p.strip() for p in producers.split(",") if p.strip()]
        if producer_list:
            conditions.append("producer = ANY(:producers)")
            params["producers"] = producer_list

    if kinds:
        kind_list = [k.strip() for k in kinds.split(",") if k.strip()]
        if kind_list:
            conditions.append("kind = ANY(:kinds)")
            params["kinds"] = kind_list

    where_clause = " AND ".join(conditions)

    result = await db.execute(
        text(
            f"SELECT id, change_seq, producer, kind, source_id, content, "
            f"metadata, schema_version, version, is_deleted, created_at, updated_at "
            f"FROM {schema}.entries "
            f"WHERE {where_clause} "
            f"ORDER BY change_seq ASC "
            f"LIMIT :limit"
        ),
        params,
    )
    rows = result.mappings().all()

    has_more = len(rows) > limit
    result_rows = rows[:limit]

    next_cursor = result_rows[-1]["change_seq"] if result_rows else cursor

    entries = [
        SyncEntryOut(
            id=row["id"],
            change_seq=row["change_seq"],
            producer=row["producer"],
            kind=row["kind"],
            source_id=row["source_id"],
            content=row["content"],
            metadata=row["metadata"],
            schema_version=row["schema_version"],
            version=row["version"],
            is_deleted=row["is_deleted"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )
        for row in result_rows
    ]

    return SyncPullResponse(
        entries=entries,
        next_cursor=next_cursor,
        has_more=has_more,
    )


# ---------------------------------------------------------------------------
# GET /status
# ---------------------------------------------------------------------------


@router.get("/status", response_model=SyncStatusResponse)
async def sync_status(
    auth: AuthContext = Depends(get_api_key_auth),
    db: AsyncSession = Depends(get_db),
) -> SyncStatusResponse:
    """Get aggregate sync status for the tenant."""
    schema = await get_tenant_schema(db, auth.tenant_id)

    # Total non-deleted entries
    total_result = await db.execute(
        text(f"SELECT COUNT(*) FROM {schema}.entries WHERE is_deleted = false")
    )
    total_entries = total_result.scalar() or 0

    # Counts by producer
    producer_result = await db.execute(
        text(
            f"SELECT producer, COUNT(*) as cnt "
            f"FROM {schema}.entries WHERE is_deleted = false "
            f"GROUP BY producer"
        )
    )
    entries_by_producer = {
        row["producer"]: row["cnt"] for row in producer_result.mappings().all()
    }

    # Counts by kind
    kind_result = await db.execute(
        text(
            f"SELECT kind, COUNT(*) as cnt "
            f"FROM {schema}.entries WHERE is_deleted = false "
            f"GROUP BY kind"
        )
    )
    entries_by_kind = {
        row["kind"]: row["cnt"] for row in kind_result.mappings().all()
    }

    # Highest change_seq
    max_seq_result = await db.execute(
        text(f"SELECT COALESCE(MAX(change_seq), 0) FROM {schema}.entries")
    )
    highest_change_seq = max_seq_result.scalar() or 0

    # Devices for this tenant
    device_result = await db.execute(
        text(
            "SELECT device_id, name, last_seen_at, created_at "
            "FROM devices WHERE tenant_id = :tenant_id"
        ),
        {"tenant_id": auth.tenant_id},
    )
    devices = [
        {
            "device_id": row["device_id"],
            "name": row["name"],
            "last_seen_at": row["last_seen_at"].isoformat() if row["last_seen_at"] else None,
            "created_at": row["created_at"].isoformat(),
        }
        for row in device_result.mappings().all()
    ]

    return SyncStatusResponse(
        total_entries=total_entries,
        entries_by_producer=entries_by_producer,
        entries_by_kind=entries_by_kind,
        highest_change_seq=highest_change_seq,
        devices=devices,
    )
