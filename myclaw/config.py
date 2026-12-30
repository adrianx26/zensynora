"""
Config - Configuration management for MyClaw.

Provides configuration schemas, loading, validation, and persistence using
Pydantic models. Supports environment variable overrides and file watching
for auto-reload.

Key Components:
    - AppConfig: Root configuration model
    - AgentsConfig: Agent-specific settings (defaults, named agents)
    - ProvidersConfig: LLM provider settings (Ollama, OpenAI, Anthropic, etc.)
    - ChannelsConfig: Messaging channel settings (Telegram, WhatsApp)
    - SwarmConfig: Agent swarm configuration
    - SecurityConfig: API keys, secrets, security settings

Features:
    - JSON-based configuration with Pydantic validation
    - Environment variable overrides (ENV_OVERRIDES mapping)
    - Automatic config file watching for hot-reload
    - Thread-safe config loading with locks
    - Default values for all settings

Usage:
    from myclaw.config import load_config

    config = load_config()
    model = config.agents.defaults.model
    api_key = config.providers.openai.api_key.get_secret_value()
"""

import json
import logging
import os
import time
import threading
from pathlib import Path
from pydantic import BaseModel, Field, SecretStr, ValidationError, field_validator
from typing import Optional, Dict, Any, List, Literal

from .exceptions import ConfigurationError
from .config_encryption import load_encrypted_or_plain, save_encrypted

# Thread-safe config loading lock
_config_lock = threading.Lock()

# 6.1: Optional watchdog for file watching
try:
    from watchdog.observers import Observer
    from watchdog.events import FileSystemEventHandler

    WATCHDOG_AVAILABLE = True
except ImportError:
    WATCHDOG_AVAILABLE = False
    Observer = None
    FileSystemEventHandler = None

logger = logging.getLogger(__name__)

DEFAULT_OLLAMA_MODEL = "phi4-mini"
CONFIG_DIR = Path.home() / ".myclaw"
CONFIG_FILE = CONFIG_DIR / "config.json"
WORKSPACE = CONFIG_DIR / "workspace"

# Config caching for faster imports
_cached_config: Optional["AppConfig"] = None
_config_mtime: float = 0

# 6.1: File watcher for config auto-reload
_config_file_watcher = None


class _ConfigFileWatcher(FileSystemEventHandler if WATCHDOG_AVAILABLE else object):
    """6.1: Watch config file for changes and invalidate cache."""

    def __init__(self):
        super().__init__()
        self._last_reload_time = 0

    def on_modified(self, event):
        if event.src_path == str(CONFIG_FILE):
            # Debounce: only reload if at least 1 second since last reload
            current_time = time.time()
            if current_time - self._last_reload_time > 1:
                global _cached_config
                _cached_config = None  # Invalidate cache
                logger.info(f"Config file changed, cache invalidated")
                self._last_reload_time = current_time


def _start_config_watcher():
    """6.1: Start file watcher for config changes."""
    global _config_file_watcher

    if not WATCHDOG_AVAILABLE:
        logger.debug("Watchdog not available, using mtime-based caching")
        return

    if _config_file_watcher is not None:
        return  # Already watching

    try:
        _config_file_watcher = _ConfigFileWatcher()
        observer = Observer()
        observer.schedule(_config_file_watcher, str(CONFIG_DIR), recursive=False)
        observer.daemon = True
        observer.start()
        logger.info("Config file watcher started")
    except Exception as e:
        logger.warning(f"Failed to start config file watcher: {e}")


# Environment variable override mapping
ENV_OVERRIDES = {
    # Providers
    "providers.ollama.base_url": "MYCLAW_OLLAMA_BASE_URL",
    "providers.ollama_cloud.api_key": "MYCLAW_OLLAMA_CLOUD_API_KEY",
    "providers.ollama_cloud.base_url": "MYCLAW_OLLAMA_CLOUD_BASE_URL",
    "providers.compatible.base_url": "MYCLAW_COMPATIBLE_BASE_URL",
    "providers.compatible.api_key": "MYCLAW_COMPATIBLE_API_KEY",
    "providers.openai.api_key": "MYCLAW_OPENAI_API_KEY",
    "providers.anthropic.api_key": "MYCLAW_ANTHROPIC_API_KEY",
    "providers.gemini.api_key": "MYCLAW_GEMINI_API_KEY",
    "providers.groq.api_key": "MYCLAW_GROQ_API_KEY",
    "providers.deepseek.api_key": "MYCLAW_DEEPSEEK_API_KEY",
    "providers.deepseek.base_url": "MYCLAW_DEEPSEEK_BASE_URL",
    "providers.byteplus.api_key": "MYCLAW_BYTEPLUS_API_KEY",
    "providers.byteplus.base_url": "MYCLAW_BYTEPLUS_BASE_URL",
    # Added 0.7.0: local OpenAI-compatible servers and OpenRouter were not overridable.
    "providers.llamacpp.base_url": "MYCLAW_LLAMACPP_BASE_URL",
    "providers.lmstudio.base_url": "MYCLAW_LMSTUDIO_BASE_URL",
    "providers.nvpair.base_url": "MYCLAW_NVPAIR_BASE_URL",        # 2026-11-08
    "providers.freetoken.base_url": "MYCLAW_FREETOKEN_BASE_URL",  # 2026-11-08
    "providers.bionic.base_url": "MYCLAW_BIONIC_BASE_URL",
    "providers.openrouter.api_key": "MYCLAW_OPENROUTER_API_KEY",
    "providers.copilot.api_key": "MYCLAW_COPILOT_API_KEY",
    "providers.github.api_key": "MYCLAW_GITHUB_API_KEY",
    "providers.kilo.api_key": "MYCLAW_KILO_API_KEY",
    "providers.opencode.api_key": "MYCLAW_OPENCODE_API_KEY",
    # Telegram
    "channels.telegram.token": "MYCLAW_TELEGRAM_TOKEN",
    # WhatsApp
    "channels.whatsapp.phone_number_id": "MYCLAW_WHATSAPP_PHONE_NUMBER_ID",
    "channels.whatsapp.business_account_id": "MYCLAW_WHATSAPP_BUSINESS_ACCOUNT_ID",
    "channels.whatsapp.access_token": "MYCLAW_WHATSAPP_ACCESS_TOKEN",
    "channels.whatsapp.verify_token": "MYCLAW_WHATSAPP_VERIFY_TOKEN",
    "channels.whatsapp.app_secret": "MYCLAW_WHATSAPP_APP_SECRET",
    # Defaults
    "agents.defaults.provider": "MYCLAW_DEFAULT_PROVIDER",
    "agents.defaults.model": "MYCLAW_DEFAULT_MODEL",
    # Swarm
    "swarm.enabled": "MYCLAW_SWARM_ENABLED",
    "swarm.max_concurrent_swarms": "MYCLAW_MAX_CONCURRENT_SWARMS",
    "swarm.timeout_seconds": "MYCLAW_SWARM_TIMEOUT",
    # Timeouts
    "timeouts.shell_seconds": "MYCLAW_SHELL_TIMEOUT",
    "timeouts.llm_seconds": "MYCLAW_LLM_TIMEOUT",
    "timeouts.http_seconds": "MYCLAW_HTTP_TIMEOUT",
    # Memory
    "memory.auto_cleanup_days": "MYCLAW_MEMORY_CLEANUP_DAYS",
    "memory.vacuum_threshold": "MYCLAW_MEMORY_VACUUM_THRESHOLD",
    "agents.summarization_threshold": "MYCLAW_AGENTS_SUMMARIZATION_THRESHOLD",
    # Knowledge
    "knowledge.auto_extract": "MYCLAW_KNOWLEDGE_AUTO_EXTRACT",
    "knowledge.extract_from_conversations": "MYCLAW_KNOWLEDGE_EXTRACT_CONVERSATIONS",
    # New Tech
    "newtech.github_token": "MYCLAW_GITHUB_TOKEN",
    "newtech.github_repo_owner": "MYCLAW_GITHUB_REPO_OWNER",
    "newtech.github_repo_name": "MYCLAW_GITHUB_REPO_NAME",
    # Semantic Cache
    "semantic_cache.enabled": "MYCLAW_SEMANTIC_CACHE_ENABLED",
    "semantic_cache.max_size": "MYCLAW_SEMANTIC_CACHE_MAX_SIZE",
    "semantic_cache.ttl": "MYCLAW_SEMANTIC_CACHE_TTL",
    "semantic_cache.similarity_threshold": "MYCLAW_SEMANTIC_CACHE_SIMILARITY",
    # Worker Pool
    "worker_pool.max_workers": "MYCLAW_WORKER_POOL_MAX_WORKERS",
    "worker_pool.task_timeout": "MYCLAW_WORKER_POOL_TASK_TIMEOUT",
    "worker_pool.queue_size": "MYCLAW_WORKER_POOL_QUEUE_SIZE",
    # Sandbox
    "sandbox.enabled": "MYCLAW_SANDBOX_ENABLED",
    "sandbox.max_memory_mb": "MYCLAW_SANDBOX_MAX_MEMORY_MB",
    "sandbox.max_time_seconds": "MYCLAW_SANDBOX_MAX_TIME_SECONDS",
    "sandbox.allow_network": "MYCLAW_SANDBOX_ALLOW_NETWORK",
    # Log Rotation
    "log_rotation.max_size_mb": "MYCLAW_LOG_ROTATION_MAX_SIZE_MB",
    "log_rotation.max_age_days": "MYCLAW_LOG_ROTATION_MAX_AGE_DAYS",
    "log_rotation.max_files": "MYCLAW_LOG_ROTATION_MAX_FILES",
    "log_rotation.compress": "MYCLAW_LOG_ROTATION_COMPRESS",
    # Intelligence
    "intelligence.research_enabled": "MYCLAW_RESEARCH_ENABLED",
    "intelligence.research_interval_hours": "MYCLAW_RESEARCH_INTERVAL",
    "intelligence.research_idle_minutes": "MYCLAW_RESEARCH_IDLE",
    "intelligence.intelligent_routing": "MYCLAW_INTELLIGENT_ROUTING",
    "intelligence.benchmarking_enabled": "MYCLAW_BENCHMARKING_ENABLED",
    "intelligence.offline_mode": "MYCLAW_OFFLINE_MODE",
    "intelligence.routing.enabled": "MYCLAW_ROUTING_ENABLED",
    "intelligence.routing.prefer_free_models": "MYCLAW_ROUTING_PREFER_FREE",
    "intelligence.routing.allowed_models": "MYCLAW_ROUTING_ALLOWED_MODELS",
    "intelligence.routing.allowed_providers": "MYCLAW_ROUTING_ALLOWED_PROVIDERS",
    # Backends
    "backends.ssh.host": "MYCLAW_SSH_HOST",
    "backends.ssh.user": "MYCLAW_SSH_USER",
    # NOTE: backends.ssh.password removed (Phase 1.6 security hotfix)
    # Plaintext SSH passwords are no longer accepted via env var to prevent
    # credential leakage in logs and process listings. Use key-based auth
    # or interactive getpass prompt instead.
    "backends.ssh.key_path": "MYCLAW_SSH_KEY_PATH",
}


def _apply_env_overrides(config_dict: Dict[str, Any]) -> Dict[str, Any]:
    """Apply environment variable overrides to config dictionary."""

    def deep_get(d: Dict[str, Any], key: str) -> Any:
        """Get nested dict value using dot notation."""
        keys = key.split(".")
        for k in keys:
            if isinstance(d, dict):
                d = d.get(k, {})
            else:
                return None
        return d if d else None

    def deep_set(d: Dict[str, Any], key: str, value: Any) -> None:
        """Set nested dict value using dot notation."""
        keys = key.split(".")
        current = d
        for k in keys[:-1]:
            if k not in current:
                current[k] = {}
            current = current[k]
        current[keys[-1]] = value

    for config_key, env_var in ENV_OVERRIDES.items():
        env_value = os.environ.get(env_var)
        if env_value is not None:
            logger.info(f"Applying env override: {env_var} -> {config_key}")

            # Try to infer type from current value
            current_value = deep_get(config_dict, config_key)
            if isinstance(current_value, bool):
                # Parse boolean
                deep_set(config_dict, config_key, env_value.lower() in ("true", "1", "yes"))
            elif isinstance(current_value, int):
                # Parse integer
                try:
                    deep_set(config_dict, config_key, int(env_value))
                except ValueError:
                    logger.warning(f"Cannot convert {env_var} value to int")
            else:
                # String value
                deep_set(config_dict, config_key, env_value)

    return config_dict


# ── Schema Models ─────────────────────────────────────────────────────────────


class TelegramConfig(BaseModel):
    enabled: bool = False
    max_workers: int = 20  # 7.1: Configurable ThreadPoolExecutor size
    token: SecretStr = SecretStr("")
    # Telegram user ids (numbers, see /whoami) or @usernames allowed to use the bot
    allowFrom: list[str] = []
    # Run the bot inside `zensynora webui` (no separate `zensynora gateway` needed)
    run_in_webui: bool = True
    # Allowed users share the main knowledge base with the Web UI (conversation
    # memory stays per user). False = every Telegram user has their own.
    shared_knowledge: bool = True
    # 2026-10-31: received files are saved in the workspace (inbox/telegram/…)
    # and shown to the agent; this also adds documents and photos to the
    # knowledge base automatically (off by default: background work is opt-in).
    files_to_knowledge: bool = False
    # 2026-11-07: who answers a message without @name: one agent, or a team whose
    # leader (answer_agent) answers and hands parts to the members ("" = default agent).
    answer_agent: str = ""
    team: list[str] = []


class WhatsAppConfig(BaseModel):
    enabled: bool = False
    phone_number_id: str = ""
    business_account_id: str = ""
    access_token: SecretStr = SecretStr("")
    verify_token: SecretStr = SecretStr("")
    app_secret: SecretStr = SecretStr("")
    allowFrom: list[str] = []


# ── Several API keys per provider (v0.7.5) ───────────────────────────────────

# Key ids: short slugs ("work", "free-2"). "default" is the provider's api_key.
KEY_ID_PATTERN = r"^[a-z0-9][a-z0-9_-]{0,31}$"


class ProviderKey(BaseModel):
    """An extra named API key of a provider (the plain ``api_key`` is the default key)."""

    id: str
    label: str = ""
    api_key: SecretStr = SecretStr("")

    @field_validator("id")
    @classmethod
    def _check_id(cls, v: str) -> str:
        import re

        v = (v or "").strip().lower()
        if v == "default":
            raise ValueError("'default' is reserved for the provider's main API key")
        if not re.match(KEY_ID_PATTERN, v):
            raise ValueError(f"key id '{v}' must use 1-32 lower-case letters, digits, - or _")
        return v


class MultiKeyMixin(BaseModel):
    """Extra keys of a provider; agents pick one by id (``agents.*.key``)."""

    keys: list[ProviderKey] = []
    # On a rate limit, quota or key error, try the same model with this
    # provider's other keys before moving to the next model.
    rotate_keys: bool = False
    # 2026-11-08: the context length (tokens) this provider's models run with
    # (0 = unknown / the model's default). Requests are fitted to it, also when
    # the routing moves a turn to this provider; Ollama gets it as num_ctx.
    context_length: int = Field(0, ge=0, le=10_000_000)
    # Generic compatible-LLM settings: optional saved models, sampling & limits.
    models: list[str] = []
    temperature: Optional[float] = Field(None, ge=0.0, le=2.0)
    max_tokens: int = Field(0, ge=0, le=1_000_000)
    timeout_seconds: int = Field(0, ge=0, le=3600)

    @field_validator("keys")
    @classmethod
    def _unique_ids(cls, v: list) -> list:
        ids = [k.id for k in v]
        dupes = sorted({i for i in ids if ids.count(i) > 1})
        if dupes:
            raise ValueError(f"two keys have the id {', '.join(dupes)}")
        return v


# ── Local Providers ───────────────────────────────────────────────────────────


class OllamaConfig(MultiKeyMixin):
    """Ollama Local server (native /api/chat and /api/tags)."""

    base_url: str = "http://localhost:11434"
    api_key: SecretStr = SecretStr("")  # optional bearer token for proxied local Ollama
    keep_alive: str = ""  # e.g. "5m", "0", "-1"


class OllamaCloudConfig(MultiKeyMixin):
    """Ollama Cloud (https://ollama.com) using an Ollama API key."""

    base_url: str = "https://ollama.com"
    api_key: SecretStr = SecretStr("")
    keep_alive: str = ""


class CompatibleConfig(MultiKeyMixin):
    """Generic OpenAI-compatible LLM endpoint (local or cloud)."""

    base_url: str = "http://localhost:8000/v1"
    api_key: SecretStr = SecretStr("")
    local: bool = False


class LMStudioConfig(MultiKeyMixin):
    """LM Studio local server — OpenAI-compatible REST API."""

    base_url: str = "http://localhost:1234/v1"
    api_key: SecretStr = SecretStr(
        "lm-studio"
    )  # LM Studio ignores the key but openai SDK requires one


class LlamaCppConfig(MultiKeyMixin):
    """llama.cpp server (`llama-server`) — OpenAI-compatible REST API."""

    base_url: str = "http://localhost:8080/v1"
    api_key: SecretStr = SecretStr("no-key")


class NVPairConfig(MultiKeyMixin):
    """NVIDIA PAIR (Personal AI Router, 2026-11-08): one local OpenAI-compatible endpoint
    that routes each request to a free GPU on your home network (Ollama, LM Studio or
    llama.cpp on each machine). Default: its Ollama endpoint; it also serves LM Studio's
    :1234 and llama.cpp's :8080 — copy the URL from PAIR's Endpoints window. Loopback
    only, no key."""

    base_url: str = "http://127.0.0.1:11434/v1"
    api_key: SecretStr = SecretStr("no-key")


class FreeTokenConfig(MultiKeyMixin):
    """FreeToken / FreeToken Desktop by FlashML (2026-11-08): large MoE models on one
    local GPU; `ft serve` speaks the OpenAI API on 127.0.0.1:1919/v1, no key."""

    base_url: str = "http://127.0.0.1:1919/v1"
    api_key: SecretStr = SecretStr("no-key")


class BionicConfig(MultiKeyMixin):
    """Bionic / BionicGPT local server — OpenAI-compatible REST API."""

    base_url: str = "http://127.0.0.1:8080/v1"
    api_key: SecretStr = SecretStr("no-key")


# ── Online Providers ──────────────────────────────────────────────────────────


class OpenAIConfig(MultiKeyMixin):
    api_key: SecretStr = SecretStr("")
    base_url: str = "https://api.openai.com/v1"  # override for Azure, proxies, etc.


class AnthropicConfig(MultiKeyMixin):
    api_key: SecretStr = SecretStr("")


class GeminiConfig(MultiKeyMixin):
    api_key: SecretStr = SecretStr("")


class GroqConfig(MultiKeyMixin):
    api_key: SecretStr = SecretStr("")
    base_url: str = "https://api.groq.com/openai/v1"


class OpenRouterConfig(MultiKeyMixin):
    api_key: SecretStr = SecretStr("")
    base_url: str = "https://openrouter.ai/api/v1"
    site_url: str = ""  # optional X-OpenRouter-Site-URL header
    site_name: str = ""  # optional X-OpenRouter-Title header


class DeepSeekConfig(MultiKeyMixin):
    """DeepSeek's official OpenAI-compatible API."""

    api_key: SecretStr = SecretStr("")
    base_url: str = "https://api.deepseek.com/v1"
    models: list[str] = ["deepseek-chat", "deepseek-reasoner"]


class BytePlusConfig(MultiKeyMixin):
    """BytePlus ModelArk DeepSeek inference endpoint."""

    api_key: SecretStr = SecretStr("")
    base_url: str = "https://ark.ap-southeast.bytepluses.com/api/v3"
    models: list[str] = [
        "deepseek-v4-1-flash-261017",
        "deepseek-v4-1-flash-economy-261017",
        "deepseek-v4-1-flash-260910",
        "deepseek-v4-pro-ga-260813",
        "deepseek-v4-flash-ga-260731",
        "deepseek-v4-pro-260425",
        "deepseek-v4-flash-260425",
    ]


class CopilotConfig(MultiKeyMixin):
    api_key: SecretStr = SecretStr("")
    base_url: str = "https://api.githubcopilot.com"


class GitHubModelsConfig(MultiKeyMixin):
    api_key: SecretStr = SecretStr("")
    base_url: str = "https://models.github.ai/inference"


class KiloConfig(MultiKeyMixin):
    api_key: SecretStr = SecretStr("")
    base_url: str = "https://api.kilo.ai/api/gateway"


class OpenCodeConfig(MultiKeyMixin):
    api_key: SecretStr = SecretStr("")
    base_url: str = "https://opencode.ai/zen/v1"


# ── Providers Container ───────────────────────────────────────────────────────


class CustomProviderConfig(MultiKeyMixin):
    """A provider added by the user (v0.7.1).

    Any OpenAI-compatible server — local (vLLM, LocalAI, Jan, KoboldCpp,
    text-generation-webui, a second llama.cpp…) or online (DeepSeek, Mistral,
    Cerebras, Together, GitHub Models…) — or another Ollama server.
    """

    name: str  # unique id used in settings, e.g. "deepseek" or "office-gpu"
    label: str = ""  # display name
    kind: str = "openai"  # "openai" (OpenAI-compatible) or "ollama"
    base_url: str = ""
    api_key: SecretStr = SecretStr("")
    local: bool = False  # True = runs on your machine/network (shown as "local")
    models: list[str] = []  # optional list for model pickers when /models is unavailable
    notes: str = ""


class ProvidersConfig(BaseModel):
    ollama: OllamaConfig = OllamaConfig()
    ollama_cloud: OllamaCloudConfig = OllamaCloudConfig()
    lmstudio: LMStudioConfig = LMStudioConfig()
    llamacpp: LlamaCppConfig = LlamaCppConfig()
    nvpair: NVPairConfig = NVPairConfig()          # 2026-11-08
    freetoken: FreeTokenConfig = FreeTokenConfig()  # 2026-11-08
    bionic: BionicConfig = BionicConfig()
    compatible: CompatibleConfig = CompatibleConfig()
    openai: OpenAIConfig = OpenAIConfig()
    anthropic: AnthropicConfig = AnthropicConfig()
    gemini: GeminiConfig = GeminiConfig()
    groq: GroqConfig = GroqConfig()
    openrouter: OpenRouterConfig = OpenRouterConfig()
    deepseek: DeepSeekConfig = DeepSeekConfig()
    byteplus: BytePlusConfig = BytePlusConfig()
    copilot: CopilotConfig = CopilotConfig()
    github: GitHubModelsConfig = GitHubModelsConfig()
    kilo: KiloConfig = KiloConfig()
    opencode: OpenCodeConfig = OpenCodeConfig()
    # v0.7.1: user-defined providers (see CustomProviderConfig).
    custom: list[CustomProviderConfig] = []


# ── Agent Config ──────────────────────────────────────────────────────────────


class AgentDefaults(BaseModel):
    model: str = DEFAULT_OLLAMA_MODEL
    provider: str = "ollama"  # which provider to use by default
    # v0.7.5: skills of the default agent (names from the Skills page)
    skills: list[str] = []
    # v0.7.5: id of the provider key to use ("" = the provider's default key)
    key: str = ""
    # Context length in tokens (0 = the model's default). Ollama gets it as
    # num_ctx; for every provider the oldest messages are left out so a turn
    # fits (myclaw/context_budget.py). Settings → Agents → Context length.
    context_length: int = Field(0, ge=0, le=10_000_000)
    # 2026-11-03: the default agent's level (see NamedAgentConfig.level)
    level: int = Field(1, ge=1, le=9)


class NamedAgentConfig(BaseModel):
    """A named agent with its own model, provider, and optional custom system prompt."""

    name: str
    model: str = "llama3.2"
    provider: str = ""  # empty = inherit from defaults
    system_prompt: str = ""
    # v0.7.1: short "what this agent does"; shown in the Web UI and used by
    # the prompt generator (Settings → Agents → ✨ Generate prompt).
    description: str = ""
    # v0.7.5: skills this agent knows about (see myclaw/agent_skills.py)
    skills: list[str] = []
    # v0.7.5: provider key id ("" = default key; with no provider of its own,
    # the agent also uses the default agent's key)
    key: str = ""
    # Context length in tokens (0 = the model's default) — see AgentDefaults.
    context_length: int = Field(0, ge=0, le=10_000_000)
    # 2026-11-03: level 1-9 (a label for now; Evolve → Agents). A fused agent gets the lower level.
    level: int = Field(1, ge=1, le=9)


class ModelChoice(BaseModel):
    """One provider + model pair (used by the rotation list)."""

    provider: str
    model: str
    key: str = ""  # v0.7.5: provider key id ("" = default key)


class RotationConfig(BaseModel):
    """Default-LLM rotation (v0.7.1).

    strategy:
      * "fallback"    — always start with the default model; on an error
                        (rate limit, server down, missing model) try the next.
      * "round_robin" — spread requests: each new request starts with the
                        next model in the list, still falling back on errors.
    Applies to the default agent and to named agents without their own model.
    """

    enabled: bool = False
    strategy: str = "fallback"
    entries: list[ModelChoice] = []


class AgentsConfig(BaseModel):
    defaults: AgentDefaults = AgentDefaults()
    named: list[NamedAgentConfig] = []
    # v0.7.1: rotate / fall back across several provider+model pairs.
    rotation: RotationConfig = RotationConfig()
    # 2026-12-03: when a named agent's own model does not answer, may the
    # default agent's model answer instead? Off by default: a silent fallback
    # made @medic (phi4-mini) answer with the default model, so the chat header
    # showed a model the agent was not set to. With it off, the failure is
    # reported instead. The rotation list (Settings → Model) still applies.
    fallback_to_default: bool = False
    # Configurable context summarization threshold
    summarization_threshold: int = 10
    # Fallback profiles directory (local workspace profiles take precedence)
    # Local profiles are loaded from: myclaw/profiles/{agent_name}.md
    # Fallback profiles are loaded from: profiles_dir/{agent_name}.md
    profiles_dir: str = "~/.myclaw/profiles"
    # v0.7.5: agents may create new named agents with the create_agent tool
    # Tool rounds an agent may use for ONE chat message after its first tool
    # call (2026-10-21: was a fixed 4 — "review all tools" stopped after 5
    # calls). Jobs have their own "max tool steps". Settings → Features.
    max_tool_rounds: int = Field(12, ge=1)   # no upper limit (2026-11-04); the task time limit still applies
    allow_agent_creation: bool = True
    # Agents may create / pause / change jobs on the Jobs page (tools job_create …).
    allow_job_creation: bool = True
    max_created_jobs: Optional[int] = Field(None, ge=1)


class ChannelsConfig(BaseModel):
    telegram: TelegramConfig = TelegramConfig()
    whatsapp: WhatsAppConfig = WhatsAppConfig()


class KnowledgeConfig(BaseModel):
    enabled: bool = True
    # Compatibility alias for pre-0.8.5 config. New configuration keeps
    # conversation extraction separate from file watching.
    auto_extract: bool = False
    extract_from_conversations: Optional[bool] = None
    knowledge_dir: str = "~/.myclaw/knowledge"
    # 2026-10-24 (KB phase 2): quality layer. Conflict detection only flags
    # contradicting facts (never changes a note); notes with more than
    # hub_degree links rank lower in the automatic context.
    detect_conflicts: bool = True
    hub_penalty: bool = True
    hub_degree: int = Field(25, ge=1, le=10000)
    # Full knowledge recall always runs local semantic search alongside FTS,
    # graph, and temporal retrieval. Kept for config compatibility.
    semantic_search: bool = True
    embedding_model: str = "BAAI/bge-small-en-v1.5"
    # cosine similarity below which a note is no semantic match (0 = the model's default)
    semantic_min_score: float = Field(0.0, ge=0.0, le=1.0)
    parallel_recall: bool = True  # compatibility field; full four-way recall is always on
    recall_timeout_seconds: float = Field(1.5, ge=0.1, le=30.0)
    # Optional on-device classification for recall; rules remain the default and fallback.
    decision_mode: Literal["rules", "local", "rules_then_local", "cloud", "rules_then_cloud"] = "rules"
    decision_provider: str = "ollama"
    decision_model: str = ""
    decision_cloud_timeout_seconds: float = Field(5.0, ge=0.1, le=30.0)
    # L0–L3 distillation is local and deterministic. It is enabled by default
    # and can be disabled when distilled facts/persona should not enter context.
    distill: bool = True
    distill_every: int = Field(20, ge=1, le=100000)          # changed notes per background run
    distill_idle_minutes: float = Field(10.0, ge=0.0, le=10080.0)  # … or this long after the last change
    max_facts_total: int = Field(50_000, ge=100, le=10_000_000)    # distilled facts kept per base
    max_notes_per_run: int = Field(5_000, ge=10, le=1_000_000)     # max notes processed per distillation run
    max_facts_per_note: int = Field(10, ge=1, le=1000)             # max facts per note in validation
    # 2026-10-25 (KB phase 6): the Web UI re-indexes note files changed by hand
    # (editor, Obsidian, git pull) within about a second. Off by default.
    watch_files: bool = False
    # 2026-10-27: usage log — which agent used which notes, and why
    # (~/.myclaw/knowledge-usage.db). Local, cheap, no model calls: on by default.
    usage_log: bool = True
    usage_retention_days: int = Field(90, ge=1, le=3650)
    usage_max_rows: int = Field(200_000, ge=1000, le=10_000_000)
    # 2026-11-03: evaluate notes, links, tags and embeddings at idle time
    # (no agent turn for evaluate_idle_minutes). Off by default; "ai" mode uses the default model.
    evaluate_idle: bool = False
    evaluate_idle_minutes: float = Field(15.0, ge=1.0, le=10080.0)
    evaluate_mode: Literal["rules", "ai"] = "rules"
    evaluate_batch: int = Field(10, ge=1, le=100)
    adaptive_workloads: bool = True
    workload_idle_seconds: float = Field(20.0, ge=0.0, le=3600.0)
    workload_cpu_max_pct: float = Field(80.0, ge=1.0, le=99.0)
    workload_memory_min_gb: float = Field(1.0, ge=0.1, le=128.0)
    workload_startup_delay_seconds: float = Field(15.0, ge=0.0, le=600.0)
    # 2026-11-11: search tuning (Knowledge → Tune; myclaw/knowledge/tuning.py). The
    # user sets any value; agents / the AI only inside each value's safe range,
    # anything else becomes a proposal. Every change is logged and can be undone.
    fusion_fts_weight: float = Field(1.0, ge=0.0, le=3.0)   # hybrid search: weight of the word ranking
    fusion_sem_weight: float = Field(0.6, ge=0.0, le=3.0)   # … and of the meaning ranking
    fusion_keep_fts: int = Field(2, ge=0, le=10)            # best word matches that always stay on top
    chunk_chars: int = Field(0, ge=0, le=4000)              # characters per embedded chunk (0 = the model's own)
    chunk_overlap: int = Field(150, ge=0, le=1000)          # characters shared by consecutive chunks
    # Temporal decay: a note not changed or used for one half-life counts half
    # in search and in the agent's context (never below decay_floor; nothing is
    # deleted). 0 = no decay. Per fact category: its own half-life in days
    # (0 = never decays). Notes tagged "evergreen" never decay.
    decay_half_life_days: float = Field(0.0, ge=0.0, le=36500.0)
    decay_floor: float = Field(0.3, ge=0.0, le=1.0)
    decay_categories: dict[str, float] = {}
    # The AI decides when, why and how decay is used: it reviews the notes' age
    # and use (button, agent tool, and about once a week while ZenSynora runs)
    # and sets the values above inside their safe ranges, with its reasons.
    decay_ai: bool = False   # the AI reviews the decay policy once a week (opt-in)
    # 2026-11-11: what the AI and agents may do with these values: "suggest" (only
    # propose; you approve) or "safe" (change inside each value's safe limits; logged, undoable)
    tuning_ai: Literal["suggest", "safe"] = "suggest"
    # 2026-11-30: how long one Web UI assimilation job may run before the
    # watchdog stops it (0 = no limit). A batch of several files/URLs is never
    # stopped by time — it ends when every request is done — because a fixed
    # limit cut a long batch short and told the user to run it again. A single
    # request keeps this limit so a stuck download cannot hold a job slot.
    assimilation_job_seconds: int = Field(1800, ge=0, le=86400)
    # 2026-12-01: how many import / upload / assimilation jobs may run at the
    # same time in the Web UI. Each job can hold a model call and several page
    # downloads, so this is a guard against a queue of heavy runs; the note
    # writes themselves still take turns per base (budget.py).
    assimilation_max_jobs: int = Field(2, ge=1, le=16)
    # 2026-11-30: how much text one model call of an assimilation sees. The
    # whole source is read in chunks of this size (map-reduce), so a long
    # document is summarised from all of it instead of its first 6 000
    # characters. 0 = the built-in default (12 000).
    assimilation_chunk_chars: int = Field(0, ge=0, le=200_000)
    # 2026-11-30: how many chunks of one source reach the model (bounded, so a
    # huge file cannot cost an unbounded number of calls). 0 = the default (40).
    assimilation_max_chunks: int = Field(0, ge=0, le=2_000)
    # 2026-11-30: check the model's summary against the sources and drop the
    # dates, numbers, versions and addresses they do not contain.
    assimilation_verify: bool = True

    def model_post_init(self, __context) -> None:
        """Materialize legacy auto_extract values before the next config save."""
        if "watch_files" not in self.model_fields_set and self.auto_extract:
            self.watch_files = True
            self.__pydantic_fields_set__.add("watch_files")
        if (
            "extract_from_conversations" not in self.model_fields_set
            and "auto_extract" in self.model_fields_set
        ):
            self.extract_from_conversations = self.auto_extract
            self.__pydantic_fields_set__.add("extract_from_conversations")

    def watch_files_enabled(self) -> bool:
        """Retain legacy file sync when old configs omit ``watch_files``."""
        if "watch_files" in self.model_fields_set:
            return bool(self.watch_files)
        return bool(self.auto_extract)


class SwarmConfig(BaseModel):
    """Configuration for Agent Swarm functionality."""

    enabled: bool = True
    max_concurrent_swarms: int = Field(3, ge=1)
    max_concurrent_agents: int = Field(5, ge=1)
    default_strategy: str = "parallel"
    default_aggregation: str = "synthesis"
    timeout_seconds: int = 300
    swarm_memory_limit: int = 50  # Max messages per swarm


class TimeoutConfig(BaseModel):
    """Timeout configuration for various operations."""

    shell_seconds: int = 30
    llm_seconds: int = 60
    http_seconds: int = 30
    # Longest an agent may work on one message before it is stopped
    # (2026-10-21: was a fixed 300 s in task_timer; jobs use their own timeout).
    task_seconds: int = Field(600, ge=60, le=7200)


class MemoryCleanupConfig(BaseModel):
    """Memory cleanup configuration."""

    auto_cleanup_days: int = 30
    auto_cleanup_enabled: bool = True  # Set to False to disable cleanup on init
    vacuum_threshold: int = 100  # Run VACUUM after this many deletions


class SecurityConfig(BaseModel):
    """Security configuration for command allowlists and GDPR."""

    allowed_commands: list[str] = [
        "ls",
        "dir",
        "cat",
        "type",
        "find",
        "grep",
        "findstr",
        "head",
        "tail",
        "wc",
        "sort",
        "uniq",
        "cut",
        "git",
        "echo",
        "pwd",
        # 2026-10-28: curl and wget are allowed again — the shell tool checks
        # every URL (public addresses only, no redirects/proxies/config files)
        # and every output path (workspace only). Interpreters (python, pip,
        # bash, node …) are never run, even when listed here.
        "curl",
        "wget",
    ]
    blocked_commands: list[str] = [
        "rm",
        "del",
        "erase",
        "format",
        "rd",
        "rmdir",
        "powershell",
        "cmd",
        "certutil",
        "bitsadmin",
        "icacls",
        "takeown",
        "reg",
        "schtasks",
        "net",
        "tasklist",
        "wmic",
        "msiexec",
        "control",
        "explorer",
        "shutdown",
        "restart",
    ]
    # 2026-12-03: run every agent as ROOT — full access to this computer.
    # Off by default. When on, the tools lose the workspace boundary: read_file
    # and write_file reach any path, shell runs any command (interpreters,
    # shells, rm, powershell …) in any folder, and local imports may read any
    # file. The timeout, the rate limit and the audit log stay. Only turn this
    # on for a machine you control: an agent can then change or delete anything
    # your user account can.
    agent_root_access: bool = False
    # CORS origins for the WebUI (default: local Vite dev server)
    cors_origins: list[str] = ["http://localhost:5173"]
    # Admin API key for protecting sensitive endpoints
    admin_api_key: SecretStr = SecretStr("")
    # GDPR compliance features (opt-in, default disabled)
    gdpr_enabled: bool = False


class SelfUpdateConfig(BaseModel):
    """Approval-gated self-update (v0.7.1) — see myclaw/selfupdate.py.

    Agents may *propose* changes to ZenSynora's code; nothing is installed
    until you approve it, and then only through the safe updater.
    """

    enabled: bool = True  # agents can read the code and file proposals
    auto_approve_low_risk: bool = False  # documentation-only changes install without asking
    run_tests: bool = False  # run the test suite on the new release before switching (needs pytest)


class MedicConfig(BaseModel):
    """Configuration for Medic Agent system health monitoring."""

    enabled: bool = False
    enable_hash_check: bool = True
    repo_url: str = "https://github.com/adrianx26/zensynora"  # used by recover_file
    scan_on_startup: bool = False
    max_loop_iterations: int = 100
    secondary_llm_provider: str = ""
    secondary_llm_model: str = ""
    backup_dir: str = ""  # Local backup directory
    virustotal_api_key: SecretStr = SecretStr("")  # VirusTotal API key
    self_update: SelfUpdateConfig = SelfUpdateConfig()  # v0.7.1
    # 2026-11-04: the default model explains new kinds of errors in the background (Doctor → Report).
    # Off by default; only writes explanations, changes nothing.
    auto_explain_errors: bool = False
    plan_jobs: bool = False
    job_plan_timeout_s: int = Field(60, ge=1, le=180)
    job_max_team: int = Field(4, ge=1)
    job_max_subtasks: int = Field(6, ge=1)


class NewTechConfig(BaseModel):
    """Configuration for New Tech Agent AI news monitoring."""

    enabled: bool = False
    interval_hours: int = 24
    share_consent: bool = False
    github_repo_for_share: str = ""
    max_news_items: int = 10
    github_token: SecretStr = SecretStr("")  # GitHub token for API auth
    github_repo_owner: str = ""
    github_repo_name: str = ""


class SemanticCacheConfig(BaseModel):
    """Configuration for semantic LLM response caching."""

    enabled: bool = True
    max_size: int = 256
    ttl: int = 3600
    similarity_threshold: float = 0.92


class WorkerPoolConfig(BaseModel):
    """Configuration for worker pool used by tool execution."""

    max_workers: int = 5
    task_timeout: int = 30
    queue_size: int = 100


class SandboxConfig(BaseModel):
    """Configuration for skill sandboxing."""

    enabled: bool = True
    max_memory_mb: int = 256
    max_time_seconds: int = 30
    allow_network: bool = False
    trusted_skills: list[str] = []
    # 2026-10-28: agent-made tools run in a separate process; they may connect
    # only to public addresses on these TCP ports (Landlock, Linux).
    tool_ports: list[int] = [80, 443]


class LogRotationConfig(BaseModel):
    """Configuration for audit/application log rotation."""

    max_size_mb: int = 10
    max_age_days: int = 7
    max_files: int = 10
    compress: bool = True


class SkillAdapterConfig(BaseModel):
    """Configuration for Skill Adapter external skill integration."""

    enabled: bool = True
    external_skill_sources: list[str] = ["agentskills.io"]
    allow_external_registration: bool = True


class DockerBackendConfig(BaseModel):
    container: str = "zensynora"
    image: str = "zensynora:latest"


class SSHBackendConfig(BaseModel):
    host: str = ""
    user: str = "root"
    port: int = 22
    key_path: str = ""
    password: SecretStr = SecretStr("")


class WSL2BackendConfig(BaseModel):
    distro: str = "Ubuntu"


class BackendConfig(BaseModel):
    """Configuration for terminal backends."""

    default_backend: str = "local"
    docker: DockerBackendConfig = DockerBackendConfig()
    ssh: SSHBackendConfig = SSHBackendConfig()
    wsl2: WSL2BackendConfig = WSL2BackendConfig()


class MCPServerConfig(BaseModel):
    command: str = ""
    args: list[str] = []
    env: dict = {}


class MCPConfig(BaseModel):
    enabled: bool = True
    expose_server: bool = False
    servers: dict[str, MCPServerConfig] = {}


class RoutingConfig(BaseModel):
    """Detailed settings for Intelligent Routing."""

    enabled: bool = False
    prefer_free_models: bool = True
    allowed_models: list[str] = []  # Empty means all registered
    allowed_providers: list[str] = []  # Empty means all registered
    auto_disable_on_single: bool = True


class IntelligenceConfig(BaseModel):
    """Configuration for AI intelligence features (Research, Routing, Benchmarking)."""

    research_enabled: bool = False
    research_interval_hours: int = 6
    research_idle_minutes: int = 15
    routing: RoutingConfig = RoutingConfig()
    intelligent_routing: bool = False  # Deprecated but kept for compatibility
    benchmarking_enabled: bool = False
    benchmark_interval_days: int = 7
    offline_mode: bool = True  # Auto-fallback to local LLM on connection failure


class BackupConfig(BaseModel):
    """Backups of settings, API keys and the knowledge base (v0.7.1)."""

    auto_enabled: bool = False  # periodic backups while the Web UI runs
    interval_hours: int = 24
    keep: int = 10  # automatic backups to keep (manual ones are never pruned)
    # What a backup contains. Settings + API keys are always included.
    include_knowledge: bool = True
    include_memory: bool = True  # conversations, chat channels
    include_jobs: bool = True  # jobs, self-made tools, skills, rules
    before_update: bool = True  # the updater always backs up; this adds a full app backup
    dir: str = ""  # empty = <install base>/backups or ~/.myclaw-backups


class RulesConfig(BaseModel):
    """Rules every agent follows (2026-10-27) — see myclaw/rules.py.

    The rules are files in ~/.myclaw/rules; agents can only propose changes,
    which you approve or reject (Web UI → Rules, ``zensynora rules``).
    """

    enabled: bool = True  # put the enabled rules in every agent's system prompt
    prompt_chars: int = 4000  # at most this many characters of rules per prompt (500-20000)
    max_pending_per_agent: int = 5  # proposals one agent may have waiting at once
    notify_telegram: bool = True  # tell allowed Telegram users about new proposals (bot in this process)


class LocalModelsConfig(BaseModel):
    """Local LLM files and servers (Settings → LLMs, 2026-12-03).

    One folder holds the model files that llama.cpp runs and that you upload or
    download from the page. Ollama keeps its own store (it manages the blobs);
    the page lists, pulls and deletes those through Ollama's API instead.
    """

    # Shared folder for model files. Empty = ~/.myclaw/models (survives updates).
    models_dir: str = ""
    # llama.cpp: the llama-server program and extra arguments it is started with.
    llamacpp_binary: str = ""
    llamacpp_profile: Literal["low", "balance", "high", "custom"] = "balance"
    llamacpp_extra_args: str = ""
    # The port llama-server listens on (the provider URL is built from it).
    llamacpp_port: int = Field(8080, ge=1, le=65535)
    # Ollama's own model store, when it is not the default (~/.ollama/models).
    # Only used to show where the space goes; Ollama manages the files.
    ollama_models_dir: str = ""
    # Start a local Ollama server and warm the selected default model on startup.
    ollama_auto_start: bool = True
    ollama_cpu_only: bool = True
    # Start llama-server automatically on startup with a model from models_dir.
    llamacpp_auto_start: bool = False
    llamacpp_auto_model: str = ""
    # Largest file the page accepts (MB) for an upload or a download.
    max_file_mb: int = Field(20_000, ge=1, le=500_000)


class StartupScript(BaseModel):
    """A custom script or command launched when ZenSynora starts."""

    name: str = ""
    command: str = ""
    enabled: bool = True


class StartupConfig(BaseModel):
    """Startup automation (Settings → Startup)."""

    scripts: List[StartupScript] = Field(default_factory=list)


class AppConfig(BaseModel):
    providers: ProvidersConfig = ProvidersConfig()
    local_models: LocalModelsConfig = LocalModelsConfig()
    startup: StartupConfig = StartupConfig()
    agents: AgentsConfig = AgentsConfig()
    channels: ChannelsConfig = ChannelsConfig()
    knowledge: KnowledgeConfig = KnowledgeConfig()
    swarm: SwarmConfig = SwarmConfig()
    timeouts: TimeoutConfig = TimeoutConfig()
    memory: MemoryCleanupConfig = MemoryCleanupConfig()
    security: SecurityConfig = SecurityConfig()
    medic: MedicConfig = MedicConfig()
    newtech: NewTechConfig = NewTechConfig()
    semantic_cache: SemanticCacheConfig = SemanticCacheConfig()
    worker_pool: WorkerPoolConfig = WorkerPoolConfig()
    sandbox: SandboxConfig = SandboxConfig()
    log_rotation: LogRotationConfig = LogRotationConfig()
    skill_adapter: SkillAdapterConfig = SkillAdapterConfig()
    backends: BackendConfig = BackendConfig()
    mcp: MCPConfig = MCPConfig()
    intelligence: IntelligenceConfig = IntelligenceConfig()
    backup: BackupConfig = BackupConfig()
    rules: RulesConfig = RulesConfig()  # 2026-10-27

    def get(self, key: str, default=None):
        """Dict-style .get() for backward compatibility."""
        return getattr(self, key, default) or default

    def __getitem__(self, key: str):
        try:
            return getattr(self, key)
        except AttributeError:
            raise KeyError(key)


# ── Validation ────────────────────────────────────────────────────────────────


_last_config_warnings: tuple = ()  # last warnings logged by _validate_config


def _validate_config(config: AppConfig) -> None:
    """Validate critical configuration and warn about missing required values.

    Checks:
      - At least one LLM provider is configured (local or API key)
      - Required credentials are present for enabled channels
      - Critical environment variables are set

    This function logs warnings but does not exit — the agent may still work
    with interactive configuration or delayed provider setup.
    """
    warnings = []

    # ── LLM Provider Check ──────────────────────────────────────────────────
    has_local = False
    has_api_key = False

    # Check Ollama / LM Studio / llama.cpp (local)
    if config.providers.ollama.base_url:
        has_local = True
    if hasattr(config.providers, "lmstudio") and config.providers.lmstudio.base_url:
        has_local = True
    if hasattr(config.providers, "llamacpp") and config.providers.llamacpp.base_url:
        has_local = True

    # Check cloud provider API keys
    for prov_name in ("ollama_cloud", "openai", "anthropic", "gemini", "groq", "openrouter",
                      "deepseek", "byteplus", "copilot", "github", "kilo", "opencode"):
        prov = getattr(config.providers, prov_name, None)
        if prov and prov.api_key and prov.api_key.get_secret_value():
            has_api_key = True
            break

    if not has_local and not has_api_key:
        warnings.append(
            "No LLM provider configured. Set at least one of:\n"
            "  - Ollama/LM Studio base_url (local)\n"
            "  - OPENAI_API_KEY, ANTHROPIC_API_KEY, GEMINI_API_KEY, GROQ_API_KEY, "
            "OPENROUTER_API_KEY, DEEPSEEK_API_KEY, or BYTEPLUS_API_KEY\n"
            "  Run `python cli.py onboard` for interactive setup."
        )

    # ── Telegram Check ──────────────────────────────────────────────────────
    if config.channels.telegram.enabled:
        if not config.channels.telegram.token.get_secret_value():
            warnings.append(
                "Telegram is enabled but no bot token is set.\n"
                "  Get one from @BotFather and paste it in Web UI → Settings → Channels "
                "(or set MYCLAW_TELEGRAM_TOKEN)."
            )
        if not config.channels.telegram.allowFrom:
            warnings.append(
                "Telegram is enabled but no user IDs are in allowFrom.\n"
                "  Add your user ID to channels.telegram.allowFrom in config.json"
            )

    # ── WhatsApp Check ──────────────────────────────────────────────────────
    if config.channels.whatsapp.enabled:
        missing = []
        if not config.channels.whatsapp.phone_number_id:
            missing.append("phone_number_id")
        if not config.channels.whatsapp.access_token.get_secret_value():
            missing.append("access_token")
        if not config.channels.whatsapp.verify_token.get_secret_value():
            missing.append("verify_token")
        if missing:
            warnings.append(
                f"WhatsApp is enabled but missing: {', '.join(missing)}.\n"
                "  See docs/dev/plans/whatsapp_implementation_plan.md for setup."
            )

    # ── Security: allowed_commands validation ───────────────────────────────
    dangerous_commands = {
        "rm",
        "del",
        "erase",
        "format",
        "rd",
        "rmdir",
        "powershell",
        "cmd",
        "python",
        "python3",
        "pip",
        "sh",
        "bash",
        "zsh",
        "nc",
        "netcat",
    }
    bad_allowed = [
        cmd for cmd in config.security.allowed_commands if cmd.lower() in dangerous_commands
    ]
    if bad_allowed:
        warnings.append(
            f"SECURITY: Dangerous commands in allowed_commands: {', '.join(bad_allowed)}.\n"
            f"  These can lead to remote code execution. Remove them immediately."
        )

    # ── Log all warnings ────────────────────────────────────────────────────
    # The config is re-read after every save (and by every agent created), so
    # the same warnings were logged hundreds of times a day (2026-10-18 log:
    # 232×). Log them once, as one entry, and again only when they change.
    global _last_config_warnings
    key = tuple(warnings)
    if key == _last_config_warnings:
        if warnings:
            logger.debug("Configuration warnings unchanged (%d)", len(warnings))
        return
    _last_config_warnings = key
    if warnings:
        body = "\n".join(f"  {i}. {w}" for i, w in enumerate(warnings, 1))
        logger.warning(
            "CONFIGURATION WARNINGS — ZenSynora may not work correctly:\n%s\n"
            "Fix them in the Web UI → Settings or run `zensynora onboard`.", body)


# ── Loaders ───────────────────────────────────────────────────────────────────


_DEFAULT_KNOWLEDGE_DIR = "~/.myclaw/knowledge"


def _apply_knowledge_dir(config: AppConfig) -> None:
    """Point the knowledge storage at ``knowledge.knowledge_dir``.

    2026-10-23 (KB phase 0): the setting was ignored everywhere. The default
    value resets to ``None`` (= ``~/.myclaw/knowledge`` of the current HOME), so
    tests that change HOME keep working. The index databases stay at
    ``~/.myclaw/knowledge_<base>.db``. Never makes loading the config fail.
    """
    try:
        value = str(getattr(getattr(config, "knowledge", None), "knowledge_dir", "") or "").strip()
        default = os.path.abspath(os.path.expanduser(_DEFAULT_KNOWLEDGE_DIR))
        target = os.path.abspath(os.path.expanduser(value)) if value else default
        from .knowledge.storage import set_knowledge_root

        set_knowledge_root(None if target == default else target)
    except Exception as e:  # a bad value must not stop ZenSynora from starting
        logger.warning("knowledge.knowledge_dir could not be applied (%s); using ~/.myclaw/knowledge", e)


def _apply_knowledge_quality(config: AppConfig) -> None:
    """Apply ``knowledge.detect_conflicts`` / ``hub_penalty`` / ``hub_degree``
    (2026-10-24, KB phase 2). Never makes loading the config fail."""
    try:
        kc = getattr(config, "knowledge", None)
        from .knowledge.quality import set_options

        set_options(detect_conflicts=getattr(kc, "detect_conflicts", True),
                    hub_penalty=getattr(kc, "hub_penalty", True),
                    hub_degree=getattr(kc, "hub_degree", 25))
    except Exception as e:
        logger.warning("knowledge quality settings could not be applied (%s); using defaults", e)


def _apply_knowledge_semantic(config: AppConfig) -> None:
    """Apply local semantic retrieval and the mandatory four-way recall settings."""
    try:
        kc = getattr(config, "knowledge", None)
        if kc is not None:
            kc.semantic_search = True
            kc.parallel_recall = True
        from .knowledge.semantic import set_options

        set_options(semantic_search=True,
                    embedding_model=getattr(kc, "embedding_model", None),
                    kb_enabled=getattr(kc, "enabled", True),
                    min_score=getattr(kc, "semantic_min_score", 0.0),
                    # 2026-11-11: fusion weights and chunking are settings
                    fusion=(getattr(kc, "fusion_fts_weight", 1.0), getattr(kc, "fusion_sem_weight", 0.6),
                            getattr(kc, "fusion_keep_fts", 2)),
                    chunking=(getattr(kc, "chunk_chars", 0), getattr(kc, "chunk_overlap", 150)))
        from .knowledge import decay as _decay

        _decay.set_options(half_life_days=getattr(kc, "decay_half_life_days", 0.0),
                           floor=getattr(kc, "decay_floor", 0.3),
                           categories=getattr(kc, "decay_categories", {}),
                           ai=getattr(kc, "decay_ai", False))
        from .knowledge import recall as _recall

        _recall.set_options(enabled=True,
                            timeout_seconds=getattr(kc, "recall_timeout_seconds", 1.5))
    except Exception as e:
        logger.warning("knowledge retrieval settings could not be applied (%s)", e)


def _apply_knowledge_distill(config: AppConfig) -> None:
    """Apply ``knowledge.distill`` / ``distill_every`` / ``distill_idle_minutes``
    (2026-10-24, KB phase 4). Never makes loading the config fail."""
    try:
        kc = getattr(config, "knowledge", None)
        from .knowledge.distill import set_options

        set_options(distill=getattr(kc, "distill", False),
                    distill_every=getattr(kc, "distill_every", 20),
                    idle_minutes=getattr(kc, "distill_idle_minutes", 10.0),
                    kb_enabled=getattr(kc, "enabled", True))
    except Exception as e:
        logger.warning("distillation settings could not be applied (%s); it stays off", e)


def _apply_knowledge_decision(config: AppConfig) -> None:
    try:
        from .knowledge.decision import set_options

        kc = config.knowledge
        set_options(mode=kc.decision_mode, provider=kc.decision_provider,
                    model=kc.decision_model, config=config)
    except Exception as e:
        logger.warning("knowledge decision settings could not be applied (%s)", e)


def _apply_doctor_ai(config: AppConfig) -> None:
    """Apply ``medic.auto_explain_errors`` (2026-11-04). Never makes loading the config fail."""
    try:
        from .doctor.ai import set_options

        set_options(auto_explain=getattr(getattr(config, "medic", None), "auto_explain_errors", False))
    except Exception as e:
        logger.warning("Doctor AI settings could not be applied (%s); auto-explain stays off", e)


def _apply_knowledge_evaluate(config: AppConfig) -> None:
    """Apply ``knowledge.evaluate_*`` (2026-11-03). Never makes loading the config fail."""
    try:
        kc = getattr(config, "knowledge", None)
        from .knowledge.evaluate import set_options

        set_options(idle=getattr(kc, "evaluate_idle", False) and getattr(kc, "enabled", True),
                    idle_minutes=getattr(kc, "evaluate_idle_minutes", 15.0),
                    mode=getattr(kc, "evaluate_mode", "rules"), batch=getattr(kc, "evaluate_batch", 10))
    except Exception as e:
        logger.warning("knowledge evaluation settings could not be applied (%s); it stays off", e)


def _apply_knowledge_watch(config: AppConfig) -> None:
    """Apply ``knowledge.watch_files`` (2026-10-25, KB phase 6): starts / stops the
    file watcher in the Web UI process. Never makes loading the config fail."""
    try:
        kc = getattr(config, "knowledge", None)
        from .knowledge.watch import set_options

        set_options(watch_files=kc.watch_files_enabled(),
                    kb_enabled=getattr(kc, "enabled", True))
    except Exception as e:
        logger.warning("file watcher settings could not be applied (%s); it stays off", e)


def _apply_knowledge_workloads(config: AppConfig) -> None:
    """Apply adaptive Knowledge Base admission and resource thresholds."""
    try:
        kc = config.knowledge
        from .knowledge.workloads import set_options

        set_options(
            adaptive=kc.adaptive_workloads,
            idle_seconds=kc.workload_idle_seconds,
            cpu_max_pct=kc.workload_cpu_max_pct,
            memory_min_gb=kc.workload_memory_min_gb,
            startup_delay_seconds=kc.workload_startup_delay_seconds,
        )
    except Exception as e:
        logger.warning("knowledge workload settings could not be applied (%s); using defaults", e)


def _apply_knowledge_usage(config: AppConfig) -> None:
    """Apply ``knowledge.usage_log`` / ``usage_retention_days`` / ``usage_max_rows``
    (2026-10-27). Never makes loading the config fail."""
    try:
        kc = getattr(config, "knowledge", None)
        from .knowledge.usage import set_options

        set_options(usage_log=getattr(kc, "usage_log", True),
                    kb_enabled=getattr(kc, "enabled", True),
                    retention_days=getattr(kc, "usage_retention_days", 90),
                    max_rows=getattr(kc, "usage_max_rows", 200_000))
    except Exception as e:
        logger.warning("knowledge usage log settings could not be applied (%s); using defaults", e)


def load_config(force_reload: bool = False) -> AppConfig:
    """Load and validate config. Exits with clear message on schema errors.

    Thread-safe: Uses a lock to prevent race conditions during config reload.
    """
    global _cached_config, _config_mtime

    with _config_lock:
        # 6.1: Start file watcher on first load
        _start_config_watcher()

        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        WORKSPACE.mkdir(parents=True, exist_ok=True)

        if not CONFIG_FILE.exists():
            return AppConfig()

        try:
            # Check if config file has been modified
            current_mtime = CONFIG_FILE.stat().st_mtime

            # Return cached config if not modified and not force reload
            if not force_reload and _cached_config is not None and current_mtime == _config_mtime:
                return _cached_config

            raw = load_encrypted_or_plain(CONFIG_FILE)
            # Apply environment variable overrides
            raw = _apply_env_overrides(raw)

            _cached_config = AppConfig(**raw)
            _config_mtime = current_mtime
            _apply_knowledge_dir(_cached_config)
            _apply_knowledge_quality(_cached_config)
            _apply_knowledge_semantic(_cached_config)
            _apply_knowledge_distill(_cached_config)
            _apply_knowledge_decision(_cached_config)
            _apply_knowledge_evaluate(_cached_config)
            _apply_doctor_ai(_cached_config)
            _apply_knowledge_watch(_cached_config)
            _apply_knowledge_workloads(_cached_config)
            _apply_knowledge_usage(_cached_config)

            # Validate critical configuration
            _validate_config(_cached_config)

            return _cached_config
        except json.JSONDecodeError as e:
            raise SystemExit(f"❌ Config error: {CONFIG_FILE} is not valid JSON — {e}")
        except ValidationError as e:
            raise SystemExit(f"❌ Config validation error:\n{e}")


def _reveal_secrets(raw: dict) -> dict:
    """Walk a plain dict and expose SecretStr values so they serialise correctly."""
    from pydantic import SecretStr

    out = {}
    for k, v in raw.items():
        if isinstance(v, dict):
            out[k] = _reveal_secrets(v)
        elif isinstance(v, SecretStr):
            out[k] = v.get_secret_value()
        else:
            out[k] = v
    return out


def save_config(config):
    """Save config dict or AppConfig to disk."""
    if isinstance(config, AppConfig):
        raw = config.model_dump()

        # Re-inject plaintext secrets that pydantic hides
        def _inject_secrets(raw_dict, model_obj):
            for field_name, field_val in raw_dict.items():
                obj_val = getattr(model_obj, field_name, None)
                if isinstance(field_val, dict) and obj_val is not None:
                    _inject_secrets(field_val, obj_val)
                elif isinstance(field_val, list) and isinstance(obj_val, list):
                    # v0.7.5: secrets inside list items (custom providers, provider keys)
                    for item_raw, item_obj in zip(field_val, obj_val):
                        if isinstance(item_raw, dict) and isinstance(item_obj, BaseModel):
                            _inject_secrets(item_raw, item_obj)
                elif isinstance(obj_val, SecretStr):
                    raw_dict[field_name] = obj_val.get_secret_value()

        _inject_secrets(raw, config)
    else:
        raw = config

    save_encrypted(CONFIG_FILE, raw)
