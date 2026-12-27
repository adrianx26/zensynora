"""MyClaw - Personal AI Agent

Task Timer Integration (v3):
---------------------------
The agent now includes automatic task timing with the following features:
- 300-second maximum timeout for any user question
- Status updates at 60s, 120s, 180s, and 240s thresholds
- Automatic task failure and logging at 300s
- User notifications at each threshold with diagnostic information

The timer starts automatically when agent.think() is called and tracks:
  1. Memory loading
  2. Knowledge base search
  3. System prompt building
  4. LLM call
  5. Tool execution (if needed)
  6. Response generation

Configuration:
- Logs are stored in ~/.myclaw/task_logs/
- Thresholds are configurable via TaskThresholdConfig
- Status updates are printed to console with color coding
"""
__version__ = "0.8.11a0"
__release_stage__ = "ALFA"

import logging
import os
import sys
from typing import Optional

logger = logging.getLogger(__name__)


def load_env_file(path=None) -> int:
    """Load the release-local .env without overwriting the process environment.

    Docker Compose already supplies these variables. Traditional installs and
    direct CLI use need the same behaviour, and loading here happens before
    configuration is imported.
    """
    from pathlib import Path

    if path is None:
        configured = os.environ.get("MYCLAW_ENV_FILE")
        path = Path(configured) if configured else Path(__file__).resolve().parent.parent / ".env"
    path = Path(path)
    if not path.is_file():
        return 0

    loaded = 0
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip()
        if not key or key in os.environ:
            continue
        quote = value[0] if value[:1] in ("'", '"') else ""
        if quote:
            end = value.find(quote, 1)
            if end < 0:
                continue
            trailing = value[end + 1:].strip()
            if trailing and not trailing.startswith("#"):
                continue
            value = value[1:end]
        else:
            value = value.split(" #", 1)[0].rstrip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        os.environ[key] = value
        loaded += 1
    return loaded


load_env_file()


# ── Centralised application bootstrapper ───────────────────────────────────
#
# Entry points (cli.py, onboard.py, deploy.py) previously duplicated
# logging configuration, config loading, and graceful-shutdown wiring.
# ``init_app()`` consolidates these steps so each script can invoke a
# single call and inherit consistent behaviour.
#
# Usage:
#     from myclaw import init_app
#     init_app()


def init_app(
    log_level: Optional[int] = None,
    log_file: Optional[str] = None,
) -> None:
    """Centralised application bootstrapping for all entry points.

    Performs the following in order:
      1. Configure logging via ``myclaw.logging.configure_logging``.
      2. Install graceful-shutdown handlers (SIGINT / SIGTERM / atexit).
      3. Verify that the myclaw config directory exists.

    Args:
        log_level: Logging level (defaults to ``logging.INFO`` or the
                   ``MYCLAW_LOG_LEVEL`` environment variable).
        log_file: Optional path for a log file output.

    Raises:
        SystemExit: If the Python version is below 3.11.5.
    """
    if log_level is None:
        env_level = __import__("os").environ.get("MYCLAW_LOG_LEVEL", "INFO")
        log_level = getattr(logging, env_level.upper(), logging.INFO)

    # 1. Centralised logging (uses structured formatter with PII scrubbing).
    # Since 0.7.0 a size-limited JSON log is written to ~/.myclaw/logs/
    # zensynora.log by default so the medic/doctor can analyse recent errors.
    # Override with MYCLAW_LOG_FILE=<path>, disable with MYCLAW_LOG_FILE=off.
    if log_file is None:
        env_file = __import__("os").environ.get("MYCLAW_LOG_FILE", "").strip()
        if env_file.lower() in ("off", "none", "0", "false"):
            log_file = None
        elif env_file:
            log_file = env_file
        else:
            from pathlib import Path as _P
            log_file = str(_P.home() / ".myclaw" / "logs" / "zensynora.log")
    from .logging_config import configure_logging as _configure_logging
    try:
        _configure_logging(level=log_level, log_file=log_file)
    except OSError:
        # Read-only home or similar: keep console logging only.
        _configure_logging(level=log_level, log_file=None)

    # 2. Graceful-shutdown handlers
    _install_shutdown_handlers()

    # cmd= lets the doctor tell service starts (gateway, webui) from short CLI
    # commands when it looks for crash loops (myclaw/doctor/logscan.py).
    _argv = __import__("sys").argv
    _cmd = next((a for a in _argv[1:] if not a.startswith("-")), "") if len(_argv) > 1 else ""
    logger.info("ZenSynora v%s initialised (log_level=%s, cmd=%s)", __version__,
                logging.getLevelName(log_level), _cmd)


def _install_shutdown_handlers() -> None:
    """Register signal handlers and atexit hooks for graceful shutdown."""
    import atexit
    import signal

    def _graceful_shutdown() -> None:
        # At interpreter exit the log streams may already be closed (pytest,
        # piped output): don't print "--- Logging error ---" tracebacks then.
        logging.raiseExceptions = False
        logger.info("Shutting down gracefully...")
        # Close shared aiohttp session
        try:
            from .aiohttp_session import close_aiohttp_session
            close_aiohttp_session()
        except Exception as exc:
            logger.debug("Error closing aiohttp session: %s", exc)
        # Close HTTP client pool
        try:
            from . import provider
            if hasattr(provider, "HTTPClientPool"):
                import asyncio
                try:
                    asyncio.get_running_loop()
                except RuntimeError:
                    # No loop running (atexit / plain CLI) — safe to run close().
                    asyncio.run(provider.HTTPClientPool.close())
                # If a loop is still running (signal inside uvicorn/telegram),
                # the server's own shutdown closes its clients; creating the
                # coroutine here would only leak an "never awaited" warning.
        except Exception as exc:
            logger.debug("Error closing HTTP pool: %s", exc)
        # Close SQLite pool
        try:
            from . import memory
            if hasattr(memory, "SQLitePool"):
                memory.SQLitePool.close_all()
        except Exception as exc:
            logger.debug("Error closing SQLite pool: %s", exc)
        # Close state store
        try:
            from .state_store import reset_state_store
            reset_state_store()
        except Exception as exc:
            logger.debug("Error resetting state store: %s", exc)
        logger.info("Graceful shutdown complete")

    def _signal_handler(signum: int, frame) -> None:  # noqa: ARG001
        logger.info("Received signal %d, initiating graceful shutdown...", signum)
        _graceful_shutdown()
        sys.exit(0)

    signal.signal(signal.SIGINT, _signal_handler)
    signal.signal(signal.SIGTERM, _signal_handler)
    atexit.register(_graceful_shutdown)


# Export task timer for external use
from .task_timer import (
    TaskTimerOrchestrator,
    TaskThresholdConfig,
    TaskStatus,
    get_task_timer_orchestrator,
)

__all__ = [
    "init_app",
    "TaskTimerOrchestrator",
    "TaskThresholdConfig",
    "TaskStatus",
    "get_task_timer_orchestrator",
]
