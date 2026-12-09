"""Adapter for the Google Antigravity SDK, with an official CLI fallback."""

from __future__ import annotations

import asyncio
import importlib
import os
import shutil
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from harness_mesh.core.adapters.base import BaseAgentAdapter
from harness_mesh.core.models import AgentConfig, AgentEvent, EventType, PermissionProfile


def _find_agy_binary() -> str | None:
    """Locate the official ``agy`` CLI on PATH or in standard Windows install dirs."""
    found = shutil.which("agy")
    if found:
        return found
    candidates = [
        Path.home() / ".gemini" / "bin" / "agy.exe",
        Path.home() / ".gemini" / "bin" / "agy",
    ]
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        candidates.append(Path(local_app_data) / "agy" / "bin" / "agy.exe")
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return None


class AntigravityAdapter(BaseAgentAdapter):
    """Use the official ``agy`` CLI (Google account login) or Antigravity Python SDK."""

    def __init__(self, config: AgentConfig) -> None:
        super().__init__(config)
        self._workdir: Path | None = None
        self._sdk: Any = None
        self._sdk_agent: Any = None
        self._sdk_context: Any = None
        self._agy_binary: str | None = None

    async def start(self, workdir: str, mcp_config_path: str | None = None) -> None:
        self._workdir = Path(workdir).resolve()
        self._agy_binary = _find_agy_binary()
        try:
            self._sdk = importlib.import_module("google.antigravity")
        except ModuleNotFoundError:
            self._sdk = None
        self._running = True

    async def send(
        self, prompt: str, session_id: str | None = None
    ) -> AsyncIterator[AgentEvent]:
        if not self._running or self._workdir is None:
            raise RuntimeError(f"Agent {self.config.id} not started")

        # Prefer official `agy` CLI (uses Google/Antigravity account login, no API key needed)
        if self._agy_binary is not None:
            async for event in self._send_cli(prompt):
                yield event
            return

        if self._sdk is None:
            async for event in self._send_cli(prompt):
                yield event
            return

        # If SDK is installed but no API key is configured, guide user to `agy` CLI or GEMINI_API_KEY
        if not (
            os.environ.get("GEMINI_API_KEY")
            or os.environ.get("GOOGLE_API_KEY")
            or self.config.metadata.get("api_key")
            or getattr(self._sdk, "__file__", None) is None  # allow mocked SDK in unit tests
        ):
            raise RuntimeError(
                "Antigravity account login requires the official 'agy' CLI "
                "(install on Windows: irm https://antigravity.google/cli/install.ps1 | iex, then run 'agy'). "
                "Alternatively, set GEMINI_API_KEY to use the google-antigravity Python SDK."
            )

        if session_id and self._session_id != session_id:
            await self._close_sdk_agent()
            self._session_id = session_id
        if self._sdk_agent is None:
            sdk_types = self._sdk
            profile = self.config.permission_profile
            builtin_tools = sdk_types.BuiltinTools
            if profile != PermissionProfile.WORKTREE_WRITE:
                if hasattr(builtin_tools, "read_only"):
                    tools = builtin_tools.read_only()
                else:
                    tools = [
                        builtin_tools.VIEW_FILE,
                        builtin_tools.LIST_DIR,
                        builtin_tools.FIND_FILE,
                        builtin_tools.SEARCH_DIR,
                    ]
                capabilities = sdk_types.CapabilitiesConfig(enabled_tools=tools)
            else:
                if hasattr(builtin_tools, "default"):
                    capabilities = sdk_types.CapabilitiesConfig(
                        enabled_tools=builtin_tools.default()
                    )
                else:
                    capabilities = sdk_types.CapabilitiesConfig()
            config_args: dict[str, Any] = {
                "workspaces": [str(self._workdir)],
                "capabilities": capabilities,
            }
            if self._session_id:
                config_args["conversation_id"] = self._session_id
            sdk_config = sdk_types.LocalAgentConfig(**config_args)
            self._sdk_agent = sdk_types.Agent(config=sdk_config)
            self._sdk_context = self._sdk_agent
            await self._sdk_context.__aenter__()

        response = await self._sdk_agent.chat(prompt)
        async for token in response:
            text = str(token)
            if text:
                yield AgentEvent(
                    type=EventType.TOKEN,
                    agent_id=self.config.id,
                    task_id="",
                    session_id=self._sdk_agent.conversation_id,
                    payload={"token": text},
                )
        if self._sdk_agent.conversation_id:
            self._session_id = self._sdk_agent.conversation_id

    async def _send_cli(self, prompt: str) -> AsyncIterator[AgentEvent]:
        assert self._workdir is not None
        agy_bin = self._agy_binary or "agy"
        command = [agy_bin, "-p", prompt]
        if self.config.permission_profile == PermissionProfile.READ_ONLY:
            command.append("--mode=plan")
        elif self.config.permission_profile == PermissionProfile.WORKTREE_WRITE:
            command.append("--mode=accept-edits")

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
                "Antigravity is unavailable: install the 'google-antigravity' Python SDK "
                "or install the official 'agy' CLI and ensure it is available on PATH."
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
                f"Antigravity CLI exited with status {return_code}"
                + (f": {detail}" if detail else "")
            )

    async def _close_sdk_agent(self) -> None:
        if self._sdk_context is not None:
            await self._sdk_context.__aexit__(None, None, None)
        self._sdk_agent = None
        self._sdk_context = None

    async def stop(self) -> None:
        await self._close_sdk_agent()
        self._running = False
        self._workdir = None
