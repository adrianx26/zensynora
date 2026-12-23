"""Knowledge base health for the Web UI (KB phase 6, 2026-10-25).

GET /api/knowledge/health?base=   index drift, waiting links, open conflicts,
                                  embeddings, distillation, file watcher,
                                  import errors, .trash size and the warnings
                                  with what to do (the same rules as the doctor)
GET /api/knowledge/maintenance?base= database size, WAL and reclaimable pages
POST /api/knowledge/maintenance?base= run guarded maintenance in a background job
DELETE /api/knowledge/maintenance?base= request a stop between maintenance actions

Health/status reads are bounded. Maintenance jobs serialize with knowledge
writers and run off the event loop; every route uses the settings guard.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from typing import Any, Dict, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from myclaw.web.knowledge_api import _base
from myclaw.web.settings_api import guard

router = APIRouter()
logger = logging.getLogger(__name__)

_maintenance_lock = threading.Lock()
_maintenance_jobs: dict[str, dict[str, Any]] = {}


@router.get("/api/knowledge/health", dependencies=guard)
async def knowledge_health(base: Optional[str] = None) -> Dict[str, Any]:
    from myclaw.knowledge import health, workloads

    data = await asyncio.to_thread(health.health, _base(base))
    data["workloads"] = workloads.status()
    return data


@router.get("/api/knowledge/workloads", dependencies=guard)
async def knowledge_workloads(hours: float = 24, limit: int = 200) -> dict[str, Any]:
    from myclaw.knowledge import workloads

    bounded_hours = max(0.25, min(hours, 24 * 31))
    return {
        "status": workloads.status(),
        "history": workloads.history(bounded_hours, max(1, min(limit, 2000))),
        "recommendations": workloads.recommendations(bounded_hours),
    }


class MaintenanceRequest(BaseModel):
    actions: list[str] = ["quick_check", "optimize", "analyze", "checkpoint"]
    vacuum_confirmed: bool = False


def _maintenance_job_view(job: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    if not job:
        return None
    return {key: value for key, value in job.items() if not key.startswith("_")}


def _run_maintenance(base: str, job: dict[str, Any]) -> None:
    from myclaw.knowledge.maintenance import maintain_database
    from myclaw.knowledge import workloads

    try:
        with workloads.run(
            "database_maintenance", base, trigger="user",
            user_requested=True, work_units=len(job["actions"]),
        ) as workload:
            if workload is None:
                raise RuntimeError("Database maintenance was deferred because system resources are too low.")
            job["result"] = maintain_database(
                base,
                job["actions"],
                vacuum_confirmed=job["vacuum_confirmed"],
                progress=lambda phase: job.update(phase=phase),
                stop=lambda: bool(job["_stop"]),
            )
            workload.result = job["result"]
            workload.update(actions=len(job["actions"]), stopped=bool(job["result"].get("stopped")))
            if job["_stop"] or job["result"].get("stopped"):
                workload.cancel("maintenance-stopped")
            job["status"] = "stopped" if job["result"].get("stopped") else "done"
    except Exception as exc:
        logger.error("Knowledge: database maintenance of %s failed: %s", base, exc, exc_info=True)
        job["status"] = "error"
        job["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        job["finished"] = time.time()
        job["phase"] = "finished"


def _spawn_maintenance(base: str, job: dict[str, Any]) -> None:
    threading.Thread(
        target=_run_maintenance,
        args=(base, job),
        name=f"kb-maintenance-{base}",
        daemon=True,
    ).start()


@router.get("/api/knowledge/maintenance", dependencies=guard)
async def knowledge_maintenance_status(base: Optional[str] = None) -> dict[str, Any]:
    from myclaw.knowledge.maintenance import inspect_database

    b = _base(base)
    database = await asyncio.to_thread(inspect_database, b)
    with _maintenance_lock:
        job = _maintenance_job_view(_maintenance_jobs.get(b))
    return {"database": database, "job": job}


@router.post("/api/knowledge/maintenance", dependencies=guard, status_code=202)
async def knowledge_maintenance_start(
    request: MaintenanceRequest, base: Optional[str] = None
) -> dict[str, Any]:
    from myclaw.knowledge.maintenance import VALID_ACTIONS

    b = _base(base)
    actions = list(dict.fromkeys(request.actions))
    if not actions:
        raise HTTPException(status_code=400, detail="Select at least one maintenance action.")
    unknown = [action for action in actions if action not in VALID_ACTIONS]
    if unknown:
        raise HTTPException(status_code=400, detail=f"Unknown maintenance action: {unknown[0]}")
    if "vacuum" in actions and not request.vacuum_confirmed:
        raise HTTPException(status_code=400, detail="VACUUM requires explicit confirmation.")
    from myclaw.knowledge import workloads

    with _maintenance_lock:
        current = _maintenance_jobs.get(b)
        if current and current["status"] == "running":
            raise HTTPException(status_code=409, detail="Database maintenance is already running.")
        job = {
            "base": b,
            "status": "running",
            "phase": "starting",
            "actions": actions,
            "vacuum_confirmed": request.vacuum_confirmed,
            "started": time.time(),
            "finished": None,
            "error": None,
            "result": None,
            "estimate": workloads.estimate("database_maintenance", b, len(actions)),
            "_stop": False,
        }
        _maintenance_jobs[b] = job
    _spawn_maintenance(b, job)
    return {"ok": True, "job": _maintenance_job_view(job)}


@router.delete("/api/knowledge/maintenance", dependencies=guard)
async def knowledge_maintenance_stop(base: Optional[str] = None) -> dict[str, Any]:
    b = _base(base)
    with _maintenance_lock:
        job = _maintenance_jobs.get(b)
        if not job or job["status"] != "running":
            raise HTTPException(status_code=404, detail="No maintenance is running for this base.")
        job["_stop"] = True
        return {"ok": True, "job": _maintenance_job_view(job)}
