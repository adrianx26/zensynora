"""Settings → Startup API: inspect and trigger boot-time LLMs, services, and scripts."""

from __future__ import annotations

from typing import Any, Dict

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from myclaw.web.settings_api import guard

router = APIRouter()


class RunScriptIn(BaseModel):
    index: int


@router.get("/api/startup", dependencies=guard)
async def get_startup() -> Dict[str, Any]:
    from myclaw.config import load_config
    from myclaw.startup import startup_summary

    return startup_summary(load_config())


@router.post("/api/startup/llamacpp/start", dependencies=guard)
async def trigger_llamacpp_startup() -> Dict[str, Any]:
    import asyncio
    from myclaw.config import load_config
    from myclaw.startup import start_llamacpp_from_config

    return await asyncio.to_thread(start_llamacpp_from_config, load_config())


@router.post("/api/startup/scripts/run", dependencies=guard)
async def trigger_startup_script(body: RunScriptIn) -> Dict[str, Any]:
    from myclaw.config import load_config
    from myclaw.startup import run_startup_script

    scripts = list(load_config().startup.scripts or [])
    if body.index < 0 or body.index >= len(scripts):
        raise HTTPException(status_code=404, detail="Startup script not found.")
    return run_startup_script(body.index, scripts[body.index])
