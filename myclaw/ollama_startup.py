"""Start a local Ollama server and warm the selected default model."""
from __future__ import annotations

import logging
import os
from pathlib import Path
import shutil
import subprocess
import threading
import time
from typing import Any
from urllib.parse import urlsplit

import httpx

from .knowledge.decision import is_loopback_url

logger = logging.getLogger(__name__)
_lock = threading.Lock()
_thread: threading.Thread | None = None
_status: dict[str, str] = {"state": "idle", "message": ""}


def startup_status() -> dict[str, str]:
    with _lock:
        return dict(_status)


def _set_status(state: str, message: str) -> None:
    with _lock:
        _status.update(state=state, message=message)
    if state == "error":
        logger.warning("Ollama startup: %s", message)
    elif message:
        logger.info("Ollama startup: %s", message)


def _binary() -> str | None:
    found = shutil.which("ollama")
    if found:
        return found
    local = os.environ.get("LOCALAPPDATA")
    if local:
        executable = Path(local) / "Programs" / "Ollama" / "ollama.exe"
        if executable.is_file():
            return str(executable)
    return None


def _server_environment(host: str, cpu_only: bool) -> dict[str, str]:
    env = os.environ.copy()
    env["OLLAMA_HOST"] = host
    if cpu_only:
        env.update({
            "OLLAMA_LLM_LIBRARY": "cpu",
            "OLLAMA_VULKAN": "false",
            "CUDA_VISIBLE_DEVICES": "-1",
            "HIP_VISIBLE_DEVICES": "-1",
            "ROCR_VISIBLE_DEVICES": "-1",
            "GGML_VK_VISIBLE_DEVICES": "-1",
        })
    return env


def _version(client: httpx.Client, url: str, headers: dict[str, str]) -> bool:
    try:
        response = client.get(f"{url}/api/version", headers=headers, timeout=2)
    except (httpx.ConnectError, httpx.ConnectTimeout):
        return False
    response.raise_for_status()
    data = response.json()
    if not isinstance(data, dict) or not data.get("version"):
        raise ValueError("The configured endpoint did not return an Ollama version.")
    return True


def prepare(config: Any) -> None:
    """Prepare local Ollama without downloading models or changing settings."""
    defaults = config.agents.defaults
    if not config.local_models.ollama_auto_start:
        _set_status("skipped", "Ollama automatic startup is disabled.")
        return
    if defaults.provider.strip().lower() != "ollama":
        _set_status("skipped", "The default agent does not use Ollama.")
        return
    url = config.providers.ollama.base_url.rstrip("/")
    if not is_loopback_url(url):
        _set_status("skipped", "Only a loopback Ollama endpoint can be started automatically.")
        return
    parsed = urlsplit(url)
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        _set_status("skipped", "Only a loopback Ollama endpoint can be started automatically.")
        return
    model = defaults.model.strip()
    if not model:
        _set_status("error", "The default Ollama model is empty; select a model in Settings.")
        return
    if model.casefold().endswith(":cloud"):
        _set_status("skipped", "Cloud models are not warmed automatically.")
        return
    key = config.providers.ollama.api_key.get_secret_value()
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    _set_status("starting", f"Preparing Ollama model {model}.")
    try:
        # Accessing port validates malformed values before any launch.
        _ = parsed.port
        with httpx.Client(trust_env=False, timeout=10) as client:
            if not _version(client, url, headers):
                if parsed.scheme != "http":
                    raise ValueError("Automatic Ollama startup requires a local HTTP endpoint.")
                binary = _binary()
                if not binary:
                    raise FileNotFoundError("Ollama was not found. Install Ollama and restart ZenSynora.")
                from .config import CONFIG_DIR

                log_dir = CONFIG_DIR / "logs"
                log_dir.mkdir(parents=True, exist_ok=True)
                kwargs: dict[str, Any] = {}
                if os.name == "nt":
                    kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
                else:
                    kwargs["start_new_session"] = True
                with (log_dir / "ollama-server.log").open("ab") as log:
                    process = subprocess.Popen(
                        [binary, "serve"], stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                        env=_server_environment(parsed.netloc, config.local_models.ollama_cpu_only),
                        **kwargs,
                    )
                deadline = time.monotonic() + 30
                while not _version(client, url, headers):
                    if process.poll() is not None:
                        raise RuntimeError(
                            f"Ollama exited with code {process.returncode}; see {log_dir / 'ollama-server.log'}."
                        )
                    if time.monotonic() >= deadline:
                        if process.poll() is None:
                            process.terminate()
                            try:
                                process.wait(timeout=5)
                            except subprocess.TimeoutExpired:
                                process.kill()
                                process.wait(timeout=5)
                        raise TimeoutError(f"Ollama did not start at {url}; see {log_dir / 'ollama-server.log'}.")
                    time.sleep(0.5)
            response = client.post(f"{url}/api/show", json={"model": model}, headers=headers)
            if response.status_code == 404:
                _set_status("error", f"Model {model} is not installed. Pull it in Settings → LLMs or run "
                            f"`ollama pull {model}`.")
                return
            response.raise_for_status()
            keep_alive = config.providers.ollama.keep_alive.strip()
            if keep_alive in {"0", "0s", "0m", "0h"}:
                _set_status("ready", f"Ollama model {model} is installed; warm-up is disabled by keep_alive=0.")
                return
            payload: dict[str, Any] = {"model": model, "prompt": "", "stream": False}
            if keep_alive:
                payload["keep_alive"] = keep_alive
            response = client.post(f"{url}/api/generate", json=payload, headers=headers, timeout=180)
            response.raise_for_status()
            data = response.json()
            if not isinstance(data, dict) or data.get("error") or data.get("done") is not True:
                raise ValueError(f"Ollama did not confirm the model was loaded: {data}")
            _set_status("ready", f"Ollama model {model} is ready.")
    except (httpx.HTTPError, OSError, RuntimeError, TimeoutError, ValueError) as exc:
        _set_status("error", f"Could not prepare Ollama model {model}: {exc}")


def _run_worker(config: Any) -> None:
    try:
        prepare(config)
    except Exception:
        logger.exception("Unexpected Ollama startup failure")
        _set_status("error", "Unexpected Ollama startup failure; see the application logs.")


def start_background(config: Any) -> None:
    """Start at most one preparation worker without blocking application startup."""
    global _thread
    with _lock:
        if _thread is not None and _thread.is_alive():
            return
        _status.update(state="starting", message="Checking Ollama startup settings.")
        _thread = threading.Thread(target=_run_worker, args=(config,), name="ollama-startup", daemon=True)
        _thread.start()
