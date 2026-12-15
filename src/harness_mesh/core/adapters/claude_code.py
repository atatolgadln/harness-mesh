"""Plugin-ready adapter for the Claude Code CLI."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast

from harness_mesh.core.adapters.base import BaseAgentAdapter
from harness_mesh.core.models import AgentConfig, AgentEvent, EventType, PermissionProfile


class ClaudeCodeAdapter(BaseAgentAdapter):
    """Run Claude Code in print/stream-json mode."""

    def __init__(self, config: AgentConfig) -> None:
        super().__init__(config)
        self._workdir: Path | None = None
        self._mcp_config_path: str | None = None

    def build_command(self, prompt: str, session_id: str | None = None) -> list[str]:
        """Build the CLI command for the given prompt and permission profile.
        
        This method is deterministic and unit-testable.
        """
        resume_id = session_id or self._session_id
        command = ["claude", "-p", prompt, "--output-format", "stream-json"]
        
        profile = self.config.permission_profile
        if profile == PermissionProfile.READ_ONLY:
            command.extend(["--permission-mode", "plan"])
        elif profile == PermissionProfile.WORKTREE_WRITE:
            command.extend(["--permission-mode", "acceptEdits"])
        elif profile == PermissionProfile.ASK_APPROVAL:
            command.extend(["--permission-mode", "acceptEdits"])
        elif profile == PermissionProfile.TURBO:
            command.append("--dangerously-skip-permissions")
        
        if resume_id:
            command.extend(["--resume", resume_id])
        if self.config.model and self.config.model not in ("claude-code", "default", "gpt-4"):
            command.extend(["--model", self.config.model])
        if self._mcp_config_path:
            command.extend(["--mcp-config", self._mcp_config_path])
        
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
                "Claude Code CLI 'claude' was not found. Install Claude Code and ensure "
                "the 'claude' executable is available on PATH."
            ) from exc

        stderr_task = (
            asyncio.create_task(process.stderr.read()) if process.stderr is not None else None
        )
        if process.stdout is not None:
            async for line in process.stdout:
                text = line.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                try:
                    message: Any = json.loads(text)
                except json.JSONDecodeError:
                    message = None

                if isinstance(message, dict):
                    reported_session = message.get("session_id")
                    if isinstance(reported_session, str):
                        self._session_id = reported_session
                    token = _extract_text(message)
                else:
                    token = text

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
                f"Claude Code CLI exited with status {return_code}"
                + (f": {detail}" if detail else "")
            )

    async def stop(self) -> None:
        self._running = False
        self._workdir = None
        self._mcp_config_path = None


def _extract_text(message: dict[str, Any]) -> str:
    """Extract streamed text while ignoring non-text stream-json metadata."""
    event = message.get("event")
    if isinstance(event, dict):
        delta = event.get("delta")
        if isinstance(delta, dict) and isinstance(delta.get("text"), str):
            return cast(str, delta["text"])

    content = message.get("content")
    if isinstance(content, list):
        return "".join(
            block["text"]
            for block in content
            if isinstance(block, dict) and isinstance(block.get("text"), str)
        )

    result = message.get("result")
    return result if isinstance(result, str) else ""
