from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Callable, Coroutine
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from valt.server.config import Settings, get_settings
from valt.server.database import get_db
from valt.server.middleware.auth import AuthContext, get_api_key_auth
from valt.server.models import SyncIdempotency
from valt.server.schemas import (
    SyncEntryOut,
    SyncIdempotencyKey,
    SyncPullResponse,
    SyncPushRequest,
    SyncPushResponse,
    SyncStatusResponse,
)
from valt.server.services.tenant_schema import get_tenant_schema

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/sync", tags=["sync"])


class _PushRoute(APIRoute):
    """Keep request values out of push validation errors."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handle = super().get_route_handler()

        async def handle_push(request: Request) -> Response:
            try:
                return await handle(request)
            except RequestValidationError as exc:
                detail = [{"loc": error["loc"], "msg": error["msg"], "type": error["type"]} for error in exc.errors()]
                raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=detail) from exc

        return handle_push


_push_router = APIRouter(route_class=_PushRoute)


def _advisory_lock_id(tenant_id: str) -> int:
    """Derive a deterministic int64 advisory lock ID from tenant UUID."""
    digest = hashlib.sha256(str(tenant_id).encode()).hexdigest()
    return int(digest[:16], 16) % (2**63)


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


async def _validate_push(
    body: SyncPushRequest,
    settings: Settings = Depends(get_settings),
) -> SyncPushRequest:
    if len(body.entries) > settings.SYNC_MAX_BATCH_SIZE:
        raise RequestValidationError(
            [
                {
                    "loc": ("body", "entries"),
                    "msg": f"Batch too large (max {settings.SYNC_MAX_BATCH_SIZE} entries)",
                    "type": "too_long",
                }
            ]
        )

    errors = []
    for i, entry in enumerate(body.entries):
        if len(entry.content.encode("utf-8")) > settings.SYNC_MAX_CONTENT_BYTES:
            errors.append(
                {
                    "loc": ("body", "entries", i, "content"),
                    "msg": f"Content exceeds {settings.SYNC_MAX_CONTENT_BYTES} UTF-8 bytes",
                    "type": "too_long",
                }
            )
        if entry.metadata is None:
            continue
        loc = ("body", "entries", i, "metadata")
        try:
            metadata = json.dumps(entry.metadata, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        except (ValueError, RecursionError):
            errors.append({"loc": loc, "msg": "Metadata must be valid JSON", "type": "value_error"})
        else:
            if len(metadata.encode("utf-8")) > settings.SYNC_MAX_METADATA_BYTES:
                errors.append(
                    {
                        "loc": loc,
                        "msg": f"Metadata exceeds {settings.SYNC_MAX_METADATA_BYTES} compact JSON UTF-8 bytes",
                        "type": "too_long",
                    }
                )
    if errors:
        raise RequestValidationError(errors)
    return body


@_push_router.post("/push", response_model=SyncPushResponse)
async def sync_push(
    body: SyncPushRequest = Depends(_validate_push),
    auth: AuthContext = Depends(get_api_key_auth),
    db: AsyncSession = Depends(get_db),
    idempotency_header: Annotated[SyncIdempotencyKey | None, Header(alias="Idempotency-Key")] = None,
) -> SyncPushResponse:
    """Push a batch of entries to the tenant's data store.

    All entries are applied atomically within a single transaction.
    Identical live entries and repeated tombstones are skipped.
    """
    if idempotency_header is not None and body.idempotency_key not in (None, idempotency_header):
        raise RequestValidationError(
            [
                {
                    "loc": ("header", "Idempotency-Key"),
                    "msg": "Idempotency-Key must match idempotency_key in the body",
                    "type": "value_error",
                }
            ]
        )
    idempotency_key = idempotency_header if idempotency_header is not None else body.idempotency_key

    entries = body.entries
    if not entries and idempotency_key is None:
        return SyncPushResponse(created=0, updated=0, skipped=0, deleted=0)

    # --- Detect duplicate identities ---
    seen_pairs: set[tuple[str, str]] = set()
    for i, entry in enumerate(entries):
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
    # rows, existing entries) happens after this point. Checked before the
    # lock, two concurrent retries with one idempotency key both miss, both
    # apply, and the second dies on the uq_sync_idempotency constraint.
    lock_id = _advisory_lock_id(auth.tenant_id)
    await db.execute(text("SELECT pg_advisory_xact_lock(:lock_id)"), {"lock_id": lock_id})

    # --- Idempotency check ---
    req_hash: str | None = None
    if idempotency_key is not None:
        req_hash = _request_hash(body)
        existing_idem = await db.execute(
            select(SyncIdempotency).where(
                SyncIdempotency.tenant_id == auth.tenant_id,
                SyncIdempotency.key_id == auth.key_id,
                SyncIdempotency.idempotency_key == idempotency_key,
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

    # --- Process entries ---
    created = 0
    updated = 0
    skipped = 0
    deleted = 0

    for entry in entries:
        entry_hash = _content_hash(entry.content)
        metadata_json = json.dumps(entry.metadata) if entry.metadata else None

        # Check if entry already exists
        existing = await db.execute(
            text(
                "SELECT id, content_hash, is_deleted, version, schema_version, kind, "
                "COALESCE(NULLIF(metadata, 'null'::jsonb), '{}'::jsonb) = "
                "COALESCE(CAST(:metadata AS jsonb), '{}'::jsonb) AS metadata_matches "
                f"FROM {schema}.entries "
                f"WHERE producer = :producer AND source_id = :source_id"
            ),
            {
                "producer": entry.producer,
                "source_id": entry.source_id,
                "metadata": None if entry.is_deleted else metadata_json,
            },
        )
        row = existing.mappings().first()

        if row is not None:
            # Entry exists
            if entry.is_deleted and row["is_deleted"]:
                # Already deleted, no-op (idempotent tombstone retry)
                skipped += 1
            elif entry.is_deleted:
                deleted_at = datetime.now(UTC)
                await db.execute(
                    text(
                        f"UPDATE {schema}.entries SET "
                        f"is_deleted = true, "
                        f"kind = :kind, "
                        f"version = :version, "
                        f"deleted_at = :deleted_at, "
                        f"change_seq = nextval('{schema}.change_seq'), "
                        f"updated_at = :updated_at "
                        f"WHERE id = :id"
                    ),
                    {
                        "kind": entry.kind,
                        "version": row["version"] + 1,
                        "deleted_at": deleted_at,
                        "updated_at": deleted_at,
                        "id": row["id"],
                    },
                )
                deleted += 1
            elif (
                entry_hash == row["content_hash"]
                and not row["is_deleted"]
                and entry.kind == row["kind"]
                and row["metadata_matches"]
                and entry.schema_version == row["schema_version"]
            ):
                # Nothing the client sent differs from what is stored: skip
                skipped += 1
            else:
                # A field changed or a tombstoned entry is being pushed live again.
                new_version = row["version"] + 1
                await db.execute(
                    text(
                        f"UPDATE {schema}.entries SET "
                        f"kind = :kind, "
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
                        "kind": entry.kind,
                        "content": entry.content,
                        "metadata": metadata_json,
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
                    f"schema_version, is_deleted, deleted_at, change_seq) "
                    f"VALUES (:producer, :kind, :source_id, :content, :metadata, "
                    f":content_hash, :schema_version, :is_deleted, :deleted_at, "
                    f"nextval('{schema}.change_seq'))"
                ),
                {
                    "producer": entry.producer,
                    "kind": entry.kind,
                    "source_id": entry.source_id,
                    "content": entry.content,
                    "metadata": metadata_json,
                    "content_hash": entry_hash,
                    "schema_version": entry.schema_version,
                    "is_deleted": entry.is_deleted,
                    "deleted_at": datetime.now(UTC) if entry.is_deleted else None,
                },
            )
            if entry.is_deleted:
                deleted += 1
            else:
                created += 1

    # --- Record idempotency key before commit ---
    response_data = {
        "created": created,
        "updated": updated,
        "skipped": skipped,
        "deleted": deleted,
    }
    if idempotency_key is not None and req_hash is not None:
        db.add(
            SyncIdempotency(
                tenant_id=auth.tenant_id,
                key_id=auth.key_id,
                idempotency_key=idempotency_key,
                request_hash=req_hash,
                response_json=response_data,
            )
        )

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


router.include_router(_push_router)


# ---------------------------------------------------------------------------
# GET /pull
# ---------------------------------------------------------------------------


@router.get("/pull", response_model=SyncPullResponse, responses={409: {"description": "Cursor is ahead of the server"}})
async def sync_pull(
    auth: AuthContext = Depends(get_api_key_auth),
    db: AsyncSession = Depends(get_db),
    cursor: int = Query(default=0, ge=0, description="Pull entries after this change_seq"),
    producers: str | None = Query(default=None, description="Comma-separated producer filter"),
    kinds: str | None = Query(default=None, description="Comma-separated kind filter"),
    limit: int = Query(default=100, ge=1, le=1000, description="Max entries to return"),
) -> SyncPullResponse | JSONResponse:
    """Pull entries from the tenant's data store, ordered by change sequence."""
    schema = await get_tenant_schema(db, auth.tenant_id)

    if cursor > 0:
        result = await db.execute(text(f"SELECT COALESCE(MAX(change_seq), 0) FROM {schema}.entries"))
        if cursor > result.scalar_one():
            return JSONResponse(
                status_code=409,
                content={"error": "stale_cursor", "detail": "Cursor is ahead of the server"},
            )

    # Build query with optional filters
    conditions = ["change_seq > :cursor"]
    params: dict[str, int | list[str]] = {"cursor": cursor, "limit": limit + 1}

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
    total_result = await db.execute(text(f"SELECT COUNT(*) FROM {schema}.entries WHERE is_deleted = false"))
    total_entries = total_result.scalar() or 0

    # Counts by producer
    producer_result = await db.execute(
        text(f"SELECT producer, COUNT(*) as cnt FROM {schema}.entries WHERE is_deleted = false GROUP BY producer")
    )
    entries_by_producer = {row["producer"]: row["cnt"] for row in producer_result.mappings().all()}

    # Counts by kind
    kind_result = await db.execute(
        text(f"SELECT kind, COUNT(*) as cnt FROM {schema}.entries WHERE is_deleted = false GROUP BY kind")
    )
    entries_by_kind = {row["kind"]: row["cnt"] for row in kind_result.mappings().all()}

    # Highest change_seq
    max_seq_result = await db.execute(text(f"SELECT COALESCE(MAX(change_seq), 0) FROM {schema}.entries"))
    highest_change_seq = max_seq_result.scalar() or 0

    return SyncStatusResponse(
        total_entries=total_entries,
        entries_by_producer=entries_by_producer,
        entries_by_kind=entries_by_kind,
        highest_change_seq=highest_change_seq,
    )
