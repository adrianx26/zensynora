"""Settings → LLMs: one folder of model files, llama.cpp and Ollama (2026-12-03).

Routes (guarded like the other settings routes: this computer or the admin key)
------
GET    /api/llms                       the folder, its files, both servers' state
POST   /api/llms/upload?name=          upload one model file (the body is the file)
POST   /api/llms/download              {url, name?} → download a file into the folder
DELETE /api/llms/file/{name}           delete a file from the folder
POST   /api/llms/llamacpp/start        start llama-server with a model from the folder
POST   /api/llms/llamacpp/stop         stop the llama-server this page started
GET    /api/llms/llamacpp/log          the last lines of its output
POST   /api/llms/ollama/pull           {model} → pull a model into Ollama
DELETE /api/llms/ollama/model/{name}   delete a model from Ollama
POST   /api/llms/test                  {target} → a real chat test (llamacpp / ollama)

The folder is ``local_models.models_dir`` (empty = ``~/.myclaw/models``). It is
the one place the page reads, writes and deletes: llama.cpp runs the ``.gguf``
files in it, and a file you upload or download is immediately usable. Ollama
keeps its own store (it manages the blobs), so its models are listed, pulled
and deleted through Ollama's API instead of the folder.

Nothing here runs a shell: the llama-server process is started with an argv
list, and every file name is checked to stay inside the folder.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import platform
import re
import shlex
import shutil
import subprocess
import tarfile
import threading
import time
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from myclaw.web.settings_api import guard

logger = logging.getLogger(__name__)
router = APIRouter()

# Model files the page manages. Anything else in the folder is listed but not
# offered to llama.cpp.
MODEL_SUFFIXES = (".gguf", ".ggml", ".bin", ".safetensors", ".onnx")
MAX_NAME = 200
CHUNK = 1024 * 1024

LLAMACPP_PROFILES: Dict[str, str] = {
    "low": "--jinja -ngl 0 -c 8192 --parallel 1",
    "balance": "--jinja -ngl 0 -c 16384 --parallel 1",
    "high": "--jinja -ngl 0 -c 32768 --parallel 1 --load-mode mmap --lazy-mode on",
    "custom": "",
}


def effective_llamacpp_args(cfg: Any) -> str:
    """Return configured extra_args, or the selected preset's CPU/RAM flags."""
    explicit = str(getattr(cfg, "llamacpp_extra_args", "") or "").strip()
    if explicit:
        return explicit
    profile = str(getattr(cfg, "llamacpp_profile", "balance") or "balance").strip().lower()
    return LLAMACPP_PROFILES.get(profile, LLAMACPP_PROFILES["balance"])

# The llama-server this page started (one at a time).
_proc: Optional[subprocess.Popen] = None
_proc_model = ""
_proc_started = 0.0
_proc_log: List[str] = []
_proc_lock = threading.Lock()

_downloads: Dict[str, Dict[str, Any]] = {}
_downloads_lock = threading.Lock()

RECOMMENDED_MODELS: List[Dict[str, Any]] = [
    {
        "profile": "low",
        "name": "Qwen3.5-9B-Q4_K_M.gguf",
        "url": "https://huggingface.co/unsloth/Qwen3.5-9B-GGUF/resolve/main/Qwen3.5-9B-Q4_K_M.gguf",
        "files": [
            {
                "name": "Qwen3.5-9B-Q4_K_M.gguf",
                "url": "https://huggingface.co/unsloth/Qwen3.5-9B-GGUF/resolve/main/Qwen3.5-9B-Q4_K_M.gguf",
            },
        ],
        "note": "Low RAM (~6–8 GB RAM, 8K CPU)",
    },
    {
        "profile": "balance",
        "name": "Qwen3.6-35B-A3B-UD-Q4_K_S.gguf",
        "url": "https://huggingface.co/unsloth/Qwen3.6-35B-A3B-GGUF/resolve/main/Qwen3.6-35B-A3B-UD-Q4_K_S.gguf",
        "files": [
            {
                "name": "Qwen3.6-35B-A3B-UD-Q4_K_S.gguf",
                "url": "https://huggingface.co/unsloth/Qwen3.6-35B-A3B-GGUF/resolve/main/Qwen3.6-35B-A3B-UD-Q4_K_S.gguf",
            },
        ],
        "note": "Balance (~20–22 GB RAM, 16K CPU, 3B active)",
    },
    {
        "profile": "high",
        "name": "Qwen4-35B-A3B-UD-Q4_K_S-00001-of-00002.gguf",
        "url": "https://huggingface.co/unsloth/Qwen4-35B-A3B-GGUF/tree/main/UD-Q4_K_S",
        "files": [
            {
                "name": "Qwen4-35B-A3B-UD-Q4_K_S-00001-of-00002.gguf",
                "url": "https://huggingface.co/unsloth/Qwen4-35B-A3B-GGUF/resolve/main/UD-Q4_K_S/Qwen4-35B-A3B-UD-Q4_K_S-00001-of-00002.gguf",
            },
            {
                "name": "Qwen4-35B-A3B-UD-Q4_K_S-00002-of-00002.gguf",
                "url": "https://huggingface.co/unsloth/Qwen4-35B-A3B-GGUF/resolve/main/UD-Q4_K_S/Qwen4-35B-A3B-UD-Q4_K_S-00002-of-00002.gguf",
            },
        ],
        "note": "High (2-part GGUF, ~23–33 GB RAM, 32K CPU + mmap, llama.cpp b12969+)",
    },
]

_HF_BLOB_RE = re.compile(r"^(https?://huggingface\.co/[^/]+/[^/]+)/blob/([^/]+/.+)$")
_HF_TREE_RE = re.compile(r"^https?://huggingface\.co/([^/]+/[^/]+)/tree/([^/]+)(?:/(.+))?$")
_SHARD_RE = re.compile(r"^(.*)-(\d{5})-of-(\d{5})(\.gguf)$", re.IGNORECASE)


def _shard_info(filename: str) -> Optional[tuple[int, int]]:
    """Return ``(part_index, total_parts)`` for a split ``-00001-of-0000N.gguf`` file."""
    m = _SHARD_RE.match(filename)
    if not m:
        return None
    idx, total = int(m.group(2)), int(m.group(3))
    if total < 2 or idx < 1 or idx > total:
        return None
    return (idx, total)


def _normalize_download_url(url: str) -> str:
    """Convert Hugging Face /blob/ URLs to /resolve/ binary URLs."""
    raw = (url or "").strip()
    m = _HF_BLOB_RE.match(raw)
    if m:
        return f"{m.group(1)}/resolve/{m.group(2)}"
    return raw


def _expand_shard_urls(url: str) -> List[str]:
    """If ``url`` points to one shard of a ``-00001-of-0000N.gguf`` split, return all shards."""
    norm = _normalize_download_url(url)
    parsed = urlsplit(norm)
    m = _SHARD_RE.match(parsed.path)
    if not m:
        return [norm]
    prefix, _idx, total_str, ext = m.groups()
    total = int(total_str)
    if total < 2 or total > 32:
        return [norm]
    return [
        parsed._replace(path=f"{prefix}-{i:05d}-of-{total:05d}{ext}").geturl()
        for i in range(1, total + 1)
    ]


async def _resolve_hf_tree_urls(url: str) -> Optional[List[str]]:
    """Resolve a Hugging Face ``/tree/<rev>/<subdir>`` folder URL into ``.gguf`` file URLs."""
    from myclaw.knowledge.ingest.sources import IngestError, check_url

    m = _HF_TREE_RE.match((url or "").strip().rstrip("/"))
    if not m:
        return None
    repo, rev, subpath = m.group(1), m.group(2), (m.group(3) or "").strip("/")
    api_url = f"https://huggingface.co/api/models/{repo}/tree/{rev}"
    if subpath:
        api_url = f"{api_url}/{subpath}"
    try:
        check_url(api_url)
        async with httpx.AsyncClient(timeout=httpx.Timeout(20), follow_redirects=False, trust_env=False) as client:
            r = await client.get(api_url)
            r.raise_for_status()
            entries = r.json()
    except (IngestError, Exception) as exc:
        raise HTTPException(status_code=400, detail=f"Could not list Hugging Face folder: {exc}") from exc
    if not isinstance(entries, list):
        raise HTTPException(status_code=400, detail="Unexpected response from Hugging Face folder API.")
    ggufs = sorted(
        str(item["path"])
        for item in entries
        if isinstance(item, dict) and item.get("type") == "file" and str(item.get("path", "")).lower().endswith(".gguf")
    )
    if not ggufs:
        raise HTTPException(status_code=400, detail="No .gguf files found in that Hugging Face folder.")
    return [f"https://huggingface.co/{repo}/resolve/{rev}/{path}" for path in ggufs]


def _recommended_models_state(folder: Path) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    with _downloads_lock:
        dl_snap = {k: dict(v) for k, v in _downloads.items()}
    for item in RECOMMENDED_MODELS:
        file_entries = item.get("files") or [{"name": item["name"], "url": item["url"]}]
        files_state: List[Dict[str, Any]] = []
        done_count = 0
        any_downloading = False
        err_msg = ""
        total_bytes = 0
        known_total = 0
        all_totals_known = True

        for f in file_entries:
            fname = f["name"]
            target = folder / fname
            part = folder / f"{fname}.part"
            dl = dl_snap.get(fname) or {}
            if target.is_file():
                try:
                    fsize = target.stat().st_size
                except OSError:
                    fsize = 0
                done_count += 1
                total_bytes += fsize
                known_total += fsize
                files_state.append({**f, "state": "downloaded", "size": fsize})
            elif dl.get("state") == "downloading" or part.is_file():
                try:
                    part_size = part.stat().st_size if part.is_file() else 0
                except OSError:
                    part_size = 0
                any_downloading = True
                fbytes = max(int(dl.get("bytes") or 0), part_size)
                ftotal = dl.get("total")
                total_bytes += fbytes
                if isinstance(ftotal, int):
                    known_total += ftotal
                else:
                    all_totals_known = False
                files_state.append({**f, "state": "downloading", "size": fbytes, "total": ftotal})
            elif dl.get("state") == "error":
                if not err_msg:
                    err_msg = str(dl.get("error") or "")
                all_totals_known = False
                files_state.append({**f, "state": "error", "size": 0, "error": str(dl.get("error") or "")})
            else:
                all_totals_known = False
                files_state.append({**f, "state": "not_downloaded", "size": 0})

        n_files = len(file_entries)
        if done_count == n_files:
            state = "downloaded"
        elif any_downloading:
            state = "downloading"
        elif err_msg:
            state = "error"
        elif done_count > 0:
            state = "partial"
        else:
            state = "not_downloaded"

        out.append({
            "profile": item["profile"],
            "name": item["name"],
            "url": item["url"],
            "urls": [f["url"] for f in file_entries],
            "files": files_state,
            "downloaded_files": done_count,
            "total_files": n_files,
            "note": item["note"],
            "state": state,
            "size": total_bytes,
            "total": known_total if (all_totals_known and known_total > 0) else None,
            "error": err_msg,
        })
    return out


# ── the folder ───────────────────────────────────────────────────────────────
def models_dir() -> Path:
    """The shared model folder (``local_models.models_dir`` or ~/.myclaw/models)."""
    from myclaw.config import load_config

    try:
        raw = str(getattr(load_config().local_models, "models_dir", "") or "").strip()
    except Exception:  # a broken config must not break the page
        raw = ""
    if raw:
        return Path(raw).expanduser().resolve()
    from myclaw.knowledge.semantic import models_dir as default_dir

    return default_dir().resolve()


def _safe_name(name: str) -> str:
    """A file name that stays inside the folder (no folders, no traversal)."""
    raw = str(name or "").replace("\\", "/").strip()
    base = Path(raw).name
    base = re.sub(r"[^\w.\-+ ()]", "_", base).strip(" .")
    if not base or base in (".", ".."):
        raise HTTPException(status_code=400, detail="Give a file name.")
    if len(base) > MAX_NAME:
        raise HTTPException(status_code=400, detail=f"The file name is longer than {MAX_NAME} characters.")
    return base


def _path_in_folder(name: str) -> Path:
    folder = models_dir()
    target = (folder / _safe_name(name)).resolve()
    if target.parent != folder:
        raise HTTPException(status_code=400, detail="That file is not in the model folder.")
    return target


def _max_bytes() -> int:
    from myclaw.config import load_config

    try:
        mb = int(getattr(load_config().local_models, "max_file_mb", 20_000) or 20_000)
    except Exception:
        mb = 20_000
    return max(1, mb) * 1024 * 1024


def _files() -> List[Dict[str, Any]]:
    folder = models_dir()
    out: List[Dict[str, Any]] = []
    try:
        entries = sorted(folder.iterdir(), key=lambda p: p.name.casefold())
    except OSError:
        return out
    for p in entries:
        try:
            if not p.is_file():
                continue
            st = p.stat()
        except OSError:
            continue
        is_model = p.suffix.casefold() in MODEL_SUFFIXES
        shard = _shard_info(p.name) if is_model else None
        entry: Dict[str, Any] = {
            "name": p.name,
            "size": st.st_size,
            "modified": int(st.st_mtime),
            "model": is_model,
            "runnable": is_model and (shard is None or shard[0] == 1),
        }
        if shard is not None:
            entry["shard_index"] = shard[0]
            entry["shard_total"] = shard[1]
        out.append(entry)
    return out


# ── llama.cpp ────────────────────────────────────────────────────────────────
def _llamacpp_url() -> str:
    from myclaw.config import load_config

    try:
        port = int(getattr(load_config().local_models, "llamacpp_port", 8080) or 8080)
    except Exception:
        port = 8080
    return f"http://127.0.0.1:{port}"


def _llamacpp_install_dir() -> Path:
    return Path.home() / ".myclaw" / "bin" / "llama.cpp"


def _llamacpp_search_candidates() -> List[Path]:
    """Return common per-user and system locations for ``llama-server``."""
    exe = "llama-server.exe" if os.name == "nt" else "llama-server"
    candidates: List[Path] = [
        _llamacpp_install_dir() / exe,
        _llamacpp_install_dir() / "build" / "bin" / exe,
    ]
    local = os.environ.get("LOCALAPPDATA")
    if local:
        candidates.append(Path(local) / "Programs" / "llama.cpp" / "llama-server.exe")
    candidates.extend([
        Path.home() / "llama.cpp" / exe,
        Path.home() / "llama.cpp" / "build" / "bin" / exe,
        Path.home() / ".local" / "bin" / exe,
    ])
    if os.name != "nt":
        candidates.extend([
            Path("/usr/local/bin/llama-server"),
            Path("/opt/homebrew/bin/llama-server"),
            Path("/usr/bin/llama-server"),
        ])
    return candidates


def _llamacpp_binary_with_source() -> tuple[str, str]:
    """Return ``(binary_path, source)`` where source is configured/path/local/empty."""
    from myclaw.config import load_config

    try:
        configured = str(getattr(load_config().local_models, "llamacpp_binary", "") or "").strip()
    except Exception:
        configured = ""
    if configured:
        return configured, "configured"
    for name in ("llama-server", "llama-server.exe", "server.exe"):
        found = shutil.which(name)
        if found:
            return found, "path"
    for path in _llamacpp_search_candidates():
        if path.is_file():
            return str(path), "local"
    return "", ""


def _llamacpp_binary() -> str:
    """Find the configured program, PATH entry, or per-user installation."""
    binary, _ = _llamacpp_binary_with_source()
    return binary


def _parse_llamacpp_version(output: str) -> str:
    text = (output or "").strip()
    if not text:
        return ""
    for line in text.splitlines():
        line = line.strip()
        if line.lower().startswith("version:"):
            return line.split(":", 1)[1].strip()
    return text.splitlines()[0].strip()[:120]


def _parse_ollama_version(output: str) -> str:
    text = (output or "").strip()
    if not text:
        return ""
    for line in text.splitlines():
        m = re.search(r"version is\s+([^\s]+)", line, re.IGNORECASE)
        if m:
            return m.group(1).strip()
    return text.splitlines()[0].strip()[:120]


def _probe_binary(binary: str, parser: Any) -> tuple[bool, str, str]:
    """Run ``<binary> --version`` to verify the binary executes cleanly."""
    if not binary:
        return False, "", ""
    try:
        proc = subprocess.run(
            [binary, "--version"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, TypeError) as e:
        return False, "", f"Cannot execute '{binary}': {e}"
    except subprocess.TimeoutExpired:
        return False, "", f"'{binary} --version' timed out."
    combined = "\n".join(p for p in (proc.stdout, proc.stderr) if p).strip()
    if proc.returncode != 0:
        detail = combined.splitlines()[0][:200] if combined else f"exit code {proc.returncode}"
        return False, "", f"'{binary}' failed (--version: {detail})."
    return True, parser(combined), ""


def _ollama_binary() -> str:
    found = shutil.which("ollama")
    if found:
        return found
    candidates: List[Path] = []
    local = os.environ.get("LOCALAPPDATA")
    if local:
        candidates.append(Path(local) / "Programs" / "Ollama" / "ollama.exe")
    if os.name != "nt":
        candidates.extend([
            Path.home() / ".local" / "bin" / "ollama",
            Path("/usr/local/bin/ollama"),
            Path("/opt/homebrew/bin/ollama"),
            Path("/usr/bin/ollama"),
        ])
    for path in candidates:
        if path.is_file():
            return str(path)
    return ""


def _proc_alive() -> bool:
    return _proc is not None and _proc.poll() is None


def _read_log() -> List[str]:
    with _proc_lock:
        return list(_proc_log[-200:])


def _pump(proc: subprocess.Popen) -> None:
    """Keep the last lines of llama-server's output for the page."""
    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            with _proc_lock:
                _proc_log.append(line.rstrip("\n")[:500])
                if len(_proc_log) > 400:
                    del _proc_log[:200]
    except Exception:  # the process ended
        pass


def _llamacpp_state() -> Dict[str, Any]:
    from myclaw.config import load_config

    binary = _llamacpp_binary()
    _, source = _llamacpp_binary_with_source()
    if binary and not source:
        source = "configured"
    running = _proc_alive()
    if running:
        ok, version, err = True, "", ""
    elif binary:
        ok, version, err = _probe_binary(binary, _parse_llamacpp_version)
    else:
        ok, version, err = False, "", ""
    try:
        lm = load_config().local_models
        profile = str(getattr(lm, "llamacpp_profile", "balance") or "balance")
        eff_args = effective_llamacpp_args(lm)
        auto_start = bool(getattr(lm, "llamacpp_auto_start", False))
        auto_model = str(getattr(lm, "llamacpp_auto_model", "") or "")
        port = int(getattr(lm, "llamacpp_port", 8080) or 8080)
    except Exception:
        profile, eff_args, auto_start, auto_model, port = "balance", "", False, "", 8080
    return {
        "running": running,
        "model": _proc_model if running else "",
        "pid": _proc.pid if running and _proc else None,
        "started": _proc_started if running else 0,
        "url": _llamacpp_url(),
        "port": port,
        "binary": binary,
        "source": source,
        "installed": bool(binary),
        "ok": ok,
        "version": version,
        "error": err,
        "profile": profile,
        "effective_args": eff_args,
        "auto_start": auto_start,
        "auto_model": auto_model,
    }


class LlamaStart(BaseModel):
    model: str
    extra_args: str = ""


@router.post("/api/llms/llamacpp/start", dependencies=guard)
async def llamacpp_start(body: LlamaStart) -> Dict[str, Any]:
    """Start llama-server with a model file from the shared folder."""
    global _proc, _proc_model, _proc_started, _proc_log
    from myclaw.config import load_config

    if _proc_alive():
        raise HTTPException(status_code=409, detail="llama-server is already running; stop it first.")
    path = _path_in_folder(body.model)
    if not path.exists():
        raise HTTPException(status_code=404, detail=f"There is no file '{path.name}' in the model folder.")
    shard = _shard_info(path.name)
    if shard is not None and shard[0] > 1:
        first_name = _SHARD_RE.sub(
            lambda m: f"{m.group(1)}-00001-of-{m.group(3)}{m.group(4)}",
            path.name,
        )
        raise HTTPException(
            status_code=400,
            detail=(
                f"Cannot start llama-server with part {shard[0]} of {shard[1]} ('{path.name}'). "
                f"Start with '{first_name}' instead."
            ),
        )
    binary = _llamacpp_binary()
    if not binary:
        raise HTTPException(status_code=400, detail=(
            "llama-server was not found. Set its path in Settings → LLMs (llama.cpp program), "
            "or install llama.cpp and put llama-server on PATH."))
    cfg = load_config().local_models
    port = int(getattr(cfg, "llamacpp_port", 8080) or 8080)
    raw_extra = (body.extra_args or effective_llamacpp_args(cfg)).strip()
    extra = shlex.split(raw_extra, posix=(os.name != "nt")) if raw_extra else []
    argv = [binary, "-m", str(path), "--host", "127.0.0.1", "--port", str(port), *extra]
    with _proc_lock:
        _proc_log = []
    try:
        _proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                 text=True, bufsize=1, cwd=str(models_dir()))
    except OSError as e:
        raise HTTPException(status_code=400, detail=f"Could not start llama-server: {e}") from e
    _proc_model, _proc_started = path.name, time.time()
    threading.Thread(target=_pump, args=(_proc,), daemon=True).start()
    logger.info("llama-server started: %s", " ".join(argv))
    return _llamacpp_state()


@router.post("/api/llms/llamacpp/stop", dependencies=guard)
async def llamacpp_stop() -> Dict[str, Any]:
    """Stop the llama-server this page started (never another process)."""
    global _proc, _proc_model
    if _proc is not None and _proc.poll() is None:
        _proc.terminate()
        try:
            _proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            _proc.kill()
        logger.info("llama-server stopped")
    _proc, _proc_model = None, ""
    return _llamacpp_state()


@router.get("/api/llms/llamacpp/log", dependencies=guard)
async def llamacpp_log() -> Dict[str, Any]:
    return {"lines": _read_log(), **_llamacpp_state()}


# ── Ollama ───────────────────────────────────────────────────────────────────
def _ollama_endpoint() -> Dict[str, str]:
    from myclaw.provider import provider_endpoint

    ep = provider_endpoint(_config(), "ollama") or {}
    url = str(ep.get("base_url") or "http://localhost:11434").rstrip("/")
    parsed = urlsplit(url)
    if parsed.hostname == "localhost":
        url = url.replace("localhost", "127.0.0.1", 1)
    return {"url": url, "key": str(ep.get("api_key") or "")}


def _config():
    from myclaw.config import load_config

    return load_config()


def _ollama_headers() -> Dict[str, str]:
    ep = _ollama_endpoint()
    return {"Authorization": f"Bearer {ep['key']}"} if ep["key"] else {}


def _ollama_local_meta() -> Dict[str, Any]:
    binary = _ollama_binary()
    installed_ok, version, bin_error = _probe_binary(binary, _parse_ollama_version) if binary else (False, "", "")
    try:
        lm = _config().local_models
        models_dir_cfg = str(getattr(lm, "ollama_models_dir", "") or "").strip()
        auto_start = bool(getattr(lm, "ollama_auto_start", True))
        cpu_only = bool(getattr(lm, "ollama_cpu_only", True))
    except Exception:
        models_dir_cfg, auto_start, cpu_only = "", True, True
    return {
        "binary": binary,
        "installed": bool(binary) and installed_ok,
        "version": version,
        "binary_error": bin_error,
        "models_dir": models_dir_cfg or str(Path.home() / ".ollama" / "models"),
        "auto_start": auto_start,
        "cpu_only": cpu_only,
    }


async def _ollama_models() -> Dict[str, Any]:
    ep = _ollama_endpoint()
    meta = _ollama_local_meta()
    api_version = ""
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(10), trust_env=False) as client:
            r = await client.get(f"{ep['url']}/api/tags", headers=_ollama_headers())
            r.raise_for_status()
            body = r.json()
            try:
                vr = await client.get(f"{ep['url']}/api/version", headers=_ollama_headers(), timeout=3)
                if vr.is_success:
                    api_version = str(vr.json().get("version") or "")
            except Exception:
                pass
    except Exception as e:
        return {
            **meta,
            "ok": False,
            "url": ep["url"],
            "error": f"Cannot reach Ollama at {ep['url']}: {e}",
            "models": [],
        }
    models = []
    for m in body.get("models") or []:
        models.append({
            "name": m.get("name") or m.get("model") or "",
            "size": int(m.get("size") or 0),
            "modified": str(m.get("modified_at") or ""),
        })
    return {
        **meta,
        "version": api_version or meta["version"],
        "ok": True,
        "url": ep["url"],
        "models": models,
    }


class OllamaPull(BaseModel):
    model: str


@router.post("/api/llms/ollama/pull", dependencies=guard)
async def ollama_pull(body: OllamaPull) -> Dict[str, Any]:
    """Pull a model into Ollama (bounded; the page shows the last status)."""
    model = (body.model or "").strip()
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,199}", model):
        raise HTTPException(status_code=400, detail="Enter a valid Ollama model name, for example qwen2.5:0.5b.")
    ep = _ollama_endpoint()
    last = "starting"
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(120), trust_env=False,
                                     follow_redirects=False) as client:
            async with client.stream("POST", f"{ep['url']}/api/pull",
                                     json={"model": model, "stream": True},
                                     headers=_ollama_headers()) as response:
                response.raise_for_status()
                async for line in response.aiter_lines():
                    if not line:
                        continue
                    event = json.loads(line)
                    if event.get("error"):
                        raise ValueError(str(event["error"]))
                    last = str(event.get("status") or last)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Ollama could not pull '{model}': {e}") from e
    if last == "success":
        cfg = _config()
        configured = cfg.agents.defaults.model.strip()
        if (cfg.agents.defaults.provider.strip().lower() == "ollama"
                and model.removesuffix(":latest") == configured.removesuffix(":latest")):
            from myclaw.ollama_startup import start_background

            start_background(cfg)
    return {"ok": True, "model": model, "status": last}


@router.delete("/api/llms/ollama/model/{name}", dependencies=guard)
async def ollama_delete(name: str) -> Dict[str, Any]:
    ep = _ollama_endpoint()
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(30), trust_env=False) as client:
            r = await client.request("DELETE", f"{ep['url']}/api/delete",
                                     json={"model": name}, headers=_ollama_headers())
            r.raise_for_status()
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Ollama could not delete '{name}': {e}") from e
    return {"ok": True, "deleted": name}


# ── the page ─────────────────────────────────────────────────────────────────
@router.get("/api/llms", dependencies=guard)
async def llms_overview() -> Dict[str, Any]:
    """The folder, its files, and the state of both local servers."""
    from myclaw.ollama_startup import startup_status

    folder = models_dir()
    try:
        folder.mkdir(parents=True, exist_ok=True)
        writable = os.access(folder, os.W_OK)
    except OSError:
        writable = False
    ollama = await _ollama_models()
    with _downloads_lock:
        downloads = {k: dict(v) for k, v in _downloads.items()}
    return {
        "folder": str(folder),
        "writable": writable,
        "max_file_mb": _max_bytes() // (1024 * 1024),
        "files": _files(),
        "recommended": _recommended_models_state(folder),
        "downloads": downloads,
        "llamacpp": _llamacpp_state(),
        "ollama": ollama,
        "ollama_startup": startup_status(),
    }


@router.post("/api/llms/upload", dependencies=guard)
async def llms_upload(request: Request, name: str = "") -> Dict[str, Any]:
    """Upload one model file into the shared folder (the body is the file)."""
    folder = models_dir()
    folder.mkdir(parents=True, exist_ok=True)
    filename = _safe_name(name or request.headers.get("x-filename", ""))
    target = _path_in_folder(filename)
    limit = _max_bytes()
    length = request.headers.get("content-length", "")
    if length.isdigit() and int(length) > limit:
        raise HTTPException(status_code=413, detail=(
            f"The file is larger than {limit // (1024 * 1024)} MB (Settings → LLMs)."))
    size = 0
    tmp = target.with_name(target.name + ".part")
    try:
        with open(tmp, "wb") as f:
            async for chunk in request.stream():
                size += len(chunk)
                if size > limit:
                    raise HTTPException(status_code=413, detail=(
                        f"The file is larger than {limit // (1024 * 1024)} MB (Settings → LLMs)."))
                f.write(chunk)
        if size == 0:
            raise HTTPException(status_code=400, detail="The uploaded file is empty.")
        os.replace(tmp, target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    logger.info("Model file uploaded: %s (%d bytes)", filename, size)
    return {"ok": True, "name": filename, "size": size}


class DownloadIn(BaseModel):
    url: str = ""
    urls: List[str] = Field(default_factory=list)
    name: str = ""


async def _download_one_file(url: str, explicit_name: str = "") -> Dict[str, Any]:
    from urllib.parse import urljoin
    from myclaw.knowledge.ingest.sources import IngestError, check_url

    url = _normalize_download_url(url)
    try:
        check_url(url)
    except IngestError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    folder = models_dir()
    folder.mkdir(parents=True, exist_ok=True)
    name = _safe_name(explicit_name or Path(urlsplit(url).path).name or "model.gguf")
    target = _path_in_folder(name)
    limit = _max_bytes()
    tmp = target.with_name(target.name + ".part")
    size = 0
    with _downloads_lock:
        _downloads[name] = {"state": "downloading", "bytes": 0, "total": None, "error": "", "url": url}
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(60, read=300), follow_redirects=False,
                                     trust_env=False) as client:
            current_url = url
            for _ in range(6):
                async with client.stream("GET", current_url) as r:
                    if (
                        getattr(r, "is_redirect", False)
                        or getattr(r, "status_code", 200) in (301, 302, 303, 307, 308)
                    ) and "location" in getattr(r, "headers", {}):
                        next_url = urljoin(current_url, r.headers["location"])
                        try:
                            check_url(next_url)
                        except IngestError as e:
                            raise HTTPException(status_code=400, detail=str(e)) from e
                        current_url = next_url
                        continue
                    r.raise_for_status()
                    raw_len = getattr(r, "headers", {}).get("content-length", "")
                    total = int(raw_len) if str(raw_len).isdigit() else None
                    with _downloads_lock:
                        _downloads[name]["total"] = total
                    with open(tmp, "wb") as f:
                        async for chunk in r.aiter_bytes(CHUNK):
                            size += len(chunk)
                            if size > limit:
                                raise HTTPException(status_code=413, detail=(
                                    f"The file is larger than {limit // (1024 * 1024)} MB (Settings → LLMs)."))
                            f.write(chunk)
                            with _downloads_lock:
                                _downloads[name]["bytes"] = size
                    break
            else:
                raise HTTPException(status_code=400, detail="Download failed: too many redirects.")
        if size == 0:
            raise HTTPException(status_code=400, detail="The download was empty.")
        os.replace(tmp, target)
        with _downloads_lock:
            _downloads[name] = {"state": "downloaded", "bytes": size, "total": size, "error": "", "url": url}
    except HTTPException as exc:
        tmp.unlink(missing_ok=True)
        with _downloads_lock:
            _downloads[name] = {"state": "error", "bytes": size, "total": None, "error": str(exc.detail), "url": url}
        raise
    except Exception as e:
        tmp.unlink(missing_ok=True)
        with _downloads_lock:
            _downloads[name] = {"state": "error", "bytes": size, "total": None, "error": str(e), "url": url}
        raise HTTPException(status_code=400, detail=f"Download failed: {e}") from e
    logger.info("Model file downloaded: %s (%d bytes) from %s", name, size, url)
    return {"name": name, "size": size}


@router.post("/api/llms/download", dependencies=guard)
async def llms_download(body: DownloadIn) -> Dict[str, Any]:
    """Download one or more model files (auto-expanding HF /blob/, /tree/, and -00001-of-0000N shards)."""
    raw_urls = [u.strip() for u in (body.urls or []) if u and u.strip()]
    single_url = (body.url or "").strip()
    if not raw_urls and not single_url:
        raise HTTPException(status_code=400, detail="Give the address of the model file.")

    resolved_urls: List[str] = []
    if raw_urls:
        for u in raw_urls:
            resolved_urls.extend(_expand_shard_urls(u))
    else:
        tree_urls = await _resolve_hf_tree_urls(single_url)
        if tree_urls is not None:
            resolved_urls.extend(tree_urls)
        else:
            resolved_urls.extend(_expand_shard_urls(single_url))

    # Deduplicate while preserving order
    resolved_urls = list(dict.fromkeys(resolved_urls))
    use_explicit_name = body.name.strip() if len(resolved_urls) == 1 else ""
    downloaded: List[Dict[str, Any]] = []
    for u in resolved_urls:
        downloaded.append(await _download_one_file(u, use_explicit_name))

    total_size = sum(int(d["size"]) for d in downloaded)
    return {
        "ok": True,
        "name": downloaded[0]["name"],
        "size": total_size,
        "files": downloaded,
    }


@router.delete("/api/llms/file/{name}", dependencies=guard)
async def llms_delete(name: str) -> Dict[str, Any]:
    """Delete a file from the shared folder."""
    target = _path_in_folder(name)
    if not target.exists():
        raise HTTPException(status_code=404, detail=f"There is no file '{target.name}' in the model folder.")
    if _proc_alive() and _proc_model == target.name:
        raise HTTPException(status_code=409, detail="llama-server is running this model; stop it first.")
    try:
        target.unlink()
    except OSError as e:
        raise HTTPException(status_code=400, detail=f"Could not delete '{target.name}': {e}") from e
    logger.info("Model file deleted: %s", target.name)
    return {"ok": True, "deleted": target.name}


class TestIn(BaseModel):
    target: str = "llamacpp"   # "llamacpp" or "ollama"
    model: str = ""


@router.post("/api/llms/test", dependencies=guard)
async def llms_test(body: TestIn) -> Dict[str, Any]:
    """A real chat request to the local server, so the page can say it works."""
    from myclaw.llm_errors import describe_llm_error
    from myclaw.provider import complete_text, get_provider

    target = (body.target or "llamacpp").strip().lower()
    if target not in ("llamacpp", "ollama"):
        raise HTTPException(status_code=400, detail="Test llama.cpp or Ollama.")
    cfg = _config()
    model = (body.model or "").strip()
    if not model:
        if target == "ollama":
            listed = await _ollama_models()
            names = [m["name"] for m in listed.get("models") or []]
            if not names:
                return {"ok": False, "error": "Ollama has no model yet — pull one first."}
            model = names[0]
        else:
            state = _llamacpp_state()
            if not state["running"]:
                return {"ok": False, "error": "llama-server is not running — start it with a model first."}
            model = state["model"]
    started = time.monotonic()
    try:
        prov = get_provider(cfg, target)
        text = await asyncio.wait_for(complete_text(
            prov, [{"role": "user", "content": "Reply with the single word: OK"}], model), timeout=120)
    except Exception as e:
        return {"ok": False, "error": describe_llm_error(e),
                "ms": int((time.monotonic() - started) * 1000)}
    ms = int((time.monotonic() - started) * 1000)
    if not (text or "").strip():
        return {"ok": False, "ms": ms, "error": "The server answered with nothing; the model may still be loading."}
    return {"ok": True, "reply": text.strip()[:200], "ms": ms, "model": model}


class FindIn(BaseModel):
    target: str = "all"   # "llamacpp", "ollama", or "all"
    save: bool = True


class InstallIn(BaseModel):
    target: str = "llamacpp"  # "llamacpp" or "ollama"
    force: bool = False


def _find_llamacpp_working() -> tuple[str, str, str]:
    """Search configured path, PATH, and common folders for a working llama-server."""
    checked: List[str] = []
    seen: set[str] = set()
    raw_candidates: List[tuple[str, str]] = []
    cfg = _config()
    configured = str(getattr(cfg.local_models, "llamacpp_binary", "") or "").strip()
    if configured:
        raw_candidates.append((configured, "configured"))
    for name in ("llama-server", "llama-server.exe", "server.exe"):
        found = shutil.which(name)
        if found:
            raw_candidates.append((found, "path"))
    for path in _llamacpp_search_candidates():
        if path.is_file():
            raw_candidates.append((str(path), "local"))
    for cand, src in raw_candidates:
        norm = os.path.normcase(os.path.abspath(cand))
        if norm in seen:
            continue
        seen.add(norm)
        ok, version, err = _probe_binary(cand, _parse_llamacpp_version)
        if ok:
            return cand, src, version
        if err:
            checked.append(err)
    return "", "", checked[0] if checked else ""


@router.post("/api/llms/find", dependencies=guard)
async def llms_find(body: FindIn) -> Dict[str, Any]:
    """Discover installed llama.cpp and/or Ollama binaries and verify them."""
    from myclaw.config import save_config

    target = (body.target or "all").strip().lower()
    if target not in ("llamacpp", "ollama", "all"):
        raise HTTPException(status_code=400, detail="Target must be llamacpp, ollama, or all.")

    out: Dict[str, Any] = {"ok": True}
    if target in ("llamacpp", "all"):
        binary, source, info = _find_llamacpp_working()
        saved = False
        if binary and body.save:
            cfg = _config()
            if (cfg.local_models.llamacpp_binary or "").strip() != binary:
                cfg.local_models.llamacpp_binary = binary
                save_config(cfg)
                saved = True
        out["llamacpp"] = {
            "found": bool(binary),
            "binary": binary,
            "source": source,
            "version": info if binary else "",
            "error": "" if binary else (info or "llama-server not found on PATH or standard install folders."),
            "saved": saved,
        }
    if target in ("ollama", "all"):
        binary = _ollama_binary()
        ok, version, err = _probe_binary(binary, _parse_ollama_version) if binary else (False, "", "")
        out["ollama"] = {
            "found": bool(binary) and ok,
            "binary": binary,
            "version": version if ok else "",
            "error": "" if (binary and ok) else (err or "ollama binary not found on PATH or standard install folders."),
        }
    return out


def _select_llamacpp_asset(assets: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Pick the best prebuilt llama.cpp release archive for the current OS/arch."""
    sys_name = platform.system().lower()
    arch = platform.machine().lower()
    is_arm = arch in ("arm64", "aarch64")
    if sys_name == "windows":
        patterns = ["win-cpu-arm64.zip"] if is_arm else ["win-cpu-x64.zip", "win-vulkan-x64.zip"]
    elif sys_name == "darwin":
        patterns = ["macos-arm64.tar.gz", "macos-arm64.zip"] if is_arm else ["macos-x64.tar.gz", "macos-x64.zip"]
    else:
        patterns = ["ubuntu-arm64.tar.gz"] if is_arm else ["ubuntu-x64.tar.gz", "ubuntu-vulkan-x64.tar.gz"]
    for pat in patterns:
        for asset in assets:
            name = str(asset.get("name") or "").lower()
            if name.startswith("llama-") and pat in name and asset.get("browser_download_url"):
                return asset
    return None


def _safe_extract_archive(archive_path: Path, dest_dir: Path) -> None:
    """Safely extract .zip or .tar.gz into ``dest_dir`` without path traversal."""
    dest_root = dest_dir.resolve()
    dest_root.mkdir(parents=True, exist_ok=True)
    lname = archive_path.name.lower()
    if lname.endswith(".zip"):
        with zipfile.ZipFile(archive_path) as zf:
            for member in zf.infolist():
                target = (dest_root / member.filename).resolve()
                if not str(target).startswith(str(dest_root) + os.sep) and target != dest_root:
                    raise ValueError(f"Unsafe zip entry: {member.filename}")
            zf.extractall(dest_root)
        return
    if lname.endswith((".tar.gz", ".tgz")):
        with tarfile.open(archive_path, "r:gz") as tf:
            for member in tf.getmembers():
                target = (dest_root / member.name).resolve()
                if not str(target).startswith(str(dest_root) + os.sep) and target != dest_root:
                    raise ValueError(f"Unsafe tar entry: {member.name}")
            tf.extractall(dest_root)
        return
    raise ValueError(f"Unsupported archive format: {archive_path.name}")


def _find_extracted_server(dest_dir: Path) -> Optional[Path]:
    exe = "llama-server.exe" if os.name == "nt" else "llama-server"
    for p in dest_dir.rglob(exe):
        if p.is_file():
            return p
    return None


async def _install_llamacpp(force: bool = False) -> Dict[str, Any]:
    from myclaw.config import save_config

    if not force:
        existing, src, ver = _find_llamacpp_working()
        if existing:
            cfg = _config()
            if not (cfg.local_models.llamacpp_binary or "").strip():
                cfg.local_models.llamacpp_binary = existing
                save_config(cfg)
            return {
                "ok": True,
                "target": "llamacpp",
                "already_installed": True,
                "binary": existing,
                "source": src,
                "version": ver,
                "message": f"llama.cpp is already installed ({ver or existing}).",
            }

    releases_api = "https://api.github.com/repos/ggml-org/llama.cpp/releases?per_page=10"
    async with httpx.AsyncClient(timeout=httpx.Timeout(300, connect=20), follow_redirects=True) as client:
        rel_resp = await client.get(releases_api, headers={"Accept": "application/vnd.github+json"})
        rel_resp.raise_for_status()
        payload = rel_resp.json()
        releases = payload if isinstance(payload, list) else [payload]
        release: Optional[Dict[str, Any]] = None
        asset: Optional[Dict[str, Any]] = None
        for rel in releases:
            if not isinstance(rel, dict):
                continue
            cand = _select_llamacpp_asset(rel.get("assets") or [])
            if cand:
                release, asset = rel, cand
                break
        if not release or not asset:
            raise RuntimeError(
                f"No prebuilt llama.cpp archive found for {platform.system()} {platform.machine()}."
            )
        install_dir = _llamacpp_install_dir()
        install_dir.mkdir(parents=True, exist_ok=True)
        archive_path = install_dir / _safe_name(str(asset["name"]))
        async with client.stream("GET", str(asset["browser_download_url"])) as dl:
            dl.raise_for_status()
            with archive_path.open("wb") as fh:
                async for chunk in dl.aiter_bytes(CHUNK):
                    fh.write(chunk)
    try:
        _safe_extract_archive(archive_path, install_dir)
    finally:
        try:
            archive_path.unlink(missing_ok=True)
        except OSError:
            pass

    server_path = _find_extracted_server(install_dir)
    if not server_path:
        raise RuntimeError("llama.cpp archive extracted, but llama-server was not found inside it.")
    if os.name != "nt":
        server_path.chmod(server_path.stat().st_mode | 0o111)
    ok, version, err = _probe_binary(str(server_path), _parse_llamacpp_version)
    if not ok:
        raise RuntimeError(err or "Installed llama-server failed its --version check.")

    cfg = _config()
    cfg.local_models.llamacpp_binary = str(server_path)
    save_config(cfg)
    tag = str(release.get("tag_name") or "")
    return {
        "ok": True,
        "target": "llamacpp",
        "already_installed": False,
        "binary": str(server_path),
        "version": version or tag,
        "message": f"Installed llama.cpp {tag or version} to {server_path}.",
    }


def _install_ollama_sync() -> Dict[str, Any]:
    existing = _ollama_binary()
    if existing:
        ok, ver, _ = _probe_binary(existing, _parse_ollama_version)
        if ok:
            return {
                "ok": True,
                "target": "ollama",
                "already_installed": True,
                "binary": existing,
                "version": ver,
                "message": f"Ollama is already installed ({ver or existing}).",
            }

    sys_name = platform.system().lower()
    if sys_name == "windows":
        winget = shutil.which("winget")
        if not winget:
            raise RuntimeError("winget was not found. Install Ollama manually from https://ollama.com/download.")
        cmd = [
            winget, "install", "--id", "Ollama.Ollama", "--exact",
            "--accept-source-agreements", "--accept-package-agreements",
        ]
    elif sys_name == "darwin":
        brew = shutil.which("brew")
        if not brew:
            raise RuntimeError("Homebrew was not found. Install Ollama manually from https://ollama.com/download.")
        cmd = [brew, "install", "ollama"]
    else:
        curl = shutil.which("curl")
        if not curl:
            raise RuntimeError("curl was not found. Install Ollama manually from https://ollama.com/download.")
        cmd = ["sh", "-c", "curl -fsSL https://ollama.com/install.sh | sh"]

    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300, check=False)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"exit code {proc.returncode}").strip().splitlines()[-1][:200]
        raise RuntimeError(f"Ollama installer failed: {detail}")

    binary = _ollama_binary()
    if not binary:
        raise RuntimeError("Ollama installer finished, but 'ollama' was not found on PATH yet (restart may be required).")
    ok, ver, err = _probe_binary(binary, _parse_ollama_version)
    if not ok:
        raise RuntimeError(err or "Ollama installed but failed its --version check.")
    return {
        "ok": True,
        "target": "ollama",
        "already_installed": False,
        "binary": binary,
        "version": ver,
        "message": f"Installed Ollama {ver} at {binary}.",
    }


@router.post("/api/llms/install", dependencies=guard)
async def llms_install(body: InstallIn) -> Dict[str, Any]:
    """Install llama.cpp (from official GitHub releases) or Ollama on this system."""
    target = (body.target or "llamacpp").strip().lower()
    if target not in ("llamacpp", "ollama"):
        raise HTTPException(status_code=400, detail="Target must be llamacpp or ollama.")
    try:
        if target == "llamacpp":
            return await _install_llamacpp(force=body.force)
        return await asyncio.to_thread(_install_ollama_sync)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

