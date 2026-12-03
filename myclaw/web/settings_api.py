"""Web UI management API: settings, live system health, costs, history.

All routes here can change configuration or reveal usage data, so they are
only served to requests from this machine (loopback) or to callers that send
the admin API key in ``X-API-Key``. The chat UI served on localhost therefore
works without extra setup, while other machines on the LAN are refused.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import re
import secrets
import time
from typing import Any, Dict, List, Literal, Optional, Tuple

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, WebSocket, WebSocketException
from pydantic import BaseModel, Field, SecretStr, ValidationError

from myclaw import activity
from myclaw.config import (
    CONFIG_FILE,
    KEY_ID_PATTERN,
    AppConfig,
    load_config,
    save_config,
)

logger = logging.getLogger(__name__)

router = APIRouter()

_LOOPBACK = {"127.0.0.1", "::1", "localhost", "testclient"}
_WS_TICKET_TTL_SECONDS = 60.0
_ws_tickets: Dict[str, float] = {}

# Python SDK each provider needs at chat time (the probe below uses plain
# HTTP, so without this check "Test connection" could pass while chat fails).
_PROVIDER_SDK = {
    "lmstudio": ("openai", "openai"),
    "llamacpp": ("openai", "openai"),
    "nvpair": ("openai", "openai"),
    "freetoken": ("openai", "openai"),
    "bionic": ("openai", "openai"),
    "compatible": ("openai", "openai"),
    "openai": ("openai", "openai"),
    "groq": ("openai", "openai"),
    "openrouter": ("openai", "openai"),
    "copilot": ("openai", "openai"),
    "github": ("openai", "openai"),
    "kilo": ("openai", "openai"),
    "opencode": ("openai", "openai"),
    "anthropic": ("anthropic", "anthropic"),
    "gemini": ("google.generativeai", "google-generativeai"),
}


def _missing_sdk(provider: str) -> Optional[str]:
    """Return the pip package to install if the provider's SDK is missing."""
    spec = _PROVIDER_SDK.get(provider)
    if not spec:
        return None
    import importlib.util

    module, pip_name = spec
    try:
        found = importlib.util.find_spec(module) is not None
    except (ImportError, ValueError):
        found = False
    return None if found else pip_name


# ── Ready-made custom providers (v0.7.1) ────────────────────────────────────
# Shown in Settings → Providers → "Add provider". All are OpenAI-compatible
# (or Ollama). "free" means the service offers a free tier or free models;
# limits change, so the UI says "check the provider's page". A preset may
# carry "models": names filled into the form for services whose model list
# cannot be relied on (the user can edit them).
PROVIDER_PRESETS: List[Dict[str, Any]] = [
    # Local servers (run on your computer or network)
    {"name": "vllm", "label": "vLLM", "kind": "openai", "base_url": "http://localhost:8000/v1", "local": True},
    {"name": "localai", "label": "LocalAI", "kind": "openai", "base_url": "http://localhost:8080/v1", "local": True},
    {"name": "jan", "label": "Jan", "kind": "openai", "base_url": "http://localhost:1337/v1", "local": True},
    {"name": "koboldcpp", "label": "KoboldCpp", "kind": "openai", "base_url": "http://localhost:5001/v1", "local": True},
    {"name": "textgen", "label": "text-generation-webui", "kind": "openai", "base_url": "http://localhost:5000/v1", "local": True},
    {"name": "ollama-remote", "label": "Ollama on another machine", "kind": "ollama", "base_url": "http://192.168.1.10:11434", "local": True},
    # Online services
    {"name": "deepseek", "label": "DeepSeek", "kind": "openai", "base_url": "https://api.deepseek.com/v1", "local": False},
    # 2026-11-29: DeepSeek models hosted by BytePlus ModelArk (key from the ModelArk console).
    {"name": "byteplus", "label": "BytePlus ModelArk (DeepSeek)", "kind": "openai",
     "base_url": "https://ark.ap-southeast.bytepluses.com/api/v3", "local": False,
     "models": ["deepseek-v4-1-flash-261017", "deepseek-v4-1-flash-economy-261017",
                "deepseek-v4-1-flash-260910", "deepseek-v4-pro-ga-260813",
                "deepseek-v4-flash-ga-260731", "deepseek-v4-pro-260425", "deepseek-v4-flash-260425"]},
    {"name": "mistral", "label": "Mistral AI", "kind": "openai", "base_url": "https://api.mistral.ai/v1", "local": False, "free": True},
    {"name": "cerebras", "label": "Cerebras", "kind": "openai", "base_url": "https://api.cerebras.ai/v1", "local": False, "free": True},
    {"name": "together", "label": "Together AI", "kind": "openai", "base_url": "https://api.together.xyz/v1", "local": False},
    {"name": "github-models", "label": "GitHub Models", "kind": "openai", "base_url": "https://models.inference.ai.azure.com", "local": False, "free": True},
    {"name": "huggingface", "label": "Hugging Face router", "kind": "openai", "base_url": "https://router.huggingface.co/v1", "local": False, "free": True},
    {"name": "nvidia", "label": "NVIDIA NIM", "kind": "openai", "base_url": "https://integrate.api.nvidia.com/v1", "local": False, "free": True},
    {"name": "gemini-openai", "label": "Google Gemini (OpenAI-compatible)", "kind": "openai", "base_url": "https://generativelanguage.googleapis.com/v1beta/openai", "local": False, "free": True},
    {"name": "xai", "label": "xAI (Grok)", "kind": "openai", "base_url": "https://api.x.ai/v1", "local": False},
    {"name": "fireworks", "label": "Fireworks AI", "kind": "openai", "base_url": "https://api.fireworks.ai/inference/v1", "local": False},
]


# Callback set by web.api so a settings change rebuilds the agent registry.
_on_config_changed = None


def _carry_over_renames(renames: Dict[str, str]) -> None:
    """Channels, direct messages and jobs follow an agent that was renamed (v0.7.5)."""
    try:
        from myclaw.chat import store as chat_store
        from myclaw.jobs import store as job_store

        for old, new in renames.items():
            chat_store.rename_member(old, new)
            job_store.rename_agent(old, new)
            logger.info("Agent renamed %s -> %s: channels and jobs updated", old, new)
    except Exception as e:  # pragma: no cover - never block a settings save
        logger.warning("Could not carry over agent rename: %s", e)


def set_config_changed_hook(fn) -> None:
    global _on_config_changed
    _on_config_changed = fn


# ── Access guard ─────────────────────────────────────────────────────────────
_SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


def _foreign_origin(request: Request) -> Optional[str]:
    """The Origin of a browser request from another site (None = same site / no browser).

    2026-10-27 (rules review): a web page open in the user's browser could post
    to the guarded routes (they trust localhost). Browsers always send Origin
    on such requests, so one that is not this server or a configured UI origin
    (security.cors_origins) is refused.
    """
    origin = request.headers.get("origin")
    if not origin:
        return None
    host = request.headers.get("host", "")
    if origin in (f"http://{host}", f"https://{host}"):
        return None
    try:
        if origin in (load_config().security.cors_origins or []):
            return None
    except Exception:  # pragma: no cover - unreadable settings: refuse
        pass
    return origin


async def require_ui(request: Request) -> None:
    """Changes through the guarded routes need the header ``X-ZenSynora-UI: 1``,
    which the Web UI sends and plain requests lack (scripts with the admin key
    add it themselves)."""
    if request.headers.get("x-zensynora-ui") != "1":
        raise HTTPException(status_code=403, detail="Changes are only accepted from the ZenSynora Web UI. "
                                                    "Scripts using the admin API key must also send the header "
                                                    "'X-ZenSynora-UI: 1'; on this computer use the `zensynora` "
                                                    "command.")


async def require_local_or_admin(request: Request) -> None:
    if request.method.upper() not in _SAFE_METHODS:
        foreign = _foreign_origin(request)
        if foreign:
            logger.warning("Refused %s %s from another site (Origin: %s)", request.method, request.url.path,
                           foreign[:100])
            raise HTTPException(status_code=403, detail="Requests from other web sites are not allowed.")
        # 2026-10-28 (re-review): every change through the guarded routes needs the
        # Web UI header. This stops web pages in the browser (they cannot send a
        # custom header to another origin without CORS consent) and plain
        # requests; local *code* is stopped by the tool sandbox and shell checks.
        await require_ui(request)
    host = request.client.host if request.client else ""
    if host in _LOOPBACK:
        return
    supplied = request.headers.get("x-api-key", "")
    cfg = load_config()
    expected = cfg.security.admin_api_key.get_secret_value()
    if expected and supplied and secrets.compare_digest(supplied, expected):
        return
    raise HTTPException(
        status_code=403,
        detail="Settings are only available from this computer (localhost) "
        "or with the admin API key (X-API-Key).",
    )


def _consume_ws_ticket(ticket: str) -> bool:
    now = time.monotonic()
    _ws_tickets.update({key: expires for key, expires in _ws_tickets.items() if expires > now})
    expires = _ws_tickets.pop(ticket, 0.0)
    return bool(ticket) and expires > now


@router.post("/api/ws-ticket", dependencies=[Depends(require_local_or_admin)])
async def websocket_ticket():
    """Short-lived, one-use credential so browsers can authenticate a WebSocket."""
    now = time.monotonic()
    _ws_tickets.update({key: expires for key, expires in _ws_tickets.items() if expires > now})
    ticket = secrets.token_urlsafe(32)
    _ws_tickets[ticket] = now + _WS_TICKET_TTL_SECONDS
    return {"ticket": ticket, "expires_in": int(_WS_TICKET_TTL_SECONDS)}


async def require_websocket(ws: WebSocket) -> None:
    """Authenticate before accepting a WebSocket.

    Loopback browser connections and same-origin requests are accepted as the
    REST endpoints are. Remote clients need a one-use ticket or the admin key.
    """
    origin = _foreign_origin(ws)  # Starlette WebSocket and Request share headers/url.
    if origin:
        logger.warning("Refused WebSocket from another site (Origin: %s)", origin[:100])
        raise WebSocketException(code=1008, reason="WebSocket origin is not allowed.")

    host = ws.client.host if ws.client else ""
    if host in _LOOPBACK:
        return
    ticket = ws.query_params.get("ticket", "")
    if _consume_ws_ticket(ticket):
        return
    supplied = ws.headers.get("x-api-key", "")
    expected = load_config().security.admin_api_key.get_secret_value()
    if expected and supplied and secrets.compare_digest(supplied, expected):
        return
    raise WebSocketException(
        code=1008,
        reason="WebSocket access is restricted; get a ticket with the admin API key.",
    )


guard = [Depends(require_local_or_admin)]
# Settings guard + the Web UI header (user-only decisions: rules, code proposals).
ui_guard = [Depends(require_local_or_admin), Depends(require_ui)]


# ── Helpers: secrets & dotted paths ──────────────────────────────────────────
def _secret_paths(model: BaseModel, prefix: str = "") -> List[str]:
    """Dotted paths of every SecretStr field in a (nested) pydantic model."""
    out: List[str] = []
    for name in type(model).model_fields:
        val = getattr(model, name)
        path = f"{prefix}{name}"
        if isinstance(val, SecretStr):
            out.append(path)
        elif isinstance(val, BaseModel):
            out.extend(_secret_paths(val, path + "."))
    return out


def _get_path(d: Dict[str, Any], path: str) -> Any:
    cur: Any = d
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def _set_path(d: Dict[str, Any], path: str, value: Any) -> None:
    parts = path.split(".")
    cur = d
    for part in parts[:-1]:
        nxt = cur.get(part)
        if not isinstance(nxt, dict):
            nxt = {}
            cur[part] = nxt
        cur = nxt
    cur[parts[-1]] = value


def _path_exists_in_schema(path: str) -> bool:
    """True when every segment of ``path`` is a declared AppConfig field."""
    model_cls: Any = AppConfig
    parts = path.split(".")
    for i, part in enumerate(parts):
        fields = getattr(model_cls, "model_fields", None)
        if fields is None or part not in fields:
            return False
        ann = fields[part].annotation
        if i < len(parts) - 1:
            if isinstance(ann, type) and issubclass(ann, BaseModel):
                model_cls = ann
            else:
                return False
    return True


def _public_config(cfg: AppConfig) -> Tuple[Dict[str, Any], List[str]]:
    """Config as JSON with secrets blanked, plus the list of secrets that are set."""
    data = cfg.model_dump(mode="json")
    set_secrets = []
    for path in _secret_paths(cfg):
        obj: Any = cfg
        for part in path.split("."):
            obj = getattr(obj, part)
        if obj.get_secret_value():
            set_secrets.append(path)
        _set_path(data, path, "")
    # v0.7.1: custom providers keep their API key inside a list item.
    for i, cp in enumerate(cfg.providers.custom):
        if cp.api_key.get_secret_value():
            set_secrets.append(f"providers.custom.{cp.name}.api_key")
        data["providers"]["custom"][i]["api_key"] = ""
        _mask_keys(cp, data["providers"]["custom"][i], f"providers.custom.{cp.name}", set_secrets)
    # v0.7.5: extra named keys of built-in providers (list items as well).
    for name in type(cfg.providers).model_fields:
        pcfg = getattr(cfg.providers, name)
        if isinstance(pcfg, BaseModel) and "keys" in type(pcfg).model_fields:
            _mask_keys(pcfg, data["providers"][name], f"providers.{name}", set_secrets)
    return data, set_secrets


def _mask_keys(pcfg: Any, out: Dict[str, Any], prefix: str, set_secrets: List[str]) -> None:
    """Blank the secrets of a provider's extra keys; note which ones are set."""
    for j, k in enumerate(getattr(pcfg, "keys", None) or []):
        if k.api_key.get_secret_value():
            set_secrets.append(f"{prefix}.keys.{k.id}.api_key")
        out["keys"][j]["api_key"] = ""


_KEY_ID_RE = re.compile(KEY_ID_PATTERN)


def _merge_keys(new_items: Any, stored_items: Any, where: str) -> List[Dict[str, Any]]:
    """Validate a provider's extra keys from the form and keep stored secrets (v0.7.5).

    Like custom providers: an empty ``api_key`` keeps the saved secret of the
    key with the same id (or ``_previous_id``); ``clear_api_key`` removes it.
    """
    if new_items is None:
        return []
    if not isinstance(new_items, list):
        raise HTTPException(status_code=400, detail=f"{where}.keys must be a list")
    stored = {k.get("id"): k for k in (stored_items or []) if isinstance(k, dict)}
    out, seen = [], set()
    for item in new_items:
        if not isinstance(item, dict):
            raise HTTPException(status_code=400, detail=f"{where}: invalid key entry")
        kid = str(item.get("id", "")).strip().lower()
        if kid == "default":
            raise HTTPException(status_code=400, detail=f"{where}: 'default' is the main API key; pick another id.")
        if not _KEY_ID_RE.match(kid):
            raise HTTPException(status_code=400, detail=f"{where}: key id '{kid}' must use lower-case letters, digits, - or _.")
        if kid in seen:
            raise HTTPException(status_code=400, detail=f"{where}: two keys have the id '{kid}'.")
        seen.add(kid)
        clean = {"id": kid, "label": str(item.get("label") or "").strip()[:80]}
        secret = "".join(str(item.get("api_key") or "").split())
        if item.get("clear_api_key"):
            secret = ""
        elif not secret:
            secret = (stored.get(item.get("_previous_id") or kid) or {}).get("api_key", "")
        clean["api_key"] = secret
        out.append(clean)
    return out


_HELPER_KEYS = ("_previous_name", "clear_api_key")


def _merge_custom_providers(new_items: Any, raw: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Validate the custom-provider list from the form and keep stored API keys.

    The browser never receives API keys, so an empty ``api_key`` means "keep
    the saved one" (matched by name, or by ``_previous_name`` after a rename);
    ``clear_api_key: true`` removes it.
    """
    from myclaw.provider import CUSTOM_PROVIDER_KINDS, SUPPORTED_PROVIDERS

    if not isinstance(new_items, list):
        raise HTTPException(status_code=400, detail="providers.custom must be a list")
    stored = {c.get("name"): c for c in (_get_path(raw, "providers.custom") or []) if isinstance(c, dict)}
    out, seen = [], set()
    for item in new_items:
        if not isinstance(item, dict):
            raise HTTPException(status_code=400, detail="Invalid custom provider entry")
        name = str(item.get("name", "")).strip()
        if not name or not all(ch.isalnum() or ch in "-_." for ch in name):
            raise HTTPException(status_code=400, detail=f"Custom provider name '{name}' must use letters, digits, - _ .")
        if name in SUPPORTED_PROVIDERS:
            raise HTTPException(status_code=400, detail=f"'{name}' is a built-in provider; pick another name.")
        if name in seen:
            raise HTTPException(status_code=400, detail=f"Two custom providers are called '{name}'.")
        seen.add(name)
        if item.get("kind", "openai") not in CUSTOM_PROVIDER_KINDS:
            raise HTTPException(status_code=400, detail=f"{name}: kind must be one of {', '.join(CUSTOM_PROVIDER_KINDS)}")
        if not str(item.get("base_url", "")).strip():
            raise HTTPException(status_code=400, detail=f"{name}: server URL is required.")
        clean = {k: v for k, v in item.items() if k not in _HELPER_KEYS}
        prev = stored.get(item.get("_previous_name") or name) or {}
        if item.get("clear_api_key"):
            clean["api_key"] = ""
        elif not clean.get("api_key"):
            clean["api_key"] = prev.get("api_key", "")
        if "keys" in item:  # v0.7.5: extra named keys keep their secrets too
            clean["keys"] = _merge_keys(item.get("keys"), prev.get("keys"), name)
        elif prev.get("keys"):
            clean["keys"] = prev["keys"]
        out.append(clean)
    return out


def _read_raw_config() -> Dict[str, Any]:
    """The on-disk config (decrypted, no env overrides) as a plain dict."""
    if not CONFIG_FILE.exists():
        return {}
    from myclaw.config_encryption import load_encrypted_or_plain

    return load_encrypted_or_plain(CONFIG_FILE) or {}


# ── Settings ─────────────────────────────────────────────────────────────────
class SettingsUpdate(BaseModel):
    # {"agents.defaults.model": "qwen3", "providers.openai.api_key": "sk-…"}
    changes: Dict[str, Any]
    # Secret paths to blank out explicitly (an empty secret input means "keep").
    clear_secrets: List[str] = []


@router.get("/api/settings", dependencies=guard)
async def get_settings():
    from myclaw.provider import provider_names

    cfg = load_config(force_reload=True)
    data, set_secrets = _public_config(cfg)
    return {
        "config": data,
        "secrets_set": set_secrets,
        "secret_paths": _secret_paths(cfg),
        "providers": provider_names(cfg),
        "provider_presets": PROVIDER_PRESETS,
        "config_file": str(CONFIG_FILE),
        "config_file_exists": CONFIG_FILE.exists(),
        "security_warnings": _security_warnings(cfg),
        "model_warnings": _model_warnings(cfg),
    }


def _model_warnings(cfg: AppConfig) -> List[str]:
    """2026-11-01: agents whose model their provider cannot serve (e.g. vendor/model on Gemini)."""
    try:
        from myclaw.model_health import mismatches

        return [f"{who}: {p}/{m} — {why}" for who, p, m, why in mismatches(cfg)]
    except Exception:  # pragma: no cover - a warning must never break the settings page
        return []


def _security_warnings(cfg: AppConfig) -> List[str]:
    """2026-10-28: allowed commands that the shell tool skips (interpreters, shells)."""
    from myclaw.tools.core import refused_command

    bad = sorted({c for c in cfg.security.allowed_commands if refused_command(c)})
    if not bad:
        return []
    return [f"Not used: {', '.join(bad)} — interpreters and shells could run any program, so the shell tool "
            "never runs them. Remove them from the allowed commands."]


@router.put("/api/settings", dependencies=guard)
@activity.recorded("setting", lambda update: "saved: " + ", ".join(sorted(update.changes))[:150])  # key names only
async def update_settings(update: SettingsUpdate):
    from myclaw import evolve

    try:
        with evolve._lifecycle_guard():
            touches_named = any(path in {"agents", "agents.named"} for path in update.changes)
            if touches_named and evolve.pending_fusions():
                raise HTTPException(status_code=409, detail="Recover the pending fusion before editing agents.")
            if touches_named:
                graveyard = {t["agent"]["name"].casefold() for t in evolve.agent_trash()}
                proposed = []
                for path, value in update.changes.items():
                    if path == "agents":
                        proposed = value.get("named", []) if isinstance(value, dict) else []
                    elif path == "agents.named":
                        proposed = value
                if isinstance(proposed, list) and any(
                    isinstance(row, dict) and str(row.get("name", "")).casefold() in graveyard for row in proposed
                ):
                    raise HTTPException(status_code=409, detail="A proposed agent is in the graveyard; use Medic revival.")
            return await _update_settings_unlocked(update)
    except evolve.LifecycleError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


async def _update_settings_unlocked(update: SettingsUpdate):
    cfg = load_config()
    secret_paths = set(_secret_paths(cfg))
    raw = copy.deepcopy(_read_raw_config())
    old_names = [(a or {}).get("name", "") for a in (_get_path(raw, "agents.named") or [])] if raw else []

    if not raw:
        # First save (no onboarding yet): start from the full defaults,
        # with secrets in plain text so they round-trip.
        base = AppConfig()
        raw = base.model_dump(mode="json")
        for path in secret_paths:
            _set_path(raw, path, "")

    for path, value in update.changes.items():
        if not _path_exists_in_schema(path):
            raise HTTPException(status_code=400, detail=f"Unknown setting: {path}")
        if path in secret_paths and isinstance(value, str):
            # A space or line break copied with a key or token broke it silently
            # (seen with the Telegram token); keys never contain whitespace.
            value = "".join(value.split())
        if path in secret_paths and (value is None or value == ""):
            continue  # empty secret field = keep the stored value
        if path == "providers.custom":
            value = _merge_custom_providers(value, raw)
        elif path.startswith("providers.") and path.endswith(".keys") and path.count(".") == 2:
            value = _merge_keys(value, _get_path(raw, path), path.split(".")[1])
        _set_path(raw, path, value)

    for path in update.clear_secrets:
        if path not in secret_paths:
            raise HTTPException(status_code=400, detail=f"Not a secret setting: {path}")
        _set_path(raw, path, "")

    provider = _get_path(raw, "agents.defaults.provider")
    from myclaw.provider import SUPPORTED_PROVIDERS

    # Built-in providers plus the user's custom ones (v0.7.1).
    known = set(SUPPORTED_PROVIDERS) | {
        c.get("name") for c in (_get_path(raw, "providers.custom") or []) if isinstance(c, dict)
    }
    if provider and provider not in known:
        raise HTTPException(status_code=400, detail=f"Unknown provider: {provider}")
    for entry in _get_path(raw, "agents.rotation.entries") or []:
        if (entry or {}).get("provider") not in known:
            raise HTTPException(status_code=400, detail=f"Unknown provider in rotation: {(entry or {}).get('provider')}")
    if (_get_path(raw, "agents.rotation.strategy") or "fallback") not in ("fallback", "round_robin"):
        raise HTTPException(status_code=400, detail="Rotation strategy must be 'fallback' or 'round_robin'.")
    for named in _get_path(raw, "agents.named") or []:
        p = (named or {}).get("provider") or ""
        if p and p not in known:
            raise HTTPException(status_code=400, detail=f"Unknown provider for agent {named.get('name')}: {p}")
        if not (named or {}).get("name", "").strip():
            raise HTTPException(status_code=400, detail="Every named agent needs a name.")
        if named["name"] == "default":
            raise HTTPException(status_code=400, detail="'default' is reserved for the main agent.")
    new_names = [(a or {}).get("name", "") for a in (_get_path(raw, "agents.named") or [])]
    lowered = [n.lower() for n in new_names]
    dupes = sorted({n for n in new_names if lowered.count(n.lower()) > 1})
    if dupes:  # v0.7.5: two agents with one name made channels and @mentions ambiguous
        raise HTTPException(status_code=400, detail=f"Two agents are called {', '.join(dupes)} — names must differ.")
    # 2026-11-07: Telegram's answering agent and its team must be agents that exist.
    agent_names = {"default", *new_names}
    lead = (_get_path(raw, "channels.telegram.answer_agent") or "").strip()
    if lead and lead not in agent_names:
        raise HTTPException(status_code=400, detail=f"Telegram: there is no agent '{lead}' to answer.")
    missing = [t for t in (_get_path(raw, "channels.telegram.team") or []) if t not in agent_names]
    if missing:
        raise HTTPException(status_code=400, detail=f"Telegram team: no agent called {', '.join(missing)}.")
    # v0.7.5: an agent renamed in the editor (same position, new name) keeps its
    # channels, conversation and jobs instead of leaving a "zombie" behind.
    renames = {}
    if "agents.named" in update.changes and len(old_names) == len(new_names):
        renames = {o: n for o, n in zip(old_names, new_names)
                   if o and n and o != n and o not in new_names and n not in old_names}

    try:
        new_cfg = AppConfig(**raw)
    except ValidationError as e:
        raise HTTPException(status_code=422, detail=f"Invalid settings: {e.errors()[:3]}")
    decision_cfg = new_cfg.knowledge
    if decision_cfg.decision_mode != "rules":
        from myclaw.knowledge.decision import is_loopback_url
        from myclaw.provider import LOCAL_BUILTIN_PROVIDERS, provider_endpoint

        if not decision_cfg.decision_model.strip():
            raise HTTPException(status_code=400, detail="Choose a local model or cloud model for knowledge decisions.")
        endpoint = provider_endpoint(new_cfg, decision_cfg.decision_provider)
        if decision_cfg.decision_mode in ("local", "rules_then_local"):
            if (decision_cfg.decision_provider not in LOCAL_BUILTIN_PROVIDERS or not endpoint
                    or not endpoint.get("local") or not is_loopback_url(endpoint.get("base_url", ""))):
                raise HTTPException(status_code=400, detail="Local knowledge decisions require a built-in loopback model server.")
        elif not endpoint or endpoint.get("local"):
            raise HTTPException(status_code=400, detail="Cloud knowledge decisions require a configured cloud provider.")
        elif decision_cfg.decision_provider in ("ollama_cloud", "openai", "groq", "openrouter",
                                                 "anthropic", "gemini", "copilot", "github", "kilo", "opencode") and not endpoint.get("api_key"):
            raise HTTPException(status_code=400, detail="Set the cloud provider's default API key in Settings → Providers.")
    # v0.7.5: an agent or rotation entry must not point at a key that does not exist.
    if any(p.startswith("agents.") or p.endswith(".keys") or p == "providers.custom" for p in update.changes):
        from myclaw.provider_keys import missing_key_refs

        missing = missing_key_refs(new_cfg)
        if missing:
            raise HTTPException(status_code=400, detail="; ".join(missing) + ".")

    save_config(raw)
    load_config(force_reload=True)
    # 2026-12-03: Settings → Security's shell lists and the ROOT switch apply to
    # the tools at once, whatever the caller (the Web UI hook also does this).
    try:
        from myclaw.tools.core import apply_security_config

        apply_security_config(new_cfg)
    except Exception as exc:  # pragma: no cover - best effort
        logger.warning("Could not apply the security settings: %s", exc)
    if renames:
        _carry_over_renames(renames)
    try:
        from myclaw.provider import clear_provider_cache

        clear_provider_cache()
    except Exception:  # pragma: no cover - defensive
        pass
    if _on_config_changed is not None:
        await _on_config_changed()

    logger.info("Settings updated from Web UI: %s", sorted(update.changes.keys()))
    return {
        "status": "saved",
        "changed": sorted(update.changes.keys()),
        "restart_needed_for": [
            p for p in update.changes if p.startswith(("channels.", "mcp.", "security.cors_origins"))
            # the Telegram bot inside the Web UI restarts by itself
            and not (p.startswith("channels.telegram.") and _telegram_in_webui())
        ],
    }


class AgentModelUpdate(BaseModel):
    agent: str
    provider: str
    model: str


@router.get("/api/settings/agent-models", dependencies=guard)
async def agent_models():
    """2026-11-08: the chat window's model picker — each agent's provider/model and the providers."""
    from myclaw.provider import provider_names

    cfg = load_config()
    d = cfg.agents.defaults
    rows = [{"agent": "default", "provider": d.provider, "model": d.model, "inherits": False}]
    for a in cfg.agents.named:
        rows.append({"agent": a.name, "provider": a.provider or d.provider, "model": a.model or d.model,
                     "inherits": not a.provider})  # the provider comes from the default agent
    return {"agents": rows, "providers": provider_names(cfg)}


@router.put("/api/settings/agent-model", dependencies=ui_guard)
async def set_agent_model(update: AgentModelUpdate):
    """2026-11-08: change one agent's provider and model from the chat window.

    Goes through the normal settings save (same checks: provider + model must work
    together, keys must exist; the agents are rebuilt). A key chosen for the old
    provider is cleared when the provider changes."""
    cfg = load_config()
    provider, model = update.provider.strip(), update.model.strip()
    if not provider or not model:
        raise HTTPException(status_code=400, detail="Pick a provider and a model.")
    from myclaw.provider import provider_names

    if provider not in provider_names(cfg):
        raise HTTPException(status_code=400, detail=f"Unknown provider '{provider}' — set it up in Settings → Providers.")
    if update.agent == "default":
        changes: Dict[str, Any] = {"agents.defaults.provider": provider, "agents.defaults.model": model}
        if provider != cfg.agents.defaults.provider:
            changes["agents.defaults.key"] = ""
    else:
        raw = _read_raw_config() or AppConfig().model_dump(mode="json")
        named = copy.deepcopy(_get_path(raw, "agents.named") or [])
        row = next((a for a in named if (a or {}).get("name") == update.agent), None)
        if row is None:
            raise HTTPException(status_code=404, detail=f"There is no agent '{update.agent}'.")
        if provider != (row.get("provider") or cfg.agents.defaults.provider):
            row["key"] = ""
        row["provider"], row["model"] = provider, model
        changes = {"agents.named": named}
    await update_settings(SettingsUpdate(changes=changes))
    logger.info("Chat: agent %s now uses %s/%s", update.agent, provider, model)
    return {"agent": update.agent, "provider": provider, "model": model}


def _telegram_in_webui() -> bool:
    try:
        return bool(load_config().channels.telegram.run_in_webui)
    except Exception:  # pragma: no cover - defensive
        return False


def _telegram_bot_state() -> Optional[str]:
    """State of the Telegram bot running inside the Web UI (lazy import: no cycle)."""
    try:
        from myclaw.web import telegram_api

        st = telegram_api.bot_status()
        state = st.get("state") or "stopped"
        if state == "running" and st.get("bot_username"):
            return f"running @{st['bot_username']}"
        return state
    except Exception:  # pragma: no cover - informational only
        return None


# ── Provider probe (test connection + list models) ───────────────────────────
class ProbeRequest(BaseModel):
    provider: str
    base_url: Optional[str] = None  # unsaved value from the form, optional
    api_key: Optional[str] = None  # unsaved value from the form, optional
    kind: Optional[str] = None  # for an unsaved custom provider: "openai" | "ollama"
    key_id: Optional[str] = None  # v0.7.5: test one of the provider's saved keys


async def _probe(provider: str, base_url: Optional[str], api_key: Optional[str],
                 kind: Optional[str] = None, key_id: Optional[str] = None) -> Dict[str, Any]:
    """Test a provider and list its models.

    v0.7.1: works for custom providers too (via provider_endpoint), and for an
    unsaved custom provider when ``kind`` + ``base_url`` come from the form.
    v0.7.5: ``key_id`` tests (and lists models with) one of the saved keys.
    """
    from myclaw.provider import normalize_provider_base_url, provider_endpoint
    from myclaw.provider_keys import UnknownKeyError

    cfg = load_config()
    try:
        ep = provider_endpoint(cfg, provider, key_id)
    except UnknownKeyError as e:
        return {"ok": False, "error": str(e), "models": []}
    if ep is None:
        if not (kind and base_url):
            return {"ok": False, "error": f"Unknown provider '{provider}'", "models": []}
        ep = {"kind": kind, "base_url": "", "api_key": "", "local": False}

    kind = kind or ep["kind"]
    url = normalize_provider_base_url(provider, base_url or ep["base_url"])
    key = api_key or ep["api_key"]
    if not url:
        return {"ok": False, "error": "No server URL set.", "models": []}

    headers: Dict[str, str] = {}
    params: Dict[str, str] = {}
    if kind == "ollama":
        endpoint = f"{url}/api/tags"
        if key:
            headers["Authorization"] = f"Bearer {key}"
    elif kind == "anthropic":
        endpoint = f"{url}/models"
        headers = {"x-api-key": key or "", "anthropic-version": "2023-06-01"}
    elif kind == "gemini":
        endpoint = f"{url}/models"
        params = {"key": key or ""}
    else:
        endpoint = f"{url}/models"
        if key:
            headers["Authorization"] = f"Bearer {key}"

    missing = _missing_sdk(provider if provider in _PROVIDER_SDK else ("openai" if kind == "openai" else ""))
    if missing:
        return {
            "ok": False,
            "error": (
                f"Python package '{missing}' is not installed, so chat cannot use "
                f"this provider. Run: pip install {missing} (or re-run install.sh)."
            ),
            "models": [],
            "url": url,
        }

    # Built-in cloud providers always need a key. Custom ones may not (local
    # servers); a cloud server without a key answers 401, reported below.
    if provider in ("ollama_cloud", "openai", "groq", "openrouter", "anthropic", "gemini",
                    "copilot", "github", "kilo", "opencode") and not key:
        return {"ok": False, "error": "API key is not set.", "models": [], "url": url}

    started = time.monotonic()
    try:
        resp = await _get_with_retry(endpoint, headers, params)
        latency_ms = int((time.monotonic() - started) * 1000)
        if resp.status_code >= 400:
            hint = " (check the API key)" if resp.status_code in (401, 403) else ""
            if provider == "freetoken" and resp.status_code == 404:
                hint = (" (check the FreeToken API URL and port; the default is "
                        "http://<server>:1919/v1)")
            return {
                "ok": False,
                "error": f"HTTP {resp.status_code} from {endpoint}{hint}",
                "models": list(ep.get("models") or []),
                "url": url,
            }
        body = resp.json()
        if kind == "ollama":
            models = [m.get("name", "") for m in body.get("models", [])]
        elif kind == "gemini":
            models = [m.get("name", "").removeprefix("models/") for m in body.get("models", [])]
        else:
            models = [m.get("id", "") for m in body.get("data", [])]
        models = sorted({m for m in models if m} | set(ep.get("models") or []))
        return {"ok": True, "models": models, "latency_ms": latency_ms, "url": url}
    except Exception as e:
        return {"ok": False, "error": _reach_error(url, provider, e),
                "models": list(ep.get("models") or []), "url": url}


# 2026-11-18: the probe waited 6 s with one attempt, while chat waits 60 s and the
# OpenAI client retries a connection error — a server that is slow to answer (a
# computer waking up, Wi-Fi) worked in chat and failed the test. The probe now uses
# the same kind of patience: 15 s to connect, 10 s to answer, one retry.
PROBE_CONNECT_S, PROBE_READ_S, PROBE_ATTEMPTS = 15.0, 10.0, 2


async def _get_with_retry(endpoint: str, headers: Dict[str, str], params: Dict[str, str]) -> httpx.Response:
    last: Optional[Exception] = None
    timeout = httpx.Timeout(PROBE_READ_S, connect=PROBE_CONNECT_S)
    for _attempt in range(PROBE_ATTEMPTS):
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                return await client.get(endpoint, headers=headers, params=params)
        except httpx.ConnectError as e:      # refused or no route: a retry can help only for a slow start
            last = e
            if "refused" in str(e).lower():
                break
        except httpx.TimeoutException as e:
            last = e
    assert last is not None
    raise last


def _reach_error(url: str, provider: str, e: Exception) -> str:
    """What the user needs to fix, from the kind of failure (2026-11-18)."""
    from urllib.parse import urlsplit

    host = (urlsplit(url).hostname or "").lower()
    loopback = host in ("localhost", "::1") or host.startswith("127.")
    text = str(e).lower()
    if isinstance(e, httpx.TimeoutException):
        cause = (f"no answer from {url} within {int(PROBE_CONNECT_S)} s. The computer may be off or asleep, "
                 "a firewall may block the port, or the server may listen only on this computer.")
    elif "refused" in text:
        cause = f"nothing accepts connections at {url} (the server is not running, or the port is wrong)."
    else:
        cause = f"could not connect to {url} ({e.__class__.__name__})."
    hint = ""
    if provider == "freetoken" and not loopback:
        hint = (" FreeToken listens on 127.0.0.1 by default: on the computer that runs it start "
                "`ft serve --host 0.0.0.0` (add --api-key to require a key), and allow port 1919 in its firewall.")
    elif provider == "freetoken" and loopback:
        hint = " Start FreeToken first (`ft serve`) or FreeToken Desktop."
    return f"Cannot reach {url}: {cause}{hint}"


@router.post("/api/settings/probe", dependencies=guard)
async def probe_provider(req: ProbeRequest):
    return await _probe(req.provider, req.base_url, req.api_key, req.kind, req.key_id)


_decision_download: Dict[str, Any] = {"state": "idle"}
_decision_download_task: Optional[asyncio.Task] = None


class DecisionDownload(BaseModel):
    model: str


@router.get("/api/settings/decision-download", dependencies=guard)
async def decision_download_status():
    return dict(_decision_download)


@router.post("/api/settings/decision-download", dependencies=guard)
async def decision_download(body: DecisionDownload):
    """Pull a user-selected model into the configured local Ollama server."""
    global _decision_download_task
    from urllib.parse import urlsplit, urlunsplit
    from myclaw.knowledge.decision import is_loopback_url
    from myclaw.provider import provider_endpoint

    model = body.model.strip()
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,199}", model):
        raise HTTPException(status_code=400, detail="Enter a valid Ollama model name, for example qwen2.5:0.5b.")
    if _decision_download_task and not _decision_download_task.done():
        raise HTTPException(status_code=409, detail="A decision model download is already running.")
    endpoint = provider_endpoint(load_config(), "ollama")
    url = endpoint.get("base_url", "") if endpoint else ""
    if not is_loopback_url(url):
        raise HTTPException(status_code=400, detail="Configure a loopback Ollama server in Settings → Providers first.")
    parsed = urlsplit(url)
    if parsed.hostname == "localhost":
        url = urlunsplit((parsed.scheme, f"127.0.0.1:{parsed.port}" if parsed.port else "127.0.0.1",
                          parsed.path, parsed.query, parsed.fragment))
    headers = {"Authorization": f"Bearer {endpoint['api_key']}"} if endpoint.get("api_key") else {}
    _decision_download.clear()
    _decision_download.update(state="downloading", model=model, message="Starting download")

    async def download():
        try:
            async def perform():
                async with httpx.AsyncClient(timeout=httpx.Timeout(120), trust_env=False,
                                             follow_redirects=False) as client:
                    async with client.stream("POST", f"{url.rstrip('/')}/api/pull",
                                             json={"model": model, "stream": True}, headers=headers) as response:
                        response.raise_for_status()
                        success = False
                        async for line in response.aiter_lines():
                            if not line:
                                continue
                            event = json.loads(line)
                            if event.get("error"):
                                raise ValueError(str(event["error"]))
                            _decision_download["message"] = str(event.get("status", "Downloading"))
                            success = event.get("status") == "success"
                        if not success:
                            raise ValueError("Ollama ended the download without confirming success.")
            await asyncio.wait_for(perform(), timeout=3600)
            _decision_download.update(state="complete", message="Downloaded. Refresh the model list to select it.")
        except (httpx.HTTPError, ValueError, asyncio.TimeoutError) as exc:
            logger.warning("Decision model download failed: %s", exc)
            _decision_download.update(state="failed", message=f"Download failed: {exc}. Check Ollama and try again.")

    _decision_download_task = asyncio.create_task(download())
    return dict(_decision_download)


# ── Live system health (replaces the hard-coded sidebar values) ──────────────
_health_cache: Dict[str, Any] = {"at": 0.0, "data": None}
_active_ws = {"count": 0}


def ws_opened() -> None:
    _active_ws["count"] += 1


def ws_closed() -> None:
    _active_ws["count"] = max(0, _active_ws["count"] - 1)


@router.get("/api/system/health")
async def system_health():
    # Cheap and read-only (no secrets), so it is served to every UI client.
    now = time.monotonic()
    if _health_cache["data"] and now - _health_cache["at"] < 10:
        data = dict(_health_cache["data"])
        data["websocket_clients"] = _active_ws["count"]
        data["telegram_bot"] = _telegram_bot_state()
        return data

    cfg = load_config()
    provider = cfg.agents.defaults.provider
    probe = await _probe(provider, None, None, None, getattr(cfg.agents.defaults, "key", "") or None)

    kb: Dict[str, Any] = {"ok": False}
    try:
        from myclaw.knowledge.db import KnowledgeDB

        def _kb_stats():
            with KnowledgeDB("default") as db:
                return db.get_stats()

        stats = await asyncio.to_thread(_kb_stats)
        kb = {"ok": True, **stats}
    except Exception as e:
        kb = {"ok": False, "error": str(e)}

    try:
        from myclaw.tools import TOOLS

        tool_count = len(TOOLS)
    except Exception:
        tool_count = 0

    data = {
        "llm": {
            "provider": provider,
            "model": cfg.agents.defaults.model,
            "ok": probe["ok"],
            "error": probe.get("error"),
            "latency_ms": probe.get("latency_ms"),
            "model_available": (cfg.agents.defaults.model in probe["models"]) if probe["ok"] and probe["models"] else None,
        },
        "knowledge": kb,
        "mcp": {"enabled": cfg.mcp.enabled, "servers": len(cfg.mcp.servers)},
        "swarm": {"enabled": cfg.swarm.enabled},
        "channels": {
            "telegram": cfg.channels.telegram.enabled,
            "whatsapp": cfg.channels.whatsapp.enabled,
        },
        "tools": tool_count,
        "config_file_exists": CONFIG_FILE.exists(),
        "version": __import__("myclaw").__version__,
    }
    # v0.7.2: tell the UI when a newer version was installed while this
    # server kept running the old one ("updated — restart ZenSynora").
    try:
        from myclaw.doctor.paths import stale_release

        data["update_installed"] = stale_release()
    except Exception:  # pragma: no cover - informational only
        data["update_installed"] = None
    _health_cache.update(at=now, data=data)
    out = dict(data)
    out["websocket_clients"] = _active_ws["count"]
    out["telegram_bot"] = _telegram_bot_state()  # live, not cached
    return out


# ── Doctor (full diagnostics, same checks as `zensynora doctor`) ────────────
@router.get("/api/system/doctor", dependencies=guard)
async def doctor_report(offline: bool = False):
    from myclaw.doctor import run_checks

    report = await asyncio.to_thread(run_checks, None, offline)
    return report.to_dict()


@router.post("/api/system/doctor/fix", dependencies=guard)
async def doctor_fix():
    from myclaw.doctor import apply_fixes, run_checks

    report = await asyncio.to_thread(run_checks)
    done = await asyncio.to_thread(apply_fixes, report)
    after = await asyncio.to_thread(run_checks)
    return {"applied": done, "report": after.to_dict()}


class DamageControlRunRequest(BaseModel):
    command: str = Field(..., min_length=1, max_length=2000)
    mode: Literal["direct", "policy"] = "direct"
    timeout: int = Field(30, ge=1, le=120)


@router.post("/api/settings/damage-control/run", dependencies=ui_guard)
@activity.recorded("settings", "damage_control_run")
async def run_damage_control_command(req: DamageControlRunRequest):
    """Run a command from Settings → Damage Control (localhost / admin + UI header only)."""
    import subprocess
    from pathlib import Path

    cmd = req.command.strip()
    if not cmd:
        raise HTTPException(status_code=400, detail="Command cannot be empty.")

    started = time.monotonic()
    if req.mode == "policy":
        from myclaw.tools.shell import shell_async

        output = await shell_async(cmd, timeout=req.timeout)
        elapsed_ms = int((time.monotonic() - started) * 1000)
        ok = not output.startswith(("Error:", "Security error:", "Blocked:"))
        return {
            "ok": ok,
            "mode": "policy",
            "exit_code": 0 if ok else 1,
            "output": output,
            "duration_ms": elapsed_ms,
        }

    cwd = str(Path(__file__).resolve().parent.parent.parent)

    def _run_direct():
        return subprocess.run(
            cmd,
            shell=True,
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=req.timeout,
        )

    try:
        proc = await asyncio.to_thread(_run_direct)
        elapsed_ms = int((time.monotonic() - started) * 1000)
        parts = [p for p in (proc.stdout, proc.stderr) if p]
        output = "\n".join(parts).strip() or "(no output)"
        return {
            "ok": proc.returncode == 0,
            "mode": "direct",
            "exit_code": proc.returncode,
            "output": output[:20000],
            "duration_ms": elapsed_ms,
        }
    except subprocess.TimeoutExpired:
        elapsed_ms = int((time.monotonic() - started) * 1000)
        return {
            "ok": False,
            "mode": "direct",
            "exit_code": 124,
            "output": f"Error: Command timed out after {req.timeout} seconds.",
            "duration_ms": elapsed_ms,
        }


# ── Conversation history (server side) ───────────────────────────────────────
@router.delete("/api/history", dependencies=guard)
async def clear_history():
    from myclaw.memory import Memory

    mem = Memory(user_id="webui")
    try:
        removed = await mem.clear()
    finally:
        await mem.close()
    if _on_config_changed is not None:
        # Agents cache Memory objects; rebuild so nothing stale is served.
        await _on_config_changed()
    return {"status": "cleared", "removed": removed}


# ── Tools list ───────────────────────────────────────────────────────────────
@router.get("/api/tools")
async def list_tools():
    try:
        from myclaw.tools import TOOL_SCHEMAS, ensure_tool_schemas

        ensure_tool_schemas()
        tools = []
        from myclaw.tools import TOOLS
        from myclaw.tools.toolbox import SKIPPED_TOOLS

        for schema in TOOL_SCHEMAS:
            fn = schema.get("function", schema)
            name = fn.get("name", "")
            sandboxed = bool(getattr(TOOLS.get(name, {}).get("func"), "sandboxed", False))
            tools.append({"name": name, "description": (fn.get("description") or "").strip(),
                          "sandboxed": sandboxed})
        # 2026-10-28: TOOLBOX tools that were not loaded, and why.
        skipped = [{"name": n, "reason": r} for n, r in sorted(SKIPPED_TOOLS.items())]
        return {"tools": sorted(tools, key=lambda t: t["name"]), "skipped": skipped}
    except Exception as e:
        from myclaw.tools import TOOLS

        return {"tools": [{"name": n, "description": ""} for n in sorted(TOOLS)], "note": str(e)}


# ── Cost dashboard (same shapes as api_server's /api/v1/costs/*) ─────────────
@router.get("/api/v1/costs/summary", dependencies=guard)
async def costs_summary():
    from myclaw.cost_tracker import get_cost_summary

    return get_cost_summary()


@router.get("/api/v1/costs/by-provider", dependencies=guard)
async def costs_by_provider(month: Optional[str] = None):
    from myclaw.cost_tracker import get_monthly_costs

    return {"month": month, "rows": get_monthly_costs(month)}


@router.get("/api/v1/costs/by-model", dependencies=guard)
async def costs_by_model(month: Optional[str] = None, limit: int = 20):
    from myclaw.cost_tracker import get_costs_by_model

    return {"month": month, "rows": get_costs_by_model(month, limit=limit)}


@router.get("/api/v1/costs/timeline", dependencies=guard)
async def costs_timeline(days: int = 30):
    from myclaw.cost_tracker import get_daily_timeline

    return {"days": days, "rows": get_daily_timeline(days)}
