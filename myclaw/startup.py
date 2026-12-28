"""Boot-time startup orchestration and status summary (Settings → Startup)."""

from __future__ import annotations

import logging
import os
import shlex
import subprocess
import threading
import time
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

_lock = threading.Lock()
_thread: Optional[threading.Thread] = None
_llamacpp_status: Dict[str, str] = {"state": "idle", "message": ""}
_script_statuses: Dict[int, Dict[str, Any]] = {}
_script_procs: Dict[int, subprocess.Popen] = {}


def _set_llamacpp_status(state: str, message: str) -> None:
    with _lock:
        _llamacpp_status.update(state=state, message=message)


def llamacpp_startup_status() -> Dict[str, str]:
    with _lock:
        return dict(_llamacpp_status)


def _pick_llamacpp_model(config: Any) -> str:
    from myclaw.web.local_models_api import _files

    configured = str(getattr(config.local_models, "llamacpp_auto_model", "") or "").strip()
    if configured:
        return configured
    for entry in _files():
        if entry.get("runnable", entry.get("model")):
            return str(entry["name"])
    return ""


def start_llamacpp_from_config(config: Any) -> Dict[str, str]:
    """Start llama-server using Settings → LLMs / Startup configuration."""
    import asyncio
    from fastapi import HTTPException
    from myclaw.web import local_models_api

    if local_models_api._proc_alive():
        st = local_models_api._llamacpp_state()
        msg = f"llama-server is already running ({st.get('model') or 'active'})."
        _set_llamacpp_status("ready", msg)
        return {"state": "ready", "message": msg}

    model = _pick_llamacpp_model(config)
    if not model:
        msg = "No model file selected or found in the models folder."
        _set_llamacpp_status("error", msg)
        return {"state": "error", "message": msg}

    _set_llamacpp_status("starting", f"Starting llama-server with {model}.")
    try:
        asyncio.run(local_models_api.llamacpp_start(local_models_api.LlamaStart(model=model)))
    except HTTPException as exc:
        _set_llamacpp_status("error", str(exc.detail))
        return {"state": "error", "message": str(exc.detail)}
    except Exception as exc:
        _set_llamacpp_status("error", str(exc))
        return {"state": "error", "message": str(exc)}

    msg = f"llama-server started with {model}."
    _set_llamacpp_status("ready", msg)
    return {"state": "ready", "message": msg}


def run_startup_script(index: int, script: Any) -> Dict[str, Any]:
    """Launch one configured startup script without invoking a host shell."""
    name = str(getattr(script, "name", "") or f"Script #{index + 1}").strip()
    command = str(getattr(script, "command", "") or "").strip()
    if not command:
        status = {"state": "skipped", "message": "Empty command.", "pid": None, "updated": time.time()}
        with _lock:
            _script_statuses[index] = status
        return status

    try:
        argv = shlex.split(command, posix=(os.name != "nt"))
    except ValueError as exc:
        status = {"state": "error", "message": f"Invalid command syntax: {exc}", "pid": None, "updated": time.time()}
        with _lock:
            _script_statuses[index] = status
        return status

    if not argv:
        status = {"state": "skipped", "message": "Empty command.", "pid": None, "updated": time.time()}
        with _lock:
            _script_statuses[index] = status
        return status

    with _lock:
        prev = _script_procs.get(index)
        if prev is not None and prev.poll() is None:
            status = {
                "state": "running",
                "message": f"{name} is already running (PID {prev.pid}).",
                "pid": prev.pid,
                "updated": time.time(),
            }
            _script_statuses[index] = status
            return status

    kwargs: Dict[str, Any] = {}
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    else:
        kwargs["start_new_session"] = True

    try:
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            **kwargs,
        )
    except OSError as exc:
        status = {"state": "error", "message": f"Could not start '{name}': {exc}", "pid": None, "updated": time.time()}
        with _lock:
            _script_statuses[index] = status
        logger.warning("Startup script '%s' failed: %s", name, exc)
        return status

    status = {"state": "running", "message": f"Started {name} (PID {proc.pid}).", "pid": proc.pid, "updated": time.time()}
    with _lock:
        _script_procs[index] = proc
        _script_statuses[index] = status
    logger.info("Startup script '%s' started (PID %s)", name, proc.pid)
    return status


def prepare(config: Any) -> None:
    """Run configured llama.cpp auto-start and enabled startup scripts."""
    if getattr(config.local_models, "llamacpp_auto_start", False):
        start_llamacpp_from_config(config)
    else:
        _set_llamacpp_status("skipped", "llama.cpp automatic startup is disabled.")

    scripts = list(getattr(getattr(config, "startup", None), "scripts", []) or [])
    for idx, script in enumerate(scripts):
        if not getattr(script, "enabled", True):
            with _lock:
                _script_statuses[idx] = {
                    "state": "skipped",
                    "message": "Disabled.",
                    "pid": None,
                    "updated": time.time(),
                }
            continue
        run_startup_script(idx, script)


def start_background(config: Any) -> None:
    """Start at most one startup worker without blocking Web UI startup."""
    global _thread
    with _lock:
        if _thread is not None and _thread.is_alive():
            return
        _thread = threading.Thread(target=prepare, args=(config,), name="zensynora-startup", daemon=True)
        _thread.start()


def stop_startup_tasks() -> None:
    """Terminate any still-running startup script processes on shutdown."""
    with _lock:
        procs = list(_script_procs.items())
        _script_procs.clear()
    for idx, proc in procs:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        with _lock:
            _script_statuses[idx] = {"state": "stopped", "message": "Stopped on shutdown.", "pid": None, "updated": time.time()}


def _script_runtime(index: int) -> Dict[str, Any]:
    with _lock:
        st = dict(_script_statuses.get(index) or {"state": "idle", "message": "", "pid": None})
        proc = _script_procs.get(index)
    if proc is not None:
        code = proc.poll()
        if code is None:
            st["state"] = "running"
            st["pid"] = proc.pid
        elif st.get("state") == "running":
            st["state"] = "exited" if code == 0 else "error"
            st["message"] = f"Exited with code {code}."
            st["pid"] = None
    return st


def startup_summary(config: Any) -> Dict[str, Any]:
    """Return a structured overview of everything configured to start at boot."""
    from myclaw.ollama_startup import startup_status as ollama_status
    from myclaw.web import local_models_api

    lm = config.local_models
    models = [f["name"] for f in local_models_api._files() if f.get("runnable", f.get("model"))]
    llama_state = local_models_api._llamacpp_state()

    tg = config.channels.telegram
    kb = config.knowledge
    mcp = config.mcp
    doc = getattr(config, "doctor", None)
    auto_explain = bool(getattr(doc, "auto_explain", False)) if doc is not None else False

    services: List[Dict[str, Any]] = [
        {
            "id": "jobs_scheduler",
            "name": "Job scheduler & automatic backups",
            "enabled": True,
            "where": "Always active in Web UI",
            "detail": "Runs scheduled jobs and backup tasks in the background.",
        },
        {
            "id": "telegram_bot",
            "name": "Telegram bot",
            "enabled": bool(tg.enabled and getattr(tg, "run_in_webui", True)),
            "where": "Settings → Channels",
            "detail": "Starts the Telegram polling bot inside the Web UI process.",
        },
        {
            "id": "mcp_servers",
            "name": "External MCP servers",
            "enabled": bool(mcp.enabled and mcp.servers),
            "where": "Settings → Features / config.json",
            "detail": f"{len(mcp.servers)} server(s) configured.",
        },
        {
            "id": "kb_semantic",
            "name": "Knowledge semantic embedding scan",
            "enabled": bool(getattr(kb, "semantic_search", True)),
            "where": "Knowledge → Semantic",
            "detail": "Backfills un-embedded notes in the background on startup.",
        },
        {
            "id": "kb_distill",
            "name": "Knowledge distillation scheduler",
            "enabled": bool(getattr(kb, "distill", True)),
            "where": "Knowledge → Tune",
            "detail": "Distils changed notes into facts, scenarios, and profiles.",
        },
        {
            "id": "kb_watch",
            "name": "Knowledge file watcher",
            "enabled": bool(getattr(kb, "watch_files", True)),
            "where": "Knowledge",
            "detail": "Re-indexes Markdown notes edited outside ZenSynora.",
        },
        {
            "id": "doctor_ai",
            "name": "Doctor AI auto-explain",
            "enabled": auto_explain,
            "where": "Doctor",
            "detail": "Automatically explains newly logged errors when enabled.",
        },
    ]

    scripts_out: List[Dict[str, Any]] = []
    for idx, s in enumerate(list(getattr(getattr(config, "startup", None), "scripts", []) or [])):
        rt = _script_runtime(idx)
        scripts_out.append({
            "index": idx,
            "name": s.name,
            "command": s.command,
            "enabled": bool(s.enabled),
            "status": rt,
        })

    return {
        "llms": {
            "ollama": {
                "auto_start": bool(lm.ollama_auto_start),
                "cpu_only": bool(lm.ollama_cpu_only),
                "default_provider": config.agents.defaults.provider,
                "default_model": config.agents.defaults.model,
                "status": ollama_status(),
            },
            "llamacpp": {
                "auto_start": bool(lm.llamacpp_auto_start),
                "auto_model": lm.llamacpp_auto_model,
                "profile": str(getattr(lm, "llamacpp_profile", "balance") or "balance"),
                "port": int(lm.llamacpp_port),
                "extra_args": local_models_api.effective_llamacpp_args(lm),
                "runtime": llama_state,
                "status": llamacpp_startup_status(),
                "models": models,
            },
        },
        "services": services,
        "scripts": scripts_out,
    }
