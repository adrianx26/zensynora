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
import re
import shlex
import shutil
import subprocess
import threading
import time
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
        out.append({
            "name": p.name,
            "size": st.st_size,
            "modified": int(st.st_mtime),
            "model": p.suffix.casefold() in MODEL_SUFFIXES,
        })
    return out


# ── llama.cpp ────────────────────────────────────────────────────────────────
def _llamacpp_url() -> str:
    from myclaw.config import load_config

    try:
        port = int(getattr(load_config().local_models, "llamacpp_port", 8080) or 8080)
    except Exception:
        port = 8080
    return f"http://127.0.0.1:{port}"


def _llamacpp_binary() -> str:
    """Find the configured program, PATH entry, or per-user installation."""
    from myclaw.config import load_config

    try:
        configured = str(getattr(load_config().local_models, "llamacpp_binary", "") or "").strip()
    except Exception:
        configured = ""
    if configured:
        return configured
    for name in ("llama-server", "llama-server.exe", "server.exe"):
        found = shutil.which(name)
        if found:
            return found
    candidates = []
    local = os.environ.get("LOCALAPPDATA")
    if local:
        candidates.append(Path(local) / "Programs" / "llama.cpp" / "llama-server.exe")
    candidates.append(Path.home() / "llama.cpp" / "llama-server.exe")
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
    return {
        "running": _proc_alive(),
        "model": _proc_model if _proc_alive() else "",
        "pid": _proc.pid if _proc_alive() and _proc else None,
        "started": _proc_started if _proc_alive() else 0,
        "url": _llamacpp_url(),
        "binary": _llamacpp_binary(),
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


async def _ollama_models() -> Dict[str, Any]:
    ep = _ollama_endpoint()
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(10), trust_env=False) as client:
            r = await client.get(f"{ep['url']}/api/tags", headers=_ollama_headers())
            r.raise_for_status()
            body = r.json()
    except Exception as e:
        return {"ok": False, "error": f"Cannot reach Ollama at {ep['url']}: {e}", "models": []}
    models = []
    for m in body.get("models") or []:
        models.append({
            "name": m.get("name") or m.get("model") or "",
            "size": int(m.get("size") or 0),
            "modified": str(m.get("modified_at") or ""),
        })
    return {"ok": True, "url": ep["url"], "models": models}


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
