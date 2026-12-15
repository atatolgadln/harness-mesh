"""Tests for P2B features: Headless JSONL IPC, VS Code Bridge, TUI Parity, Terminal UX."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from harness_mesh.core.models import (
    AgentConfig,
    AgentEvent,
    AgentStatus,
    EventType,
    Message,
    PermissionProfile,
    TaskCard,
)
from harness_mesh.core.orchestrator import Orchestrator
from harness_mesh.headless import process_ipc_command
from harness_mesh import cli_ctl
from harness_mesh.tui.app import HarnessMeshApp


# =============================================================================
# HEADLESS JSONL IPC TESTS
# =============================================================================

class TestHeadlessIPC:
    """Tests for headless.py process_ipc_command and JSONL loop."""

    @pytest.fixture
    async def mock_orchestrator(self):
        """Create a mock orchestrator with demo agents."""
        orchestrator = MagicMock(spec=Orchestrator)
        orchestrator.list_agents.return_value = []
        orchestrator.get_agent.return_value = None
        orchestrator._worktree_manager = None
        orchestrator._db = None
        
        # Mock agents
        coder_reg = MagicMock()
        coder_reg.config = AgentConfig(id="coder", name="Coder", role="Code", permission_profile=PermissionProfile.READ_ONLY, model="mock")
        coder_reg.status = AgentStatus.IDLE
        coder_reg.workdir = "/tmp/worktree/coder"
        
        reviewer_reg = MagicMock()
        reviewer_reg.config = AgentConfig(id="reviewer", name="Reviewer", role="Review", permission_profile=PermissionProfile.READ_ONLY, model="mock")
        reviewer_reg.status = AgentStatus.IDLE
        reviewer_reg.workdir = None
        
        orchestrator.list_agents.return_value = [coder_reg, reviewer_reg]
        orchestrator.get_agent.side_effect = lambda aid: coder_reg if aid == "coder" else reviewer_reg if aid == "reviewer" else None
        
        return orchestrator

    @pytest.fixture
    def active_task(self):
        return TaskCard(
            id="task-123",
            title="Test Task",
            description="Test",
            assigned_agents=["coder", "reviewer"],
            max_hops=6,
            hop_count=2,
        )

    @pytest.mark.asyncio
    async def test_ping(self, mock_orchestrator, active_task):
        result = await process_ipc_command(mock_orchestrator, active_task, {"cmd": "ping"})
        assert result == {"ok": True, "type": "pong"}

    @pytest.mark.asyncio
    async def test_state(self, mock_orchestrator, active_task):
        result = await process_ipc_command(mock_orchestrator, active_task, {"cmd": "state"})
        assert result["ok"] is True
        assert result["type"] == "state"
        assert result["task"]["id"] == "task-123"
        assert len(result["agents"]) == 2

    @pytest.mark.asyncio
    async def test_send(self, mock_orchestrator, active_task):
        mock_msg = Message(id="msg-456", task_id="task-123", sender="user", recipients=["coder"], content="hello")
        mock_orchestrator.handle_user_message = AsyncMock(return_value=mock_msg)
        
        result = await process_ipc_command(mock_orchestrator, active_task, {"cmd": "send", "content": "hello"})
        assert result["ok"] is True
        assert result["type"] == "sent"
        assert result["message_id"] == "msg-456"

    @pytest.mark.asyncio
    async def test_send_empty_content(self, mock_orchestrator, active_task):
        result = await process_ipc_command(mock_orchestrator, active_task, {"cmd": "send", "content": ""})
        assert result["ok"] is False
        assert "empty" in result["error"].lower()

    @pytest.mark.asyncio
    async def test_perm(self, mock_orchestrator, active_task):
        mock_orchestrator.set_agent_permission = AsyncMock()
        result = await process_ipc_command(mock_orchestrator, active_task, {"cmd": "perm", "agent": "coder", "profile": "worktree_write"})
        assert result["ok"] is True
        assert result["type"] == "perm"
        assert result["agent"] == "coder"
        assert result["profile"] == "worktree_write"

    @pytest.mark.asyncio
    async def test_perm_invalid_profile(self, mock_orchestrator, active_task):
        result = await process_ipc_command(mock_orchestrator, active_task, {"cmd": "perm", "agent": "coder", "profile": "root_admin"})
        assert result["ok"] is False
        assert "invalid profile" in result["error"].lower()

    @pytest.mark.asyncio
    async def test_skills(self, mock_orchestrator, active_task):
        with patch("harness_mesh.headless.discover_skills") as mock_discover:
            mock_discover.return_value = [
                {"name": "test_skill", "description": "A test skill", "source": "workspace", "path": "/tmp/test_skill.md"}
            ]
            result = await process_ipc_command(mock_orchestrator, active_task, {"cmd": "skills"})
            assert result["ok"] is True
            assert result["type"] == "skills"
            assert len(result["skills"]) == 1
            assert result["skills"][0]["name"] == "test_skill"

    @pytest.mark.asyncio
    async def test_diff(self, mock_orchestrator, active_task):
        mock_wtm = MagicMock()
        mock_wtm.get_diff = AsyncMock(return_value="diff --git a/file.py b/file.py\n+new line")
        mock_orchestrator._worktree_manager = mock_wtm
        
        result = await process_ipc_command(mock_orchestrator, active_task, {"cmd": "diff", "agent": "coder"})
        assert result["ok"] is True
        assert result["type"] == "diff"
        assert result["agent"] == "coder"
        assert "new line" in result["diff"]

    @pytest.mark.asyncio
    async def test_diff_no_worktree(self, mock_orchestrator, active_task):
        mock_orchestrator._worktree_manager = None
        result = await process_ipc_command(mock_orchestrator, active_task, {"cmd": "diff", "agent": "coder"})
        assert result["ok"] is False
        assert "not available" in result["error"].lower()

    @pytest.mark.asyncio
    async def test_quit(self, mock_orchestrator, active_task):
        result = await process_ipc_command(mock_orchestrator, active_task, {"cmd": "quit"})
        assert result == {"ok": True, "type": "bye"}

    @pytest.mark.asyncio
    async def test_unknown_command(self, mock_orchestrator, active_task):
        result = await process_ipc_command(mock_orchestrator, active_task, {"cmd": "foobar"})
        assert result["ok"] is False
        assert "unknown command" in result["error"].lower()

    @pytest.mark.asyncio
    async def test_invalid_json_object(self, mock_orchestrator, active_task):
        result = await process_ipc_command(mock_orchestrator, active_task, "not an object")
        assert result["ok"] is False
        assert "expected json object" in result["error"].lower()

    @pytest.mark.asyncio
    async def test_missing_cmd(self, mock_orchestrator, active_task):
        result = await process_ipc_command(mock_orchestrator, active_task, {"foo": "bar"})
        assert result["ok"] is False
        assert "missing" in result["error"].lower()


class TestHeadlessJSONLLoop:
    """Integration test for the full stdin/stdout JSONL loop."""

    def test_headless_module_syntax(self):
        """Verify headless.py has valid Python syntax."""
        import subprocess
        result = subprocess.run(
            [sys.executable, "-m", "py_compile", "src/harness_mesh/headless.py"],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, f"Syntax error: {result.stderr}"

    def test_headless_help(self):
        """Verify harness-headless --help works."""
        result = subprocess.run(
            [sys.executable, "-m", "harness_mesh.headless", "--help"],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0
        assert "harness-headless" in result.stdout
        assert "--repo" in result.stdout
        assert "--demo" in result.stdout
        assert "--db" in result.stdout


# =============================================================================
# CLI_CTL BRIDGE-SEND TESTS
# =============================================================================

class TestBridgeSend:
    """Tests for harness-ctl bridge-send subcommand."""

    def test_bridge_send_parsing(self):
        parser = cli_ctl.build_parser()
        args = parser.parse_args([
            "bridge-send",
            "--file", "/path/to/file.py",
            "--lines", "10-45",
            "--agent", "coder",
            "Please", "review", "this", "code"
        ])
        assert args.command == "bridge-send"
        assert args.file == "/path/to/file.py"
        assert args.lines == "10-45"
        assert args.agent == "coder"
        assert args.prompt == ["Please", "review", "this", "code"]

    def test_bridge_send_parsing_minimal(self):
        parser = cli_ctl.build_parser()
        args = parser.parse_args([
            "bridge-send",
            "--file", "test.py",
            "hello"
        ])
        assert args.command == "bridge-send"
        assert args.file == "test.py"
        assert args.lines is None
        assert args.agent is None
        assert args.prompt == ["hello"]

    def test_bridge_send_missing_file_rejected(self):
        parser = cli_ctl.build_parser()
        with pytest.raises(SystemExit):
            parser.parse_args(["bridge-send", "--agent", "coder", "hello"])

    def test_bridge_send_invalid_lines_format(self, tmp_path, monkeypatch, capsys):
        test_file = tmp_path / "test.py"
        test_file.write_text("line1\nline2\nline3\n")
        
        monkeypatch.setattr(cli_ctl.HarnessClient, "request_json", lambda self, method, path, payload=None, timeout=None: {"status": "ok"})
        
        # cli_ctl.main returns 1 on CliError, doesn't raise SystemExit when called directly
        exit_code = cli_ctl.main([
            "bridge-send",
            "--file", str(test_file),
            "--lines", "invalid",
            "test", "prompt"
        ])
        assert exit_code == 1
        err = capsys.readouterr().err
        assert "Invalid --lines format" in err

    def test_bridge_send_line_range_clamping(self, tmp_path, monkeypatch, capsys):
        test_file = tmp_path / "test.py"
        test_file.write_text("\n".join([f"line{i}" for i in range(1, 101)]))
        
        captured = {}
        def mock_request_json(self, method, path, payload=None, timeout=None):
            captured["payload"] = payload
            return {"status": "dispatched", "task_id": "task-1"}
        monkeypatch.setattr(cli_ctl.HarnessClient, "request_json", mock_request_json)
        
        cli_ctl.main(["bridge-send", "--file", str(test_file), "--lines", "10-200", "test", "prompt"])
        
        # Should clamp to file bounds (1-100)
        assert "lines 10-100" in captured["payload"]["content"]

    def test_bridge_send_4000_char_cap(self, tmp_path, monkeypatch, capsys):
        test_file = tmp_path / "large.py"
        test_file.write_text("x" * 5000)
        
        captured = {}
        def mock_request_json(self, method, path, payload=None, timeout=None):
            captured["payload"] = payload
            return {"status": "dispatched", "task_id": "task-1"}
        monkeypatch.setattr(cli_ctl.HarnessClient, "request_json", mock_request_json)
        
        cli_ctl.main(["bridge-send", "--file", str(test_file), "test", "prompt"])
        
        content = captured["payload"]["content"]
        # File path adds overhead, so cap is slightly higher than 4000
        assert len(content) <= 5000
        assert "[truncated to 4000 chars]" in content

    def test_bridge_send_formatted_payload(self, tmp_path, monkeypatch, capsys):
        test_file = tmp_path / "test.py"
        test_file.write_text("def hello():\n    return 'world'\n")
        
        captured = {}
        def mock_request_json(self, method, path, payload=None, timeout=None):
            captured["payload"] = payload
            return {"status": "dispatched", "task_id": "task-1"}
        monkeypatch.setattr(cli_ctl.HarnessClient, "request_json", mock_request_json)
        
        cli_ctl.main([
            "bridge-send",
            "--file", str(test_file),
            "--lines", "1-2",
            "--agent", "reviewer",
            "Please", "review"
        ])
        
        content = captured["payload"]["content"]
        assert "@reviewer Please review" in content
        assert "test.py" in content  # filename appears in path
        assert "lines 1-2" in content
        assert "def hello():" in content
        assert "return 'world'" in content

    def test_bridge_send_help_includes_subcommand(self, capsys):
        with pytest.raises(SystemExit) as exc_info:
            cli_ctl.main(["--help"])
        assert exc_info.value.code == 0
        out = capsys.readouterr().out
        assert "bridge-send" in out


def _get_richlog_text(feed) -> str:
    """Extract plain text from a RichLog widget."""
    return "".join(segment.text for strip in feed.lines for segment in strip)


# =============================================================================
# TUI PARITY TESTS
# =============================================================================

class TestTUIParity:
    """Tests for new TUI slash commands: /skills, /checkpoints, /rewind, /compact, /scan, /help."""

    @pytest.fixture
    def app(self, tmp_path):
        subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
        return HarnessMeshApp(repo_path=tmp_path, demo=True, db_path=tmp_path / "test_tui.db")

    @pytest.mark.asyncio
    async def test_help_includes_new_commands(self, app):
        async with app.run_test() as pilot:
            await pilot.pause()
            prompt = app.query_one("#prompt-input")
            prompt.value = "/help"
            await pilot.press("enter")
            await pilot.pause()
            
            feed = app.query_one("#chat-feed")
            content = _get_richlog_text(feed)
            assert "/skills" in content
            assert "/checkpoints" in content
            assert "/rewind" in content
            assert "/compact" in content
            assert "/scan" in content

    @pytest.mark.asyncio
    async def test_skills_command(self, app):
        async with app.run_test() as pilot:
            await pilot.pause()
            prompt = app.query_one("#prompt-input")
            prompt.value = "/skills"
            await pilot.press("enter")
            await pilot.pause()
            
            feed = app.query_one("#chat-feed")
            content = _get_richlog_text(feed)
            # Should show discovered skills (even if empty)
            assert "skill" in content.lower() or "no skills" in content.lower()

    @pytest.mark.asyncio
    async def test_checkpoints_usage(self, app):
        async with app.run_test() as pilot:
            await pilot.pause()
            prompt = app.query_one("#prompt-input")
            prompt.value = "/checkpoints"
            await pilot.press("enter")
            await pilot.pause()
            
            feed = app.query_one("#chat-feed")
            content = _get_richlog_text(feed)
            assert "Usage: /checkpoints <agent_id>" in content

    @pytest.mark.asyncio
    async def test_rewind_usage(self, app):
        async with app.run_test() as pilot:
            await pilot.pause()
            prompt = app.query_one("#prompt-input")
            prompt.value = "/rewind"
            await pilot.press("enter")
            await pilot.pause()
            
            feed = app.query_one("#chat-feed")
            content = _get_richlog_text(feed)
            assert "Usage: /rewind <agent_id> <checkpoint_id>" in content

    @pytest.mark.asyncio
    async def test_compact_command(self, app):
        async with app.run_test() as pilot:
            await pilot.pause()
            prompt = app.query_one("#prompt-input")
            prompt.value = "/compact"
            await pilot.press("enter")
            await pilot.pause()
            
            feed = app.query_one("#chat-feed")
            content = _get_richlog_text(feed)
            # Should either compact or show no messages message
            assert "compact" in content.lower() or "no messages" in content.lower()

    @pytest.mark.asyncio
    async def test_scan_command(self, app):
        async with app.run_test() as pilot:
            await pilot.pause()
            prompt = app.query_one("#prompt-input")
            prompt.value = "/scan"
            await pilot.press("enter")
            await pilot.pause()
            
            feed = app.query_one("#chat-feed")
            content = _get_richlog_text(feed)
            # Should run scan and show results
            assert "scan" in content.lower() or "secret" in content.lower() or "pii" in content.lower() or "no " in content.lower()


# =============================================================================
# EXISTING TESTS MUST STILL PASS
# =============================================================================

class TestNoRegressions:
    """Verify existing functionality still works."""

    def test_cli_ctl_help_still_works(self):
        result = subprocess.run(
            [sys.executable, "-m", "harness_mesh.cli_ctl", "--help"],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0
        for subcmd in ("health", "state", "send", "perm", "diff", "qa-api", "qa-ui", "bridge-send"):
            assert subcmd in result.stdout

    def test_tui_app_help_still_works(self):
        result = subprocess.run(
            [sys.executable, "-m", "harness_mesh.tui.app", "--help"],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0
        assert "harness-mesh" in result.stdout

    def test_pyproject_toml_has_harness_headless(self):
        import tomllib
        with open("pyproject.toml", "rb") as f:
            data = tomllib.load(f)
        assert "harness-headless" in data["project"]["scripts"]
        assert data["project"]["scripts"]["harness-headless"] == "harness_mesh.headless:main"

    @pytest.mark.asyncio
    async def test_existing_slash_commands_still_work(self, tmp_path):
        subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
        app = HarnessMeshApp(repo_path=tmp_path, demo=True, db_path=tmp_path / "test.db")
        
        async with app.run_test() as pilot:
            await pilot.pause()
            prompt = app.query_one("#prompt-input")
            
            # Test /agents
            prompt.value = "/agents"
            await pilot.press("enter")
            await pilot.pause()
            feed = app.query_one("#chat-feed")
            content = _get_richlog_text(feed)
            assert "coder" in content
            assert "reviewer" in content
            
            # Test /clear
            prompt.value = "/clear"
            await pilot.press("enter")
            await pilot.pause()
            # Should clear feed
            
            # Test /diff usage
            prompt.value = "/diff"
            await pilot.press("enter")
            await pilot.pause()
            feed = app.query_one("#chat-feed")
            content = _get_richlog_text(feed)
            assert "Usage: /diff <agent_id>" in content


# =============================================================================
# APP.JS SYNTAX CHECK
# =============================================================================

class TestDesktopAppSyntax:
    """Verify desktop/renderer/app.js has valid JavaScript syntax."""

    def test_app_js_syntax(self):
        result = subprocess.run(
            ["node", "--check", "desktop/renderer/app.js"],
            capture_output=True,
            text=True,
            cwd="."
        )
        assert result.returncode == 0, f"JavaScript syntax error: {result.stderr}"