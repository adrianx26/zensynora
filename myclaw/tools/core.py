"""
Tools Core — Infrastructure for MyClaw tool system.

Provides shared registry, hooks, rate limiting, audit logging,
and validation used by all tool submodules.
"""

import asyncio
import weakref
import subprocess
import shlex
import logging
import json
import time
import re
import inspect
import threading
from pathlib import Path
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple
from collections import defaultdict, deque

from ..worker_pool import WorkerPoolManager
from ..sandbox import SecuritySandbox, SecurityPolicy
from ..audit_log import TamperEvidentAuditLog

logger = logging.getLogger(__name__)

WORKSPACE = Path.home() / ".myclaw" / "workspace"
TOOLBOX_DIR = Path.home() / ".myclaw" / "TOOLBOX"
TOOLBOX_REG = Path.home() / ".myclaw" / "TOOLBOX" / "toolbox_registry.json"
TOOLBOX_DOCS = Path.home() / ".myclaw" / "TOOLBOX" / "README.md"

_runtime_config = None

# ── 2026-12-03: ROOT mode (Settings → Security → "Run agents as ROOT") ───────
# One switch for every tool. When it is on, the workspace boundary is gone:
# read_file/write_file reach any path, shell runs any command in any folder and
# local imports may read any file. The timeout, the rate limit and the audit
# log stay. It is read at call time, so a saved setting applies to the next
# tool call without a restart.
ROOT_ACCESS = False


def set_root_access(enabled: bool) -> None:
    """Turn ROOT mode on or off (called from the settings, at start-up and on save)."""
    global ROOT_ACCESS
    ROOT_ACCESS = bool(enabled)
    if ROOT_ACCESS:
        logger.warning("Settings → Security: agents run as ROOT — the workspace boundary is off. "
                       "Every tool can read and write anything this user account can.")


def root_access() -> bool:
    """Is ROOT mode on? (read at call time by every tool)"""
    return ROOT_ACCESS


# ── Security lists ────────────────────────────────────────────────────────────

ALLOWED_COMMANDS = frozenset(
    {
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
        "curl",
        "wget",
        # NOTE: python, python3, pip removed (Phase 1.1 security hotfix)
        # to prevent shell sandbox escape via: python -c "import os; os.system('rm -rf ~')"
        # Users can still register custom Python tools via register_tool() if needed.
    }
)

BLOCKED_COMMANDS = frozenset(
    {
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
    }
)


# ── 5.1 Rate Limiter for Tool Execution ──────────────────────────────────────────


class RateLimiter:
    """Per-tool rate limiter using token bucket algorithm.

    Limits tool execution to prevent abuse. Default: 10 calls per minute per tool.

    Phase 6.1: When a Redis-backed StateStore is configured, rate-limit checks
    are distributed across workers. Otherwise falls back to in-memory tracking.

    SECURITY FIX (2026-04-23): Added asyncio.Lock for async contexts and
    threading.Lock for sync contexts to prevent race conditions under
    concurrent tool execution.
    """

    def __init__(self):
        # _limits: tool_name -> (timestamps list, max_calls, window_seconds)
        self._limits = defaultdict(lambda: ([], 10, 60))
        self._async_lock = asyncio.Lock()
        self._sync_lock = threading.Lock()

    def _get_state_store(self):
        """Lazy import to avoid circular dependencies."""
        try:
            from ..state_store import get_state_store

            return get_state_store()
        except Exception:
            return None

    def _do_check(self, tool_name: str, max_calls: int, window: int) -> bool:
        """Internal check logic (not thread-safe — caller must hold lock)."""
        now = time.time()
        timestamps, _, _ = self._limits[tool_name]
        # Remove old timestamps outside the window
        self._limits[tool_name] = (
            [t for t in timestamps if now - t < window],
            max_calls,
            window,
        )

        timestamps, max_calls, window = self._limits[tool_name]
        if len(timestamps) >= max_calls:
            return False
        timestamps.append(now)

        # Phase 6.1: Sync to state store for multi-worker awareness (Redis only)
        # Local limiter is source of truth; state store is for cross-worker visibility
        store = self._get_state_store()
        if store is not None:
            try:
                from ..state_store import RedisStateStore

                if isinstance(store, RedisStateStore):
                    store.rate_limit_add(tool_name, max_calls, window)
                    # Note: Redis result is advisory; local already decided
                    store.rate_limit_check(tool_name, max_calls, window)
            except Exception:
                pass

        return True

    def check(self, tool_name: str, max_calls: int = 10, window: int = 60) -> bool:
        """Synchronous check. Use in sync tool functions like shell()."""
        with self._sync_lock:
            return self._do_check(tool_name, max_calls, window)

    async def acheck(self, tool_name: str, max_calls: int = 10, window: int = 60) -> bool:
        """Asynchronous check. Use in async tool functions like shell_async()."""
        async with self._async_lock:
            return self._do_check(tool_name, max_calls, window)

    def get_remaining(self, tool_name: str, max_calls: int = 10, window: int = 60) -> int:
        """Get remaining calls available for the tool in current window."""
        now = time.time()
        timestamps, max_calls, window = self._limits[tool_name]
        current_calls = len([t for t in timestamps if now - t < window])
        return max(0, max_calls - current_calls)


_rate_limiter = RateLimiter()


# ── 5.3 Runtime Allowlist Updates ────────────────────────────────────────────────


def update_allowlist(new_commands: List[str]) -> None:
    """Update the allowed commands list at runtime.

    Args:
        new_commands: List of command names to allow

    Note: This does NOT affect BLOCKED_COMMANDS which remain enforced.
    """
    global ALLOWED_COMMANDS
    ALLOWED_COMMANDS = frozenset(new_commands)
    logger.info(f"Updated ALLOWED_COMMANDS with {len(new_commands)} commands")


_DEFAULT_BLOCKED = BLOCKED_COMMANDS
REFUSED_COMMANDS: tuple = ()  # allowed in the settings but skipped (interpreters, shells)
_INTERPRETERS = {"bash", "sh", "zsh", "fish", "dash", "ksh", "csh", "tcsh", "ash", "node", "nodejs", "deno",
                 "bun", "perl", "ruby", "irb", "php", "lua", "luajit", "powershell", "pwsh", "cmd", "env", "xargs",
                 "nohup", "sudo", "su", "doas", "nc", "ncat", "netcat", "socat", "busybox", "awk", "gawk", "mawk",
                 "nawk", "tclsh", "wish", "osascript", "expect", "script", "time", "timeout", "nice", "strace",
                 "ssh", "scp", "rsync", "make", "docker", "pip", "pip3", "uv", "uvx", "npx", "npm"}


def refused_command(name: str) -> bool:
    """Commands the shell tool never runs, even when listed in the settings."""
    n = (name or "").strip().lower().rsplit("/", 1)[-1]
    n = n[:-4] if n.endswith(".exe") else n
    return n in _INTERPRETERS or n.startswith(("python", "pypy", "jython", "ipython", "perl", "ruby", "php",
                                               "lua", "node"))


def apply_security_config(cfg) -> None:
    """Use Settings → Security's command lists for the shell tool (2026-10-27).

    ``security.allowed_commands`` / ``blocked_commands`` were never applied, so
    the shell used the built-in list above (which includes curl and wget,
    unlike the settings' default). Called at start-up and after every settings
    save. Blocked commands always include the built-in ones.
    """
    global ALLOWED_COMMANDS, BLOCKED_COMMANDS, REFUSED_COMMANDS
    sec = getattr(cfg, "security", None)
    if sec is None:
        return
    # 2026-12-03: the ROOT switch lives in the same tab; apply it here so every
    # caller of apply_security_config (start-up, settings save) picks it up.
    set_root_access(bool(getattr(sec, "agent_root_access", False)))
    allowed = [str(c).strip().lower() for c in (getattr(sec, "allowed_commands", None) or []) if str(c).strip()]
    blocked = [str(c).strip().lower() for c in (getattr(sec, "blocked_commands", None) or []) if str(c).strip()]
    # 2026-10-28 (rules re-review): an interpreter or shell would run anything —
    # every other check would be pointless. Skip them (Settings → Security and
    # the doctor show which).
    refused = sorted({c for c in allowed if refused_command(c)})
    if refused and refused != list(REFUSED_COMMANDS):
        logger.warning("Settings → Security: these allowed commands are interpreters or shells and are not "
                       "used: %s", ", ".join(refused))
    REFUSED_COMMANDS = tuple(refused)
    allowed = [c for c in allowed if c not in refused]
    ALLOWED_COMMANDS = frozenset(allowed)
    BLOCKED_COMMANDS = frozenset(_DEFAULT_BLOCKED | set(blocked))
    logger.debug("Shell allow-list from settings: %s", ", ".join(sorted(ALLOWED_COMMANDS)))


# ── 5.4 Tool Execution Audit Logging ─────────────────────────────────────────────


class ToolAuditLogger:
    """Structured audit logger for tool executions."""

    def __init__(self):
        # Bounded deque: O(1) FIFO eviction. The previous list grew to 1000
        # entries before a single slice rebuilt it, causing periodic GC spikes
        # under heavy tool use; a deque with maxlen evicts amortized-O(1).
        self._max_logs = 1000
        self._logs: "deque[Dict]" = deque(maxlen=self._max_logs)
        self._persistent = TamperEvidentAuditLog(
            log_path=Path.home() / ".myclaw" / "audit" / "tools_audit.log.jsonl"
        )

    def log(
        self,
        tool_name: str,
        user: str,
        duration_ms: float,
        success: bool,
        error: Optional[str] = None,
    ) -> None:
        """Log a tool execution event."""
        entry = {
            "timestamp": datetime.utcnow().isoformat(),
            "tool": tool_name,
            "user": user or "system",
            "duration_ms": duration_ms,
            "success": success,
            "error": error,
        }
        self._logs.append(entry)  # deque auto-evicts oldest at maxlen
        self._persistent.append(
            event_type=f"tool:{tool_name}",
            details=entry,
            severity="INFO" if success else "WARNING",
        )

        # Log to standard logger
        if success:
            logger.info(f"AUDIT: {tool_name} executed by {user or 'system'} in {duration_ms:.2f}ms")
        else:
            logger.warning(
                f"AUDIT: {tool_name} failed for {user or 'system'} in {duration_ms:.2f}ms: {error}"
            )

    def get_logs(self, limit: int = 100, tool_name: Optional[str] = None) -> List[Dict]:
        """Get recent audit logs, optionally filtered by tool name."""
        persisted_logs = self._persistent.read_entries(limit=limit * 5)
        if persisted_logs:
            logs = [
                p.get("details", {})
                for p in persisted_logs
                if p.get("event_type", "").startswith("tool:")
            ]
        else:
            logs = self._logs[-limit:]
        if tool_name:
            logs = [l for l in logs if l["tool"] == tool_name]
        return logs[-limit:]

    def verify(self) -> Dict[str, Any]:
        return self._persistent.verify_integrity()

    def export(self, export_path: str) -> str:
        return self._persistent.export(export_path)

    def clear(self) -> None:
        self._persistent.clear()
        self._logs = []


_tool_audit_logger = ToolAuditLogger()


# ── Parallel Tool Executor (Optimization #3) ───────────────────────────────────


class ParallelToolExecutor:
    """Execute multiple independent tools concurrently for better throughput.

    Uses asyncio.gather to run independent tools in parallel, significantly
    reducing total execution time when multiple tools are called at once.
    """

    def __init__(self, max_concurrent: int = 5, timeout: float = 30.0):
        self.max_concurrent = max_concurrent
        self.timeout = timeout
        # One semaphore per event loop (2026-10-29): the executor is a process
        # singleton, and a loop that closed while tool runs held permits left
        # a shared semaphore at 0 — every later run waited for the timeout.
        self._semaphores: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore]" = (
            weakref.WeakKeyDictionary()
        )

    @property
    def _semaphore(self) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        sem = self._semaphores.get(loop)
        if sem is None:
            sem = asyncio.Semaphore(self.max_concurrent)
            self._semaphores[loop] = sem
        return sem

    async def execute_tools(
        self, tool_calls: List[Dict], user_id: str = "default"
    ) -> List[Dict[str, Any]]:
        """Execute multiple tools in parallel.

        Args:
            tool_calls: List of tool call dicts with 'function' containing 'name' and 'arguments'
            user_id: User ID for context

        Returns:
            List of result dicts with 'tool_name', 'result', 'error', 'duration'
        """
        if not tool_calls:
            return []

        # Reuse identical read-only work only within this dispatch. Never retain
        # file/KB results across rounds, users or writes.
        reusable = {"read_file", "read_knowledge", "get_tool_documentation"}
        in_flight = {}
        tasks = []
        for tc in tool_calls:
            fn = tc.get("function", {})
            key = None
            if fn.get("name") in reusable:
                try:
                    args = fn.get("arguments", {})
                    if isinstance(args, str):
                        args = json.loads(args)
                    key = (fn["name"], json.dumps(args, sort_keys=True))
                except (TypeError, ValueError):
                    key = None
            task = in_flight.get(key) if key is not None else None
            if task is None:
                task = asyncio.create_task(self._execute_and_notify(tc, user_id))
                if key is not None:
                    in_flight[key] = task
            tasks.append(task)

        try:
            _, pending = await asyncio.wait(tasks, timeout=self.timeout)
            if pending:
                from ..executions import retain_until_exit

                retain_until_exit()
                logger.error("Parallel tool execution timed out after %ss", self.timeout)
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
            processed_results = []
            for tc, task in zip(tool_calls, tasks):
                if task.cancelled() or task.exception() is not None:
                    if task in pending:
                        error = f"Execution timed out after {self.timeout}s"
                    elif task.cancelled():
                        error = "Tool execution cancelled"
                    else:
                        error = str(task.exception())
                    processed_results.append({
                        "tool_name": tc.get("function", {}).get("name", "unknown"),
                        "result": "",
                        "error": error,
                        "duration": self.timeout if task in pending else 0.0,
                        "success": False,
                    })
                else:
                    processed_results.append(dict(task.result()))
            return processed_results
        except BaseException:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise

    async def _execute_and_notify(self, tool_call: Dict, user_id: str) -> Dict[str, Any]:
        from ..events import emit, short

        fn = tool_call.get("function", {})
        name = fn.get("name", "")
        args = fn.get("arguments", {})
        if isinstance(args, dict):
            args = {k: v for k, v in args.items() if not str(k).startswith("_")}
        emit({"type": "tool_start", "tool": name, "args": short(args, 200)})
        try:
            result = await self._execute_single_tool(tool_call, user_id)
        except BaseException:
            emit({"type": "tool_end", "tool": name, "ok": False,
                  "result": "Tool execution cancelled or interrupted"})
            raise
        emit({"type": "tool_end", "tool": name, "ok": result["success"],
              "args": short(args, 200),
              "result": short(result["result"] if result["success"] else result["error"], 400),
              "ms": int(float(result.get("duration") or 0) * 1000)})
        return result

    async def _execute_single_tool(self, tool_call: Dict, user_id: str) -> Dict[str, Any]:
        """Execute a single tool with semaphore control."""
        async with self._semaphore:
            tool_name = tool_call.get("function", {}).get("name", "")
            args = tool_call.get("function", {}).get("arguments", {})
            if isinstance(args, str):  # 2026-10-27: OpenAI-style JSON string arguments
                try:
                    args = json.loads(args) if args.strip() else {}
                except ValueError:
                    args = {}
            if not isinstance(args, dict):
                args = {}
            start_time = time.time()

            try:
                if tool_name not in TOOLS:
                    logger.info("Unknown tool called: %s", tool_name)
                    return {
                        "tool_name": tool_name,
                        "result": "",
                        "error": unknown_tool_message(tool_name),
                        "duration": time.time() - start_time,
                        "success": False,
                    }

                # Check rate limit
                if not await _rate_limiter.acheck(tool_name):
                    duration = time.time() - start_time
                    try:
                        from ..metrics import get_metrics

                        get_metrics().record_tool_execution(
                            tool_name, duration, status="rate_limited"
                        )
                    except Exception:
                        pass
                    return {
                        "tool_name": tool_name,
                        "result": "",
                        "error": f"Rate limit exceeded for {tool_name}",
                        "duration": duration,
                        "success": False,
                    }

                func = TOOLS[tool_name]["func"]
                sandbox_cfg = getattr(_runtime_config, "sandbox", None)
                sandbox_enabled = bool(getattr(sandbox_cfg, "enabled", False))
                if sandbox_enabled and _is_untrusted_skill(tool_name):
                    violations = _validate_skill_for_sandbox(tool_name)
                    if violations:
                        duration = time.time() - start_time
                        _get_security_sandbox()._log_audit(
                            "sandbox_violation",
                            {"tool": tool_name, "violations": violations},
                            severity="WARNING",
                        )
                        try:
                            from ..metrics import get_metrics

                            get_metrics().record_tool_execution(
                                tool_name, duration, status="blocked"
                            )
                        except Exception:
                            pass
                        return {
                            "tool_name": tool_name,
                            "result": "",
                            "error": f"Sandbox blocked execution: {violations}",
                            "duration": duration,
                            "success": False,
                        }

                # 2026-10-29: drop arguments the tool doesn't take; report missing ones.
                sent_args = args
                args, ignored_args, missing_args = fit_tool_arguments(func, args)
                if missing_args:
                    logger.info("Tool %s not run: missing %s", tool_name, ", ".join(missing_args))
                    return {
                        "tool_name": tool_name,
                        "result": "",
                        "error": missing_arguments_message(tool_name, func, missing_args, sent_args),
                        "duration": time.time() - start_time,
                        "success": False,
                    }
                if ignored_args:
                    logger.info("Tool %s: ignored arguments it does not take: %s", tool_name, ", ".join(ignored_args))

                # Execute the tool
                if inspect.iscoroutinefunction(func):
                    result = await func(**args)
                else:
                    pool = _get_worker_pool_manager()
                    result = await pool.submit(func, **args)
                if inspect.isawaitable(result):  # 2026-10-27: async tools behind lazy wrappers
                    result = await result
                result = str(result) + ignored_arguments_note(tool_name, func, ignored_args)

                duration = time.time() - start_time

                # Log the execution
                _tool_audit_logger.log(tool_name, user_id, duration * 1000, True)

                # Record Prometheus metrics
                try:
                    from ..metrics import get_metrics

                    get_metrics().record_tool_execution(tool_name, duration, status="success")
                except Exception:
                    pass

                return {
                    "tool_name": tool_name,
                    "result": str(result),
                    "error": "",
                    "duration": duration,
                    "success": True,
                }

            except Exception as e:
                duration = time.time() - start_time
                logger.error(f"Tool execution error ({tool_name}): {e}")

                _tool_audit_logger.log(tool_name, user_id, duration * 1000, False, str(e))

                # Record Prometheus metrics
                try:
                    from ..metrics import get_metrics

                    get_metrics().record_tool_execution(tool_name, duration, status="error")
                except Exception:
                    pass

                return {
                    "tool_name": tool_name,
                    "result": "",
                    "error": str(e),
                    "duration": duration,
                    "success": False,
                }


# Global parallel executor instance
_parallel_executor: Optional[ParallelToolExecutor] = None
_worker_pool_manager: Optional[WorkerPoolManager] = None
_security_sandbox: Optional[SecuritySandbox] = None


def get_parallel_executor(max_concurrent: int = 5, timeout: float = 30.0) -> ParallelToolExecutor:
    """Get or create the global parallel executor instance."""
    global _parallel_executor

    if _parallel_executor is None:
        _parallel_executor = ParallelToolExecutor(max_concurrent=max_concurrent, timeout=timeout)

    return _parallel_executor


def _get_worker_pool_manager() -> WorkerPoolManager:
    """Get or create worker pool manager configured from runtime config."""
    global _worker_pool_manager
    if _worker_pool_manager is None:
        cfg = getattr(_runtime_config, "worker_pool", None)
        max_workers = getattr(cfg, "max_workers", 5) if cfg else 5
        task_timeout = getattr(cfg, "task_timeout", 30) if cfg else 30
        queue_size = getattr(cfg, "queue_size", 100) if cfg else 100
        _worker_pool_manager = WorkerPoolManager(
            max_workers=max_workers,
            task_timeout=task_timeout,
            queue_size=queue_size,
        )
    return _worker_pool_manager


def _get_security_sandbox() -> SecuritySandbox:
    """Get or create security sandbox configured from runtime config."""
    global _security_sandbox
    if _security_sandbox is None:
        cfg = getattr(_runtime_config, "sandbox", None)
        policy = SecurityPolicy(
            max_memory_mb=getattr(cfg, "max_memory_mb", 256),
            max_execution_seconds=getattr(cfg, "max_time_seconds", 30),
            allow_network=getattr(cfg, "allow_network", False),
        )
        _security_sandbox = SecuritySandbox(policy=policy)
    return _security_sandbox


def _is_untrusted_skill(tool_name: str) -> bool:
    """Return True when tool looks like an external/custom skill and is not trusted."""
    if not _runtime_config or not hasattr(_runtime_config, "sandbox"):
        return False
    trusted = set(getattr(_runtime_config.sandbox, "trusted_skills", []) or [])
    if tool_name in trusted:
        return False
    return (TOOLBOX_DIR / f"{tool_name}.py").exists()


def _validate_skill_for_sandbox(tool_name: str) -> Optional[str]:
    """Validate tool source before execution when sandboxing is enabled."""
    skill_path = TOOLBOX_DIR / f"{tool_name}.py"
    if not skill_path.exists():
        return None
    source = skill_path.read_text(encoding="utf-8")
    violations = _get_security_sandbox().validate_code(source)
    if violations:
        return "; ".join(violations)
    return None



# ── 2026-10-29: fit a model's tool arguments to the tool's real signature ────
# Models often add arguments a tool doesn't take (shell(description=…)) or
# guess parameters of a tool that takes none (an agent-made tool called with
# url=, platform=, tool= … 15 times in the 2026-10-29 report). Each call failed
# with "unexpected keyword argument", was logged as ERROR and cost a tool step.
def fit_tool_arguments(func: Any, args: Dict[str, Any]) -> Tuple[Dict[str, Any], List[str], List[str]]:
    """``(args_to_pass, ignored_names, missing_required_names)`` for a call.

    Arguments the function does not accept are dropped (unless it takes
    ``**kwargs``); required parameters that are absent are reported. Internal
    keys (``_depth`` …) are kept when the function accepts them. When the
    signature can't be read, the arguments are passed unchanged.
    """
    try:
        sig = inspect.signature(func)
    except (TypeError, ValueError):
        return dict(args), [], []
    params = sig.parameters
    if any(p.kind == p.VAR_KEYWORD for p in params.values()):
        accepted = dict(args)
        ignored: List[str] = []
    else:
        names = {n for n, p in params.items() if p.kind in (p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY)}
        accepted = {k: v for k, v in args.items() if k in names}
        ignored = [k for k in args if k not in names and not str(k).startswith("_")]
    missing = [n for n, p in params.items()
               if p.default is p.empty and p.kind in (p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY)
               and n not in accepted and n not in ("self", "user_id")]
    return accepted, ignored, missing


def describe_tool_parameters(func: Any) -> str:
    """'cmd (required), user_id' — for messages to the model."""
    try:
        params = inspect.signature(func).parameters
    except (TypeError, ValueError):
        return "unknown"
    parts = [f"{n}{' (required)' if p.default is p.empty else ''}" for n, p in params.items()
             if p.kind in (p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY) and not n.startswith("_")
             and n not in ("self", "user_id")]
    return ", ".join(parts) or "none"


def ignored_arguments_note(tool_name: str, func: Any, ignored: List[str]) -> str:
    if not ignored:
        return ""
    return (f"\n[Note: {tool_name} does not take {', '.join(ignored)} — ignored. "
            f"Its arguments: {describe_tool_parameters(func)}.]")


def missing_arguments_message(tool_name: str, func: Any, missing: List[str], sent: Dict[str, Any]) -> str:
    shown = ", ".join(k for k in sent if not str(k).startswith("_")) or "no arguments"
    return (f"Tool {tool_name} was not run: missing required argument(s) {', '.join(missing)}. "
            f"Its arguments: {describe_tool_parameters(func)}. You sent: {shown}. "
            f"Call {tool_name} again with the required arguments.")


def suggest_tool_names(name: str, limit: int = 3) -> List[str]:
    """Registered tools close to ``name`` (2026-10-29): ``list_jobs`` → ``job_list``."""
    import difflib

    wanted = (name or "").strip().lower()
    if not wanted:
        return []
    names = list(TOOLS)

    def words(n: str) -> List[str]:
        return sorted(w.rstrip("s") for w in re.split(r"[_\-\s.]+", n.lower()) if w)

    out = [n for n in names if words(n) == words(wanted)]
    out += [n for n in difflib.get_close_matches(wanted, names, n=limit, cutoff=0.6) if n not in out]
    if len(out) < limit:
        key = set(words(wanted))
        out += [n for n in names if n not in out and key and key <= set(words(n))]
    return out[:limit]


def unknown_tool_message(name: str) -> str:
    """Actionable reply for a call to a tool that does not exist."""
    close = suggest_tool_names(name)
    if close:
        return f"Unknown tool: {name}. Did you mean: {', '.join(close)}? Call one of those instead."
    return f"Unknown tool: {name}. Use only the tools listed in your tool definitions."


def is_tool_independent(tool_name: str) -> bool:
    """Check if a tool can be executed in parallel (has no dependencies).

    Tools that modify shared state or have side effects should not be
    executed in parallel with other tools.
    """
    # Tools that are NOT safe for parallel execution
    dependent_tools = {
        "shell",
        "run_command",
        "delegate",
        "write_file",
        "create_file",
        "edit_file",
        "schedule",
        "cancel_schedule",
        "edit_schedule",
        "auto_schedule",
        "clear_checkpoint",
    }

    return tool_name not in dependent_tools


# ── Module-level references injected by gateway / telegram / whatsapp ──────────

_agent_registry: dict = {}  # name -> Agent  (Feature 2 / 3)
_job_queue = None  # python-telegram-bot JobQueue  (Feature 1 / 5)
_user_chat_ids: dict = {}  # user_id -> chat_id  (Feature 5 notifications)
_notification_callback = (
    None  # Callback: async fn(user_id, message) for channel-agnostic notifications
)


# ── Plugin Lifecycle Hooks ──────────────────────────────────────────────────────

# QUALITY FIX (2026-04-23): Extracted _HOOKS into HookRegistry class to reduce
# global mutable state. The module-level _HOOKS dict remains for backwards
# compatibility but is now backed by a class that can be instantiated per-test.


class HookRegistry:
    """Lifecycle hook registry with typed event support."""

    _VALID_EVENTS = frozenset(
        {"pre_llm_call", "post_llm_call", "on_session_start", "on_session_end"}
    )

    def __init__(self):
        self._hooks: dict[str, list] = {ev: [] for ev in self._VALID_EVENTS}

    def register(self, event_type: str, callback) -> str:
        if event_type not in self._VALID_EVENTS:
            return f"Error: Invalid event type '{event_type}'. Use: {', '.join(sorted(self._VALID_EVENTS))}"
        if not callable(callback):
            return "Error: Callback must be a callable function"
        if callback not in self._hooks[event_type]:
            self._hooks[event_type].append(callback)
            logger.info(f"Hook registered: {event_type} -> {callback.__name__}")
            return f"Hook registered: {event_type}"
        return f"Hook already registered for {event_type}"

    def trigger(self, event_type: str, *args, **kwargs):
        if event_type not in self._hooks:
            return []
        results = []
        for callback in list(self._hooks[event_type]):
            try:
                result = callback(*args, **kwargs)
                results.append(result)
            except Exception as e:
                logger.error(f"Hook error in {event_type}->{callback.__name__}: {e}")
                results.append({"error": str(e)})
        return results

    def list(self) -> str:
        lines = ["Registered hooks:"]
        for event_type, callbacks in self._hooks.items():
            if callbacks:
                lines.append(f"  {event_type}:")
                for cb in callbacks:
                    lines.append(f"    - {cb.__name__}")
            else:
                lines.append(f"  {event_type}: (empty)")
        return "\n".join(lines)

    def clear(self, event_type: str | None = None) -> str:
        if event_type:
            if event_type in self._hooks:
                count = len(self._hooks[event_type])
                self._hooks[event_type] = []
                return f"Cleared {count} hooks for {event_type}"
            return f"Error: Unknown event type '{event_type}'"
        for event_type in self._hooks:
            self._hooks[event_type] = []
        return "Cleared all hooks"

    def __getitem__(self, event_type: str):
        return self._hooks.get(event_type, [])

    def __contains__(self, event_type: str) -> bool:
        return event_type in self._hooks


# Backwards-compatible module-level registry
_hook_registry = HookRegistry()
_HOOKS: dict[str, list] = _hook_registry._hooks  # alias for existing code


def register_hook(event_type: str, callback) -> str:
    """Register a callback function for a lifecycle event.

    event_type: One of: pre_llm_call, post_llm_call, on_session_start, on_session_end
    callback: Function to call - signature varies by event type:
        - pre_llm_call: fn(messages: list, model: str) -> list | None (return modified messages or None)
        - post_llm_call: fn(response: str, tool_calls: list) -> tuple | None
        - on_session_start: fn(user_id: str, agent_name: str) -> None
        - on_session_end: fn(user_id: str, agent_name: str, message_count: int) -> None

    Returns:
        Success or error message.
    """
    return _hook_registry.register(event_type, callback)


def trigger_hook(event_type: str, *args, **kwargs):
    """Trigger all callbacks for a lifecycle event.

    event_type: The event type to trigger
    *args, **kwargs: Arguments passed to each callback

    Returns:
        List of results from each callback (if they return anything).
    """
    return _hook_registry.trigger(event_type, *args, **kwargs)


def list_hooks() -> str:
    """List all registered lifecycle hooks.

    Returns:
        Formatted list of registered hooks by event type.
    """
    return _hook_registry.list()


def clear_hooks(event_type: str = None) -> str:
    """Clear all hooks, or hooks for a specific event type.

    event_type: Optional specific event type to clear. If None, clears all hooks.

    Returns:
        Success message.
    """
    return _hook_registry.clear(event_type)


def set_registry(registry: dict):
    """Called by gateway.py, the CLI and the Web UI after building the agent registry.

    Fixed 2026-10-13 (v0.7.1): this used to *rebind* the module global, but
    the tool modules (swarm.py's ``delegate``, scheduler.py, …) did
    ``from .core import _agent_registry`` at import time and kept the old,
    empty dict — so every delegation answered "Agent registry not
    initialized". The dict is now updated in place, so all of them see it.
    """
    if registry is not _agent_registry:
        _agent_registry.clear()
        _agent_registry.update(registry)
    # Phase 6.1: Sync to state store for multi-worker awareness
    try:
        from ..state_store import get_state_store

        store = get_state_store()
        store.set_agent_registry(registry)
    except Exception:
        pass


def set_config(cfg):
    """Inject runtime configuration for tools, worker pool, and sandbox."""
    global _runtime_config, _worker_pool_manager, _security_sandbox
    _runtime_config = cfg
    apply_security_config(cfg)  # 2026-10-27: the settings' shell command lists
    # 2026-12-03: the ROOT switch is applied by apply_security_config above, so
    # a start-up and a settings save both take effect without a restart.
    _worker_pool_manager = None
    _security_sandbox = None
    # Phase 6.1: Initialise state store with config (triggers Redis if configured)
    try:
        from ..state_store import get_state_store

        get_state_store(config=cfg)
    except Exception:
        pass


def set_job_queue(jq):
    """Called by telegram.py after the Application is built."""
    global _job_queue
    _job_queue = jq


def set_notification_callback(callback):
    """Set the notification callback: async fn(user_id, message).

    Used by WhatsApp (and future channels) so scheduled jobs can
    send results back without depending on Telegram's bot object.
    """
    global _notification_callback
    _notification_callback = callback
    # Phase 6.1: Sync to state store
    try:
        from ..state_store import get_state_store

        store = get_state_store()
        store.set_notification_callback(callback)
    except Exception:
        pass


def register_chat_id(user_id: str, chat_id: int):
    """Store a user's Telegram chat_id so scheduled jobs can notify them."""
    _user_chat_ids[user_id] = chat_id
    # Phase 6.1: Sync to state store for multi-worker awareness
    try:
        from ..state_store import get_state_store

        store = get_state_store()
        store.set_chat_id(user_id, chat_id)
    except Exception:
        pass


# ── Core Tools ────────────────────────────────────────────────────────────────


def validate_path(path: str) -> Path:
    """Validate that path stays within workspace — prevents traversal attacks.

    2026-12-03: in ROOT mode (Settings → Security) the workspace boundary is
    off: an absolute path is used as given and a relative one is resolved
    against the workspace. Null bytes are still refused.
    """
    # Reject null bytes which can bypass path validation on some systems
    if "\x00" in path:
        raise ValueError(f"Invalid path: null bytes are not allowed")

    workspace = WORKSPACE.resolve()
    if ROOT_ACCESS:
        p = Path(path).expanduser()
        return (p if p.is_absolute() else workspace / p).resolve()
    try:
        target = (workspace / path).resolve()
        # Use is_relative_to for proper path traversal validation
        # This handles case variations and different path separators correctly
        if not target.is_relative_to(workspace):
            raise ValueError(f"Path traversal detected: {path}")
        return target
    except (ValueError, RuntimeError) as e:
        if "Path traversal detected" in str(e) or "null bytes" in str(e):
            raise
        raise ValueError(f"Invalid path: {path}") from e


def register_mcp_tool(name: str, server_name: str, func, documentation: str = "",
                      parameters: dict | None = None) -> str:
    """Register a remote tool retrieved via MCP (with its input schema, v0.7.5)."""
    global TOOLS
    local_name = f"mcp_{server_name}_{name}"
    entry = {"func": func, "desc": f"[{server_name} MCP] {documentation}"}
    if isinstance(parameters, dict) and parameters.get("type") == "object":
        entry["parameters"] = {"type": "object", "properties": parameters.get("properties") or {},
                               "required": list(parameters.get("required") or [])}
    TOOLS[local_name] = entry
    return f"MCP tool '{local_name}' registered successfully."


# -- Tool Registry -----------------------------------------------------------
# NOTE: new custom tools are added to this dict at runtime by register_tool()

TOOLS: Dict[str, dict] = {}


def _generate_schemas() -> list[dict]:
    schemas = []
    for name, info in TOOLS.items():
        func = info["func"]
        if isinstance(info.get("parameters"), dict):  # v0.7.5: MCP tools bring their own schema
            schemas.append({"type": "function", "function": {
                "name": name, "description": info["desc"] or "", "parameters": info["parameters"]}})
            continue
        try:
            sig = inspect.signature(func)
        except ValueError:
            continue

        params = {}
        required = []
        for param_name, param in sig.parameters.items():
            if param_name in ("user_id", "_depth", "context"):
                continue
            if param.kind in (inspect.Parameter.VAR_KEYWORD, inspect.Parameter.VAR_POSITIONAL):
                continue

            ptype = "string"
            if param.annotation == int:
                ptype = "integer"
            elif param.annotation == bool:
                ptype = "boolean"
            elif param.annotation == float:
                ptype = "number"

            params[param_name] = {"type": ptype, "description": ""}
            if param.default == inspect.Parameter.empty:
                required.append(param_name)

        schemas.append(
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": info["desc"] or "",
                    "parameters": {"type": "object", "properties": params, "required": required},
                },
            }
        )
    return schemas


TOOL_SCHEMAS: list[dict] = []


class _ToolFunctionsProxy(dict):
    """Proxy dict that reads tool functions from TOOLS registry."""

    def __contains__(self, key):
        return key in TOOLS

    def __getitem__(self, key):
        return TOOLS[key]["func"]

    def get(self, key, default=None):
        if key in TOOLS:
            return TOOLS[key]["func"]
        return default

    def keys(self):
        return TOOLS.keys()

    def __iter__(self):
        return iter(TOOLS)

    def __len__(self):
        return len(TOOLS)

    def items(self):
        return ((k, TOOLS[k]["func"]) for k in TOOLS)

    def values(self):
        return (TOOLS[k]["func"] for k in TOOLS)


TOOL_FUNCTIONS = _ToolFunctionsProxy()
