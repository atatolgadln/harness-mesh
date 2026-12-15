"""Adapter for the official GitHub Copilot CLI."""

from __future__ import annotations

import asyncio
import shutil
from collections.abc import AsyncIterator
from pathlib import Path

from harness_mesh.core.adapters.base import BaseAgentAdapter
from harness_mesh.core.models import AgentConfig, AgentEvent, EventType, PermissionProfile


class CopilotAdapter(BaseAgentAdapter):
    """Run Copilot CLI prompts and stream its output."""

    def __init__(self, config: AgentConfig) -> None:
        super().__init__(config)
        self._workdir: Path | None = None
        self._mcp_config_path: str | None = None

    def build_command(self, prompt: str, session_id: str | None = None) -> list[str]:
        """Build the CLI command for the given prompt and permission profile.
        
        This method is deterministic and unit-testable.
        """
        resume_id = session_id or self._session_id
        copilot_bin = shutil.which("copilot") or "copilot"
        command = [copilot_bin, "-p", prompt, "-s"]
        if resume_id:
            command.append(f"--resume={resume_id}")
        else:
            command.append("--trust-folder")
        if self.config.model and self.config.model not in ("copilot", "default", "gpt-4"):
            command.extend(["--model", self.config.model])
        if self._mcp_config_path:
            command.extend(["--additional-mcp-config", f"@{self._mcp_config_path}"])

        profile = self.config.permission_profile
        if profile == PermissionProfile.READ_ONLY:
            command.extend(
                [
                    "--allow-tool=harness-mesh",
                    "--deny-tool=write",
                    "--deny-tool=shell",
                    "--deny-tool=harness-mesh(run_verify)",
                    "--deny-tool=harness-mesh(merge_worktree)",
                    "--deny-tool=harness-mesh(update_scratchpad)",
                    "--deny-tool=harness-mesh(update_task_status)",
                    "--deny-tool=harness-mesh(update_plan_steps)",
                ]
            )
        elif profile == PermissionProfile.WORKTREE_WRITE:
            command.extend(
                [
                    "--allow-tool=write",
                    "--add-dir",
                    str(self._workdir) if self._workdir else ".",
                    "--allow-tool=harness-mesh",
                ]
            )
        elif profile == PermissionProfile.TURBO:
            command.extend(["--allow-all", "--add-dir", str(self._workdir) if self._workdir else "."])
        elif profile == PermissionProfile.ASK_APPROVAL:
            command.append("--assisted-approval")

        return command

    async def start(self, workdir: str, mcp_config_path: str | None = None) -> None:
        self._workdir = Path(workdir).resolve()
        self._mcp_config_path = mcp_config_path
        self._running = True

    async def send(
        self, prompt: str, session_id: str | None = None
    ) -> AsyncIterator[AgentEvent]:
        if not self._running or self._workdir is None:
            raise RuntimeError(f"Agent {self.config.id} not started")

        command = self.build_command(prompt, session_id)
        if session_id:
            self._session_id = session_id

        try:
            process = await asyncio.create_subprocess_exec(
                *command,
                cwd=str(self._workdir),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=10 * 1024 * 1024,
            )
        except FileNotFoundError as exc:
            raise RuntimeError(
                "GitHub Copilot CLI 'copilot' was not found. Install the official "
                "GitHub Copilot CLI and ensure it is available on PATH."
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
                        session_id=self._session_id,
                        payload={"token": token},
                    )

        return_code = await process.wait()
        stderr = await stderr_task if stderr_task is not None else b""
        if return_code:
            detail = stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(
                f"Copilot CLI exited with status {return_code}"
                + (f": {detail}" if detail else "")
            )

    async def stop(self) -> None:
        self._running = False
        self._workdir = None
        self._mcp_config_path = None
