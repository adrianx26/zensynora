"""Legacy source checks and best-effort runner for trusted Python code.

This module does not provide an OS security boundary. Its source checks are
heuristics and its subprocess limits are platform-dependent. Untrusted tools
must use ``myclaw.tools.tool_sandbox``; secure execution is refused here by
default.
"""

import asyncio
import hashlib
import logging
import os
import signal
import subprocess
import tempfile
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Callable

from .audit_log import TamperEvidentAuditLog

logger = logging.getLogger(__name__)

try:
    import resource
except ImportError:  # pragma: no cover - platform-specific
    resource = None

SANDBOX_DIR = Path.home() / ".myclaw" / "sandbox"
SANDBOX_DIR.mkdir(parents=True, exist_ok=True)


@dataclass
class SecurityPolicy:
    """Legacy best-effort limits; these settings do not isolate untrusted code."""
    max_memory_mb: int = 256
    max_cpu_percent: int = 50
    max_execution_seconds: int = 30
    max_file_size_mb: int = 10
    max_processes: int = 5
    allow_network: bool = False
    allow_file_write: bool = False
    allowed_paths: List[str] = field(default_factory=list)
    blocked_imports: List[str] = field(default_factory=list)
    blocked_modules: List[str] = field(default_factory=list)


@dataclass
class ExecutionResult:
    """Result of sandboxed execution."""
    success: bool
    output: str = ""
    error: Optional[str] = None
    exit_code: Optional[int] = None
    execution_time_seconds: float = 0.0
    memory_used_mb: float = 0.0
    return_value: Any = None
    sandbox_violations: List[str] = field(default_factory=list)


@dataclass
class AuditEntry:
    """Security audit log entry."""
    timestamp: datetime
    event_type: str
    details: Dict[str, Any]
    severity: str = "INFO"


class SecuritySandbox:
    """Legacy validator plus an opt-in subprocess runner for trusted code.

    ``validate_code`` is a source heuristic, not enforcement. ``execute_code``
    refuses untrusted code unless a caller explicitly marks it trusted. For
    untrusted tools, use the OS-isolated runner in ``myclaw.tools.tool_sandbox``.
    """
    
    DEFAULT_POLICY = SecurityPolicy(
        max_memory_mb=256,
        max_cpu_percent=50,
        max_execution_seconds=30,
        max_file_size_mb=10,
        max_processes=5,
        allow_network=False,
        allow_file_write=False,
        allowed_paths=[str(Path.home() / ".myclaw" / "workspace")],
        blocked_imports=["os.system", "subprocess.Popen", "ctypes", "winreg", "socket"],
        blocked_modules=["ctypes", "winreg", "multiprocessing"]
    )
    
    def __init__(self, policy: Optional[SecurityPolicy] = None):
        self._policy = policy or self.DEFAULT_POLICY
        self._audit_log: List[AuditEntry] = []
        self._audit_backend = TamperEvidentAuditLog(
            log_path=SANDBOX_DIR / "sandbox_audit.log.jsonl"
        )
        self._active_executions: Dict[str, subprocess.Popen] = {}
    
    @property
    def policy(self) -> SecurityPolicy:
        return self._policy
    
    def update_policy(self, **kwargs):
        """Update security policy settings."""
        for key, value in kwargs.items():
            if hasattr(self._policy, key):
                setattr(self._policy, key, value)
        self._log_audit("policy_update", {"changes": kwargs})
    
    def _log_audit(self, event_type: str, details: Dict[str, Any], severity: str = "INFO"):
        """Log a security audit entry."""
        entry = AuditEntry(
            timestamp=datetime.now(),
            event_type=event_type,
            details=details,
            severity=severity
        )
        self._audit_log.append(entry)
        self._audit_backend.append(
            event_type=event_type,
            details=details,
            severity=severity,
        )
        
        if len(self._audit_log) > 1000:
            self._audit_log = self._audit_log[-500:]
        
        logger.debug(f"Sandbox audit: {event_type} - {severity}")
    
    def validate_code(self, code: str) -> List[str]:
        """Return heuristic warnings for suspicious source; this is not a boundary.
        
        Args:
            code: Python code to validate
            
        Returns:
            List of security violation messages
        """
        violations = []
        
        for blocked in self._policy.blocked_imports:
            if blocked in code:
                violations.append(f"Blocked import: {blocked}")
        
        for blocked in self._policy.blocked_modules:
            if f"import {blocked}" in code or f"from {blocked}" in code:
                violations.append(f"Blocked module: {blocked}")
        
        dangerous_patterns = [
            (r"__import__\s*\(", "Dynamic import"),
            (r"eval\s*\(", "eval() usage"),
            (r"exec\s*\(", "exec() usage"),
            (r"os\.system\s*\(", "os.system() call"),
            (r"subprocess\.run\s*\(.*shell\s*=\s*True", "shell=True in subprocess"),
            (r"open\s*\([^)]*['\"].*['\"].*['\"].*['\"]", "unsafe file open"),
            (r"shutil\.rmtree\s*\(", "shutil.rmtree() call"),
            (r"os\.remove\s*\(", "os.remove() call"),
            (r" pathlib.*\.unlink\s*\(", "file deletion"),
        ]
        
        for pattern, description in dangerous_patterns:
            import re
            if re.search(pattern, code):
                violations.append(f"Dangerous pattern: {description}")
        
        if not self._policy.allow_file_write:
            write_patterns = [r"open\s*\([^)]*['\"].*['\"].*['\"].*['\"]", r"Path.*\.touch\s*\("]
            for pattern in write_patterns:
                if re.search(pattern, code, re.DOTALL):
                    violations.append("File write not allowed in sandbox")
                    break
        
        return violations
    
    def execute_code(
        self,
        code: str,
        timeout: Optional[int] = None,
        capture_output: bool = True,
        *,
        trusted: bool = False,
    ) -> ExecutionResult:
        """Run explicitly trusted code in a best-effort child process.
        
        Args:
            code: Python code to execute
            timeout: Execution deadline, capped by the configured policy limit.
            capture_output: Whether to capture stdout/stderr
            trusted: Must be true; this runner is not safe for untrusted code.
            
        Returns:
            ExecutionResult with execution details
        """
        import time
        start_time = time.time()

        if not trusted:
            logger.warning("Refusing untrusted execution through the legacy SecuritySandbox")
            try:
                self._log_audit(
                    "untrusted_execution_refused",
                    {"reason": "legacy runner does not isolate untrusted code"},
                    "WARNING",
                )
            except Exception:
                logger.warning("Could not persist sandbox refusal audit event", exc_info=True)
            return ExecutionResult(
                success=False,
                error=(
                    "Legacy SecuritySandbox does not isolate untrusted code. "
                    "Use myclaw.tools.tool_sandbox for untrusted tools."
                ),
            )

        policy_timeout = max(1, min(3600, int(self._policy.max_execution_seconds)))
        timeout = policy_timeout if timeout is None else max(1, min(int(timeout), policy_timeout))

        with tempfile.TemporaryDirectory(dir=SANDBOX_DIR) as tmpdir:
            script_path = Path(tmpdir) / "sandbox_script.py"
            
            sandbox_wrapper = self._create_sandbox_wrapper(code)
            script_path.write_text(sandbox_wrapper, encoding="utf-8")
            
            try:
                process = self._run_in_sandbox(script_path, timeout, tmpdir, capture_output)
                execution_id = str(script_path)
                self._active_executions[execution_id] = process

                try:
                    stdout, stderr = process.communicate(timeout=timeout)
                finally:
                    self._active_executions.pop(execution_id, None)
                
                execution_time = time.time() - start_time
                
                if capture_output:
                    output = (stdout or b"").decode("utf-8", errors="replace")
                    error = (stderr or b"").decode("utf-8", errors="replace")
                else:
                    output = ""
                    error = ""
                
                success = process.returncode == 0
                
                return ExecutionResult(
                    success=success,
                    output=output,
                    error=error if not success else None,
                    exit_code=process.returncode,
                    execution_time_seconds=execution_time
                )
                
            except subprocess.TimeoutExpired:
                self._terminate_process(process)
                self._log_audit("execution_timeout", {"timeout": timeout}, "WARNING")
                return ExecutionResult(
                    success=False,
                    error=f"Execution timed out after {timeout}s",
                    execution_time_seconds=timeout
                )
            except Exception as e:
                logger.error(f"Sandbox execution error: {e}")
                return ExecutionResult(
                    success=False,
                    error=str(e),
                    execution_time_seconds=time.time() - start_time
                )
            finally:
                try:
                    script_path.unlink(missing_ok=True)
                except Exception:
                    pass
    
    def _create_sandbox_wrapper(self, code: str) -> str:
        """Return trusted source unchanged; no Python-level filter is a sandbox."""
        return code
    
    def _indent_code(self, code: str, spaces: int) -> str:
        """Indent code by specified spaces."""
        indent = " " * spaces
        return "\n".join(
            indent + line if line.strip() else ""
            for line in code.split("\n")
        )
    
    def _run_in_sandbox(
        self,
        script_path: Path,
        timeout: Optional[int],
        tmpdir: str,
        capture_output: bool = True,
    ) -> subprocess.Popen:
        """Run trusted script with best-effort platform resource limits."""
        
        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["PYTHONPATH"] = ""
        
        options: Dict[str, Any] = {}
        if os.name == "nt":
            options["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            options["start_new_session"] = True
            if resource is not None:
                options["preexec_fn"] = lambda: self._set_resource_limits(timeout)
        return subprocess.Popen(
            [sys.executable, str(script_path)],
            stdout=subprocess.PIPE if capture_output else subprocess.DEVNULL,
            stderr=subprocess.PIPE if capture_output else subprocess.DEVNULL,
            cwd=tmpdir,
            env=env,
            **options,
        )

    def _set_resource_limits(self, timeout: Optional[int] = None):
        """Apply best-effort Unix resource limits to trusted child code."""
        if resource is None:
            return
        try:
            max_mem = max(1, self._policy.max_memory_mb) * 1024 * 1024
            resource.setrlimit(resource.RLIMIT_AS, (max_mem, max_mem))
            cpu_seconds = max(1, int(timeout or self._policy.max_execution_seconds))
            resource.setrlimit(
                resource.RLIMIT_CPU,
                (cpu_seconds, cpu_seconds)
            )
            if hasattr(resource, "RLIMIT_NPROC"):
                max_processes = max(1, self._policy.max_processes)
                resource.setrlimit(resource.RLIMIT_NPROC, (max_processes, max_processes))
            if hasattr(resource, "RLIMIT_FSIZE"):
                max_file_size = max(1, self._policy.max_file_size_mb) * 1024 * 1024
                resource.setrlimit(resource.RLIMIT_FSIZE, (max_file_size, max_file_size))
        except Exception as e:
            logger.warning(f"Failed to set resource limits: {e}")

    @staticmethod
    def _terminate_process(process: subprocess.Popen) -> None:
        """Stop and reap a timed-out child, including its POSIX process group."""
        try:
            if process.poll() is None:
                if os.name != "nt":
                    os.killpg(process.pid, signal.SIGKILL)
                else:
                    process.kill()
            process.communicate(timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            try:
                process.kill()
                process.communicate(timeout=5)
            except Exception:
                pass
    
    def terminate_all(self) -> int:
        """Terminate all active sandboxed executions."""
        count = 0
        for path, process in list(self._active_executions.items()):
            try:
                self._terminate_process(process)
                count += 1
            except Exception:
                try:
                    process.kill()
                    count += 1
                except Exception:
                    pass
        
        self._log_audit("terminate_all", {"count": count})
        return count
    
    def get_audit_log(self, limit: int = 100) -> List[Dict[str, Any]]:
        """Get security audit log entries."""
        persisted = self._audit_backend.read_entries(limit=limit)
        if persisted:
            return persisted
        return [
            {
                "timestamp": e.timestamp.isoformat(),
                "event_type": e.event_type,
                "severity": e.severity,
                "details": e.details
            }
            for e in self._audit_log[-limit:]
        ]

    def clear_audit_log(self) -> None:
        """Clear sandbox persistent audit log."""
        self._audit_backend.clear()
        self._audit_log = []

    def get_stats(self) -> Dict[str, Any]:
        """Get current sandbox runtime stats."""
        return {
            "active_executions": len(self._active_executions),
            "memory_audit_entries": len(self._audit_log),
            "policy": {
                "max_memory_mb": self._policy.max_memory_mb,
                "max_execution_seconds": self._policy.max_execution_seconds,
                "allow_network": self._policy.allow_network,
            },
            "audit_integrity": self._audit_backend.verify_integrity(),
        }


class SandboxedFunction:
    """Legacy decorator retained for compatibility; invocations fail closed.
    
    Usage:
        @SandboxedFunction(max_time=5)
        def dangerous_operation(data):
            ...

    The implementation cannot transfer a function and its closure safely to
    the child process. Use ``myclaw.tools.tool_sandbox`` for untrusted tools.
    """
    
    def __init__(
        self,
        max_memory_mb: int = 128,
        max_time_seconds: int = 10,
        policy: Optional[SecurityPolicy] = None
    ):
        self._max_memory = max_memory_mb
        self._max_time = max_time_seconds
        self._sandbox = SecuritySandbox(policy or SecurityPolicy(
            max_memory_mb=max_memory_mb,
            max_execution_seconds=max_time_seconds
        ))
    
    def __call__(self, func: Callable) -> Callable:
        """Decorator call."""
        def wrapper(*args, **kwargs):
            import sys
            code = f"""import json
result = None
try:
    result = {func.__name__}(*args, **kwargs)
except Exception as e:
    print(f"ERROR: {{e}}", file=sys.stderr)
    raise
print(f"RESULT: {{json.dumps(result) if result is not None else 'None'}}")
"""
            result = self._sandbox.execute_code(code, timeout=self._max_time)
            
            if result.success:
                return result.return_value
            else:
                raise RuntimeError(result.error or "Sandbox execution failed")
        
        return wrapper


def create_sandbox(
    max_memory_mb: int = 256,
    max_time_seconds: int = 30,
    allow_network: bool = False
) -> SecuritySandbox:
    """Create a configured legacy source checker and trusted-code runner.
    
    Args:
        max_memory_mb: Maximum memory in MB
        max_time_seconds: Maximum execution time
        allow_network: Whether to allow network access
        
    Returns:
        Configured legacy runner. It is not safe for untrusted code.
    """
    policy = SecurityPolicy(
        max_memory_mb=max_memory_mb,
        max_execution_seconds=max_time_seconds,
        allow_network=allow_network
    )
    return SecuritySandbox(policy)


async def execute_in_sandbox(
    code: str,
    timeout: int = 30,
    **kwargs
) -> ExecutionResult:
    """Async wrapper for the legacy runner; refuses untrusted code by default.
    
    Args:
        code: Python code to execute
        timeout: Execution timeout
        **kwargs: Additional sandbox options
        
    Returns:
        ExecutionResult
    """
    sandbox = create_sandbox(**kwargs)
    loop = asyncio.get_event_loop()
    
    return await loop.run_in_executor(
        None,
        lambda: sandbox.execute_code(code, timeout=timeout)
    )


__all__ = [
    "SecurityPolicy",
    "ExecutionResult",
    "AuditEntry",
    "SecuritySandbox",
    "SandboxedFunction",
    "create_sandbox",
    "execute_in_sandbox",
]
