"""Check for updates, update, roll back and restart — from the Web UI (v0.7.4).

GET  /api/update/status?check=true   versions (installed / running / latest),
                                     progress of a running update, history
POST /api/update/start {ref}         run the safe updater in the background
POST /api/update/decision            continue/skip/abort the waiting optional step
POST /api/update/rollback            back to the previous version
POST /api/update/restart             restart this server with the installed version
POST /api/update/restart-app         restart the app as it was started (no update needed)

The update itself is the normal safe updater (`update.sh update`): data and
program-folder backup, side-by-side install, checks, automatic rollback. It
runs as a separate process (its own session), so it keeps going even if the
Web UI is closed, and writes its log to ``<base>/logs/webui-update-*.log``.
The running server keeps the old code until it is restarted — the Restart
button re-executes this process with the newly installed version, so nobody
has to find the right terminal.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, Optional
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict
from updater.progress import PREFIX

from myclaw import activity
from myclaw.doctor.paths import active_release, install_base, install_root, release_version, stale_release
from myclaw.web.settings_api import guard
from myclaw.web.settings_api import ui_guard
from myclaw.config_encryption import _atomic_write
from myclaw.doctor.logscan import redact

logger = logging.getLogger(__name__)
router = APIRouter()

_STEP = re.compile(r"^\[(\d+)/(\d+)\]\s+(.*)$")
_DONE = re.compile(r"✔ (Updated|Rolled back|Already on) (.*?)(?:\. Use --force.*)?$")
_proc: Optional[subprocess.Popen] = None
_bad_progress_logs: set[str] = set()


class ProcessEvent(BaseModel):
    model_config = ConfigDict(extra="allow", allow_inf_nan=False)
    step: str
    status: Literal["running", "ok", "failed", "skipped", "waiting", "detail",
                    "rollback-running", "rolled-back", "rollback-failed"]
    text: str
    at: float
    seconds: float | None = None
    index: int | None = None
    total: int | None = None
    request: str | None = None


def _state_file() -> Optional[Path]:
    base = install_base()
    return base / "webui-update.json" if base else None


def _read_state() -> Dict[str, Any]:
    f = _state_file()
    try:
        return json.loads(f.read_text(encoding="utf-8")) if f and f.exists() else {}
    except (OSError, ValueError):
        return {}


def _write_state(data: Dict[str, Any]) -> None:
    f = _state_file()
    if f:
        # Atomic: a status request reading a half-written file used to see
        # "no update" (flaky "finished" reports while the waiter thread wrote).
        tmp = f.with_name(f"{f.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        os.replace(tmp, f)


def _clean_env() -> Dict[str, str]:
    env = dict(os.environ)
    for k in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV"):
        env.pop(k, None)
    return env


def _managed() -> Optional[str]:
    """None if updates can run here, else the reason why not."""
    if install_base() is None:
        return ("This copy of ZenSynora is not a standard install (~/.local/share/zensynora), "
                "so it cannot update itself. Use git pull, or install with install-online.sh.")
    if not (install_root() / "update.sh").exists():
        return "update.sh is missing from this install."
    return None


def _pid_alive(pid: Optional[int]) -> bool:
    if not pid:
        return False
    if _proc is not None and _proc.pid == pid:
        return _proc.poll() is None
    import psutil

    return psutil.pid_exists(pid)


def _progress(log: Optional[str]) -> Dict[str, Any]:
    """Current step, result and tail from an updater log."""
    out: Dict[str, Any] = {"step": None, "steps": None, "step_text": "", "result": None, "tail": "",
                           "process_steps": {}, "events": [], "waiting": None}
    if not log or not Path(log).exists():
        return out
    try:
        text = Path(log).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return out
    for line in text.splitlines():
        line = line.strip()
        if line.startswith(PREFIX):
            try:
                event = ProcessEvent.model_validate_json(line[len(PREFIX):]).model_dump(exclude_none=True)
            except ValueError:
                if log not in _bad_progress_logs:
                    logger.warning("Invalid maintenance progress event in %s; check the updater log for details.", log)
                    _bad_progress_logs.add(log)
                continue
            event["text"] = redact(str(event["text"]))[:1000]
            out["events"] = [*out["events"][-499:], event]
            if event["status"] != "detail":
                out["process_steps"][event["step"]] = event
            if event["status"] == "waiting":
                out["waiting"] = event
            elif out["waiting"] and out["waiting"]["step"] == event["step"]:
                out["waiting"] = None
            continue
        m = _STEP.match(line)
        if m:
            out.update(step=int(m.group(1)), steps=int(m.group(2)), step_text=m.group(3))
        d = _DONE.search(line)
        if d:
            out["result"] = f"{d.group(1)} {d.group(2)}"
    out["tail"] = redact("\n".join(line for line in text.splitlines()[-100:] if not line.startswith(PREFIX)))
    return out


def _run_updater_json(args: list, timeout: int = 45) -> Dict[str, Any]:
    base = install_base()
    cmd = [sys.executable, "-m", "updater", *args, "--base", str(base), "--json"]
    r = subprocess.run(cmd, cwd=str(install_root()), env=_clean_env(), capture_output=True,
                       text=True, timeout=timeout)
    try:
        return json.loads(r.stdout)
    except ValueError:
        raise RuntimeError((r.stderr or r.stdout or "updater gave no answer").strip()[-400:])


@router.get("/api/update/status", dependencies=guard)
async def update_status(check: bool = False):
    import asyncio

    from myclaw import __version__

    active = active_release()
    st = _read_state()
    running = _pid_alive(st.get("pid"))
    info: Dict[str, Any] = {
        "running_version": __version__,
        "installed_version": release_version(active) if active else __version__,
        "restart_needed": stale_release() is not None,
        "managed": _managed() is None,
        "not_managed_reason": _managed(),
        "update_running": running,
        "action": st.get("action"),
        "started": st.get("started"),
        "log": st.get("log"),
        **_progress(st.get("log")),
    }
    if st and not running and st.get("pid"):
        info["exit_code"] = st.get("exit_code")
        if _proc is not None and _proc.pid == st.get("pid") and _proc.returncode is not None:
            info["exit_code"] = _proc.returncode
        info["finished_ok"] = bool(info["result"]) and info.get("exit_code") in (0, None)
    if check and info["managed"]:
        try:
            data = await asyncio.to_thread(_run_updater_json, ["status", "--check"])
            info.update(latest_version=data.get("latest_version"),
                        update_available=bool(data.get("update_available")),
                        history=data.get("last_actions", []), releases=data.get("releases", []),
                        active_release=data.get("active_release"))
            if not data.get("latest_version"):
                info["check_error"] = "Could not reach GitHub to look for a new version."
        except Exception as e:
            info["check_error"] = f"Could not check for updates: {str(e)[:300]}"
    return info


class StartIn(BaseModel):
    ref: str = "main"
    force: bool = False  # reinstall even when the version is the same (repair)
    app_backup: Literal["full", "code", "none"] = "full"
    interactive: bool = False


@activity.recorded("update", lambda action, args: f"{action} started")
def _spawn(action: str, args: list) -> Dict[str, Any]:
    global _proc
    reason = _managed()
    if reason:
        raise HTTPException(status_code=400, detail=reason)
    st = _read_state()
    if _pid_alive(st.get("pid")):
        raise HTTPException(status_code=409, detail="An update is already running.")
    base = install_base()
    (base / "logs").mkdir(parents=True, exist_ok=True)
    log = base / "logs" / f"webui-{action}-{time.strftime('%Y%m%dT%H%M%S')}.log"
    cmd = ["bash", str(install_root() / "update.sh"), action, "--base", str(base), *args]
    control = None
    if "--interactive" in args:
        import uuid

        control = base / "logs" / f"decisions-{uuid.uuid4().hex}"
        control.mkdir(mode=0o700)
        cmd += ["--control-dir", str(control)]
    fh = open(log, "w", encoding="utf-8")
    fh.write("$ " + " ".join(cmd) + "\n")
    fh.flush()
    # Own session: the update survives the Web UI being stopped or restarted.
    _proc = subprocess.Popen(cmd, stdout=fh, stderr=subprocess.STDOUT, cwd="/", env=_clean_env(),
                             start_new_session=True)
    fh.close()
    _write_state({"pid": _proc.pid, "action": action, "log": str(log), "started": time.time(),
                  "control_dir": str(control) if control else None})

    def _wait(p=_proc):
        code = p.wait()
        cur = _read_state()
        if cur.get("pid") == p.pid:
            cur["exit_code"] = code
            _write_state(cur)

    threading.Thread(target=_wait, daemon=True).start()
    return {"ok": True, "log": str(log)}


@router.post("/api/update/start", dependencies=guard)
async def start_update(body: StartIn = StartIn()):
    ref = (body.ref or "main").strip()
    if not re.fullmatch(r"[A-Za-z0-9._/-]{1,100}", ref):
        raise HTTPException(status_code=400, detail="Invalid branch or tag name.")
    args = [] if ref == "main" else ["--ref", ref]
    if body.force:
        args.append("--force")
    if body.app_backup != "full":
        args += ["--app-backup", body.app_backup]
    if body.interactive:
        args.append("--interactive")
    return _spawn("update", args)


class DecisionIn(BaseModel):
    request: str
    action: Literal["continue", "skip", "abort"]


@router.post("/api/update/decision", dependencies=ui_guard)
async def decide(body: DecisionIn):
    state = _read_state()
    waiting = _progress(state.get("log")).get("waiting")
    if (not _pid_alive(state.get("pid")) or not state.get("control_dir")
            or not waiting or waiting.get("request") != body.request):
        raise HTTPException(status_code=409, detail="This optional step is no longer waiting for a decision.")
    if not re.fullmatch(r"[0-9a-f]{32}", body.request):
        raise HTTPException(status_code=400, detail="Invalid decision request.")
    path = Path(state["control_dir"]) / f"{body.request}.json"
    if path.exists():
        raise HTTPException(status_code=409, detail="A decision has already been submitted; wait for the next step.")
    # No await between checking and writing: decisions are serialized by this event loop.
    _atomic_write(path, json.dumps({"action": body.action}))
    return {"ok": True}


@router.post("/api/update/rollback", dependencies=guard)
async def rollback():
    return _spawn("rollback", [])


def _restart_argv() -> list:
    """The command that starts this server again, with the same arguments.

    ``zensynora webui`` is the normal case. A server started another way (a
    launcher script, ``uvicorn myclaw.web.api:app``, a service) is restarted
    with the same interpreter and arguments it was started with, so the
    Restart button works there too.
    """
    active = active_release()
    py = (active / "venv" / "bin" / "python") if active else Path(sys.executable)
    if not py.exists():
        py = Path(sys.executable)
    argv = [str(py), "-m", "myclaw", *sys.argv[1:]]
    if "webui" in argv:
        return argv
    # Not started through the CLI. Re-run the module that is actually running
    # this server (a launcher script, `python -m something`), never a test
    # runner: restarting pytest would not bring the server back.
    main = sys.modules.get("__main__")
    spec = getattr(main, "__spec__", None)
    name = str(getattr(spec, "name", "") or "")
    if name and not name.split(".")[0] in ("pytest", "unittest", "py.test"):
        return [str(py), "-m", name, *sys.argv[1:]]
    script = getattr(main, "__file__", "") or ""
    if script and Path(script).exists():
        # a test runner's __main__.py is not this server
        parts = {part.casefold() for part in Path(script).parts}
        if not parts & {"pytest", "unittest", "_pytest", "py.test"}:
            return [str(py), script, *sys.argv[1:]]
    # Last resort: the documented way to run the server, keeping the port.
    port = []
    for i, arg in enumerate(sys.argv):
        if arg == "--port" and i + 1 < len(sys.argv):
            port = ["--port", sys.argv[i + 1]]
        elif arg.startswith("--port="):
            port = [arg]
    return [str(py), "-m", "myclaw", "webui", *port]


def _restart_env(active: Optional[Path]) -> Dict[str, str]:
    env = _clean_env()
    env["ZENSYNORA_NO_REEXEC"] = "1"
    if active:
        env["VIRTUAL_ENV"] = str(active / "venv")
        env["PATH"] = os.pathsep.join([str(active / "venv" / "bin"), env.get("PATH", "")])
    return env


async def _stop_bot_for_restart() -> None:
    """Close the Telegram bot's connection first (2026-10-18).

    Otherwise Telegram keeps the old request open and the restarted bot sees a
    "conflict". Never blocks a restart.
    """
    try:
        from myclaw.web import telegram_api

        await telegram_api.stop_bot()
    except Exception as e:  # pragma: no cover
        logger.warning("Could not stop the Telegram bot before restarting: %s", e)


def _reexec_later(argv: list, env: Dict[str, str], delay: float = 1.0) -> None:
    """Replace this process after the response has reached the browser."""

    def _reexec():
        time.sleep(delay)
        logger.info("Restarting the Web UI: %s", " ".join(argv))
        try:
            os.execve(argv[0], argv, env)
        except OSError as e:  # pragma: no cover - logged, server keeps running
            logger.error("Restart failed: %s", e)

    threading.Thread(target=_reexec, daemon=True).start()


@router.post("/api/update/restart", dependencies=guard)
async def restart():
    """Replace this server process with the installed version (same arguments)."""
    if _pid_alive(_read_state().get("pid")):
        raise HTTPException(status_code=409, detail="Wait until the update has finished.")
    active = active_release()
    # This route switches to a newly installed release, so it keeps its rule:
    # the server must have been started through the CLI. The Restart button
    # uses /api/update/restart-app, which works for any launch style.
    if "webui" not in sys.argv:
        raise HTTPException(status_code=400, detail="Restart works when ZenSynora was started with `zensynora webui`.")
    argv = _restart_argv()
    await _stop_bot_for_restart()
    _reexec_later(argv, _restart_env(active))
    return {"ok": True, "restarting_with": release_version(active) if active else None}


@router.post("/api/update/restart-app", dependencies=guard)
async def restart_app():
    """Restart the app as it was started — no update, no version change.

    The Restart button on the Web UI uses this: it stops this server and starts
    it again with the same interpreter and arguments, so a changed setting, a
    reloaded module or a stuck background job is cleared without a terminal.
    Unlike ``/api/update/restart`` it does not require a standard install and
    does not switch to a newly installed release.
    """
    if _pid_alive(_read_state().get("pid")):
        raise HTTPException(status_code=409, detail="Wait until the update has finished.")
    argv = _restart_argv()
    await _stop_bot_for_restart()
    _reexec_later(argv, _restart_env(active_release()))
    return {"ok": True, "restarting": True, "argv": argv[:3]}
