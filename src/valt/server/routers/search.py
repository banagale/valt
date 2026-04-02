from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, Query
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from valt.server.database import get_db
from valt.server.middleware.auth import AuthContext, get_api_key_auth
from valt.server.schemas import SearchResponse, SearchResult
from valt.server.services.tenant_schema import get_tenant_schema

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1", tags=["search"])


@router.get("/search", response_model=SearchResponse)
async def search(
    auth: AuthContext = Depends(get_api_key_auth),
    db: AsyncSession = Depends(get_db),
    q: str = Query(..., min_length=1, description="Search query"),
    producers: str | None = Query(default=None, description="Comma-separated producer filter"),
    kinds: str | None = Query(default=None, description="Comma-separated kind filter"),
    limit: int = Query(default=50, ge=1, le=200, description="Max results to return"),
) -> SearchResponse:
    """Full-text search across the tenant's entries."""
    schema = await get_tenant_schema(db, auth.tenant_id)

    # Build query with optional filters
    conditions = [
        "search_vector @@ plainto_tsquery('english', :q)",
        "is_deleted = false",
    ]
    params: dict = {"q": q, "limit": limit}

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

    # Get matching results with headline
    result = await db.execute(
        text(
            f"SELECT id, producer, kind, source_id, content, metadata, "
            f"ts_headline('english', content, plainto_tsquery('english', :q)) as headline "
            f"FROM {schema}.entries "
            f"WHERE {where_clause} "
            f"ORDER BY ts_rank(search_vector, plainto_tsquery('english', :q)) DESC "
            f"LIMIT :limit"
        ),
        params,
    )
    rows = result.mappings().all()

    # Get total count (without limit)
    count_result = await db.execute(
        text(
            f"SELECT COUNT(*) FROM {schema}.entries "
            f"WHERE {where_clause}"
        ),
        params,
    )
    total = count_result.scalar() or 0

    results = [
        SearchResult(
            id=row["id"],
            producer=row["producer"],
            kind=row["kind"],
            source_id=row["source_id"],
            content=row["content"],
            metadata=row["metadata"],
            headline=row["headline"],
        )
        for row in rows
    ]

    logger.info(
        "Search: tenant=%s query=%r results=%d total=%d",
        auth.tenant_id,
        q,
        len(results),
        total,
    )

    return SearchResponse(results=results, total=total)
