"""Security regression tests for audit fixes across HTTP/WS, Git, MCP, Hooks, and Orchestrator."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from harness_mesh.core.adapters.copilot import CopilotAdapter
from harness_mesh.core.hooks import evaluate_tool_permission, run_lifecycle_hooks, save_hooks_config
from harness_mesh.core.mcp_server import write_mcp_config
from harness_mesh.core.models import AgentConfig, PermissionProfile
from harness_mesh.core.skills import _is_safe_skill_file
from harness_mesh.server.api import _validate_loopback_host, create_app, is_allowed_ws_origin
from harness_mesh.ui_qa_mcp import _resolve_safe_output_path


def _init_git_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=path, check=True, capture_output=True)
    (path / "README.md").write_text("# Test\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=path, check=True, capture_output=True)
    return path


class TestHttpAndWebSocketSecurity:
    def test_trusted_host_blocks_dns_rebinding_host(self, tmp_path: Path) -> None:
        repo = _init_git_repo(tmp_path / "repo")
        app = create_app(repo, demo=True)
        with TestClient(app) as client:
            resp = client.get("/api/state", headers={"Host": "rebind.evil.example:8765"})
            assert resp.status_code == 400

    def test_cross_origin_mutating_post_blocked(self, tmp_path: Path) -> None:
        repo = _init_git_repo(tmp_path / "repo")
        app = create_app(repo, demo=True)
        with TestClient(app) as client:
            resp = client.post("/api/task/kill", headers={"Origin": "https://evil.example"})
            assert resp.status_code == 403

    def test_optional_bearer_token_enforced_when_configured(self, tmp_path: Path) -> None:
        repo = _init_git_repo(tmp_path / "repo")
        app = create_app(repo, demo=True, api_token="test-secret-token-123")
        with TestClient(app) as client:
            assert client.get("/api/state").status_code == 401
            assert client.get("/api/state", headers={"Authorization": "Bearer wrong"}).status_code == 401
            assert client.get("/api/state", headers={"Authorization": "Bearer test-secret-token-123"}).status_code == 200

    def test_ws_origin_validation(self) -> None:
        assert is_allowed_ws_origin(None) is True
        assert is_allowed_ws_origin("null") is True
        assert is_allowed_ws_origin("http://127.0.0.1:8765") is True
        assert is_allowed_ws_origin("http://localhost:8765") is True
        assert is_allowed_ws_origin("https://evil.example") is False
        assert is_allowed_ws_origin("http://127.0.0.1.evil.example") is False

    def test_loopback_host_validator_rejects_non_loopback(self) -> None:
        _validate_loopback_host("127.0.0.1")
        _validate_loopback_host("localhost")
        _validate_loopback_host("::1")
        for bad in ("0.0.0.0", "::", "192.168.1.10", "example.com"):
            with pytest.raises(ValueError):
                _validate_loopback_host(bad)


class TestGitAndFileControls:
    def test_commit_rejects_leading_dash_git_flag_injection(self, tmp_path: Path) -> None:
        repo = _init_git_repo(tmp_path / "repo")
        app = create_app(repo, demo=True)
        with TestClient(app) as client:
            resp = client.post(
                "/api/workspace/commit",
                json={"message": "test", "files": ["--chmod=+x", "README.md"]},
            )
            assert resp.status_code == 400

    def test_commit_fails_closed_when_secret_scanner_errors(self, tmp_path: Path) -> None:
        repo = _init_git_repo(tmp_path / "repo")
        (repo / "note.txt").write_text("hello\n", encoding="utf-8")
        app = create_app(repo, demo=True)
        with TestClient(app) as client:
            with patch("harness_mesh.server.api._scan_workspace_diff", side_effect=RuntimeError("boom")):
                resp = client.post(
                    "/api/workspace/commit",
                    json={"message": "test", "files": ["note.txt"]},
                )
                assert resp.status_code == 500

    def test_workspace_file_blocks_git_internals_variants(self, tmp_path: Path) -> None:
        repo = _init_git_repo(tmp_path / "repo")
        app = create_app(repo, demo=True)
        with TestClient(app) as client:
            for probe in (".git/config", ".\\.git\\config", ".GIT/config"):
                resp = client.get("/api/workspace/file", params={"path": probe})
                assert resp.status_code in (400, 403)


class TestMcpHooksAndSkillsSecurity:
    def test_write_mcp_config_excludes_ui_qa_by_default(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("HARNESS_ENABLE_UI_QA_MCP", raising=False)
        cfg_path = tmp_path / "mcp_config.json"
        write_mcp_config(tmp_path / "harness.db", cfg_path)
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
        assert "harness-mesh" in data["mcpServers"]
        assert "harness-mesh-ui-qa" not in data["mcpServers"]

    def test_copilot_read_only_denies_write_shell_and_dangerous_mcp_tools(self) -> None:
        adapter = CopilotAdapter(
            AgentConfig(id="cop", name="Cop", role="reviewer", permission_profile=PermissionProfile.READ_ONLY)
        )
        cmd = adapter.build_command("inspect")
        assert "--deny-tool=write" in cmd
        assert "--deny-tool=shell" in cmd
        assert "--deny-tool=harness-mesh(run_verify)" in cmd
        assert "--deny-tool=harness-mesh(merge_worktree)" in cmd

    def test_hook_prefix_rule_blocks_shell_chaining(self) -> None:
        cfg = {"permissions": {"allow": ["Bash(pytest:*)"], "ask": [], "deny": []}}
        assert evaluate_tool_permission("Bash", "pytest tests/", config=cfg)["decision"] == "allow"
        assert evaluate_tool_permission("Bash", "pytest && whoami", config=cfg)["decision"] != "allow"
        assert evaluate_tool_permission("Bash", "pytest_evil", config=cfg)["decision"] != "allow"

    @pytest.mark.asyncio
    async def test_hook_env_scrubs_sensitive_tokens(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("GEMINI_API_KEY", "super-secret-value")
        save_hooks_config(
            tmp_path,
            {
                "hooks": {
                    "PreMerge": [
                        {
                            "command": 'python -c "import os, sys; sys.exit(1 if os.environ.get(\'GEMINI_API_KEY\') else 0)"'
                        }
                    ]
                }
            },
        )
        res = await run_lifecycle_hooks("PreMerge", tmp_path, cwd=tmp_path)
        assert res["passed"] is True

    def test_ui_qa_output_path_rejects_escape(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError):
            _resolve_safe_output_path(str(tmp_path / "outside.png"))

    def test_skills_reject_symlinks(self, tmp_path: Path) -> None:
        skill_file = tmp_path / "SKILL.md"
        skill_file.write_text("# skill", encoding="utf-8")
        with patch.object(Path, "is_symlink", return_value=True):
            assert _is_safe_skill_file(skill_file, tmp_path) is False
