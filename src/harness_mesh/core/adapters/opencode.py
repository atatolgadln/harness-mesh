"""Adapter for OpenCode's CLI runner."""

from __future__ import annotations

import asyncio
import os
import shutil
from collections.abc import AsyncIterator
from pathlib import Path

from harness_mesh.core.adapters.base import BaseAgentAdapter
from harness_mesh.core.models import AgentConfig, AgentEvent, EventType


def _find_opencode_binary() -> str:
    """Resolve the native ``opencode.exe`` on Windows (avoiding .CMD multiline bugs)."""
    appdata = os.environ.get("APPDATA")
    if appdata:
        native = (
            Path(appdata)
            / "npm"
            / "node_modules"
            / "@opencode"
            / "cli"
            / "bin"
            / "opencode.exe"
        )
        if native.is_file():
            return str(native)
    return shutil.which("opencode") or "opencode"


class OpenCodeAdapter(BaseAgentAdapter):
    """Run OpenCode with the configured model and stream output."""

    def __init__(self, config: AgentConfig) -> None:
        super().__init__(config)
        self._workdir: Path | None = None

    async def start(self, workdir: str, mcp_config_path: str | None = None) -> None:
        self._workdir = Path(workdir).resolve()
        self._running = True

    async def send(
        self, prompt: str, session_id: str | None = None
    ) -> AsyncIterator[AgentEvent]:
        if not self._running or self._workdir is None:
            raise RuntimeError(f"Agent {self.config.id} not started")

        opencode_bin = _find_opencode_binary()
        command = [opencode_bin, "run", "-m", self.config.model, prompt]
        try:
            process = await asyncio.create_subprocess_exec(
                *command,
                cwd=str(self._workdir),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except FileNotFoundError as exc:
            raise RuntimeError(
                "OpenCode CLI 'opencode' was not found. Install OpenCode and ensure "
                "the 'opencode' executable is available on PATH."
            ) from exc

        stderr_task = (
            asyncio.create_task(process.stderr.read()) if process.stderr is not None else None
        )
        if process.stdout is not None:
            async for line in process.stdout:
                token = line.decode("utf-8", errors="replace").rstrip("\r\n")
                if token:
                    yield AgentEvent(
                        type=EventType.TOKEN,
                        agent_id=self.config.id,
                        task_id="",
                        payload={"token": token},
                    )

        return_code = await process.wait()
        stderr = await stderr_task if stderr_task is not None else b""
        if return_code:
            detail = stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(
                f"OpenCode CLI exited with status {return_code}"
                + (f": {detail}" if detail else "")
            )

    async def stop(self) -> None:
        self._running = False
        self._workdir = None
