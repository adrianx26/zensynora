"""Docker backend - Execute commands in Docker containers."""

import logging
import os
import subprocess
import tempfile
import uuid
from pathlib import Path, PurePosixPath
from typing import Tuple

from .base import AbstractBackend, run_argv

logger = logging.getLogger(__name__)

TRANSFER_TIMEOUT_SECONDS = 30
CLEANUP_TIMEOUT_SECONDS = 5
class DockerBackend(AbstractBackend):
    """Docker container execution backend."""

    def __init__(self, config: dict = None):
        super().__init__(config)
        self.container = config.get("container", "zensynora") if config else "zensynora"
        self.image = config.get("image", "zensynora:latest") if config else "zensynora:latest"

    async def execute(self, command: str, timeout: int = 30) -> Tuple[str, int]:
        """Execute a shell command in the container; arguments are never host-shell parsed."""
        try:
            return await run_argv(
                ["docker", "exec", self.container, "sh", "-lc", command],
                timeout,
                "Docker",
            )
        except Exception as e:
            logger.error("Docker execution error: %s", e)
            return f"Error: {e}", -1

    async def _remote(self, *args: str, timeout: float = TRANSFER_TIMEOUT_SECONDS) -> bool:
        output, code = await run_argv(
            ["docker", "exec", self.container, *args],
            timeout,
            "Docker",
        )
        if code != 0:
            logger.warning(
                "Docker file operation failed (exit code %d): %s",
                code,
                output or "(no output)",
            )
        return code == 0

    async def upload(self, local_path: str, remote_path: str) -> bool:
        """Upload a host file to the container, committing it atomically."""
        temporary = None
        try:
            parent = str(PurePosixPath(remote_path).parent)
            temporary = f"{remote_path}.zensynora-{uuid.uuid4().hex}.tmp"
            if not await self._remote("mkdir", "-p", "--", parent, timeout=10):
                return False
            output, code = await run_argv(
                ["docker", "cp", str(Path(local_path).resolve()), f"{self.container}:{temporary}"],
                TRANSFER_TIMEOUT_SECONDS,
                "Docker",
            )
            if code != 0:
                logger.error(
                    "Docker upload copy failed (exit code %d): %s",
                    code,
                    output or "(no output)",
                )
                return False
            return await self._remote("mv", "--", temporary, remote_path, timeout=10)
        except Exception as e:
            logger.error("Docker upload error: %s", e)
            return False
        finally:
            if temporary:
                try:
                    await self._remote(
                        "rm", "-f", "--", temporary, timeout=CLEANUP_TIMEOUT_SECONDS
                    )
                except Exception:
                    logger.debug("Docker upload temporary-file cleanup failed", exc_info=True)

    async def download(self, remote_path: str, local_path: str) -> bool:
        """Download a container file atomically and remove partial downloads."""
        temporary = None
        try:
            destination = Path(local_path)
            destination.parent.mkdir(parents=True, exist_ok=True)
            fd, temporary = tempfile.mkstemp(
                prefix=f".{destination.name}.", suffix=".part", dir=destination.parent
            )
            os.close(fd)
            os.unlink(temporary)
            output, code = await run_argv(
                ["docker", "cp", f"{self.container}:{remote_path}", temporary],
                TRANSFER_TIMEOUT_SECONDS,
                "Docker",
            )
            if code == 0:
                os.replace(temporary, destination)
                temporary = None
            else:
                logger.error(
                    "Docker download copy failed (exit code %d): %s",
                    code,
                    output or "(no output)",
                )
            return code == 0
        except Exception as e:
            logger.error("Docker download error: %s", e)
            return False
        finally:
            if temporary:
                Path(temporary).unlink(missing_ok=True)

    def get_type(self) -> str:
        """Get backend type."""
        return "docker"

    def _check_availability(self) -> bool:
        """Check if Docker is available."""
        try:
            proc = subprocess.run(["docker", "--version"], capture_output=True, timeout=5)
            return proc.returncode == 0
        except Exception:
            return False
