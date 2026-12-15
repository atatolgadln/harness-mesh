"""Tests for harness_mesh.cli_ctl (`harness-ctl`)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from harness_mesh import cli_ctl


class TestCliParsing:
    """Verify argument parsing for all subcommands and flag positions."""

    def test_help_exits_zero(self, capsys: pytest.CaptureFixture[str]) -> None:
        with pytest.raises(SystemExit) as exc_info:
            cli_ctl.main(["--help"])
        assert exc_info.value.code == 0
        out = capsys.readouterr().out
        for subcmd in ("health", "state", "models", "files", "tasks", "send", "perm", "approvals", "diff", "verify", "discard", "scratchpad", "qa-api", "qa-ui"):
            assert subcmd in out

    @pytest.mark.parametrize(
        "argv,expected_cmd",
        [
            (["health"], "health"),
            (["--json", "health"], "health"),
            (["health", "--json"], "health"),
            (["--base-url", "http://127.0.0.1:9000", "state", "--json"], "state"),
            (["models"], "models"),
            (["files"], "files"),
            (["tasks", "list"], "tasks"),
            (["tasks", "new", "--title", "My Task"], "tasks"),
            (["tasks", "select", "task-123"], "tasks"),
            (["tasks", "analytics", "task-123"], "tasks"),
            (["tasks", "export", "task-123"], "tasks"),
            (["send", "hello", "@coder"], "send"),
            (["perm", "coder", "worktree_write"], "perm"),
            (["approvals", "list"], "approvals"),
            (["approvals", "approve", "req-1"], "approvals"),
            (["approvals", "reject", "req-2"], "approvals"),
            (["diff", "coder"], "diff"),
            (["verify", "coder", "--cmd", "pytest -q"], "verify"),
            (["discard", "coder"], "discard"),
            (["scratchpad", "get"], "scratchpad"),
            (["scratchpad", "set", "Spec:", "v1"], "scratchpad"),
            (["qa-api", "--spawn-demo", "--json"], "qa-api"),
            (["qa-ui", "--cdp-port", "9222", "--screenshot", "out.png"], "qa-ui"),
        ],
    )
    def test_subcommand_parsing(self, argv: list[str], expected_cmd: str) -> None:
        parser = cli_ctl.build_parser()
        args = parser.parse_args(argv)
        assert args.command == expected_cmd

    def test_global_flags_both_positions(self) -> None:
        parser = cli_ctl.build_parser()
        a1 = parser.parse_args(["--json", "--base-url", "http://127.0.0.1:9999", "health"])
        assert a1.as_json is True
        assert a1.base_url == "http://127.0.0.1:9999"

        a2 = parser.parse_args(["qa-api", "--spawn-demo", "--json", "--base-url", "http://127.0.0.1:9998"])
        assert a2.as_json is True
        assert a2.base_url == "http://127.0.0.1:9998"
        assert a2.spawn_demo is True

    def test_invalid_permission_rejected(self) -> None:
        parser = cli_ctl.build_parser()
        with pytest.raises(SystemExit) as exc_info:
            parser.parse_args(["perm", "coder", "root_admin"])
        assert exc_info.value.code != 0

    def test_invalid_base_url_scheme_rejected(self) -> None:
        with pytest.raises(cli_ctl.CliError):
            cli_ctl._validate_base_url("file:///etc/passwd")


class TestQaApiSpawnDemo:
    """End-to-end test of `qa-api --spawn-demo` against a real temporary demo server."""

    def test_qa_api_spawn_demo_passes(self, capsys: pytest.CaptureFixture[str]) -> None:
        code = cli_ctl.main(["qa-api", "--spawn-demo", "--json"])
        out = capsys.readouterr().out
        assert code == 0, f"qa-api failed with output:\n{out}"

        report = json.loads(out)
        assert report["suite"] == "qa-api"
        assert report["spawn_demo"] is True
        assert report["passed"] is True
        assert report["summary"]["failed"] == 0

        check_names = {c["name"]: c["passed"] for c in report["checks"]}
        expected = {
            "health",
            "state",
            "new_task_hop_count",
            "scratchpad_roundtrip",
            "model_discovery",
            "task_analytics",
            "task_export",
            "agent_presets",
        }
        assert expected.issubset(check_names.keys())
        assert all(check_names[name] for name in expected)

    def test_module_invocation_qa_api(self) -> None:
        res = subprocess.run(
            [sys.executable, "-m", "harness_mesh.cli_ctl", "qa-api", "--spawn-demo", "--json"],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert res.returncode == 0, f"stderr={res.stderr}\nstdout={res.stdout}"
        report = json.loads(res.stdout)
        assert report["passed"] is True


class TestSubcommandDispatchMocked:
    """Test CLI subcommand dispatch wiring with a mocked HarnessClient."""

    def test_dispatch_commands(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        calls: list[tuple[str, str, dict[str, Any] | None]] = []

        def fake_request_json(
            self: cli_ctl.HarnessClient,
            method: str,
            path: str,
            payload: dict[str, Any] | None = None,
            timeout: float | None = None,
        ) -> Any:
            calls.append((method, path, payload))
            if path == "/api/health":
                return {"status": "ok", "version": "0.2.0"}
            if path == "/api/agents/coder/permission":
                return {"status": "updated", "agent_id": "coder", "profile": "turbo"}
            if path == "/api/approvals":
                return {"approvals": []}
            if path == "/api/task/scratchpad":
                return {"content": payload["content"] if payload else "hello"}
            if path == "/api/worktree/coder/verify":
                return {"passed": True, "exit_code": 0, "command": "pytest -q", "output": "ok"}
            return {"status": "ok"}

        monkeypatch.setattr(cli_ctl.HarnessClient, "request_json", fake_request_json)

        assert cli_ctl.main(["health", "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["status"] == "ok"

        assert cli_ctl.main(["perm", "coder", "turbo", "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["profile"] == "turbo"

        assert cli_ctl.main(["approvals", "list", "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["approvals"] == []

        assert cli_ctl.main(["scratchpad", "set", "Plan", "A", "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["content"] == "Plan A"

        assert cli_ctl.main(["verify", "coder", "--cmd", "pytest -q", "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["passed"] is True

        assert ("POST", "/api/agents/coder/permission", {"profile": "turbo"}) in calls
        assert ("PUT", "/api/task/scratchpad", {"content": "Plan A"}) in calls
        assert ("POST", "/api/worktree/coder/verify", {"command": "pytest -q"}) in calls

    def test_qa_ui_dispatch_mocked(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        shot_path = tmp_path / "ui.png"

        def fake_qa_ui(cdp_port: int, screenshot_path: str | None = None) -> dict[str, Any]:
            assert cdp_port == 9222
            assert screenshot_path == str(shot_path)
            return {
                "suite": "qa-ui",
                "cdp_port": cdp_port,
                "target_url": "file:///index.html",
                "passed": True,
                "summary": {"passed": 4, "failed": 0, "total": 4},
                "checks": [],
                "screenshot": screenshot_path,
            }

        monkeypatch.setattr(cli_ctl, "run_qa_ui", fake_qa_ui)
        code = cli_ctl.main(["qa-ui", "--cdp-port", "9222", "--screenshot", str(shot_path), "--json"])
        assert code == 0
        report = json.loads(capsys.readouterr().out)
        assert report["suite"] == "qa-ui"
        assert report["passed"] is True
