"""Adapter for the Google Antigravity SDK, with an official CLI fallback."""

from __future__ import annotations

import asyncio
import importlib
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


def _extract_step_output(step: dict[str, Any], tool_result: dict[str, Any], metadata: dict[str, Any]) -> str:
    """Extract combined tool output/result/error text from an Antigravity step_update."""
    for container in (step, tool_result, metadata):
        for key in ("output", "result", "response"):
            val = container.get(key)
            if val not in (None, ""):
                return _stringify_and_cap(val, 6000)

    parts: list[str] = []
    for container in (step, tool_result, metadata):
        stdout = container.get("stdout")
        stderr = container.get("stderr")
        if stdout not in (None, ""):
            parts.append(_stringify_and_cap(stdout, 6000))
        if stderr not in (None, ""):
            parts.append(_stringify_and_cap(stderr, 6000))
        if parts:
            return _stringify_and_cap("\n".join(parts), 6000)

    for container in (step, tool_result, metadata):
        err = container.get("error")
        if err not in (None, ""):
            return _stringify_and_cap(err, 6000)

    return ""


def _extract_step_exit_code(step: dict[str, Any], tool_result: dict[str, Any], metadata: dict[str, Any]) -> int | None:
    """Extract integer exit code if present in step/tool_result/metadata."""
    for container in (step, tool_result, metadata):
        for key in ("exit_code", "exitCode", "exit", "returncode"):
            val = container.get(key)
            if isinstance(val, int) and not isinstance(val, bool):
                return val
    return None


INTERACTIVE_QUESTION_TOOLS: frozenset[str] = frozenset({"question", "ask_question"})


def _extract_interactive_questions(tool_name: str, tool_input: Any) -> list[dict[str, Any]]:
    """Return the structured question list when the tool is an interactive question prompt."""
    if str(tool_name or "").lower() not in INTERACTIVE_QUESTION_TOOLS:
        return []
    questions = tool_input.get("questions") if isinstance(tool_input, dict) else None
    if not isinstance(questions, list):
        return []
    return [q for q in questions if isinstance(q, dict)]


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

    def build_command(self, prompt: str, session_id: str | None = None) -> list[str]:
        """Build the CLI command for the given prompt and permission profile.
        
        This method is deterministic and unit-testable.
        """
        agy_bin = self._agy_binary or "agy"
        command = [agy_bin, "-p", prompt, "--output-format", "stream-json"]
        
        profile = self.config.permission_profile
        if profile == PermissionProfile.READ_ONLY:
            command.append("--mode=plan")
        elif profile == PermissionProfile.WORKTREE_WRITE:
            command.append("--mode=accept-edits")
        elif profile == PermissionProfile.ASK_APPROVAL:
            command.append("--mode=accept-edits")
        elif profile == PermissionProfile.TURBO:
            command.extend(["--mode=auto", "--dangerously-skip-permissions"])
        
        if self.config.model and self.config.model not in ("antigravity", "default", "gpt-4"):
            command.extend(["--model", self.config.model])
        if session_id or self._session_id:
            command.extend(["--resume", session_id or self._session_id or ""])
        
        return command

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
            async for event in self._send_cli(prompt, session_id):
                yield event
            return

        if self._sdk is None:
            async for event in self._send_cli(prompt, session_id):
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
            if profile not in (PermissionProfile.WORKTREE_WRITE, PermissionProfile.TURBO):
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

    async def _send_cli(self, prompt: str, session_id: str | None = None) -> AsyncIterator[AgentEvent]:
        assert self._workdir is not None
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
                "Antigravity is unavailable: install the 'google-antigravity' Python SDK "
                "or install the official 'agy' CLI and ensure it is available on PATH."
            ) from exc

        started_at = time.monotonic()
        usage_stats: dict[str, Any] = {}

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
                        session_id=self._session_id,
                        payload={"token": raw},
                    )
                    continue

                if not isinstance(data, dict):
                    continue

                raw_usage = data.get("usage") or data.get("stats")
                if isinstance(raw_usage, dict):
                    for key in ("input_tokens", "output_tokens", "total_tokens", "prompt_tokens", "completion_tokens"):
                        if isinstance(raw_usage.get(key), (int, float)):
                            usage_stats[key] = int(raw_usage[key])

                ev_name = data.get("event")
                if ev_name == "init" and data.get("conversation_id"):
                    self._session_id = str(data["conversation_id"])
                    continue

                if ev_name == "step_update":
                    step = data.get("step_update") or {}
                    step_usage = step.get("usage")
                    if isinstance(step_usage, dict):
                        for key in ("input_tokens", "output_tokens", "total_tokens", "prompt_tokens", "completion_tokens"):
                            if isinstance(step_usage.get(key), (int, float)):
                                usage_stats[key] = int(step_usage[key])
                    if step.get("conversation_id"):
                        self._session_id = str(step["conversation_id"])
                    step_type = str(step.get("step_type", ""))
                    state = str(step.get("state", ""))
                    thought = step.get("thinking_delta") or step.get("thought")
                    if thought:
                        yield AgentEvent(
                            type=EventType.THOUGHT,
                            agent_id=self.config.id,
                            task_id="",
                            session_id=self._session_id,
                            payload={"thought": str(thought)},
                        )
                    text_delta = step.get("text_delta")
                    if text_delta:
                        yield AgentEvent(
                            type=EventType.TOKEN,
                            agent_id=self.config.id,
                            task_id="",
                            session_id=self._session_id,
                            payload={"token": str(text_delta)},
                        )
                    elif step_type and step_type not in ("user_input", "agent_response"):
                        tool_info = step.get("tool_info") if isinstance(step.get("tool_info"), dict) else {}
                        params = tool_info.get("parameters") if isinstance(tool_info.get("parameters"), dict) else {}
                        tool_result = step.get("tool_result") if isinstance(step.get("tool_result"), dict) else {}
                        metadata = step.get("metadata") if isinstance(step.get("metadata"), dict) else {}
                        tool_name = str(
                            step.get("tool_name") or tool_info.get("name") or step_type
                        )
                        detail = (
                            params.get("toolSummary")
                            or params.get("Path")
                            or params.get("TargetFile")
                            or params.get("AbsolutePath")
                            or params.get("DirectoryPath")
                            or params.get("CommandLine")
                            or params.get("Query")
                            or params.get("focus")
                            or step.get("summary")
                            or step.get("command")
                            or step.get("path")
                            or ""
                        )
                        if not detail and params:
                            first_k, first_v = next(iter(params.items()))
                            detail = f"{first_k}={str(first_v)[:80]}"

                        raw_input: Any = (
                            params.get("CommandLine")
                            or params.get("command")
                            or (params if params else None)
                            or step.get("command")
                            or step.get("input")
                            or step.get("path")
                        )
                        input_str = _stringify_and_cap(raw_input, 1500)
                        output_str = _extract_step_output(step, tool_result, metadata)
                        exit_code = _extract_step_exit_code(step, tool_result, metadata)
                        state_lower = state.lower()
                        status_lower = str(step.get("status") or tool_result.get("status") or "").lower()
                        has_err = bool(
                            step.get("error") or tool_result.get("error") or metadata.get("error")
                        )
                        is_error = (
                            state_lower in ("error", "failed", "failure")
                            or status_lower in ("error", "failed", "failure")
                            or "error" in state_lower
                            or "fail" in state_lower
                            or has_err
                            or (isinstance(exit_code, int) and exit_code != 0)
                        )
                        # Include structured steps for update_steps tool
                        payload = {
                            "tool": tool_name,
                            "state": state,
                            "step_index": step.get("step_index"),
                            "duration": step.get("duration_seconds"),
                            "detail": str(detail),
                            "input": input_str,
                            "output": output_str,
                            "exit_code": exit_code,
                            "is_error": is_error,
                        }
                        # If this is an update_steps tool with a steps list, include it
                        if tool_name == "update_steps":
                            steps_list = params.get("steps")
                            if isinstance(steps_list, list):
                                valid_statuses = {
                                    "pending",
                                    "in_progress",
                                    "done",
                                    "completed",
                                    "skipped",
                                    "failed",
                                }
                                payload["steps"] = [
                                    {
                                        **step,
                                        "status": (
                                            step.get("status")
                                            if step.get("status") in valid_statuses
                                            else "pending"
                                        ),
                                    }
                                    for step in steps_list
                                    if isinstance(step, dict)
                                ]

                        # Interactive question prompts render as a question card, not an error
                        questions = _extract_interactive_questions(tool_name, params)
                        if questions:
                            payload["is_error"] = False
                            payload["interactive_question"] = True
                            payload["questions"] = questions

                        yield AgentEvent(
                            type=EventType.TOOL_CALL,
                            agent_id=self.config.id,
                            task_id="",
                            session_id=self._session_id,
                            payload=payload,
                        )

        return_code = await process.wait()
        stderr = await stderr_task if stderr_task is not None else b""
        if return_code:
            detail = stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(
                f"Antigravity CLI exited with status {return_code}"
                + (f": {detail}" if detail else "")
            )

        elapsed_ms = int((time.monotonic() - started_at) * 1000)
        input_tokens = usage_stats.get("input_tokens") or usage_stats.get("prompt_tokens")
        output_tokens = usage_stats.get("output_tokens") or usage_stats.get("completion_tokens")
        total_tokens = usage_stats.get("total_tokens")
        if total_tokens is None and (input_tokens is not None or output_tokens is not None):
            total_tokens = (input_tokens or 0) + (output_tokens or 0)

        usage_payload: dict[str, Any] = {"elapsed_ms": elapsed_ms}
        if input_tokens is not None:
            usage_payload["input_tokens"] = input_tokens
        if output_tokens is not None:
            usage_payload["output_tokens"] = output_tokens
        if total_tokens is not None:
            usage_payload["total_tokens"] = total_tokens

        yield AgentEvent(
            type=EventType.STATUS_CHANGED,
            agent_id=self.config.id,
            task_id="",
            session_id=self._session_id,
            payload={"usage": usage_payload},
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
