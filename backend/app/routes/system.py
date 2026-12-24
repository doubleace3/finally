"""System endpoints."""

from typing import Any

from fastapi import APIRouter

from app.dependencies import Source

router = APIRouter(prefix="/api", tags=["system"])


@router.get("/health")
async def health(source: Source) -> dict[str, Any]:
    return {"status": "ok", "market_data": source.status()}
