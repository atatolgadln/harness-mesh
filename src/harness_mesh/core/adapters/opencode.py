"""Adapter for OpenCode's CLI runner."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from harness_mesh.core.adapters.base import BaseAgentAdapter
from harness_mesh.core.models import AgentConfig, AgentEvent, EventType, PermissionProfile


def _stringify_and_cap(value: Any, max_chars: int) -> str:
    """Convert tool input/output values to a string and cap length cleanly."""
    if value is None:
        return ""
    if isinstance(value, str):
        text = value
    else:
        try:
            text = json.dumps(value, ensure_ascii=False, indent=2)
        except TypeError:
            text = str(value)
    if len(text) > max_chars:
        return text[:max_chars] + "\n... [truncated]"
    return text


INTERACTIVE_QUESTION_TOOLS: frozenset[str] = frozenset({"question", "ask_question"})


def _extract_interactive_questions(tool_name: str, tool_input: Any) -> list[dict[str, Any]]:
    """Return the structured question list when the tool is an interactive question prompt."""
    if str(tool_name or "").lower() not in INTERACTIVE_QUESTION_TOOLS:
        return []
    questions = tool_input.get("questions") if isinstance(tool_input, dict) else None
    if not isinstance(questions, list):
        return []
    return [q for q in questions if isinstance(q, dict)]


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

    def build_command(self, prompt: str, session_id: str | None = None) -> list[str]:
        """Build the CLI command for the given prompt and permission profile.
        
        This method is deterministic and unit-testable.
        """
        opencode_bin = _find_opencode_binary()
        command = [opencode_bin, "run", "--format", "json", "--thinking"]
        
        profile = self.config.permission_profile
        if profile == PermissionProfile.READ_ONLY:
            command.extend(["--agent", "plan"])
        elif profile in (PermissionProfile.WORKTREE_WRITE, PermissionProfile.ASK_APPROVAL, PermissionProfile.TURBO):
            command.extend(["--agent", "build", "--auto"])
        
        command.extend(["-m", self.config.model, prompt])
        return command

    async def start(self, workdir: str, mcp_config_path: str | None = None) -> None:
        self._workdir = Path(workdir).resolve()
        self._running = True

    async def send(
        self, prompt: str, session_id: str | None = None
    ) -> AsyncIterator[AgentEvent]:
        if not self._running or self._workdir is None:
            raise RuntimeError(f"Agent {self.config.id} not started")

        command = self.build_command(prompt, session_id)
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
                "OpenCode CLI 'opencode' was not found. Install OpenCode and ensure "
                "the 'opencode' executable is available on PATH."
            ) from exc

        # Track usage metrics
        start_time = time.monotonic()
        input_tokens = 0
        output_tokens = 0
        total_tokens = 0

        stderr_task = (
            asyncio.create_task(process.stderr.read()) if process.stderr is not None else None
        )
        if process.stdout is not None:
            async for line in process.stdout:
                raw = line.decode("utf-8", errors="replace").strip()
                if not raw:
                    continue
                try:
                    data = json.loads(raw)
                except json.JSONDecodeError:
                    yield AgentEvent(
                        type=EventType.TOKEN,
                        agent_id=self.config.id,
                        task_id="",
                        payload={"token": raw},
                    )
                    continue

                if not isinstance(data, dict):
                    continue
                if data.get("sessionID"):
                    self._session_id = str(data["sessionID"])

                # Track token usage from OpenCode events
                if "usage" in data and isinstance(data["usage"], dict):
                    usage = data["usage"]
                    input_tokens += usage.get("input_tokens", 0) or usage.get("prompt_tokens", 0)
                    output_tokens += usage.get("output_tokens", 0) or usage.get("completion_tokens", 0)
                    total_tokens += usage.get("total_tokens", 0)
                elif "tokens" in data and isinstance(data["tokens"], dict):
                    tokens = data["tokens"]
                    input_tokens += tokens.get("input", 0) or tokens.get("prompt", 0)
                    output_tokens += tokens.get("output", 0) or tokens.get("completion", 0)
                    total_tokens += tokens.get("total", 0)

                ev_type = str(data.get("type", ""))
                part = data.get("part") if isinstance(data.get("part"), dict) else {}
                if ev_type in ("reasoning", "thinking"):
                    thought = part.get("text") or data.get("text") or ""
                    if thought:
                        yield AgentEvent(
                            type=EventType.THOUGHT,
                            agent_id=self.config.id,
                            task_id="",
                            session_id=self._session_id,
                            payload={"thought": str(thought)},
                        )
                elif ev_type in ("tool_use", "tool"):
                    tool_name = str(part.get("tool") or part.get("name") or "tool")
                    tool_state = part.get("state") if isinstance(part.get("state"), dict) else {}
                    tool_input = tool_state.get("input") if isinstance(tool_state.get("input"), dict) else {}
                    detail = (
                        tool_input.get("filePath")
                        or tool_input.get("path")
                        or tool_input.get("command")
                        or tool_state.get("title")
                        or ""
                    )
                    raw_output = (
                        tool_state.get("output")
                        if tool_state.get("output") not in (None, "")
                        else tool_state.get("error")
                    )
                    output_str = _stringify_and_cap(raw_output, 6000)
                    meta = tool_state.get("metadata") if isinstance(tool_state.get("metadata"), dict) else {}
                    exit_code_raw = meta.get("exit") if "exit" in meta else meta.get("exitCode")
                    exit_code = (
                        exit_code_raw
                        if isinstance(exit_code_raw, int) and not isinstance(exit_code_raw, bool)
                        else None
                    )
                    status_str = str(tool_state.get("status", ""))
                    questions = _extract_interactive_questions(tool_name, tool_input)
                    is_error = (
                        status_str.lower() in ("error", "failed")
                        or bool(tool_state.get("error"))
                        or (isinstance(exit_code, int) and exit_code != 0)
                    )
                    # Interactive question prompts should render as a question card, never a red error
                    if questions:
                        is_error = False
                        raw_output = (
                            tool_state.get("output")
                            if tool_state.get("output") not in (None, "")
                            else ""
                        )
                        output_str = _stringify_and_cap(raw_output, 6000)
                    call_id = str(part.get("callID") or part.get("id") or "")
                    duration: float | None = None
                    time_info = tool_state.get("time") if isinstance(tool_state.get("time"), dict) else {}
                    if isinstance(time_info.get("start"), (int, float)) and isinstance(
                        time_info.get("end"), (int, float)
                    ):
                        duration = (time_info["end"] - time_info["start"]) / 1000.0

                    raw_input: Any = (
                        tool_input.get("command")
                        or tool_input.get("filePath")
                        or tool_input.get("path")
                        or (tool_input if tool_input else None)
                    )
                    input_str = _stringify_and_cap(raw_input, 1500)

                    payload: dict[str, Any] = {
                        "call_id": call_id,
                        "tool": tool_name,
                        "state": status_str,
                        "detail": str(detail),
                        "input": input_str,
                        "output": output_str,
                        "exit_code": exit_code,
                        "is_error": is_error,
                        "duration": duration,
                    }
                    if questions:
                        payload["interactive_question"] = True
                        payload["questions"] = questions

                    yield AgentEvent(
                        type=EventType.TOOL_CALL,
                        agent_id=self.config.id,
                        task_id="",
                        session_id=self._session_id,
                        payload=payload,
                    )
                elif ev_type == "text":
                    text = part.get("text") or data.get("text") or ""
                    if text:
                        yield AgentEvent(
                            type=EventType.TOKEN,
                            agent_id=self.config.id,
                            task_id="",
                            session_id=self._session_id,
                            payload={"token": str(text)},
                        )

        return_code = await process.wait()
        stderr = await stderr_task if stderr_task is not None else b""
        if return_code:
            detail = stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(
                f"OpenCode CLI exited with status {return_code}"
                + (f": {detail}" if detail else "")
            )

        # Emit usage metrics on successful completion
        elapsed_ms = int((time.monotonic() - start_time) * 1000)
        usage_payload = {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "total_tokens": total_tokens,
            "elapsed_ms": elapsed_ms,
        }
        yield AgentEvent(
            type=EventType.STATUS_CHANGED,
            agent_id=self.config.id,
            task_id="",
            session_id=self._session_id,
            payload={"usage": usage_payload},
        )

    async def stop(self) -> None:
        self._running = False
        self._workdir = None
