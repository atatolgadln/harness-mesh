from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from harness_mesh.core.adapters.antigravity import AntigravityAdapter
from harness_mesh.core.adapters.claude_code import ClaudeCodeAdapter
from harness_mesh.core.adapters.copilot import CopilotAdapter
from harness_mesh.core.adapters.opencode import OpenCodeAdapter
from harness_mesh.core.models import AgentConfig, EventType, PermissionProfile


class _Stdout:
    def __init__(self, lines: list[bytes]) -> None:
        self._lines = lines

    def __aiter__(self) -> AsyncIterator[bytes]:
        async def iterate() -> AsyncIterator[bytes]:
            for line in self._lines:
                yield line

        return iterate()


class _Stderr:
    async def read(self) -> bytes:
        return b""


class _Process:
    def __init__(self, lines: list[bytes] | None = None, returncode: int = 0) -> None:
        self.stdout = _Stdout(lines or [])
        self.stderr = _Stderr()
        self._returncode = returncode

    async def wait(self) -> int:
        return self._returncode


def _config(
    permission: PermissionProfile = PermissionProfile.READ_ONLY, model: str = "qwen3:8b"
) -> AgentConfig:
    return AgentConfig(
        id="agent_test",
        name="Test Agent",
        role="test",
        permission_profile=permission,
        model=model,
    )


async def _events(adapter: Any, prompt: str, session_id: str | None = None) -> list[Any]:
    return [event async for event in adapter.send(prompt, session_id)]


@pytest.mark.parametrize(
    ("permission", "expected_flags"),
    [
        (PermissionProfile.READ_ONLY, ["--allow-tool=harness-mesh"]),
        (
            PermissionProfile.WORKTREE_WRITE,
            ["--allow-tool=write", "--add-dir", "--allow-tool=harness-mesh"],
        ),
        (PermissionProfile.ASK_APPROVAL, ["--assisted-approval"]),
    ],
)
async def test_copilot_builds_profile_and_mcp_arguments(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    permission: PermissionProfile,
    expected_flags: list[str],
) -> None:
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    async def create_process(*args: Any, **kwargs: Any) -> _Process:
        calls.append((args, kwargs))
        return _Process([b"response line\n"])

    monkeypatch.setattr("harness_mesh.core.adapters.copilot.shutil.which", lambda _name: None)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", create_process)
    adapter = CopilotAdapter(_config(permission))
    await adapter.start(str(tmp_path), "mcp.json")
    events = await _events(adapter, "do the task")

    args, kwargs = calls[0]
    command = list(args)
    assert command[:5] == ["copilot", "-p", "do the task", "-s", "--trust-folder"]
    assert command[5:7] == ["--model", "qwen3:8b"]
    assert command[7:9] == ["--additional-mcp-config", "@mcp.json"]
    assert all(flag in command for flag in expected_flags)
    if permission == PermissionProfile.WORKTREE_WRITE:
        assert command[command.index("--add-dir") + 1] == str(tmp_path.resolve())
    assert kwargs["cwd"] == str(tmp_path.resolve())
    assert events[0].type == EventType.TOKEN
    assert events[0].payload["token"] == "response line"


async def test_copilot_resumes_a_supplied_session(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[list[str]] = []

    async def create_process(*args: Any, **_kwargs: Any) -> _Process:
        calls.append(list(args))
        return _Process()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", create_process)
    adapter = CopilotAdapter(_config())
    await adapter.start(str(tmp_path))

    await _events(adapter, "continue", "known-session")

    assert "--resume=known-session" in calls[0]
    assert not any(arg.startswith("--session-id=") for arg in calls[0])


async def test_claude_code_builds_streaming_resume_and_mcp_arguments(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    stdout = [
        b'{"type":"system","session_id":"claude-session"}\n',
        b'{"type":"stream_event","event":{"type":"content_block_delta","delta":{"text":"hello"}}}\n',
    ]

    async def create_process(*args: Any, **kwargs: Any) -> _Process:
        calls.append((args, kwargs))
        return _Process(stdout)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", create_process)
    adapter = ClaudeCodeAdapter(_config())
    await adapter.start(str(tmp_path), "claude-mcp.json")

    first_events = await _events(adapter, "first")
    second_events = await _events(adapter, "second")

    assert list(calls[0][0])[:5] == [
        "claude",
        "-p",
        "first",
        "--output-format",
        "stream-json",
    ]
    assert list(calls[0][0])[5:7] == ["--permission-mode", "plan"]
    assert "--resume" not in calls[0][0]
    assert list(calls[0][0])[-2:] == ["--mcp-config", "claude-mcp.json"]
    assert list(calls[1][0])[1:3] == ["-p", "second"]
    assert list(calls[1][0])[7:9] == ["--resume", "claude-session"]
    assert first_events[-1].payload["token"] == "hello"
    assert second_events[-1].session_id == "claude-session"


async def test_claude_code_maps_worktree_write_to_accept_edits(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[list[str]] = []

    async def create_process(*args: Any, **_kwargs: Any) -> _Process:
        calls.append(list(args))
        return _Process()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", create_process)
    adapter = ClaudeCodeAdapter(_config(PermissionProfile.WORKTREE_WRITE))
    await adapter.start(str(tmp_path))

    await _events(adapter, "edit files")

    assert calls[0][5:7] == ["--permission-mode", "acceptEdits"]


async def test_opencode_uses_configured_model_and_disables_stdin(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    async def create_process(*args: Any, **kwargs: Any) -> _Process:
        calls.append((args, kwargs))
        return _Process([b"local response\n"])

    monkeypatch.setattr(
        "harness_mesh.core.adapters.opencode._find_opencode_binary", lambda: "opencode"
    )
    monkeypatch.setattr(asyncio, "create_subprocess_exec", create_process)
    adapter = OpenCodeAdapter(_config(model="ollama/qwen3:8b"))
    await adapter.start(str(tmp_path))

    events = await _events(adapter, "answer")

    # READ_ONLY profile uses --agent plan
    assert list(calls[0][0]) == [
        "opencode",
        "run",
        "--format",
        "json",
        "--thinking",
        "--agent",
        "plan",
        "-m",
        "ollama/qwen3:8b",
        "answer",
    ]
    assert calls[0][1]["stdin"] == asyncio.subprocess.DEVNULL
    assert events[0].payload["token"] == "local response"


@pytest.mark.parametrize(
    ("adapter_type", "binary", "prompt_args"),
    [
        (CopilotAdapter, "copilot", ["-p", "hello", "--trust-folder", "-s"]),
        (
            ClaudeCodeAdapter,
            "claude",
            ["-p", "hello", "--output-format", "stream-json"],
        ),
        (OpenCodeAdapter, "opencode", ["run", "--format", "json", "--thinking", "--agent", "plan", "-m", "qwen3:8b", "hello"]),
    ],
)
async def test_cli_adapters_raise_actionable_error_when_binary_is_missing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, adapter_type: type, binary: str,
    prompt_args: list[str],
) -> None:
    async def missing_binary(*_args: Any, **_kwargs: Any) -> _Process:
        raise FileNotFoundError(binary)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", missing_binary)
    adapter = adapter_type(_config())
    await adapter.start(str(tmp_path))

    with pytest.raises(RuntimeError, match=binary):
        await _events(adapter, "hello")


async def test_antigravity_falls_back_to_headless_cli_and_reports_missing_tools(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def sdk_missing(_name: str) -> Any:
        raise ModuleNotFoundError("google.antigravity")

    async def missing_cli(*args: Any, **kwargs: Any) -> _Process:
        calls.append((args, kwargs))
        raise FileNotFoundError("agy")

    monkeypatch.setattr(
        "harness_mesh.core.adapters.antigravity._find_agy_binary", lambda: None
    )
    monkeypatch.setattr(
        "harness_mesh.core.adapters.antigravity.importlib.import_module", sdk_missing
    )
    monkeypatch.setattr(asyncio, "create_subprocess_exec", missing_cli)
    adapter = AntigravityAdapter(_config())
    await adapter.start(str(tmp_path))

    with pytest.raises(RuntimeError, match="google-antigravity.*agy"):
        await _events(adapter, "hello")

    assert list(calls[0][0]) == [
        "agy",
        "-p",
        "hello",
        "--output-format",
        "stream-json",
        "--mode=plan",
        "--model",
        "qwen3:8b",
    ]


async def test_antigravity_cli_maps_worktree_write_mode(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[list[str]] = []

    def sdk_missing(_name: str) -> Any:
        raise ModuleNotFoundError("google.antigravity")

    async def create_process(*args: Any, **_kwargs: Any) -> _Process:
        calls.append(list(args))
        return _Process()

    monkeypatch.setattr(
        "harness_mesh.core.adapters.antigravity._find_agy_binary", lambda: None
    )
    monkeypatch.setattr(
        "harness_mesh.core.adapters.antigravity.importlib.import_module", sdk_missing
    )
    monkeypatch.setattr(asyncio, "create_subprocess_exec", create_process)
    adapter = AntigravityAdapter(_config(PermissionProfile.WORKTREE_WRITE))
    await adapter.start(str(tmp_path))

    await _events(adapter, "edit files")

    assert calls[0] == [
        "agy",
        "-p",
        "edit files",
        "--output-format",
        "stream-json",
        "--mode=accept-edits",
        "--model",
        "qwen3:8b",
    ]


@pytest.mark.parametrize(
    ("permission", "expected_tools"),
    [
        (PermissionProfile.READ_ONLY, ["read"]),
        (PermissionProfile.WORKTREE_WRITE, ["read", "write"]),
    ],
)
async def test_antigravity_sdk_applies_profile_capabilities_in_workspace(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    permission: PermissionProfile,
    expected_tools: list[str],
) -> None:
    captured: dict[str, Any] = {}

    class FakeAgent:
        conversation_id = "sdk-session"

        def __init__(self, config: Any) -> None:
            captured["agent_config"] = config

        async def __aenter__(self) -> FakeAgent:
            return self

        async def __aexit__(self, *_args: Any) -> None:
            return None

        async def chat(self, _prompt: str) -> AsyncIterator[str]:
            async def stream() -> AsyncIterator[str]:
                yield "sdk response"

            return stream()

    class FakeConfig:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

    module = SimpleNamespace(
        Agent=FakeAgent,
        LocalAgentConfig=FakeConfig,
        CapabilitiesConfig=FakeConfig,
        BuiltinTools=SimpleNamespace(
            read_only=lambda: ["read"],
            default=lambda: ["read", "write"],
        ),
    )
    monkeypatch.setattr(
        "harness_mesh.core.adapters.antigravity._find_agy_binary", lambda: None
    )
    monkeypatch.setattr(
        "harness_mesh.core.adapters.antigravity.importlib.import_module",
        lambda _name: module,
    )
    adapter = AntigravityAdapter(_config(permission))
    await adapter.start(str(tmp_path))

    events = await _events(adapter, "hello")

    agent_config = captured["agent_config"]
    capabilities = agent_config.kwargs["capabilities"]
    assert capabilities.kwargs["enabled_tools"] == expected_tools
    assert agent_config.kwargs["workspaces"] == [str(tmp_path.resolve())]
    assert events[0].payload["token"] == "sdk response"
    await adapter.stop()


async def test_opencode_adapter_emits_usage_and_elapsed_ms(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Test that OpenCodeAdapter emits usage metrics and elapsed_ms on completion."""
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    # Simulate OpenCode JSON output with usage events
    stdout_lines = [
        b'{"type":"text","part":{"text":"Hello"}}\n',
        b'{"type":"usage","usage":{"input_tokens":100,"output_tokens":50,"total_tokens":150}}\n',
        b'{"type":"usage","usage":{"input_tokens":20,"output_tokens":30,"total_tokens":50}}\n',
    ]

    async def create_process(*args: Any, **kwargs: Any) -> _Process:
        calls.append((args, kwargs))
        return _Process(stdout_lines, returncode=0)

    monkeypatch.setattr(
        "harness_mesh.core.adapters.opencode._find_opencode_binary", lambda: "opencode"
    )
    monkeypatch.setattr(asyncio, "create_subprocess_exec", create_process)
    adapter = OpenCodeAdapter(_config(model="test-model"))
    await adapter.start(str(tmp_path))

    events = await _events(adapter, "test prompt")

    # Verify command was constructed correctly (READ_ONLY uses --agent plan)
    assert list(calls[0][0])[:8] == [
        "opencode",
        "run",
        "--format",
        "json",
        "--thinking",
        "--agent",
        "plan",
        "-m",
    ]
    assert calls[0][0][8] == "test-model"

    # Collect all events
    token_events = [e for e in events if e.type == EventType.TOKEN]
    status_events = [e for e in events if e.type == EventType.STATUS_CHANGED]

    # Should have token events
    assert len(token_events) >= 1
    assert token_events[0].payload["token"] == "Hello"

    # Should have exactly one STATUS_CHANGED event with usage payload (no "status" key)
    assert len(status_events) == 1
    usage_event = status_events[0]
    assert usage_event.type == EventType.STATUS_CHANGED
    assert "usage" in usage_event.payload
    assert "status" not in usage_event.payload  # Must NOT have "status" key

    usage = usage_event.payload["usage"]
    assert usage["input_tokens"] == 120  # 100 + 20
    assert usage["output_tokens"] == 80  # 50 + 30
    assert usage["total_tokens"] == 200  # 150 + 50
    assert "elapsed_ms" in usage
    assert isinstance(usage["elapsed_ms"], int)
    assert usage["elapsed_ms"] >= 0


async def test_antigravity_tool_call_payload_output_input_error_and_truncation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """AntigravityAdapter includes output, input, exit_code, is_error, and caps long payloads."""
    long_out = "x" * 7000
    long_in = "y" * 2000
    lines = [
        (
            json.dumps(
                {
                    "event": "step_update",
                    "step_update": {
                        "step_index": 1,
                        "step_type": "run_command",
                        "state": "completed",
                        "duration_seconds": 1.25,
                        "tool_info": {
                            "name": "run_command",
                            "parameters": {"CommandLine": "pytest -q"},
                        },
                        "output": "10 passed",
                        "exit_code": 0,
                    },
                }
            )
            + "\n"
        ).encode("utf-8"),
        (
            json.dumps(
                {
                    "event": "step_update",
                    "step_update": {
                        "step_index": 2,
                        "step_type": "run_command",
                        "state": "failed",
                        "tool_info": {
                            "name": "run_command",
                            "parameters": {"CommandLine": long_in},
                        },
                        "tool_result": {"stdout": long_out, "exitCode": 2},
                    },
                }
            )
            + "\n"
        ).encode("utf-8"),
    ]

    async def create_process(*_args: Any, **_kwargs: Any) -> _Process:
        return _Process(lines, returncode=0)

    monkeypatch.setattr("harness_mesh.core.adapters.antigravity._find_agy_binary", lambda: "agy")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", create_process)

    adapter = AntigravityAdapter(_config())
    await adapter.start(str(tmp_path))
    events = await _events(adapter, "run checks")
    tool_events = [e for e in events if e.type == EventType.TOOL_CALL]

    assert len(tool_events) == 2

    ok_payload = tool_events[0].payload
    assert ok_payload["tool"] == "run_command"
    assert ok_payload["input"] == "pytest -q"
    assert ok_payload["output"] == "10 passed"
    assert ok_payload["exit_code"] == 0
    assert ok_payload["is_error"] is False
    assert ok_payload["step_index"] == 1
    assert ok_payload["duration"] == 1.25

    err_payload = tool_events[1].payload
    assert err_payload["exit_code"] == 2
    assert err_payload["is_error"] is True
    assert err_payload["input"].endswith("\n... [truncated]")
    assert len(err_payload["input"]) == 1500 + len("\n... [truncated]")
    assert err_payload["output"].endswith("\n... [truncated]")
    assert len(err_payload["output"]) == 6000 + len("\n... [truncated]")


async def test_opencode_tool_call_payload_output_input_error_and_truncation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """OpenCodeAdapter includes call_id, output, input, exit_code, is_error, duration, and truncation."""
    long_out = "z" * 6500
    lines = [
        (
            json.dumps(
                {
                    "type": "tool_use",
                    "part": {
                        "callID": "call-1",
                        "tool": "bash",
                        "state": {
                            "status": "completed",
                            "input": {"command": "pytest -q"},
                            "output": "all green",
                            "metadata": {"exit": 0},
                            "time": {"start": 1000, "end": 2500},
                        },
                    },
                }
            )
            + "\n"
        ).encode("utf-8"),
        (
            json.dumps(
                {
                    "type": "tool",
                    "part": {
                        "id": "call-2",
                        "name": "bash",
                        "state": {
                            "status": "error",
                            "input": {"command": "false"},
                            "output": long_out,
                            "metadata": {"exitCode": 1},
                        },
                    },
                }
            )
            + "\n"
        ).encode("utf-8"),
    ]

    async def create_process(*_args: Any, **_kwargs: Any) -> _Process:
        return _Process(lines, returncode=0)

    monkeypatch.setattr(
        "harness_mesh.core.adapters.opencode._find_opencode_binary", lambda: "opencode"
    )
    monkeypatch.setattr(asyncio, "create_subprocess_exec", create_process)

    adapter = OpenCodeAdapter(_config())
    await adapter.start(str(tmp_path))
    events = await _events(adapter, "run checks")
    tool_events = [e for e in events if e.type == EventType.TOOL_CALL]

    assert len(tool_events) == 2

    ok_payload = tool_events[0].payload
    assert ok_payload["call_id"] == "call-1"
    assert ok_payload["tool"] == "bash"
    assert ok_payload["input"] == "pytest -q"
    assert ok_payload["output"] == "all green"
    assert ok_payload["exit_code"] == 0
    assert ok_payload["is_error"] is False
    assert ok_payload["duration"] == pytest.approx(1.5)

    err_payload = tool_events[1].payload
    assert err_payload["call_id"] == "call-2"
    assert err_payload["exit_code"] == 1
    assert err_payload["is_error"] is True
    assert err_payload["output"].endswith("\n... [truncated]")
    assert len(err_payload["output"]) == 6000 + len("\n... [truncated]")
