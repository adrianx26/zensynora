"""Knowledge base import for the Web UI (KB phase 5, 2026-10-24).

Routes (guarded like the other knowledge routes: this computer or the admin key)
------
POST   /api/knowledge/assimilate           {base, source, max_notes} → {job_id}
POST   /api/knowledge/import?base=&kind=&filename=
                                           upload → {job_id}. The body is the file itself
                                           (application/octet-stream — what the Web UI
                                           sends), or multipart/form-data with the
                                           fields base, kind, file (needs python-multipart).
                                           2026-12-01: several files at once — repeat the
                                           ``file`` field (or send ``files``); one job
                                           imports them all and reports each one.
GET    /api/knowledge/import/{job_id}      status, progress, result
DELETE /api/knowledge/import/{job_id}      ask a running job to stop (keeps what it wrote)

Jobs run in a background thread (never on the event loop), at most
``knowledge.assimilation_max_jobs`` at a time (default 2, Settings → Features),
each with a time limit. Uploads are limited to ``MAX_UPLOAD_BYTES``, stored in
a temporary folder and deleted when the job ends.
"""

from __future__ import annotations

import asyncio
import logging
import re
import shutil
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from myclaw.web.settings_api import guard

logger = logging.getLogger(__name__)
router = APIRouter()

MAX_UPLOAD_BYTES = 200 * 1024 * 1024
# 2026-12-01: one upload may carry several files (the Web UI's file picker takes
# a selection). The per-file limit stays MAX_UPLOAD_BYTES; this bounds the batch.
MAX_UPLOAD_FILES = 50
MAX_UPLOAD_TOTAL_BYTES = 500 * 1024 * 1024
# 2026-12-01: the default number of jobs that may run at once. The real limit
# is ``knowledge.assimilation_max_jobs`` (Settings → Features), read at call
# time so a changed setting applies to the next job without a restart.
MAX_RUNNING = 2
JOB_SECONDS = 1800.0
KEEP_JOBS = 50
# 2026-12-01: a job that stopped to ask which subject is meant is kept this
# much longer, so the question is still there when the user comes back.
CLARIFY_KEEP = 150
BASE_RE = re.compile(r"^[\w.@-]{1,64}$")

_jobs: Dict[str, Dict[str, Any]] = {}
_budgets: Dict[str, Any] = {}
_lock = threading.Lock()
_uploads = 0           # uploads being received (they count against MAX_RUNNING)
GRACE_SECONDS = 60     # a job past JOB_SECONDS + this is marked failed and frees its slot


def _job_seconds() -> float:
    """How long one job may run (0 = no limit), from ``knowledge.assimilation_job_seconds``.

    2026-11-30: the limit is a setting now, and a batch of several files/URLs
    is never stopped by time (see ``_start``). Read at call time so a changed
    setting applies to the next job without a restart.
    """
    try:
        from myclaw.config import load_config

        value = int(getattr(load_config().knowledge, "assimilation_job_seconds", 1800))
    except Exception:  # a broken config must not stop an import
        return JOB_SECONDS
    return float(max(0, value))


def _base(base: Optional[str]) -> str:
    b = (base or "default").strip() or "default"
    if not BASE_RE.match(b) or b.startswith("."):
        raise HTTPException(status_code=400, detail="Unknown knowledge base.")
    return b


def _reap() -> None:
    """Watchdog: a job past its time limit is cancelled, marked failed and frees its slot.

    2026-10-24 (KB phase 5, review): a stuck job (e.g. a hanging download)
    blocked the two job slots for good. 2026-11-30: a job with no time limit
    (``seconds`` 0 — a batch of several files/URLs) is never reaped; it ends
    when its work ends, and the user can still stop it from the Jobs panel.
    """
    now = time.time()
    for job in list(_jobs.values()):
        limit = float(job.get("seconds") or 0)
        if job["status"] != "running" or limit <= 0:
            continue
        if now - job["started"] > limit + GRACE_SECONDS:
            budget = _budgets.pop(job["id"], None)
            if budget is not None:
                budget.cancel.set()
            job["status"] = "error"
            job["error"] = (f"Stopped: the import took longer than {int(limit // 60)} minutes. "
                            "Notes saved so far are kept; run it again to continue.")
            job["finished"] = now
            logger.warning("Knowledge import %s timed out and was stopped", job["id"])


def _max_running() -> int:
    """How many jobs may run at once (``knowledge.assimilation_max_jobs``)."""
    try:
        from myclaw.config import load_config

        value = int(getattr(load_config().knowledge, "assimilation_max_jobs", MAX_RUNNING))
    except Exception:  # a broken config must not stop an import
        return MAX_RUNNING
    return max(1, min(value, 16))


def _running() -> int:
    _reap()
    return sum(1 for j in _jobs.values() if j["status"] == "running") + _uploads


def _new_job(kind: str, source: str, base: str, reserved: bool = False,
             seconds: Optional[float] = None, keep: int = KEEP_JOBS) -> str:
    """Register a job; ``reserved``: the caller already holds an upload slot.

    ``seconds``: this job's time limit (0 = none); the watchdog reads it from
    the job, so a batch can run without one while a single import keeps it.
    ``keep``: how many finished jobs are kept (2026-12-01: a job that asks the
    user to choose a subject is kept longer, so the question is not lost).
    """
    from myclaw.knowledge import workloads

    global _uploads
    with _lock:
        limit = _max_running()
        if _running() - (1 if reserved else 0) >= limit:
            raise HTTPException(status_code=429, detail=(
                f"{limit} imports are already running; wait until one has finished "
                "(Settings → Features → Jobs at once)."))
        if reserved:  # the upload's slot becomes the job's
            _uploads = max(0, _uploads - 1)
        job_id = uuid.uuid4().hex[:12]
        _jobs[job_id] = {"id": job_id, "kind": kind, "source": source, "base": base,
                         "status": "running", "progress": "starting", "result": None,
                         "error": "", "started": time.time(), "finished": None,
                         "seconds": float(seconds if seconds is not None else _job_seconds()),
                         "estimate": workloads.estimate("assimilation", base)}
        old = sorted((j for j in _jobs.values() if j["status"] != "running"),
                     key=lambda j: j["started"])
        for j in old[: max(0, len(_jobs) - max(KEEP_JOBS, int(keep or KEEP_JOBS)))]:
            _jobs.pop(j["id"], None)
        return job_id


def _start(job_id: str, work, cleanup: Optional[Path] = None, max_notes: int = 10_000,
           seconds: Optional[float] = None) -> None:
    """Run ``work`` in a background thread under the job's budget.

    ``seconds``: the job's time limit (0 = none). The budget gets the same
    limit, so the work itself stops at the limit instead of being cancelled
    from outside; with 0 the budget has no deadline and the job runs until the
    work ends (or the user stops it).
    """
    from myclaw.knowledge.ingest import Budget, IngestError

    limit = float(seconds if seconds is not None else _job_seconds())
    _jobs[job_id]["seconds"] = limit

    def progress(text: str) -> None:
        _jobs[job_id]["progress"] = text

    budget = Budget(max_notes=max_notes, max_bytes=2_000_000_000,
                    seconds=(limit or None), progress=progress)
    _budgets[job_id] = budget

    def run() -> None:
        job = _jobs[job_id]
        from myclaw.knowledge import workloads

        try:
            with workloads.run(
                "assimilation", job["base"], trigger="user",
                user_requested=True, work_units=max(1, int(job.get("max_notes") or 1)),
            ) as workload:
                if workload is None:
                    raise RuntimeError("The import was deferred because system resources are too low.")
                result = work(budget)
                payload = result.to_dict()
                workload.update(kind=job["kind"], source_type=job["kind"])
                stopped = bool(payload.get("stopped") or budget.cancel.is_set())
                if stopped:
                    workload.cancel("import-stopped")
                workload.result = payload
            if job["status"] != "running":  # the watchdog gave up on it meanwhile
                return
            job["result"] = payload
            job["status"] = "stopped" if stopped else "done"
            job["progress"] = "finished"
        except IngestError as e:
            if job["status"] == "running":
                job["status"], job["error"] = "error", str(e)
            logger.info("Knowledge import %s: %s", job_id, e)
        except Exception as e:  # already logged with traceback by the entry point
            if job["status"] == "running":
                job["status"] = "error"
                job["error"] = (f"The import failed unexpectedly ({type(e).__name__}). "
                                "Details are in the log (Doctor → Errors).")
        finally:
            job["finished"] = job["finished"] or time.time()
            _budgets.pop(job_id, None)
            if cleanup is not None:
                shutil.rmtree(cleanup, ignore_errors=True)

    threading.Thread(target=run, name=f"kb-import-{job_id}", daemon=True).start()


class AssimilateIn(BaseModel):
    base: str = "default"
    source: str
    max_notes: int = 40


class DeepAssimilateIn(BaseModel):
    base: str = "default"
    request: str = ""
    # 2026-11-29: a batch — one request per line, or a list of files/URLs.
    requests: list[str] = []
    max_questions: int = 6
    max_pages: int = 12
    rounds: int = 2
    # 2026-12-01: the subject the user picked when a topic was ambiguous.
    choice: str = ""
    # New URL/file workflow. Zero leaves a direct URL/file uncrawled.
    crawl_depth: int = 1
    # The Web UI requires an explicit finite duration or unlimited choice.
    duration_seconds: Optional[float] = None
    unlimited: bool = False


def _batch_items(body: "DeepAssimilateIn") -> list[str]:
    """The requests of one run: the list, or the text box split by lines."""
    items = [str(r).strip() for r in (body.requests or []) if str(r).strip()]
    if not items and (body.request or "").strip():
        items = [line.strip() for line in body.request.splitlines() if line.strip()]
    seen: set = set()
    out: list[str] = []
    for item in items:
        key = item.casefold()
        if key not in seen:
            seen.add(key)
            out.append(item[:500])
    return out[:50]


@router.post("/api/knowledge/assimilation", dependencies=guard)
async def deep_assimilation(body: DeepAssimilateIn) -> Dict[str, Any]:
    """Deep research on topics/questions/URLs/files that adds notes to the base.

    Unlike ``/assimilate`` (one source → its notes), this plans sub-questions,
    searches the web, reads the pages it finds through the normal ingest, asks
    the model whether the result is enough (researching again when it is not)
    and writes one overview note that links them. Runs as a background job, so
    the Web UI is never blocked; one job may carry a batch of requests.
    """
    from myclaw.config import load_config
    from myclaw.knowledge.assimilation import run as run_assimilation
    from myclaw.knowledge.ingest.safety import clean_source

    base = _base(body.base)
    items = _batch_items(body)
    if not items:
        raise HTTPException(status_code=400, detail="Give a topic, a question, a web address "
                                                    "or a file to assimilate.")
    questions = max(1, min(int(body.max_questions), 50))
    pages = max(1, min(int(body.max_pages), 100))
    rounds = max(1, min(int(body.rounds), 4))
    depth = max(0, min(int(body.crawl_depth), 3))
    if body.unlimited and body.duration_seconds is not None:
        raise HTTPException(status_code=400, detail="Choose a duration or unlimited, not both.")
    if body.duration_seconds is not None and float(body.duration_seconds) <= 0:
        raise HTTPException(status_code=400, detail="Run duration must be greater than zero.")
    label = items[0] if len(items) == 1 else f"{len(items)} requests"
    # 2026-11-30: a batch of several files/URLs has **no time limit** — it ends
    # when every request is done. A fixed 30 minutes cut a long batch short and
    # told the user to run it again, which is exactly what a batch is meant to
    # avoid. A single request keeps the limit (``knowledge.assimilation_job_seconds``)
    # so a stuck download cannot hold a job slot; the user can always stop a
    # batch from the Jobs panel.
    if body.unlimited:
        limit = 0.0
    elif body.duration_seconds is not None:
        limit = float(body.duration_seconds)
    else:
        # Backward compatibility for API clients; the Web UI always sends an
        # explicit duration mode.
        limit = 0.0 if len(items) > 1 else _job_seconds()
    # 2026-12-01: the subject the user picked for an ambiguous topic. It only
    # applies to a single request (a batch asks about several subjects).
    choice = (body.choice or "").strip()[:200] if len(items) == 1 else ""
    # 2026-12-01: a topic that needs a choice stops before reading anything, so
    # the job is done in seconds. It is kept longer than the other jobs, so the
    # question is still there when the user comes back to answer it.
    keep = KEEP_JOBS + (CLARIFY_KEEP if not choice else 0)
    job_id = _new_job("assimilation", clean_source(label), base, seconds=limit, keep=keep)
    cfg = load_config()

    def work(budget):
        results = []
        # 2026-11-30: every request of the batch gets its own share of the
        # job's notes, so the first one cannot take the whole room.
        share = max(1, budget.max_notes // max(1, len(items)))
        for i, item in enumerate(items, 1):
            if budget.cancel.is_set():
                break
            if budget._progress:
                budget._progress(f"assimilation {i}/{len(items)}: {item[:80]}")
            results.append(asyncio.run(run_assimilation(
                cfg, item, base, max_questions=questions, max_pages=pages,
                seconds=limit, budget=budget, rounds=rounds, max_notes=share,
                choice=choice, crawl_depth=depth)))
        if len(results) == 1:
            return results[0]
        return _BatchResult(results)

    # A long or unlimited duration controls how long a job may run, not how
    # much data it may create. Keep the UI's page limit finite so a repository
    # crawl cannot expand into an unbounded graph and starve normal KB reads.
    _start(job_id, work, max_notes=max(40, pages * 40) * len(items), seconds=limit)
    return {"job_id": job_id, "items": len(items)}


class _BatchResult:
    """Several assimilation runs reported as one job result (2026-11-29)."""

    def __init__(self, results: list) -> None:
        self.results = results

    def to_dict(self) -> Dict[str, Any]:
        runs = [r.to_dict() for r in self.results]
        # 2026-12-01: the same shape serves a batch of assimilation requests and
        # a multi-file upload, so a run is named by its request or its file.
        def _label(r: Dict[str, Any]) -> str:
            return str(r.get("request") or r.get("source") or "")

        def _ok(r: Dict[str, Any]) -> bool:
            if "success" in r:
                return bool(r["success"])
            return not r.get("errors")

        return {
            "batch": True, "count": len(runs), "runs": runs,
            "created": sum(r["created"] for r in runs),
            "updated": sum(r["updated"] for r in runs),
            "unchanged": sum(r["unchanged"] for r in runs),
            "success": all(_ok(r) for r in runs) if runs else False,
            "failed": [_label(r) for r in runs if not _ok(r)],
            "duration": round(sum(r["duration"] for r in runs), 1),
            # 2026-12-01: a batch may contain a topic that needs a choice.
            "needs_clarification": any(r.get("needs_clarification") for r in runs),
        }


@router.post("/api/knowledge/assimilate", dependencies=guard)
async def assimilate(body: AssimilateIn) -> Dict[str, Any]:
    from myclaw.knowledge.ingest import assimilate as run_assimilate
    from myclaw.knowledge.ingest.safety import clean_source

    base = _base(body.base)
    source = (body.source or "").strip()
    if not source:
        raise HTTPException(status_code=400, detail="Enter a web address, a GitHub repository URL "
                                                    "or a file/folder path.")
    n = max(1, min(int(body.max_notes or 40), 500))
    job_id = _new_job("assimilate", clean_source(source), base)
    _start(job_id, lambda b: run_assimilate(source, base=base, max_notes=n, budget=b), max_notes=n)
    return {"job_id": job_id}


def _safe_name(name: str) -> str:
    name = Path((name or "").replace("\\", "/")).name
    name = re.sub(r"[^\w.\- ()]", "_", name).strip(" .")
    return name[:120] or "upload"


async def _save_stream(stream, dest: Path, limit: int = 0) -> int:
    """Write one upload to ``dest``; ``limit`` is this file's byte limit."""
    cap = int(limit or MAX_UPLOAD_BYTES)
    size = 0
    with open(dest, "wb") as f:
        async for chunk in stream:
            size += len(chunk)
            if size > cap:
                raise HTTPException(status_code=413, detail=(
                    f"The file is larger than {cap // (1024 * 1024)} MB. Import it "
                    "with: zensynora knowledge import FILE"))
            f.write(chunk)
    return size


def _unique_name(name: str, taken: set) -> str:
    """A file name that does not collide with another upload of the same batch."""
    if name not in taken:
        taken.add(name)
        return name
    stem, suffix = Path(name).stem, Path(name).suffix
    n = 2
    while f"{stem}-{n}{suffix}" in taken:
        n += 1
    out = f"{stem}-{n}{suffix}"
    taken.add(out)
    return out


def _guess_suffix(path: Path, kind: str) -> Path:
    """No extension (some browsers): guess zip vs json from the first bytes."""
    if path.suffix or kind not in ("auto", "chatgpt", "claude", "mcp_memory"):
        return path
    head = path.read_bytes()[:4]
    return path.rename(path.with_suffix(".zip" if head.startswith(b"PK") else ".json"))


@router.post("/api/knowledge/import", dependencies=guard)
async def import_upload(request: Request, base: str = "default", kind: str = "auto",
                        filename: str = "") -> Dict[str, Any]:
    """Import one or more uploaded files as one background job.

    2026-12-01: the Web UI's file picker takes a selection, so this route
    accepts several files in one request — repeat the ``file`` field (or send
    ``files``) in a multipart body. Each file is imported on its own (its own
    kind detection, its own notes) and the job reports every one of them; a
    file that fails does not stop the others. A single file sent as the raw
    request body (application/octet-stream) still works as before.
    """
    from myclaw.knowledge.ingest import import_file
    from myclaw.knowledge.ingest.importers import IngestError, normalize_kind

    global _uploads
    too_big = HTTPException(status_code=413, detail=(
        f"A file is larger than {MAX_UPLOAD_BYTES // (1024 * 1024)} MB. Import it with: "
        "zensynora knowledge import FILE"))
    length = request.headers.get("content-length", "")
    ctype = request.headers.get("content-type", "")
    if length.isdigit() and int(length) > MAX_UPLOAD_TOTAL_BYTES + 1_000_000:
        raise too_big
    if ctype.startswith("multipart/form-data") and not length.isdigit():
        # 2026-10-24 (KB phase 5, review): the form parser stores the whole
        # file before we see it — only uploads of a known, allowed size
        raise HTTPException(status_code=411, detail=(
            "Multipart uploads need a Content-Length; send the file as the request body instead "
            "(?base=&kind=&filename=)."))
    with _lock:  # an upload in progress takes a job slot (disk + work)
        limit = _max_running()
        if _running() >= limit:
            raise HTTPException(status_code=429, detail=(
                f"{limit} imports are already running; wait until one has finished "
                "(Settings → Features → Jobs at once)."))
        _uploads += 1
    reserved = True
    tmp = Path(tempfile.mkdtemp(prefix="zensynora-import-"))
    try:
        uploads: list = []          # [(path, display name)]
        if ctype.startswith("multipart/form-data"):
            try:
                form = await request.form()
            except AssertionError as e:  # python-multipart is missing
                raise HTTPException(status_code=400, detail=(
                    "Multipart uploads need the python-multipart package; send the file as the "
                    "request body instead (?base=&kind=&filename=).")) from e
            base = str(form.get("base") or base)
            kind = str(form.get("kind") or kind)
            # 2026-12-01: every "file" (and "files") field is one upload.
            parts = [v for key in ("file", "files") for v in form.getlist(key)
                     if hasattr(v, "read")]
            if not parts:
                raise HTTPException(status_code=400, detail="No file in the upload (field 'file').")
            if len(parts) > MAX_UPLOAD_FILES:
                raise HTTPException(status_code=413, detail=(
                    f"At most {MAX_UPLOAD_FILES} files in one upload; send the rest in another "
                    "batch."))
            taken: set = set()
            total = 0
            for part in parts:
                name = _unique_name(_safe_name(getattr(part, "filename", "") or filename), taken)

                async def chunks(part=part):
                    while True:
                        data = await part.read(1024 * 1024)
                        if not data:
                            break
                        yield data

                size = await _save_stream(chunks(), tmp / name)
                total += size
                if total > MAX_UPLOAD_TOTAL_BYTES:
                    raise HTTPException(status_code=413, detail=(
                        f"The upload is larger than {MAX_UPLOAD_TOTAL_BYTES // (1024 * 1024)} MB "
                        "in all; send fewer files at a time."))
                if size == 0:
                    raise HTTPException(status_code=400, detail=f"'{name}' is empty.")
                uploads.append((tmp / name, name))
        else:
            name = _safe_name(filename or request.headers.get("x-filename", ""))
            size = await _save_stream(request.stream(), tmp / name)
            if size == 0:
                raise HTTPException(status_code=400, detail="The uploaded file is empty.")
            uploads.append((tmp / name, name))
        b = _base(base)
        try:
            k = normalize_kind(kind)
        except IngestError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        paths = [(p, n, _guess_suffix(p, k)) for p, n in uploads]
        label = paths[0][1] if len(paths) == 1 else f"{len(paths)} files"
        job_id = _new_job(f"import:{k}", label, b, reserved=True)
        reserved = False
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    finally:
        if reserved:
            with _lock:
                _uploads = max(0, _uploads - 1)

    def work(budget):
        """Import every uploaded file; one failure does not stop the others."""
        results = []
        for i, (path, name, final) in enumerate(paths, 1):
            if budget.cancel.is_set():
                break
            if budget._progress:
                budget._progress(f"importing {i}/{len(paths)}: {name[:80]}")
            try:
                results.append(import_file(str(final), base=b, kind=k, budget=budget,
                                           trusted=True, display_name=name))
            except IngestError as e:
                results.append(_FailedImport(name, str(e)))
            except Exception as e:  # a broken file is reported, not fatal
                logger.exception("Knowledge import of %s failed", name)
                results.append(_FailedImport(name, f"{type(e).__name__}: {e}"))
        if len(results) == 1:
            return results[0]
        return _BatchResult(results)

    _start(job_id, work, cleanup=tmp, max_notes=10_000 * max(1, len(paths)))
    return {"job_id": job_id, "files": len(paths)}


class _FailedImport:
    """One file of a multi-file upload that could not be imported."""

    def __init__(self, name: str, error: str) -> None:
        self.name = name
        self.error = error

    def to_dict(self) -> Dict[str, Any]:
        return {"base": "", "source": self.name, "kind": "", "created": 0, "updated": 0,
                "unchanged": 0, "kept": 0, "notes": [], "overview": None, "diagram": "",
                "errors": [self.error], "skipped": [], "stopped": "", "resume": 0,
                "unit": "", "read_units": 0, "total_units": 0, "coverage": 1.0,
                "elements": 0, "entities": 0, "timeline": 0, "dropped_unsupported": 0,
                "parts": 1, "duration": 0.0, "success": False}


@router.get("/api/knowledge/import", dependencies=guard)
async def import_jobs(base: str | None = None, limit: int = 20) -> Dict[str, Any]:
    """Recent import / assimilation jobs (2026-11-29).

    The dialog closes as soon as a job starts, so the Knowledge page shows
    this list to follow progress and see the result.
    """
    _reap()
    b = _base(base) if base else None
    jobs = [j for j in _jobs.values() if b is None or j["base"] == b]
    jobs.sort(key=lambda j: j["started"], reverse=True)
    out = []
    for job in jobs[: max(1, min(int(limit or 20), 50))]:
        item = {k: job[k] for k in ("id", "kind", "source", "base", "status", "progress", "error")}
        item["elapsed"] = round((job["finished"] or time.time()) - job["started"], 1)
        item["result"] = job["result"]
        out.append(item)
    return {"jobs": out}


@router.get("/api/knowledge/import/{job_id}", dependencies=guard)
async def import_status(job_id: str) -> Dict[str, Any]:
    _reap()
    job = _jobs.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Unknown import job (jobs are kept until the "
                                                    "Web UI restarts).")
    out = dict(job)
    out["elapsed"] = round((job["finished"] or time.time()) - job["started"], 1)
    return out


@router.delete("/api/knowledge/import/{job_id}", dependencies=guard)
async def import_cancel(job_id: str) -> Dict[str, Any]:
    job = _jobs.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Unknown import job.")
    budget = _budgets.get(job_id)
    if budget is not None:
        budget.cancel.set()
    elif job["status"] != "running":
        with _lock:
            _jobs.pop(job_id, None)
    return {"ok": True, "status": job["status"]}
