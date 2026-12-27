"""
LLM provider layer for MyClaw.

Supported providers
───────────────────
Local
  ollama      – Ollama  (http://localhost:11434)
  lmstudio    – LM Studio  (OpenAI-compat, http://localhost:1234/v1)
  llamacpp    – llama-server  (OpenAI-compat, http://localhost:8080/v1)
  nvpair      – NVIDIA PAIR, Personal AI Router (OpenAI-compat, http://127.0.0.1:11434/v1)
  freetoken   – FreeToken / FreeToken Desktop (OpenAI-compat, http://127.0.0.1:1919/v1)

Online
  openai      – OpenAI  (gpt-4o, gpt-4-turbo, …)
  anthropic   – Anthropic Claude  (claude-3-5-sonnet, …)
  gemini      – Google Gemini  (gemini-1.5-pro, …)
  groq        – Groq  (llama3-70b-8192, mixtral-8x7b-32768, …)
  openrouter  – OpenRouter  (any model via openrouter.ai)
  deepseek    – DeepSeek  (deepseek-chat, deepseek-reasoner)
  byteplus    – BytePlus ModelArk  (hosted DeepSeek models)

Select with  agents.defaults.provider  (or per named-agent  provider  field)
in ~/.myclaw/config.json.
"""

from __future__ import annotations

import json as _json
import logging
import asyncio
import time
import hashlib
import threading
from pathlib import Path
from abc import ABC, abstractmethod
from functools import wraps, lru_cache
from typing import List, Dict, Tuple, Optional, AsyncIterator, TypedDict
from collections import OrderedDict

from .config import DEFAULT_OLLAMA_MODEL


# ── Message envelope types ──────────────────────────────────────────────────────
#
# Until now, every helper that touched ``messages`` used `List[Dict]` —
# which is what the OpenAI and Anthropic SDKs hand us, but it told the
# type checker nothing. These TypedDicts give static analyzers (and
# readers) a single canonical reference for the shapes we actually
# expect on the wire. Runtime behavior is unchanged.

class ToolCallFunction(TypedDict, total=False):
    """Inner function block of an OpenAI-style tool call."""
    name: str
    # `arguments` may be a JSON string OR an already-parsed dict; we accept
    # both because providers vary. Callers that need parsing should call
    # ``json.loads`` defensively.
    arguments: Any
    # ``arguments_str`` is set by some legacy paths to preserve the raw
    # string after we've also normalized into ``arguments``.
    arguments_str: str


class ToolCall(TypedDict, total=False):
    """OpenAI-style tool call entry inside an assistant message."""
    id: str
    type: str  # "function"
    function: ToolCallFunction


class Message(TypedDict, total=False):
    """OpenAI-compatible chat message envelope.

    ``total=False`` because not every role uses every field — system and
    user messages typically have only ``role``+``content``, assistant
    messages may carry ``tool_calls``, tool messages carry
    ``tool_call_id``.
    """
    role: str           # "system" | "user" | "assistant" | "tool"
    content: str
    tool_calls: List[ToolCall]
    tool_call_id: str   # for role="tool" replies
    name: str           # legacy function name (function-calling v1)

import httpx

from .semantic_cache import get_semantic_cache, SemanticCache

# Lazy import of TOOL_SCHEMAS to avoid circular import risk
# tools.py imports from many modules, so we import at runtime
_TOOL_SCHEMAS_CACHE = None
_FILTERED_TOOL_SCHEMAS_CACHE: "OrderedDict[tuple, List[Dict]]" = OrderedDict()
_FILTERED_TOOL_SCHEMAS_LOCK = threading.Lock()
_FILTERED_TOOL_SCHEMAS_MAXSIZE = 64


def clear_tool_schema_cache() -> None:
    """Clear the cached filtered/fitted tool schema lists."""
    with _FILTERED_TOOL_SCHEMAS_LOCK:
        _FILTERED_TOOL_SCHEMAS_CACHE.clear()


def _get_tool_schemas() -> List[Dict]:
    """Lazy import TOOL_SCHEMAS and cache filtered/fitted variants by context."""
    global _TOOL_SCHEMAS_CACHE
    if _TOOL_SCHEMAS_CACHE is None:
        from .tools import TOOL_SCHEMAS, ensure_tool_schemas

        ensure_tool_schemas()
        _TOOL_SCHEMAS_CACHE = TOOL_SCHEMAS
    from .context_budget import TOOL_BUDGET, fit_tool_list  # 2026-11-08: shortened for a small context
    from .customize import HIDDEN_TOOLS, filter_schemas  # 2026-11-07: tools switched off by the profile

    schemas = _TOOL_SCHEMAS_CACHE
    cache_key = (id(schemas), len(schemas), frozenset(HIDDEN_TOOLS.get()), TOOL_BUDGET.get())
    with _FILTERED_TOOL_SCHEMAS_LOCK:
        cached = _FILTERED_TOOL_SCHEMAS_CACHE.get(cache_key)
        if cached is not None:
            _FILTERED_TOOL_SCHEMAS_CACHE.move_to_end(cache_key)
            return list(cached)

    fitted = fit_tool_list(filter_schemas(schemas))

    with _FILTERED_TOOL_SCHEMAS_LOCK:
        if len(_FILTERED_TOOL_SCHEMAS_CACHE) >= _FILTERED_TOOL_SCHEMAS_MAXSIZE:
            _FILTERED_TOOL_SCHEMAS_CACHE.popitem(last=False)
        _FILTERED_TOOL_SCHEMAS_CACHE[cache_key] = fitted
    return list(fitted)


# ── Configuration Constants ──────────────────────────────────────────────────────
DEFAULT_MAX_RETRIES = 3
DEFAULT_BACKOFF_BASE = 1.0
DEFAULT_BACKOFF_MAX = 30.0
DEFAULT_BACKOFF_EXPONENTIAL = 2.0


# ── LRU Cache with TTL Decorator ─────────────────────────────────────────────────

from dataclasses import dataclass, field
from typing import Any, Callable
import functools


@dataclass
class _CacheInfo:
    """Cache statistics similar to functools.lru_cache."""

    hits: int = 0
    misses: int = 0
    maxsize: int = 128
    currsize: int = 0
    ttl: int = 300


class _CacheEntry:
    """A single cache entry with value and expiration time."""

    __slots__ = ["value", "expires_at"]

    def __init__(self, value: Any, expires_at: float):
        self.value = value
        self.expires_at = expires_at


class LRUCacheWithTTL:
    """Thread-safe LRU cache with TTL support.

    Improvements over basic implementation:
    - Actual thread-safety using RLock
    - Faster key generation (no MD5 overhead)
    - Cache statistics via cache_info()
    - Efficient entry storage using __slots__
    - Automatic cleanup of expired entries during access
    """

    def __init__(self, maxsize: int = 128, ttl: int = 300):
        self.maxsize = maxsize
        self.ttl = ttl
        self._cache: OrderedDict = OrderedDict()
        self._lock = threading.RLock()
        self._info = _CacheInfo(maxsize=maxsize, ttl=ttl)

    def _make_key(self, *args, **kwargs) -> int:
        """Create a fast hashable cache key from arguments.

        Uses hash() for speed instead of MD5. Handles unhashable types
        by converting to a hashable representation.
        """
        # Fast path for common cases
        if not kwargs:
            try:
                return hash(args)
            except TypeError:
                pass

        # Build a hashable key
        # PERF FIX (2026-04-23): Include ALL args in the cache key.
        # Previously skipped args[0] assuming it was 'self', causing cache
        # collisions when the same method was called with different first args
        # on the same instance, or when used on free functions.
        key_parts = []
        for arg in args:
            try:
                key_parts.append(hash(arg))
            except TypeError:
                # For unhashable types, use the string representation hash
                key_parts.append(hash(str(arg)))

        if kwargs:
            for k in sorted(kwargs.keys()):
                v = kwargs[k]
                try:
                    key_parts.append((k, hash(v)))
                except TypeError:
                    key_parts.append((k, hash(str(v))))

        return hash(tuple(key_parts))

    def _cleanup_expired(self):
        """Remove expired entries efficiently."""
        now = time.time()
        expired_keys = [k for k, entry in self._cache.items() if now > entry.expires_at]
        for k in expired_keys:
            del self._cache[k]

    def get(self, key: int) -> Any:
        """Get value from cache if exists and not expired."""
        with self._lock:
            if key not in self._cache:
                return None

            entry = self._cache[key]
            if time.time() > entry.expires_at:
                # Expired - remove it
                del self._cache[key]
                self._info.currsize = len(self._cache)
                return None

            # Move to end (most recently used)
            self._cache.move_to_end(key)
            self._info.hits += 1
            return entry.value

    def set(self, key: int, value: Any):
        """Set value in cache with TTL."""
        with self._lock:
            now = time.time()

            if key in self._cache:
                # Update existing entry
                self._cache[key] = _CacheEntry(value, now + self.ttl)
                self._cache.move_to_end(key)
            else:
                # Check if we need to evict
                if len(self._cache) >= self.maxsize:
                    # First, try to clean up expired entries
                    self._cleanup_expired()

                    # If still at capacity, evict oldest
                    if len(self._cache) >= self.maxsize:
                        oldest_key = next(iter(self._cache))
                        del self._cache[oldest_key]

                self._cache[key] = _CacheEntry(value, now + self.ttl)

            self._info.currsize = len(self._cache)

    def clear(self):
        """Clear all cache entries."""
        with self._lock:
            self._cache.clear()
            self._info.currsize = 0

    def cache_info(self) -> _CacheInfo:
        """Return cache statistics."""
        with self._lock:
            self._info.currsize = len(self._cache)
            return self._info


def lru_cache_with_ttl(maxsize: int = 128, ttl: int = 300):
    """Decorator that adds LRU caching with TTL to an async function.

    Args:
        maxsize: Maximum number of entries to cache (default 128)
        ttl: Time-to-live in seconds (default 300 = 5 minutes)
    """

    def decorator(func):
        cache = LRUCacheWithTTL(maxsize=maxsize, ttl=ttl)

        @wraps(func)
        async def wrapper(*args, **kwargs):
            # Generate cache key from messages and model
            cache_key = cache._make_key(*args, **kwargs)

            # Try to get from cache
            cached_value = cache.get(cache_key)
            if cached_value is not None:
                return cached_value

            # Call the original function
            result = await func(*args, **kwargs)

            # Store in cache
            cache.set(cache_key, result)
            return result

        # Expose cache management methods on the wrapper
        def clear_cache():
            """Clear all cache entries."""
            cache.clear()

        def cache_info() -> _CacheInfo:
            """Return cache statistics (hits, misses, maxsize, currsize, ttl)."""
            return cache.cache_info()

        wrapper.clear_cache = clear_cache
        wrapper.cache_info = cache_info
        return wrapper

    return decorator


# Global cache instance for provider chat methods
_provider_chat_cache = LRUCacheWithTTL(maxsize=128, ttl=300)

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT = 60  # seconds

_semantic_cache_cfg = {
    "enabled": True,
    "max_size": 256,
    "ttl": 3600,
    "similarity_threshold": 0.92,
}


def _configure_semantic_cache(config) -> None:
    cfg = getattr(config, "semantic_cache", None)
    if cfg is None:
        return
    _semantic_cache_cfg["enabled"] = bool(getattr(cfg, "enabled", True))
    _semantic_cache_cfg["max_size"] = int(getattr(cfg, "max_size", 256))
    _semantic_cache_cfg["ttl"] = int(getattr(cfg, "ttl", 3600))
    _semantic_cache_cfg["similarity_threshold"] = float(getattr(cfg, "similarity_threshold", 0.92))


def _get_configured_semantic_cache() -> Optional[SemanticCache]:
    if not _semantic_cache_cfg["enabled"]:
        return None
    return get_semantic_cache(
        max_size=_semantic_cache_cfg["max_size"],
        ttl=_semantic_cache_cfg["ttl"],
        similarity_threshold=_semantic_cache_cfg["similarity_threshold"],
    )


# ── HTTP Connection Pool ───────────────────────────────────────────────────────────


class HTTPClientPool:
    """Shared HTTP client with connection pooling.

    SECURITY / STABILITY FIX (2026-04-23):
        - Stores clients per-event-loop instead of a global singleton.
        - Prevents crashes when the event loop changes (tests, reloads).
    """

    _clients: dict[int, httpx.AsyncClient] = {}
    _timeout: int = DEFAULT_TIMEOUT

    @classmethod
    def get_client(cls, timeout: int = None) -> httpx.AsyncClient:
        """Get or create the shared async client with connection pooling."""
        if timeout is not None:
            cls._timeout = timeout

        loop = asyncio.get_running_loop()
        client = cls._clients.get(id(loop))

        if client is None or client.is_closed:
            client = httpx.AsyncClient(
                timeout=httpx.Timeout(cls._timeout),
                limits=httpx.Limits(
                    max_keepalive_connections=20, max_connections=100, keepalive_expiry=30.0
                ),
                http2=True,  # Enable HTTP/2 for better multiplexing
            )
            cls._clients[id(loop)] = client

        return client

    @classmethod
    async def close(cls):
        """Close all shared clients."""
        for client in list(cls._clients.values()):
            if not client.is_closed:
                await client.aclose()
        cls._clients.clear()


# ── Retry Logic with Exponential Backoff ─────────────────────────────────────────


def retry_with_backoff(
    max_retries: int = DEFAULT_MAX_RETRIES,
    base_delay: float = DEFAULT_BACKOFF_BASE,
    max_delay: float = DEFAULT_BACKOFF_MAX,
    exponential_base: float = DEFAULT_BACKOFF_EXPONENTIAL,
    retriable_exceptions: tuple = (
        httpx.TimeoutException,
        httpx.ConnectError,
        httpx.HTTPStatusError,
    ),
):
    """Decorator for retrying async functions with exponential backoff."""

    def decorator(func):
        @wraps(func)
        async def wrapper(*args, **kwargs):
            last_exception = None
            for attempt in range(max_retries + 1):
                try:
                    return await func(*args, **kwargs)
                except retriable_exceptions as e:
                    last_exception = e
                    if attempt < max_retries:
                        delay = min(base_delay * (exponential_base**attempt), max_delay)
                        logger.warning(
                            f"Attempt {attempt + 1}/{max_retries + 1} failed: {e}. "
                            f"Retrying in {delay:.1f}s..."
                        )
                        await asyncio.sleep(delay)
                    else:
                        logger.error(f"All {max_retries + 1} attempts failed")
            raise last_exception

        return wrapper

    return decorator


# ── Helpers ────────────────────────────────────────────────────────────────────


def _openai_tool_calls_to_dict(tool_calls) -> Optional[List[Dict]]:
    """Convert openai SDK ToolCall objects to the dict format agent.py expects."""
    if not tool_calls:
        return None
    result = []
    for tc in tool_calls:
        args = tc.function.arguments
        if isinstance(args, str):
            try:
                args_dict = _json.loads(args)
            except Exception:
                args_dict = {}
        else:
            args_dict = args
        result.append(
            {
                "id": tc.id,
                "type": getattr(tc, "type", "function"),
                "function": {
                    "name": tc.function.name,
                    "arguments": args_dict,
                    "arguments_str": args if isinstance(args, str) else _json.dumps(args),
                },
            }
        )
    return result or None


def _sanitize_messages_for_openai(messages: List[Message]) -> List[Message]:
    """Sanitize messages to ensure OpenAI API compatibility.

    Specifically handles orphaned 'tool' messages that don't follow an assistant
    message with 'tool_calls' by converting them to 'user' messages.
    Multiple consecutive tool messages following an assistant with tool_calls are preserved.
    """
    sanitized = []
    in_tool_block = False  # True after we see an assistant with tool_calls

    for msg in messages:
        role = msg.get("role")

        if role == "assistant" and msg.get("tool_calls"):
            in_tool_block = True
            sanitized.append(msg)
        elif role == "tool":
            if in_tool_block:
                sanitized.append(msg)
            else:
                sanitized.append(
                    {"role": "user", "content": f"[tool result] {msg.get('content', '')}"}
                )
        else:
            in_tool_block = False
            sanitized.append(msg)

    return sanitized


def _ensure_tool_messages(messages: List[Message]) -> List[Message]:
    """Ensure every assistant message with tool_calls is followed by matching tool messages.

    If an assistant message with tool_calls is not followed by tool messages responding
    to each tool_call_id, append dummy tool messages to satisfy OpenAI's API requirements.
    """
    result = []
    pending_tool_calls = None

    for msg in messages:
        if msg.get("role") == "assistant" and msg.get("tool_calls"):
            # If there were pending tool calls from a previous assistant, add dummy responses
            if pending_tool_calls:
                for tc in pending_tool_calls:
                    result.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc.get("id", "call_default"),
                            "content": "[No tool response available from history]",
                        }
                    )
            pending_tool_calls = msg.get("tool_calls", [])
            result.append(msg)
        elif msg.get("role") == "tool" and pending_tool_calls:
            # Track which tool calls have been responded to
            tool_call_id = msg.get("tool_call_id")
            pending_tool_calls = [tc for tc in pending_tool_calls if tc.get("id") != tool_call_id]
            result.append(msg)
        else:
            # If there were pending tool calls, add dummy responses before non-tool messages
            if pending_tool_calls:
                for tc in pending_tool_calls:
                    result.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc.get("id", "call_default"),
                            "content": "[No tool response available from history]",
                        }
                    )
                pending_tool_calls = None
            result.append(msg)

    # Handle any remaining pending tool calls at the end
    if pending_tool_calls:
        for tc in pending_tool_calls:
            result.append(
                {
                    "role": "tool",
                    "tool_call_id": tc.get("id", "call_default"),
                    "content": "[No tool response available from history]",
                }
            )

    return result


def _fill_empty_content(messages: List[Message]) -> List[Message]:
    """No message may have empty content (v0.7.3).

    Several providers reject a request when any message has empty content —
    Cohere via OpenRouter answers "invalid message provided at index N: must
    have non-empty content". ZenSynora produced such messages: the assistant
    turn that carries tool calls (content ""), empty replies kept in the
    conversation history, and the recovery prompt. This broke every follow-up
    after a tool call with those models. Now:

    * assistant + tool_calls, no text → a short note naming the tools;
    * assistant / user / system with no text and no tool calls → dropped;
    * tool result with no text → "(no output)".
    """
    out: List[Message] = []
    for msg in messages:
        content = msg.get("content")
        empty = content is None or (isinstance(content, str) and not content.strip())
        if not empty:
            out.append(msg)
            continue
        role = msg.get("role")
        if role == "assistant" and msg.get("tool_calls"):
            names = ", ".join(
                (tc.get("function") or {}).get("name", "?") for tc in msg["tool_calls"]
            )
            out.append({**msg, "content": f"(calling {names})"})
        elif role == "tool":
            out.append({**msg, "content": "(no output)"})
        # empty assistant / user / system messages carry nothing: drop them
    return out


# ── Abstract Base ──────────────────────────────────────────────────────────────


class BaseLLMProvider(ABC):
    """All providers implement this interface."""

    @abstractmethod
    async def chat(
        self,
        messages: List[Dict],
        model: str,
        stream: bool = False,
    ) -> Tuple[str, Optional[List[Dict]]]:
        """Send messages to the LLM.

        Args:
            messages: List of message dicts with 'role' and 'content' keys.
            model: Model identifier string.
            stream: If True, return an async iterator yielding content chunks.

        Returns:
            If stream=False: (response_text, tool_calls) - tool_calls is None when no tools were invoked.
            If stream=True: (async_iterator, None) - iterator yields content chunks for streaming.
        """

    async def stream_chat(
        self,
        messages: List[Dict],
        model: str,
    ) -> AsyncIterator[str]:
        """Stream chat response as an async iterator.

        Default implementation falls back to non-streaming and yields chunks.
        Override this in subclasses for true streaming support.
        """
        response, _ = await self.chat(messages, model, stream=False)
        # Yield in small chunks to simulate streaming
        for i in range(0, len(response), 4):
            yield response[i : i + 4]
            await asyncio.sleep(0.01)


# ── Local Providers ────────────────────────────────────────────────────────────


class OllamaProvider(BaseLLMProvider):
    """Ollama native API (http://localhost:11434 or Ollama Cloud)."""

    NAME = "ollama"
    DEFAULT_URL = "http://localhost:11434"
    REQUIRE_KEY = False

    def __init__(self, config, timeout: int = DEFAULT_TIMEOUT):
        self.api_key = ""
        self.keep_alive = ""
        self.temperature: Optional[float] = None
        self.max_tokens: int = 0
        try:
            cfg = getattr(config.providers, self.NAME)
            self.base_url = (getattr(cfg, "base_url", "") or self.DEFAULT_URL).rstrip("/")
            if hasattr(cfg, "api_key") and cfg.api_key:
                self.api_key = cfg.api_key.get_secret_value()
            self.keep_alive = str(getattr(cfg, "keep_alive", "") or "").strip()
            self.temperature = getattr(cfg, "temperature", None)
            self.max_tokens = int(getattr(cfg, "max_tokens", 0) or 0)
            cfg_timeout = int(getattr(cfg, "timeout_seconds", 0) or 0)
            if cfg_timeout > 0:
                timeout = cfg_timeout
        except Exception:
            self.base_url = self.DEFAULT_URL
        if self.REQUIRE_KEY and not self.api_key:
            raise ValueError(f"{self.NAME}.api_key is not set in config.")
        self.timeout = timeout

    @retry_with_backoff(max_retries=3, base_delay=1.0)
    async def chat(self, messages, model=DEFAULT_OLLAMA_MODEL, stream: bool = False):
        # Check semantic cache first (skip for streaming)
        if not stream:
            cache = _get_configured_semantic_cache()
            if cache is not None:
                cached = cache.get(messages, model)
                if cached:
                    logger.debug(f"Semantic cache hit for {model}")
                    return cached

        payload: Dict[str, Any] = {
            "model": model,
            "messages": messages,
            "stream": stream,
            "tools": _get_tool_schemas(),
        }
        if self.keep_alive:
            payload["keep_alive"] = self.keep_alive
        options: Dict[str, Any] = {}
        from .context_budget import CONTEXT_LENGTH

        # the agent's context length, or this provider's if smaller (set per call in Agent._fitted)
        if CONTEXT_LENGTH.get() > 0:
            options["num_ctx"] = CONTEXT_LENGTH.get()
        if self.temperature is not None:
            options["temperature"] = float(self.temperature)
        if self.max_tokens > 0:
            options["num_predict"] = int(self.max_tokens)
        if options:
            payload["options"] = options
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        try:
            # Use pooled client instead of creating new one
            client = HTTPClientPool.get_client(self.timeout)

            if stream:
                # Streaming response with tool call collection
                tool_calls_collector: List[Dict] = []

                async def generate():
                    _final_msg = None
                    async with client.stream(
                        "POST", f"{self.base_url}/api/chat", json=payload, headers=headers
                    ) as r:
                        r.raise_for_status()
                        async for line in r.aiter_lines():
                            if line.strip():
                                try:
                                    data = _json.loads(line)
                                    if "message" in data:
                                        msg = data["message"]
                                        if "content" in msg and msg["content"]:
                                            yield msg["content"]
                                        # Ollama may include tool_calls in the final message
                                        if "tool_calls" in msg:
                                            _final_msg = msg
                                except _json.JSONDecodeError:
                                    continue
                    # Populate collector from final message if tool_calls were present
                    if _final_msg and _final_msg.get("tool_calls"):
                        for tc in _final_msg["tool_calls"]:
                            tool_calls_collector.append(
                                {
                                    "id": tc.get("id", f"call_{len(tool_calls_collector)}"),
                                    "type": "function",
                                    "function": {
                                        "name": tc["function"]["name"],
                                        "arguments": tc["function"].get("arguments", {}),
                                        "arguments_str": _json.dumps(
                                            tc["function"].get("arguments", {})
                                        ),
                                    },
                                }
                            )

                return generate(), tool_calls_collector

            r = await client.post(
                f"{self.base_url}/api/chat",
                json=payload,
                headers=headers,
            )
            r.raise_for_status()
            msg = r.json()["message"]
            tool_calls = msg.get("tool_calls") or None
            result = (msg.get("content", ""), tool_calls)

            # Record metrics. Failures here must never break a successful LLM
            # response, but they should be visible in logs (a silent metrics
            # outage means our dashboards lie).
            try:
                from .metrics import get_metrics

                get_metrics().record_llm_request(provider="ollama", model=model, status="success")
            except Exception as metrics_err:
                logger.warning("Metrics recording failed (ollama)", exc_info=metrics_err)

            # Cache the response
            cache = _get_configured_semantic_cache()
            if cache is not None:
                cache.set(messages, model, result[0], result[1])

            return result
        except httpx.TimeoutException:
            raise TimeoutError(f"Ollama request timed out after {self.timeout}s")
        except httpx.ConnectError as e:
            raise ConnectionError(f"Could not connect to Ollama at {self.base_url}") from e
        except httpx.HTTPStatusError as e:
            raise RuntimeError(f"Ollama HTTP error: {e}") from e

    async def stream_chat(
        self, messages: List[Dict], model: str = DEFAULT_OLLAMA_MODEL
    ) -> AsyncIterator[str]:
        """Stream chat response from Ollama."""
        # chat(stream=True) returns (async_generator, tool_calls_collector); unpack
        # the generator and iterate it. Iterating the tuple itself silently yields
        # the generator object and an empty list, breaking streaming entirely.
        iterator, _ = await self.chat(messages, model, stream=True)
        async for chunk in iterator:
            yield chunk


class OllamaCloudProvider(OllamaProvider):
    """Ollama Cloud (https://ollama.com) using an Ollama API key."""

    NAME = "ollama_cloud"
    DEFAULT_URL = "https://ollama.com"
    REQUIRE_KEY = True


class OpenAICompatProvider(BaseLLMProvider):
    """
    Generic OpenAI-compatible provider.

    Works for: LM Studio, llama.cpp server, Groq, OpenRouter — all expose
    the same /chat/completions endpoint with OpenAI request/response schema.
    """

    def __init__(
        self,
        api_key: str,
        base_url: str,
        timeout: int = DEFAULT_TIMEOUT,
        extra_headers: Optional[Dict[str, str]] = None,
        temperature: Optional[float] = None,
        max_tokens: int = 0,
        provider_name: str = "openai_compat",
    ):
        try:
            from openai import AsyncOpenAI
        except ImportError:
            raise ImportError(
                "The 'openai' package is required for this provider.\n"
                "Install it with:  pip install openai"
            )
        # SECURITY / PERF FIX (2026-04-23): Use AsyncOpenAI instead of sync OpenAI.
        # The sync client blocks the event loop, freezing all concurrent requests.
        self.client = AsyncOpenAI(
            api_key=api_key or "no-key",
            base_url=base_url,
            timeout=timeout,
            default_headers=extra_headers or {},
        )
        self.temperature = temperature
        self.max_tokens = int(max_tokens or 0)
        self.provider_name = provider_name

    # None = unknown, False = the server rejected tool definitions once
    # (e.g. llama-server started without --jinja); then we stop sending them.
    _tools_supported: Optional[bool] = None

    @staticmethod
    def _is_tools_rejection(err: Exception) -> bool:
        """True only when the server says it cannot handle tool definitions.

        Fixed 2026-10-14 (v0.7.3): any 400 whose text contained "tool" counted,
        e.g. "invalid message … must have non-empty content" from a request
        that merely *contained* tool messages — tools were then switched off
        for that provider until restart, so agents silently lost their tools.
        """
        status = getattr(err, "status_code", None)
        if status not in (400, 422, 500, 501):
            return False
        text = str(err).lower()
        if any(k in text for k in ("invalid message", "non-empty content", "rate limit", "rate-limited",
                                   "context length", "maximum context", "too many tokens")):
            return False
        return any(k in text for k in (
            "jinja", "tools are not supported", "does not support tools", "tool use is not supported",
            "tool calling is not supported", "function calling is not supported", "tools not supported",
            "unsupported parameter: 'tools'", "unrecognized request argument supplied: tools",
            "unknown field \"tools\"", "'tools' is not supported", "tool_choice",
        ))

    async def _create_completion(self, **kwargs):
        """chat.completions.create() that retries once without `tools` when
        the server cannot handle them (llama.cpp without --jinja, some LM
        Studio models), so plain chat still works."""
        if getattr(self, "temperature", None) is not None and "temperature" not in kwargs:
            kwargs["temperature"] = float(self.temperature)
        if getattr(self, "max_tokens", 0) > 0 and "max_tokens" not in kwargs:
            kwargs["max_tokens"] = int(self.max_tokens)
        if self._tools_supported is not False:
            try:
                return await self.client.chat.completions.create(tools=_get_tool_schemas(), **kwargs)
            except Exception as e:
                if not self._is_tools_rejection(e):
                    raise
                logger.warning(
                    "Server rejected tool definitions (%s); continuing without tools. "
                    "For llama.cpp start llama-server with --jinja to enable tools.",
                    str(e)[:200],
                )
                self._tools_supported = False
        return await self.client.chat.completions.create(**kwargs)

    @retry_with_backoff(max_retries=3, base_delay=1.0)
    async def chat(self, messages, model="gpt-4o-mini", stream: bool = False):
        # Sanitize messages to ensure OpenAI API compatibility
        messages = _sanitize_messages_for_openai(messages)
        messages = _ensure_tool_messages(messages)
        messages = _fill_empty_content(messages)  # v0.7.3

        # Check semantic cache first (skip for streaming)
        if not stream:
            cache = _get_configured_semantic_cache()
            if cache is not None:
                cached = cache.get(messages, model)
                if cached:
                    logger.debug(f"Semantic cache hit for {model}")
                    return cached

        if stream:
            # Streaming response with tool call collection
            tool_calls_collector: List[Dict] = []

            async def generate():
                # Buffer for incremental tool call assembly (OpenAI streams tool_calls in deltas)
                _tc_buffer: Dict[int, Dict] = {}
                response = await self._create_completion(
                    model=model,
                    messages=messages,
                    stream=True,
                )
                async for chunk in response:
                    # v0.7.1: OpenRouter and some gateways report problems
                    # (rate limit, model overloaded, context too long) as an
                    # "error" object inside the stream instead of an HTTP
                    # error. Raise it, so the user sees the real reason (and
                    # rotation can try the next model) instead of an empty reply.
                    extra = getattr(chunk, "model_extra", None) or {}
                    err = extra.get("error")
                    if err:
                        msg = err.get("message") if isinstance(err, dict) else str(err)
                        raise RuntimeError(f"{model}: {msg or 'error from the model server'}")
                    if chunk.choices and len(chunk.choices) > 0:
                        delta = chunk.choices[0].delta
                        if delta and delta.content:
                            yield delta.content
                        # Capture tool call deltas
                        if delta and delta.tool_calls:
                            for tc in delta.tool_calls:
                                idx = tc.index
                                if idx not in _tc_buffer:
                                    _tc_buffer[idx] = {"id": "", "name": "", "arguments": ""}
                                if tc.id:
                                    _tc_buffer[idx]["id"] = tc.id
                                if tc.function and tc.function.name:
                                    _tc_buffer[idx]["name"] = tc.function.name
                                if tc.function and tc.function.arguments:
                                    _tc_buffer[idx]["arguments"] += tc.function.arguments
                # Assemble completed tool calls into collector
                for idx in sorted(_tc_buffer.keys()):
                    tc = _tc_buffer[idx]
                    if tc["name"]:
                        try:
                            args = _json.loads(tc["arguments"]) if tc["arguments"] else {}
                        except _json.JSONDecodeError:
                            args = {}
                        tool_calls_collector.append(
                            {
                                "id": tc["id"] or f"call_{idx}",
                                "type": "function",
                                "function": {
                                    "name": tc["name"],
                                    "arguments": args,
                                    "arguments_str": tc["arguments"],
                                },
                            }
                        )

            return generate(), tool_calls_collector

        response = await self._create_completion(
            model=model,
            messages=messages,
        )
        err = (getattr(response, "model_extra", None) or {}).get("error")  # see the streaming note above
        if err or not getattr(response, "choices", None):
            detail = err.get("message") if isinstance(err, dict) else (str(err) if err else "no choices in the reply")
            raise RuntimeError(f"{model}: {detail}")
        msg = response.choices[0].message
        tool_calls = _openai_tool_calls_to_dict(msg.tool_calls)
        result = (msg.content or "", tool_calls)

        # Record metrics (token usage if available)
        try:
            from .metrics import get_metrics

            metrics = get_metrics()
            usage = getattr(response, "usage", None)
            pt = getattr(usage, "prompt_tokens", 0) if usage else 0
            ct = getattr(usage, "completion_tokens", 0) if usage else 0
            metrics.record_llm_request(
                provider=self.provider_name,
                model=model,
                prompt_tokens=pt,
                completion_tokens=ct,
                status="success",
            )
            # Record cost
            try:
                from .cost_tracker import record_usage

                record_usage(self.provider_name, model, pt, ct)
            except Exception as cost_err:
                logger.warning("Cost tracking failed (%s)", self.provider_name, exc_info=cost_err)
        except Exception as metrics_err:
            logger.warning("Metrics recording failed (%s)", self.provider_name, exc_info=metrics_err)

        # Cache the response
        cache = _get_configured_semantic_cache()
        if cache is not None:
            cache.set(messages, model, result[0], result[1])

        return result

    async def stream_chat(
        self, messages: List[Dict], model: str = "gpt-4o-mini"
    ) -> AsyncIterator[str]:
        """Stream chat response from OpenAI-compatible providers."""
        # chat(stream=True) returns (async_generator, tool_calls_collector); unpack
        # the generator and iterate it. Iterating the tuple itself silently yields
        # the generator object and an empty list, breaking streaming entirely.
        iterator, _ = await self.chat(messages, model, stream=True)
        async for chunk in iterator:
            yield chunk


def _with_v1(url: str) -> str:
    """LM Studio / llama.cpp serve the OpenAI API under /v1 (v0.7.3).

    A URL without a path (``http://host:1234``) made every request fail with
    "Unexpected endpoint or method (POST /chat/completions)". When the URL
    has no path, /v1 is added; any explicit path is kept as it is.
    """
    from urllib.parse import urlparse

    url = (url or "").rstrip("/")
    try:
        if url and urlparse(url).path in ("", "/"):
            return url + "/v1"
    except ValueError:
        pass
    return url


def normalize_provider_base_url(name: str, url: str) -> str:
    """Apply the same built-in URL rules to saved and unsaved provider settings."""
    if name in ("lmstudio", "llamacpp", "nvpair", "freetoken", "bionic", "compatible"):
        return _with_v1(url)
    return url.rstrip("/")


class LMStudioProvider(OpenAICompatProvider):
    """LM Studio local server (OpenAI-compat, default http://localhost:1234/v1)."""

    def __init__(self, config, timeout: int = DEFAULT_TIMEOUT):
        try:
            cfg = config.providers.lmstudio
            base_url = _with_v1(cfg.base_url)
            api_key = cfg.api_key.get_secret_value()
        except Exception:
            base_url = "http://localhost:1234/v1"
            api_key = "lm-studio"
        super().__init__(api_key=api_key, base_url=base_url, timeout=timeout)


class _LocalOpenAIProvider(OpenAICompatProvider):
    """A built-in local OpenAI-compatible server configured under providers.<NAME>."""

    NAME = ""
    DEFAULT_URL = ""

    def __init__(self, config, timeout: int = DEFAULT_TIMEOUT):
        try:
            cfg = getattr(config.providers, self.NAME)
            base_url = _with_v1(cfg.base_url)
            api_key = cfg.api_key.get_secret_value() or "no-key"
        except Exception:
            base_url, api_key = self.DEFAULT_URL, "no-key"
        super().__init__(api_key=api_key, base_url=base_url, timeout=timeout)


class NVPairProvider(_LocalOpenAIProvider):
    """NVIDIA PAIR — Personal AI Router (2026-11-08): routes to a free GPU at home."""

    NAME, DEFAULT_URL = "nvpair", "http://127.0.0.1:11434/v1"


class FreeTokenProvider(_LocalOpenAIProvider):
    """FreeToken / FreeToken Desktop by FlashML (2026-11-08)."""

    NAME, DEFAULT_URL = "freetoken", "http://127.0.0.1:1919/v1"


class BionicProvider(_LocalOpenAIProvider):
    """Bionic / BionicGPT local OpenAI-compatible server."""

    NAME, DEFAULT_URL = "bionic", "http://127.0.0.1:8080/v1"


class LlamaCppProvider(OpenAICompatProvider):
    """llama-server (llama.cpp) — OpenAI-compat, default http://localhost:8080/v1."""

    def __init__(self, config, timeout: int = DEFAULT_TIMEOUT):
        try:
            cfg = config.providers.llamacpp
            base_url = _with_v1(cfg.base_url)
            api_key = cfg.api_key.get_secret_value()
        except Exception:
            base_url = "http://localhost:8080/v1"
            api_key = "no-key"
        super().__init__(api_key=api_key, base_url=base_url, timeout=timeout)


# ── Online Providers ───────────────────────────────────────────────────────────


class OpenAIProvider(OpenAICompatProvider):
    """OpenAI cloud (gpt-4o, gpt-4-turbo, gpt-3.5-turbo, …)."""

    def __init__(self, config, timeout: int = DEFAULT_TIMEOUT):
        try:
            cfg = config.providers.openai
            api_key = cfg.api_key.get_secret_value()
            base_url = cfg.base_url
        except Exception:
            api_key = ""
            base_url = "https://api.openai.com/v1"
        if not api_key:
            raise ValueError("openai.api_key is not set in config.")
        super().__init__(api_key=api_key, base_url=base_url, timeout=timeout)


class GroqProvider(OpenAICompatProvider):
    """Groq cloud (llama3-70b-8192, mixtral-8x7b-32768, gemma-7b-it, …)."""

    def __init__(self, config, timeout: int = DEFAULT_TIMEOUT):
        try:
            cfg = config.providers.groq
            api_key = cfg.api_key.get_secret_value()
            base_url = cfg.base_url
        except Exception:
            api_key = ""
            base_url = "https://api.groq.com/openai/v1"
        if not api_key:
            raise ValueError("groq.api_key is not set in config.")
        super().__init__(api_key=api_key, base_url=base_url, timeout=timeout)


class OpenRouterProvider(OpenAICompatProvider):
    """OpenRouter cloud — routes to 100+ models via a single API."""

    def __init__(self, config, timeout: int = DEFAULT_TIMEOUT):
        try:
            cfg = config.providers.openrouter
            api_key = cfg.api_key.get_secret_value()
            base_url = cfg.base_url
            site_url = cfg.site_url
            site_name = cfg.site_name
        except Exception:
            api_key = ""
            base_url = "https://openrouter.ai/api/v1"
            site_url = ""
            site_name = ""
        if not api_key:
            raise ValueError("openrouter.api_key is not set in config.")
        headers = {}
        if site_url:
            headers["X-OpenRouter-Site-URL"] = site_url
        if site_name:
            headers["X-OpenRouter-Title"] = site_name
        super().__init__(api_key=api_key, base_url=base_url, timeout=timeout, extra_headers=headers)


class _CloudOpenAIProvider(OpenAICompatProvider):
    """Online OpenAI-compatible provider reading ``config.providers.<NAME>``."""

    NAME: str = ""
    DEFAULT_URL: str = ""

    def __init__(self, config, timeout: int = DEFAULT_TIMEOUT):
        temperature: Optional[float] = None
        max_tokens = 0
        try:
            cfg = getattr(config.providers, self.NAME)
            api_key = cfg.api_key.get_secret_value()
            base_url = getattr(cfg, "base_url", "") or self.DEFAULT_URL
            temperature = getattr(cfg, "temperature", None)
            max_tokens = int(getattr(cfg, "max_tokens", 0) or 0)
            cfg_timeout = int(getattr(cfg, "timeout_seconds", 0) or 0)
            if cfg_timeout > 0:
                timeout = cfg_timeout
        except Exception:
            api_key = ""
            base_url = self.DEFAULT_URL
        if not api_key:
            raise ValueError(f"{self.NAME}.api_key is not set in config.")
        super().__init__(
            api_key=api_key,
            base_url=base_url,
            timeout=timeout,
            provider_name=self.NAME,
            temperature=temperature,
            max_tokens=max_tokens,
        )


class CopilotProvider(_CloudOpenAIProvider):
    """GitHub Copilot OpenAI-compatible provider."""

    NAME, DEFAULT_URL = "copilot", "https://api.githubcopilot.com"


class GitHubProvider(_CloudOpenAIProvider):
    """GitHub Models OpenAI-compatible provider."""

    NAME, DEFAULT_URL = "github", "https://models.github.ai/inference"


class KiloProvider(_CloudOpenAIProvider):
    """Kilo Gateway OpenAI-compatible provider."""

    NAME, DEFAULT_URL = "kilo", "https://api.kilo.ai/api/gateway"


class OpenCodeProvider(_CloudOpenAIProvider):
    """OpenCode Zen OpenAI-compatible provider."""

    NAME, DEFAULT_URL = "opencode", "https://opencode.ai/zen/v1"


class DeepSeekProvider(_CloudOpenAIProvider):
    """DeepSeek's official OpenAI-compatible API."""

    NAME, DEFAULT_URL = "deepseek", "https://api.deepseek.com/v1"


class BytePlusProvider(_CloudOpenAIProvider):
    """BytePlus ModelArk OpenAI-compatible DeepSeek endpoint."""

    NAME, DEFAULT_URL = "byteplus", "https://ark.ap-southeast.bytepluses.com/api/v3"


class CompatibleProvider(OpenAICompatProvider):
    """Generic OpenAI-compatible LLM provider (local or cloud)."""

    def __init__(self, config, timeout: int = DEFAULT_TIMEOUT):
        try:
            cfg = config.providers.compatible
            base_url = _with_v1(cfg.base_url or "http://localhost:8000/v1")
            api_key = cfg.api_key.get_secret_value() or "no-key"
            temperature = getattr(cfg, "temperature", None)
            max_tokens = int(getattr(cfg, "max_tokens", 0) or 0)
            cfg_timeout = int(getattr(cfg, "timeout_seconds", 0) or 0)
            if cfg_timeout > 0:
                timeout = cfg_timeout
        except Exception:
            base_url = "http://localhost:8000/v1"
            api_key = "no-key"
            temperature = None
            max_tokens = 0
        super().__init__(
            api_key=api_key, base_url=base_url, timeout=timeout,
            temperature=temperature, max_tokens=max_tokens,
        )


class AnthropicProvider(BaseLLMProvider):
    """Anthropic Claude (claude-3-5-sonnet-20241022, claude-3-haiku-20240307, …)."""

    def __init__(self, config, timeout: int = DEFAULT_TIMEOUT):
        try:
            from anthropic import AsyncAnthropic
        except ImportError:
            raise ImportError(
                "The 'anthropic' package is required.\nInstall it with:  pip install anthropic"
            )
        try:
            api_key = config.providers.anthropic.api_key.get_secret_value()
        except Exception:
            api_key = ""
        if not api_key:
            raise ValueError("anthropic.api_key is not set in config.")
        self.client = AsyncAnthropic(api_key=api_key)
        self.timeout = timeout

    @retry_with_backoff(max_retries=3, base_delay=1.0)
    async def chat(self, messages, model="claude-3-5-sonnet-20241022", stream: bool = False):
        # Check semantic cache first (skip for streaming)
        if not stream:
            cache = _get_configured_semantic_cache()
            if cache is not None:
                cached = cache.get(messages, model)
                if cached:
                    logger.debug(f"Semantic cache hit for {model}")
                    return cached

        # Anthropic separates the system prompt from the conversation
        system_parts = []
        conv_messages = []
        for m in messages:
            role = m["role"]
            content = m.get("content", "")
            if role == "system":
                system_parts.append(content)
            elif role in ("user", "assistant"):
                conv_messages.append({"role": role, "content": content})
            elif role == "tool":
                # Append tool result as a user turn
                conv_messages.append({"role": "user", "content": f"[tool result] {content}"})
        system_content = "\n".join(system_parts)

        # Build Anthropic tool definitions
        ant_tools = []
        for ts in _get_tool_schemas():
            f = ts["function"]
            ant_tools.append(
                {
                    "name": f["name"],
                    "description": f.get("description", ""),
                    "input_schema": f.get("parameters", {"type": "object", "properties": {}}),
                }
            )

        kwargs = dict(
            model=model,
            max_tokens=4096,
            messages=conv_messages,
            tools=ant_tools,
        )
        if system_content.strip():
            kwargs["system"] = system_content.strip()

        if stream:
            # Streaming response with tool call collection
            tool_calls_collector: List[Dict] = []

            async def generate():
                async with self.client.messages.stream(**kwargs) as stream_response:
                    # Iterate over raw events to capture both text and tool_use blocks
                    async for event in stream_response:
                        # Text delta events
                        if hasattr(event, "type") and event.type == "content_block_delta":
                            if hasattr(event, "delta") and hasattr(event.delta, "text"):
                                yield event.delta.text
                        # Capture completed tool_use blocks
                        if hasattr(event, "type") and event.type == "content_block_stop":
                            if hasattr(event, "content_block") and event.content_block:
                                block = event.content_block
                                if getattr(block, "type", None) == "tool_use":
                                    tool_calls_collector.append(
                                        {
                                            "id": getattr(
                                                block, "id", f"call_{len(tool_calls_collector)}"
                                            ),
                                            "type": "function",
                                            "function": {
                                                "name": getattr(block, "name", ""),
                                                "arguments": getattr(block, "input", {})
                                                if isinstance(getattr(block, "input", {}), dict)
                                                else {},
                                            },
                                        }
                                    )

            return generate(), tool_calls_collector

        response = await self.client.messages.create(**kwargs)

        text_parts = []
        tool_calls = []

        for block in response.content:
            if block.type == "text":
                text_parts.append(block.text)
            elif block.type == "tool_use":
                args = block.input if isinstance(block.input, dict) else {}
                tool_calls.append(
                    {
                        "function": {
                            "name": block.name,
                            "arguments": args,
                        }
                    }
                )

        result = ("\n".join(text_parts), (tool_calls or None))

        # Record metrics
        try:
            from .metrics import get_metrics

            get_metrics().record_llm_request(provider="anthropic", model=model, status="success")
        except Exception as metrics_err:
            logger.warning("Metrics recording failed (anthropic)", exc_info=metrics_err)

        # Cache the response
        cache = _get_configured_semantic_cache()
        if cache is not None:
            cache.set(messages, model, result[0], result[1])

        return result

    async def stream_chat(
        self, messages: List[Dict], model: str = "claude-3-5-sonnet-20241022"
    ) -> AsyncIterator[str]:
        """Stream chat response from Anthropic."""
        # chat(stream=True) returns (async_generator, tool_calls_collector); unpack
        # the generator and iterate it. Iterating the tuple itself silently yields
        # the generator object and an empty list, breaking streaming entirely.
        iterator, _ = await self.chat(messages, model, stream=True)
        async for chunk in iterator:
            yield chunk


class GeminiProvider(BaseLLMProvider):
    """Google Gemini (gemini-1.5-pro, gemini-1.5-flash, gemini-2.0-flash, …)."""

    def __init__(self, config, timeout: int = DEFAULT_TIMEOUT):
        try:
            import google.generativeai as genai
        except ImportError:
            raise ImportError(
                "The 'google-generativeai' package is required.\n"
                "Install it with:  pip install google-generativeai"
            )
        try:
            api_key = config.providers.gemini.api_key.get_secret_value()
        except Exception:
            api_key = ""
        if not api_key:
            raise ValueError("gemini.api_key is not set in config.")
        genai.configure(api_key=api_key)
        self._genai = genai
        self.timeout = timeout

    def _build_tools(self):
        """Convert _get_tool_schemas() to Gemini FunctionDeclaration list."""
        from google.generativeai.types import content_types

        declarations = []
        for ts in _get_tool_schemas():
            f = ts["function"]
            declarations.append(
                self._genai.protos.FunctionDeclaration(
                    name=f["name"],
                    description=f.get("description", ""),
                    parameters=self._genai.protos.Schema(
                        type=self._genai.protos.Type.OBJECT,
                        properties={
                            k: self._genai.protos.Schema(
                                type=self._genai.protos.Type.STRING,
                                description=v.get("description", ""),
                            )
                            for k, v in f.get("parameters", {}).get("properties", {}).items()
                        },
                        required=f.get("parameters", {}).get("required", []),
                    ),
                )
            )
        return [self._genai.protos.Tool(function_declarations=declarations)]

    async def chat(self, messages, model="gemini-1.5-flash", stream: bool = False):
        # Check semantic cache first (skip for streaming)
        if not stream:
            cache = _get_configured_semantic_cache()
            if cache is not None:
                cached = cache.get(messages, model)
                if cached:
                    logger.debug(f"Semantic cache hit for {model}")
                    return cached

        system_parts = []
        history = []
        last_user = None

        for m in messages:
            role = m["role"]
            content = m.get("content", "")
            if role == "system":
                system_parts.append(content)
            elif role == "user":
                last_user = content
                history.append({"role": "user", "parts": [content]})
            elif role == "assistant":
                history.append({"role": "model", "parts": [content]})
            elif role == "tool":
                history.append({"role": "user", "parts": [f"[tool result] {content}"]})

        gen_model = self._genai.GenerativeModel(
            model_name=model,
            system_instruction="\n".join(system_parts) if system_parts else None,
            tools=self._build_tools(),
        )

        chat_session = gen_model.start_chat(history=history[:-1] if history else [])

        if stream:
            # Streaming response with tool call collection
            tool_calls_collector: List[Dict] = []

            async def generate():
                response = await chat_session.send_message_async(last_user or "", stream=True)
                async for chunk in response:
                    for part in chunk.parts:
                        if hasattr(part, "text") and part.text:
                            yield part.text
                        # Capture function calls from streaming chunks
                        if hasattr(part, "function_call") and part.function_call:
                            fc = part.function_call
                            tool_calls_collector.append(
                                {
                                    "id": f"call_{len(tool_calls_collector)}",
                                    "type": "function",
                                    "function": {
                                        "name": fc.name,
                                        "arguments": dict(fc.args) if hasattr(fc, "args") else {},
                                    },
                                }
                            )

            return generate(), tool_calls_collector

        response = await chat_session.send_message_async(last_user or "")

        text_parts = []
        tool_calls = []

        for part in response.parts:
            if hasattr(part, "text") and part.text:
                text_parts.append(part.text)
            if hasattr(part, "function_call") and part.function_call:
                fc = part.function_call
                tool_calls.append(
                    {
                        "function": {
                            "name": fc.name,
                            "arguments": dict(fc.args),
                        }
                    }
                )

        result = ("\n".join(text_parts), (tool_calls or None))

        # Record metrics
        try:
            from .metrics import get_metrics

            get_metrics().record_llm_request(provider="gemini", model=model, status="success")
        except Exception as metrics_err:
            logger.warning("Metrics recording failed (gemini)", exc_info=metrics_err)

        # Cache the response
        cache = _get_configured_semantic_cache()
        if cache is not None:
            cache.set(messages, model, result[0], result[1])

        return result

    async def stream_chat(
        self, messages: List[Dict], model: str = "gemini-1.5-flash"
    ) -> AsyncIterator[str]:
        """Stream chat response from Gemini."""
        # chat(stream=True) returns (async_generator, tool_calls_collector); unpack
        # the generator and iterate it. Iterating the tuple itself silently yields
        # the generator object and an empty list, breaking streaming entirely.
        iterator, _ = await self.chat(messages, model, stream=True)
        async for chunk in iterator:
            yield chunk


# ── Provider Factory ──────────────────────────────────────────────────────────

_PROVIDER_MAP = {
    "ollama": OllamaProvider,
    "ollama_cloud": OllamaCloudProvider,
    "lmstudio": LMStudioProvider,
    "llamacpp": LlamaCppProvider,
    "nvpair": NVPairProvider,
    "freetoken": FreeTokenProvider,
    "bionic": BionicProvider,
    "compatible": CompatibleProvider,
    "openai": OpenAIProvider,
    "anthropic": AnthropicProvider,
    "gemini": GeminiProvider,
    "groq": GroqProvider,
    "openrouter": OpenRouterProvider,
    "copilot": CopilotProvider,
    "github": GitHubProvider,
    "kilo": KiloProvider,
    "opencode": OpenCodeProvider,
    "deepseek": DeepSeekProvider,
    "byteplus": BytePlusProvider,
}

SUPPORTED_PROVIDERS = list(_PROVIDER_MAP.keys())

# Lazy provider caching with TTL - only create provider instance when needed
_provider_cache: Dict[str, Any] = {}
_provider_cache_timestamps: Dict[str, float] = {}
_provider_cache_ttl: float = 300.0  # 5 minutes default TTL
_provider_lock = threading.Lock()


def get_provider(config, provider_name: str = "ollama", key_id: Optional[str] = None, *,
                 use_cache: bool = True) -> BaseLLMProvider:
    """Return an initialised provider instance for *provider_name*.

    Uses a TTL-based cache with config mtime invalidation. If the config
    file has been modified since the provider was cached, the cache is
    invalidated and a new provider is created.

    v0.7.5: *key_id* picks one of the provider's named API keys
    (``providers.<name>.keys``); None / "" / "default" is the plain api_key.
    The cache is keyed by (provider, key), so each key has its own client.

    Raises:
        ValueError  – unknown provider name
        ImportError – required SDK not installed
        ValueError  – API key missing for cloud providers
        UnknownKeyError (a ValueError) – the provider has no such key
    """
    from .provider_keys import config_with_key, key_secret, normalize_key_id

    name = (provider_name or "ollama").lower().strip()
    kid = normalize_key_id(key_id)
    # The default key keeps the plain name as cache key (as before 0.7.5).
    cache_key: Any = name if kid is None else (name, kid)
    _configure_semantic_cache(config)

    # Check config file mtime for cache invalidation. A stat failure here is
    # non-fatal (we just skip cache invalidation), but log it so a permission
    # or path issue is visible.
    config_mtime = 0.0
    try:
        config_path = getattr(config, "_config_path", None)
        if config_path:
            config_mtime = Path(config_path).stat().st_mtime
    except Exception as stat_err:
        logger.debug("Could not stat config path for mtime check", exc_info=stat_err)

    # Thread-safe provider cache access with TTL check
    with _provider_lock:
        now = time.time()
        cached_entry = _provider_cache.get(cache_key) if use_cache else None
        cached_time = _provider_cache_timestamps.get(cache_key, 0)

        if cached_entry is not None:
            # Check if cache entry is expired or config has changed
            is_expired = (now - cached_time) > _provider_cache_ttl
            is_stale = cached_time < config_mtime

            if not is_expired and not is_stale:
                logger.debug(f"Provider cache hit: {cache_key}")
                return cached_entry

            logger.debug(
                f"Provider cache invalidated for {cache_key}: expired={is_expired}, stale={is_stale}"
            )
            _provider_cache.pop(cache_key, None)
            _provider_cache_timestamps.pop(cache_key, None)

        cls = _PROVIDER_MAP.get(name)
        legacy_custom = None
        if cls is not None and name in {"deepseek", "byteplus"}:
            built_in = getattr(config.providers, name, None)
            if not built_in.api_key.get_secret_value():
                legacy_custom = find_custom_provider(config, name)
        if cls is None or legacy_custom is not None:
            custom = legacy_custom or find_custom_provider(config, name)
            if custom is None:
                raise ValueError(
                    f"Unknown provider '{name}'. Available: {', '.join(provider_names(config))}"
                )
            if kid is not None:
                from pydantic import SecretStr

                custom = custom.model_copy(update={"api_key": SecretStr(key_secret(config, name, kid))})
            logger.debug(f"Initialising custom provider: {name} (key {kid or 'default'})")
            provider = _build_custom_provider(custom)
        else:
            logger.debug(f"Initialising provider: {name} (key {kid or 'default'})")
            if kid is not None:
                provider = cls(config_with_key(config, name, key_secret(config, name, kid)))
            else:
                provider = cls(config)
            if isinstance(provider, OpenAICompatProvider):
                pcfg = getattr(config.providers, name, None)
                if pcfg is not None:
                    if getattr(pcfg, "temperature", None) is not None:
                        provider.temperature = float(pcfg.temperature)
                    if int(getattr(pcfg, "max_tokens", 0) or 0) > 0:
                        provider.max_tokens = int(pcfg.max_tokens)
                    cfg_timeout = int(getattr(pcfg, "timeout_seconds", 0) or 0)
                    if cfg_timeout > 0:
                        provider.client.timeout = cfg_timeout
        if use_cache:
            _provider_cache[cache_key] = provider
            _provider_cache_timestamps[cache_key] = now
        return provider


# ── Custom providers (v0.7.1) ────────────────────────────────────────────────
# Users can add their own providers in Settings → Providers. They live in
# config.providers.custom and are looked up by name after the built-in ones.

CUSTOM_PROVIDER_KINDS = ("openai", "ollama")


def find_custom_provider(config, name: str):
    """Return the CustomProviderConfig called *name*, or None."""
    try:
        for cp in config.providers.custom:
            if cp.name.strip().lower() == name.strip().lower():
                return cp
    except AttributeError:
        pass
    return None


def provider_names(config=None) -> List[str]:
    """Built-in provider names followed by the user's custom providers."""
    names = list(SUPPORTED_PROVIDERS)
    if config is not None:
        try:
            names += [cp.name for cp in config.providers.custom if cp.name not in names]
        except AttributeError:
            pass
    return names


LOCAL_BUILTIN_PROVIDERS = ("ollama", "lmstudio", "llamacpp", "nvpair", "freetoken", "bionic")
_CLOUD_DEFAULT_URLS = {
    "anthropic": "https://api.anthropic.com/v1",
    "gemini": "https://generativelanguage.googleapis.com/v1beta",
    "deepseek": "https://api.deepseek.com/v1",
    "byteplus": "https://ark.ap-southeast.bytepluses.com/api/v3",
}
_BUILTIN_PROVIDER_LABELS = {
    "deepseek": "DeepSeek",
    "byteplus": "BytePlus ModelArk (DeepSeek)",
}


def provider_endpoint(config, name: str, key_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """How to reach a provider: {kind, base_url, api_key, local, label}.

    kind is "ollama", "anthropic", "gemini" or "openai" (OpenAI-compatible).
    Used by the connection test, the doctor and the model lists so built-in
    and custom providers are handled the same way. None if unknown.
    v0.7.5: *key_id* returns that named key as api_key (UnknownKeyError if missing).
    """
    from .provider_keys import key_secret, normalize_key_id

    name = (name or "").strip()
    if normalize_key_id(key_id) is not None:
        ep = provider_endpoint(config, name)
        if ep is not None:
            ep["api_key"] = key_secret(config, name, key_id)
        return ep
    if name in SUPPORTED_PROVIDERS:
        pcfg = getattr(config.providers, name, None)
        if name in {"deepseek", "byteplus"} and not pcfg.api_key.get_secret_value():
            legacy = find_custom_provider(config, name)
            if legacy is not None and legacy.api_key.get_secret_value():
                return {
                    "kind": (legacy.kind or "openai").lower(),
                    "base_url": legacy.base_url.rstrip("/"),
                    "api_key": legacy.api_key.get_secret_value(),
                    "local": bool(legacy.local),
                    "label": legacy.label or legacy.name,
                    "custom": True,
                    "models": list(legacy.models),
                    "legacy_custom": True,
                }
        key = pcfg.api_key.get_secret_value() if pcfg is not None and hasattr(pcfg, "api_key") else ""
        kind = "ollama" if name in ("ollama", "ollama_cloud") else (
            name if name in ("anthropic", "gemini") else "openai"
        )
        url = getattr(pcfg, "base_url", "") or _CLOUD_DEFAULT_URLS.get(name, "")
        url = normalize_provider_base_url(name, url)
        is_local = bool(getattr(pcfg, "local", False)) if name == "compatible" else (name in LOCAL_BUILTIN_PROVIDERS)
        return {"kind": kind, "base_url": url.rstrip("/"), "api_key": key,
                "local": is_local, "label": _BUILTIN_PROVIDER_LABELS.get(name, name), "custom": False,
                "models": list(getattr(pcfg, "models", []) or [])}
    cp = find_custom_provider(config, name)
    if cp is None:
        return None
    return {"kind": (cp.kind or "openai").lower(), "base_url": cp.base_url.rstrip("/"),
            "api_key": cp.api_key.get_secret_value(), "local": bool(cp.local),
            "label": cp.label or cp.name, "custom": True, "models": list(cp.models)}


def _build_custom_provider(cp) -> BaseLLMProvider:
    kind = (cp.kind or "openai").lower()
    if kind == "ollama":
        prov = OllamaProvider.__new__(OllamaProvider)
        prov.base_url = (cp.base_url or "http://localhost:11434").rstrip("/")
        prov.timeout = DEFAULT_TIMEOUT
        return prov
    if kind != "openai":
        raise ValueError(f"Custom provider '{cp.name}': unknown kind '{cp.kind}' "
                         f"(use one of: {', '.join(CUSTOM_PROVIDER_KINDS)})")
    if not cp.base_url:
        raise ValueError(f"Custom provider '{cp.name}' has no server URL.")
    return OpenAICompatProvider(
        api_key=cp.api_key.get_secret_value(), base_url=cp.base_url.rstrip("/"),
        provider_name=cp.name,
    )


async def complete_with_fallback(config, messages: List[Dict], provider: Optional[str] = None,
                                 model: Optional[str] = None, *, fitted: bool = False) -> Tuple[str, str, str]:
    """A plain completion for utility work, trying fallbacks (added in v0.7.4).

    Writing an agent's prompt and scoring a job used ONLY the default model;
    when that model fails (e.g. OpenRouter refuses it with "only available on
    agentic harnesses") they failed even though the rotation list had working
    models. Now: an explicit provider+model is used as given; otherwise the
    default model, then every rotation entry, skipping models that failed
    recently. Returns (text, provider, model); raises with all reasons.
    """
    import time as _t

    from .llm_errors import MODEL_COOLDOWN, cooldown_for, describe_llm_error

    from .llm_errors import cooldown_key
    from .provider_keys import normalize_key_id

    candidates: List[Tuple[str, str, Optional[str]]]
    if provider and model:
        candidates = [(provider, model, None)]
    else:
        d = config.agents.defaults
        candidates = [(d.provider, d.model, normalize_key_id(getattr(d, "key", "")))]
        for e in getattr(getattr(config.agents, "rotation", None), "entries", []) or []:
            c = (e.provider, e.model, normalize_key_id(getattr(e, "key", "")))
            if c not in candidates and e.provider and e.model:
                candidates.append(c)
    now = _t.time()
    usable = [c for c in candidates if MODEL_COOLDOWN.get(cooldown_key(*c), 0) <= now] or candidates
    errors: List[str] = []
    for prov_name, mdl, kid in usable:
        try:
            prov = get_provider(config, prov_name, key_id=kid) if kid else get_provider(config, prov_name)
            if fitted:
                from .agent import Agent

                async def send(fitted_messages):
                    return await complete_text(prov, fitted_messages, mdl)

                text = await object.__new__(Agent)._fitted(prov_name, mdl, messages, send)
            else:
                text = await complete_text(prov, messages, mdl)
        except Exception as e:
            wait = cooldown_for(e)
            if wait:
                MODEL_COOLDOWN[cooldown_key(prov_name, mdl, kid)] = _t.time() + wait
            errors.append(describe_llm_error(e, f"{prov_name}/{mdl}" + (f" (key {kid})" if kid else "")))
            continue
        if (text or "").strip():
            return text, prov_name, mdl
        errors.append(f"{prov_name}/{mdl}: empty answer")
    raise RuntimeError(" | ".join(errors) or "no model configured")


async def complete_text(provider: BaseLLMProvider, messages: List[Dict], model: str) -> str:
    """One plain completion WITHOUT tool definitions (v0.7.1).

    ``provider.chat()`` always offers the agent's tools, so a small model may
    answer with a tool call instead of text. Utility calls — writing an agent
    prompt, judging a job result — use this instead.
    """
    if isinstance(provider, OpenAICompatProvider):
        resp = await provider.client.chat.completions.create(model=model, messages=messages)
        err = (getattr(resp, "model_extra", None) or {}).get("error")  # v0.7.3: gateway errors in a 200 reply
        if err or not getattr(resp, "choices", None):
            raise RuntimeError(f"{model}: {err.get('message') if isinstance(err, dict) else err or 'no answer'}")
        return (resp.choices[0].message.content or "").strip()
    if isinstance(provider, OllamaProvider):
        client = HTTPClientPool.get_client(provider.timeout)
        r = await client.post(f"{provider.base_url}/api/chat",
                              json={"model": model, "messages": messages, "stream": False})
        r.raise_for_status()
        return (r.json().get("message", {}).get("content") or "").strip()
    text, _ = await provider.chat(messages, model)
    return (text or "").strip()


def clear_provider_cache():
    """Clear the provider cache (useful for testing or config changes)."""
    global _provider_cache, _provider_cache_timestamps
    _provider_cache = {}
    _provider_cache_timestamps = {}
    clear_tool_schema_cache()


# ── Legacy alias (keeps old import `from .provider import LLMProvider` working) ─

LLMProvider = OllamaProvider


# ── Public API surface ───────────────────────────────────────────────
# Listing __all__ explicitly so `from this_module import *` doesn't leak
# internal helpers (e.g. _profile_cache, _LAST_ACTIVE_TIME). Names that
# aren't here are still importable by direct attribute access — they
# just don't participate in star imports.
__all__ = ['LLMProvider', 'Message', 'ToolCall', 'ToolCallFunction', 'get_provider', 'SUPPORTED_PROVIDERS',
           'provider_names', 'find_custom_provider', 'complete_text']
