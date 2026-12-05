"""Read-only and resume endpoints for durable assimilation crawl manifests."""

from __future__ import annotations

from typing import Any, Dict, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from myclaw.knowledge.crawl_state import list_manifests
from myclaw.web.settings_api import guard

from .knowledge_import_api import DeepAssimilateIn, _base, deep_assimilation

router = APIRouter()


class ResumeCrawlIn(BaseModel):
    base: str = "default"
    source: str
    depth: int
    duration_seconds: Optional[float] = None
    unlimited: bool = False


@router.get("/api/knowledge/assimilation/manifests", dependencies=guard)
async def assimilation_manifests(base: str = "default") -> Dict[str, Any]:
    return {"manifests": list_manifests(_base(base))}


@router.post("/api/knowledge/assimilation/manifests/resume", dependencies=guard)
async def resume_assimilation(body: ResumeCrawlIn) -> Dict[str, Any]:
    if body.depth < 0 or body.depth > 3:
        raise HTTPException(status_code=400, detail="Crawl depth must be from 0 to 3.")
    selected_base = _base(body.base)
    return await deep_assimilation(DeepAssimilateIn(
        base=selected_base,
        request=body.source,
        crawl_depth=body.depth,
        duration_seconds=body.duration_seconds,
        unlimited=body.unlimited,
    ))
