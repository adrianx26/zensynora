"""Model switching, rotation and agent-prompt generation (added in v0.7.1).

Routes
------
GET  /api/models                 current default, rotation list, every provider
GET  /api/models/{provider}      models offered by one provider (live probe; ?key=<id> uses that key)
POST /api/models/default         switch the default provider + model now
POST /api/models/rotate          make the next rotation entry the default
POST /api/agents/generate-prompt write a system prompt from a name/description

All routes change settings or call the LLM, so they use the same guard as
the settings API (this computer, or the admin API key).
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from myclaw.config import load_config
from myclaw.provider_keys import has_key, keys_overview, normalize_key_id
from myclaw.web import settings_api
from myclaw.web.settings_api import SettingsUpdate, guard

logger = logging.getLogger(__name__)
router = APIRouter()


def _provider_list(cfg) -> list[dict[str, Any]]:
    from myclaw.provider import provider_endpoint, provider_names

    out = []
    for name in provider_names(cfg):
        ep = provider_endpoint(cfg, name) or {}
        out.append({
            "name": name,
            "label": ep.get("label", name),
            "local": bool(ep.get("local")),
            "custom": bool(ep.get("custom")),
            "configured": bool(ep.get("local") or ep.get("api_key") or ep.get("custom")),
        })
    return out


def _choice(provider: str, model: str, key: str = "") -> dict[str, str]:
    """{provider, model} plus "key" only for a named key (v0.7.5; same shape as before otherwise)."""
    out = {"provider": provider, "model": model}
    if normalize_key_id(key):
        out["key"] = normalize_key_id(key)
    return out


@router.get("/api/models", dependencies=guard)
async def models_overview():
    cfg = load_config()
    rot = cfg.agents.rotation
    return {
        "default": _choice(cfg.agents.defaults.provider, cfg.agents.defaults.model, cfg.agents.defaults.key),
        "rotation": {
            "enabled": rot.enabled,
            "strategy": rot.strategy,
            "entries": [_choice(e.provider, e.model, e.key) for e in rot.entries],
        },
        "providers": _provider_list(cfg),
        # v0.7.5: every provider's API keys (ids and labels only) and who uses them
        "keys": keys_overview(cfg),
    }


# 2026-11-01: model health (latency, failures) and replacing a model everywhere.
# Registered before /api/models/{provider}, which would otherwise match "health".
@router.get("/api/models/health", dependencies=guard)
async def models_health():
    from myclaw import model_health

    cfg = load_config()
    return {"models": model_health.snapshot(), "history": model_health.history(20),
            "mismatches": [{"who": w, "provider": p, "model": m, "why": why}
                           for w, p, m, why in model_health.mismatches(cfg)],
            "attempt_seconds": model_health.ATTEMPT_SECONDS, "budget_seconds": model_health.CALL_BUDGET_SECONDS}


class ReplaceIn(BaseModel):
    old_provider: str
    old_model: str
    new_provider: str
    new_model: str


@router.post("/api/models/replace", dependencies=guard)
async def replace_everywhere(body: ReplaceIn):
    """Use another model wherever this one is set (default, agents, rotation list)."""
    from myclaw import model_health

    try:
        return await model_health.replace_model(body.old_provider.strip(), body.old_model.strip(),
                                                body.new_provider.strip(), body.new_model.strip(), reason="by hand")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/api/models/{provider}", dependencies=guard)
async def provider_models(provider: str, key: str | None = None):
    return await settings_api._probe(provider, None, None, None, key or None)


class DefaultModel(BaseModel):
    provider: str
    model: str
    key: str = ""  # v0.7.5: provider key id ("" = default key)
    # Keep the previous default in the rotation list so you can switch back.
    remember_previous: bool = True


@router.post("/api/models/default", dependencies=guard)
async def set_default_model(req: DefaultModel):
    cfg = load_config()
    if not req.model.strip():
        raise HTTPException(status_code=400, detail="Pick a model.")
    key = normalize_key_id(req.key) or ""
    if not has_key(cfg, req.provider, key):
        raise HTTPException(status_code=400, detail=f"{req.provider} has no key '{key}'.")
    changes: dict[str, Any] = {
        "agents.defaults.provider": req.provider,
        "agents.defaults.model": req.model.strip(),
        "agents.defaults.key": key,
    }
    if req.remember_previous:
        d = cfg.agents.defaults
        prev = _choice(d.provider, d.model, d.key)
        entries = [_choice(e.provider, e.model, e.key) for e in cfg.agents.rotation.entries]
        new = _choice(req.provider, req.model.strip(), key)
        entries = [e for e in entries if e != new]
        if prev != new and prev not in entries:
            entries.append(prev)
        changes["agents.rotation.entries"] = entries
    await settings_api.update_settings(SettingsUpdate(changes=changes))
    return await models_overview()


@router.post("/api/models/rotate", dependencies=guard)
async def rotate_default_model():
    """Next model in the rotation list becomes the default; the old default moves to the end."""
    cfg = load_config()
    entries = [_choice(e.provider, e.model, e.key) for e in cfg.agents.rotation.entries]
    if not entries:
        raise HTTPException(status_code=400, detail="The rotation list is empty — add models in Settings → Model.")
    nxt = entries.pop(0)
    d = cfg.agents.defaults
    entries.append(_choice(d.provider, d.model, d.key))
    await settings_api.update_settings(SettingsUpdate(changes={
        "agents.defaults.provider": nxt["provider"],
        "agents.defaults.model": nxt["model"],
        "agents.defaults.key": nxt.get("key", ""),
        "agents.rotation.entries": entries,
    }))
    return await models_overview()


# ── Agent prompt generator ───────────────────────────────────────────────────
PROMPT_WRITER = """You write system prompts for AI agents inside ZenSynora, a personal \
multi-agent assistant. Agents can use tools (files in a workspace, web search, \
knowledge base, scheduling) and can delegate tasks to other agents.

Write the system prompt for the agent described below. Requirements:
- Start with "You are <name>," and state the role in one sentence.
- Then 4-8 short bullet points: responsibilities, how to work step by step, \
which tools to prefer, when to ask a question or delegate, and the output style.
- Add one line on what the agent must NOT do (stay in scope, no invented facts).
- Plain text only, under 220 words, in the language of the description.
Return ONLY the prompt text, no preface and no code fences."""


class PromptRequest(BaseModel):
    name: str
    description: str = ""
    # Optional: use a specific provider/model instead of the default ("main") LLM.
    provider: str | None = None
    model: str | None = None


def _clean_prompt(text: str) -> str:
    text = text.strip()
    if text.startswith("```"):
        text = text.strip("`")
        text = text.split("\n", 1)[1] if "\n" in text else text
    for prefix in ("Here is", "Here's", "Sure"):
        if text.startswith(prefix) and "\n" in text:
            text = text.split("\n", 1)[1]
    return text.strip()


@router.post("/api/agents/generate-prompt", dependencies=guard)
async def generate_agent_prompt(req: PromptRequest):
    from myclaw.provider import complete_with_fallback

    name = req.name.strip()
    if not name and not req.description.strip():
        raise HTTPException(status_code=400, detail="Give the agent a name or a short description first.")
    cfg = load_config()
    messages = [
        {"role": "system", "content": PROMPT_WRITER},
        {"role": "user", "content": f"Agent name: {name or '(none)'}\nDescription: {req.description.strip() or '(none — infer the role from the name)'}"},
    ]
    # v0.7.4: the main model first, then the rotation list (it only ever used
    # the main model — a refused or rate-limited one made the button fail).
    try:
        text, provider, model = await complete_with_fallback(cfg, messages, req.provider, req.model)
    except Exception as e:
        logger.warning("Prompt generation failed: %s", e)
        raise HTTPException(status_code=502, detail=f"No model could write the prompt — {str(e)[:600]}. "
                            "Test your models on the Models page.")
    text = _clean_prompt(text)
    if not text:
        raise HTTPException(status_code=502, detail="The model returned an empty answer. Try again or pick another model.")
    return {"prompt": text, "provider": provider, "model": model}


# ── Context length estimate (Settings → Agents) ──────────────────────────────
class ContextEstimateRequest(BaseModel):
    name: str = "default"
    system_prompt: str = ""
    skills: list[str] = []
    provider: str = ""
    model: str = ""
    key: str = ""


@router.post("/api/agents/context-estimate", dependencies=guard)
async def context_estimate(req: ContextEstimateRequest):
    """Minimum / recommended context for this (possibly unsaved) prompt, and the model's maximum."""
    import asyncio

    from myclaw.context_budget import FALLBACK_MAX, estimate_context, model_context_max

    cfg = load_config()
    est = await asyncio.to_thread(estimate_context, cfg, req.name or "default", req.system_prompt, req.skills)
    provider = req.provider or cfg.agents.defaults.provider
    model = req.model or cfg.agents.defaults.model
    limit = await model_context_max(cfg, provider, model, req.key)
    est["model_max"] = limit["max"]
    est["model_max_source"] = limit["source"]
    if limit.get("error"):
        est["model_max_error"] = limit["error"]
    est["slider_max"] = limit["max"] or FALLBACK_MAX
    est["provider"], est["model"] = provider, model
    return est


# ── Real test of a model (v0.7.3) ────────────────────────────────────────────
class TestRequest(BaseModel):
    provider: str
    model: str
    key: str = ""  # v0.7.5: test with this provider key ("" = default key)


@router.post("/api/models/test", dependencies=guard)
async def test_model(req: TestRequest):
    """Send a tiny real chat request and report whether the model answers.

    Listing a provider's models only proves the server is reachable; a model
    can still refuse ZenSynora (e.g. OpenRouter's "only available on agentic
    harnesses"), need credits, be rate-limited or not be loaded.
    """
    import asyncio
    import time

    from myclaw.llm_errors import describe_llm_error
    from myclaw.provider import complete_text, get_provider

    cfg = load_config()
    started = time.monotonic()
    try:
        prov = get_provider(cfg, req.provider, key_id=req.key) if req.key else get_provider(cfg, req.provider)
        text = await asyncio.wait_for(complete_text(
            prov,
            [{"role": "user", "content": "Reply with the single word: OK"}], req.model), timeout=60)
    except Exception as e:
        return {"ok": False, "error": describe_llm_error(e), "ms": int((time.monotonic() - started) * 1000)}
    ms = int((time.monotonic() - started) * 1000)
    if not (text or "").strip():
        return {"ok": False, "error": "The model answered with nothing. It may not be loaded, or it "
                "only works through other apps.", "ms": ms}
    return {"ok": True, "reply": text.strip()[:200], "ms": ms}


# v0.7.5: several API keys per provider (add / rename / delete / test).
from myclaw.web import provider_keys_api as _provider_keys_api  # noqa: E402

router.include_router(_provider_keys_api.router)

# 2026-12-03: Settings → LLMs — the shared model folder, llama.cpp and Ollama.
from myclaw.web import local_models_api as _local_models_api  # noqa: E402

router.include_router(_local_models_api.router)
