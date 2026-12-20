"""WSL2 backend - Execute commands in a WSL2 Linux environment."""

import logging
import os
import re
import subprocess
import tempfile
import uuid
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Tuple

from .base import AbstractBackend, run_argv

logger = logging.getLogger(__name__)

TRANSFER_TIMEOUT_SECONDS = 30
CLEANUP_TIMEOUT_SECONDS = 5
class WSL2Backend(AbstractBackend):
    """WSL2 (Windows Subsystem for Linux) execution backend."""

    def __init__(self, config: dict = None):
        super().__init__(config)
        self.distro = config.get("distro", "Ubuntu") if config else "Ubuntu"

    def _wsl(self, *args: str) -> list[str]:
        return ["wsl", "--distribution", self.distro, "--exec", *args]

    async def execute(self, command: str, timeout: int = 30) -> Tuple[str, int]:
        """Execute a shell command in WSL; command text is passed as one argv item."""
        try:
            return await run_argv(self._wsl("sh", "-lc", command), timeout, "WSL")
        except Exception as e:
            logger.error("WSL2 execution error: %s", e)
            return f"Error: {e}", -1

    async def _remote(self, *args: str, timeout: float = TRANSFER_TIMEOUT_SECONDS) -> bool:
        output, code = await run_argv(self._wsl(*args), timeout, "WSL")
        if code != 0:
            logger.warning(
                "WSL2 file operation failed (exit code %d): %s",
                code,
                output or "(no output)",
            )
        return code == 0

    async def upload(self, local_path: str, remote_path: str) -> bool:
        """Upload a host file to WSL, committing the remote file atomically."""
        temporary = None
        try:
            remote = self._convert_to_wsl_path(remote_path)
            parent = str(PurePosixPath(remote).parent)
            temporary = f"{remote}.zensynora-{uuid.uuid4().hex}.tmp"
            local = Path(local_path).resolve()
            source = self._convert_to_wsl_path(str(local))
            if not await self._remote("mkdir", "-p", "--", parent, timeout=10):
                return False
            copied = await self._remote(
                "cp", "--", source, temporary, timeout=TRANSFER_TIMEOUT_SECONDS
            )
            if not copied:
                return False
            moved = await self._remote("mv", "--", temporary, remote, timeout=10)
            return moved
        except Exception as e:
            logger.error("WSL2 upload error: %s", e)
            return False
        finally:
            if temporary:
                try:
                    await self._remote(
                        "rm", "-f", "--", temporary, timeout=CLEANUP_TIMEOUT_SECONDS
                    )
                except Exception:
                    logger.debug("WSL upload temporary-file cleanup failed", exc_info=True)

    async def download(self, remote_path: str, local_path: str) -> bool:
        """Download a WSL file to a sibling temporary file and replace on success."""
        temporary = None
        try:
            remote = self._convert_to_wsl_path(remote_path)
            destination = Path(local_path)
            destination.parent.mkdir(parents=True, exist_ok=True)
            fd, temporary = tempfile.mkstemp(
                prefix=f".{destination.name}.", suffix=".part", dir=destination.parent
            )
            os.close(fd)
            os.unlink(temporary)
            target = self._convert_to_wsl_path(str(Path(temporary).resolve()))
            copied = await self._remote(
                "cp", "--", remote, target, timeout=TRANSFER_TIMEOUT_SECONDS
            )
            if copied:
                os.replace(temporary, destination)
                temporary = None
            return copied
        except Exception as e:
            logger.error("WSL2 download error: %s", e)
            return False
        finally:
            if temporary:
                Path(temporary).unlink(missing_ok=True)

    @staticmethod
    def _convert_to_wsl_path(path: str) -> str:
        """Map rooted Windows drive paths to /mnt/<drive>; preserve Linux paths."""
        if path.startswith("\\\\"):
            raise ValueError("UNC paths cannot be converted to WSL drive paths")
        windows_path = PureWindowsPath(path)
        if windows_path.drive:
            if not windows_path.root or not re.fullmatch(r"[A-Za-z]:", windows_path.drive):
                raise ValueError(f"Unsupported Windows path: {path}")
            suffix = "/".join(windows_path.parts[1:])
            return f"/mnt/{windows_path.drive[0].lower()}/{suffix}".rstrip("/") or (
                f"/mnt/{windows_path.drive[0].lower()}"
            )
        return path.replace("\\", "/")

    def get_type(self) -> str:
        """Get backend type."""
        return "wsl2"

    def _check_availability(self) -> bool:
        """Check if WSL2 is available."""
        try:
            proc = subprocess.run(["wsl", "--list"], capture_output=True, timeout=5)
            return proc.returncode == 0 and self.distro.lower() in proc.stdout.decode().lower()
        except Exception:
            return False
