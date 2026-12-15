"""Tests for the P0 Quick Wins: autonomous /goal loop, secret/PII pre-commit scanner,
and ecosystem rules/skills unification.
"""

from __future__ import annotations

import subprocess
import time
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from harness_mesh.core.adapters.mock import MockAdapter
from harness_mesh.core.models import AgentConfig, AgentEvent, EventType, PermissionProfile
from harness_mesh.core.orchestrator import Orchestrator
from harness_mesh.core.security_scan import scan_text_for_secrets
from harness_mesh.core.skills import discover_skills
from harness_mesh.server import api as api_module
from harness_mesh.server.api import create_app

# A syntactically valid-looking but fake GitHub token used only for testing.
FAKE_GHP = "ghp_" + "TestOnlyFakeToken0123456789abcdefghij"  # noqa: S105


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "README.md").write_text("# Test Repo\n", encoding="utf-8")
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    _init_git_repo(path)
    return path


def _wait_for_goal(client: TestClient, goal_id: str, timeout: float = 15.0) -> dict:
    deadline = time.time() + timeout
    data: dict = {}
    while time.time() < deadline:
        resp = client.get(f"/api/workflows/goal/{goal_id}")
        assert resp.status_code == 200
        data = resp.json()
        if data["status"] in ("completed", "failed"):
            return data
        time.sleep(0.05)
    pytest.fail(f"Goal {goal_id} did not finish within {timeout}s: {data}")


# ---------------------------------------------------------------------------
# 1. Autonomous /goal loop
# ---------------------------------------------------------------------------

FIXED_BY_AGENT = "fixed.txt"


class _FixingAdapter(MockAdapter):
    """Simulates an agent that only fixes the bug when handed the failing output.

    The first invocation (the initial goal prompt) does nothing, so verification
    fails; the second invocation (the "fix this" dispatch) writes the marker so
    the next verification passes.
    """

    def __init__(self, config: AgentConfig, workdir: Path) -> None:
        super().__init__(config, response_delay=0, enable_file_ops=False)
        self._target_workdir = workdir
        self.calls = 0

    async def send(self, prompt: str, session_id: str | None = None) -> AsyncIterator[AgentEvent]:
        self.calls += 1
        if self.calls >= 2:
            self._target_workdir.mkdir(parents=True, exist_ok=True)
            (self._target_workdir / FIXED_BY_AGENT).write_text("fixed\n", encoding="utf-8")
        yield AgentEvent(
            type=EventType.TOKEN,
            agent_id=self.config.id,
            task_id="",
            payload={"token": "done"},
        )


def _marker_verify_command() -> str:
    """Portable (no-Windows-builtin) verify command that passes once the marker exists."""
    import sys

    code = f"import pathlib,sys; sys.exit(0 if pathlib.Path('{FIXED_BY_AGENT}').exists() else 1)"
    return f'"{sys.executable}" -c "{code}"'


class TestGoalLoop:
    def test_passing_verification_stops_at_iteration_1(self, repo: Path) -> None:
        app = create_app(repo_path=repo, demo=True)
        with TestClient(app) as client:
            resp = client.post(
                "/api/workflows/goal",
                json={
                    "prompt": "verify this",
                    "verify_command": "exit 0",
                    "max_iterations": 3,
                },
            )
            assert resp.status_code == 200, resp.text
            created = resp.json()
            assert created["status"] == "running"
            assert created["agent_id"] == "coder"
            assert created["max_iterations"] == 3

            data = _wait_for_goal(client, created["goal_id"])
            assert data["status"] == "completed"
            assert data["passed"] is True
            assert len(data["iterations"]) == 1
            first = data["iterations"][0]
            assert first["iteration"] == 1
            assert first["passed"] is True
            assert first["exit_code"] == 0
            assert first["command"] == "exit 0"
            assert "output_preview" in first
            assert data["verify_command"] == "exit 0"

    def test_failing_verification_retries_until_max_iterations(self, repo: Path) -> None:
        app = create_app(repo_path=repo, demo=True)
        with TestClient(app) as client:
            resp = client.post(
                "/api/workflows/goal",
                json={
                    "prompt": "make it pass",
                    "verify_command": "exit 7",
                    "max_iterations": 2,
                },
            )
            assert resp.status_code == 200, resp.text
            goal_id = resp.json()["goal_id"]

            data = _wait_for_goal(client, goal_id)
            assert data["status"] == "failed"
            assert data["passed"] is False
            assert len(data["iterations"]) == 2
            assert [it["iteration"] for it in data["iterations"]] == [1, 2]
            assert all(it["passed"] is False for it in data["iterations"])
            assert all(it["exit_code"] == 7 for it in data["iterations"])
            assert all(it["command"] == "exit 7" for it in data["iterations"])

    def test_failing_verification_retries_then_passes(self, repo: Path) -> None:
        # Ensure a clean starting state (a prior run may have left the marker).
        marker = repo / FIXED_BY_AGENT
        if marker.exists():
            marker.unlink()

        app = create_app(repo_path=repo, demo=True)
        with TestClient(app) as client:
            orchestrator = api_module._orchestrator
            assert orchestrator is not None

            # READ_ONLY in demo mode => no worktree, so verification runs in the repo root.
            cfg = AgentConfig(
                id="fixer",
                name="Fixer",
                role="fixer",
                permission_profile=PermissionProfile.READ_ONLY,
            )
            workdir = repo.resolve()
            adapter = _FixingAdapter(cfg, workdir)

            async def register() -> None:
                await orchestrator.register_agent(cfg, adapter)

            # TestClient already runs a portal; drive the coroutine on it.
            client.portal.call(register)  # type: ignore[attr-defined]
            add_resp = client.post("/api/task/agents/add", json={"agent_id": "fixer"})
            assert add_resp.status_code == 200

            verify = _marker_verify_command()
            resp = client.post(
                "/api/workflows/goal",
                json={"prompt": "fix it", "agent_id": "fixer", "verify_command": verify, "max_iterations": 3},
            )
            assert resp.status_code == 200, resp.text
            data = _wait_for_goal(client, resp.json()["goal_id"])

            assert data["status"] == "completed"
            assert data["passed"] is True
            assert len(data["iterations"]) == 2
            assert data["iterations"][0]["passed"] is False
            assert data["iterations"][1]["passed"] is True
            assert data["iterations"][1]["exit_code"] == 0

            # Evidence from the last iteration is persisted on the active task (via /api/state).
            active = client.get("/api/state").json()["active_task"]
            evidence = active["metadata"].get("goal_evidence")
            assert evidence is not None
            assert evidence["passed"] is True
            assert evidence["iteration"] == 2

    def test_unknown_agent_returns_404(self, repo: Path) -> None:
        app = create_app(repo_path=repo, demo=True)
        with TestClient(app) as client:
            resp = client.post(
                "/api/workflows/goal",
                json={"prompt": "x", "agent_id": "nope", "verify_command": "exit 0"},
            )
            assert resp.status_code == 404

    def test_get_unknown_goal_returns_404(self, repo: Path) -> None:
        app = create_app(repo_path=repo, demo=True)
        with TestClient(app) as client:
            resp = client.get("/api/workflows/goal/does-not-exist")
            assert resp.status_code == 404

    def test_goal_listed_in_commands(self, repo: Path) -> None:
        app = create_app(repo_path=repo, demo=True)
        with TestClient(app) as client:
            cmds = {c["name"]: c for c in client.get("/api/commands").json()["commands"]}
            assert "/goal" in cmds
            assert cmds["/goal"]["source"] == "builtin"
            assert "verify-until-pass" in cmds["/goal"]["description"]


# ---------------------------------------------------------------------------
# 2. Secret / PII scanner
# ---------------------------------------------------------------------------

class TestScanTextForSecrets:
    def test_detects_openai_key_redacted(self) -> None:
        raw = "sk-" + "abcdef0123456789abcdef0123456789"
        findings = scan_text_for_secrets(f'key = "{raw}"\n')
        highs = [f for f in findings if f["severity"] == "high"]
        assert highs, findings
        assert any(f["type"] == "OpenAI API key" for f in highs)
        assert all(raw not in f["snippet"] for f in findings)

    def test_detects_github_token_redacted(self) -> None:
        findings = scan_text_for_secrets(f"token: {FAKE_GHP}\n")
        assert any(f["type"] == "GitHub token" and f["severity"] == "high" for f in findings)
        assert all(FAKE_GHP not in f["snippet"] for f in findings)

    def test_detects_multiple_vendor_keys(self) -> None:
        nvapi = "nvapi-" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6"
        aiza = "AIza" + "B" * 35
        aws = "AKIA" + "Q1W2E3R4T5Y6U7I8"
        text = "\n".join([nvapi, aiza, aws])
        findings = scan_text_for_secrets(text)
        types = {f["type"] for f in findings if f["severity"] == "high"}
        assert {"NVIDIA NIM API key", "Google AI API key", "AWS access key"} <= types

    def test_detects_private_key(self) -> None:
        text = "-----BEGIN RSA PRIVATE KEY-----\nMIIEow...\n-----END RSA PRIVATE KEY-----\n"
        findings = scan_text_for_secrets(text)
        assert any(f["type"] == "Private key" and f["severity"] == "high" for f in findings)

    def test_detects_password_and_api_key_assignment(self) -> None:
        text = 'password = "hunter2secret"\napi_key = "ABCDEFGHIJKLMNOP"\n'
        findings = scan_text_for_secrets(text)
        types = {f["type"] for f in findings if f["severity"] == "high"}
        assert "Hardcoded password" in types
        assert "Hardcoded API key" in types

    def test_email_and_ssn_are_warnings(self) -> None:
        text = "contact: dev@example.com\nssn: 123-45-6789\n"
        findings = scan_text_for_secrets(text)
        by_type = {f["type"]: f for f in findings}
        assert by_type["Email address"]["severity"] == "warning"
        assert by_type["SSN-like PII"]["severity"] == "warning"

    def test_line_numbers_reported(self) -> None:
        text = "line one\nline two\n" + "sk-" + "z" * 32 + "\n"
        findings = scan_text_for_secrets(text)
        assert any(f["line"] == 3 for f in findings)

    def test_clean_code_returns_empty(self) -> None:
        clean = (
            "def add(a, b):\n"
            '    """Add two numbers."""\n'
            "    return a + b\n"
        )
        assert scan_text_for_secrets(clean) == []
        assert scan_text_for_secrets("") == []


class TestSecretScanEndpoints:
    def test_scan_secrets_clean(self, repo: Path) -> None:
        (repo / "clean.py").write_text("x = 1\ny = x + 2\n", encoding="utf-8")
        app = create_app(repo_path=repo, demo=True)
        with TestClient(app) as client:
            resp = client.get("/api/workspace/scan-secrets")
            assert resp.status_code == 200
            data = resp.json()
            assert data["clean"] is True
            assert data["high_count"] == 0
            assert data["findings"] == []

    def test_scan_secrets_detects_working_tree(self, repo: Path) -> None:
        (repo / "leak.py").write_text(f'TOKEN = "{FAKE_GHP}"\n', encoding="utf-8")
        app = create_app(repo_path=repo, demo=True)
        with TestClient(app) as client:
            data = client.get("/api/workspace/scan-secrets").json()
            assert data["clean"] is False
            assert data["high_count"] >= 1
            assert any(f["type"] == "GitHub token" for f in data["findings"])
            assert any(f.get("file") == "leak.py" for f in data["findings"])
            assert all(FAKE_GHP not in f["snippet"] for f in data["findings"])

    def test_commit_blocks_high_severity_secret(self, repo: Path) -> None:
        (repo / "leak.env").write_text(f"GH_TOKEN={FAKE_GHP}\n", encoding="utf-8")
        app = create_app(repo_path=repo, demo=True)
        with TestClient(app) as client:
            resp = client.post(
                "/api/workspace/commit",
                json={"message": "add leak", "files": ["leak.env"]},
            )
            assert resp.status_code == 400, resp.text
            detail = resp.json()["detail"]
            assert "GitHub token" in detail
            assert "leak.env" in detail
            assert FAKE_GHP not in detail

            # Nothing was committed.
            log = subprocess.run(
                ["git", "log", "--oneline"], cwd=repo, capture_output=True, text=True
            ).stdout
            assert "add leak" not in log

    def test_commit_allows_with_allow_secrets(self, repo: Path) -> None:
        (repo / "leak.env").write_text(f"GH_TOKEN={FAKE_GHP}\n", encoding="utf-8")
        app = create_app(repo_path=repo, demo=True)
        with TestClient(app) as client:
            resp = client.post(
                "/api/workspace/commit",
                json={"message": "add leak override", "files": ["leak.env"], "allow_secrets": True},
            )
            assert resp.status_code == 200, resp.text
            assert resp.json()["commit_hash"] != ""

            log = subprocess.run(
                ["git", "log", "--oneline"], cwd=repo, capture_output=True, text=True
            ).stdout
            assert "add leak override" in log

    def test_commit_clean_file_succeeds(self, repo: Path) -> None:
        (repo / "feature.py").write_text("def f():\n    return 42\n", encoding="utf-8")
        app = create_app(repo_path=repo, demo=True)
        with TestClient(app) as client:
            resp = client.post(
                "/api/workspace/commit",
                json={"message": "add feature", "files": ["feature.py"]},
            )
            assert resp.status_code == 200, resp.text


# ---------------------------------------------------------------------------
# 3. Ecosystem rules & skills unification
# ---------------------------------------------------------------------------

class TestProjectMemoryUnification:
    def test_loads_copilot_instructions(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        (repo / ".github").mkdir(parents=True)
        (repo / ".github" / "copilot-instructions.md").write_text(
            "Copilot says: prefer small functions.\n", encoding="utf-8"
        )
        filename, content = Orchestrator._load_project_memory(repo)
        assert ".github/copilot-instructions.md" in filename
        assert "prefer small functions" in content

    def test_combines_harness_and_claude_md(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        repo.mkdir(parents=True)
        (repo / "HARNESS.md").write_text("Harness rule alpha.\n", encoding="utf-8")
        (repo / "CLAUDE.md").write_text("Claude rule beta.\n", encoding="utf-8")
        filename, content = Orchestrator._load_project_memory(repo)
        assert "HARNESS.md" in filename
        assert "CLAUDE.md" in filename
        assert "Harness rule alpha." in content
        assert "Claude rule beta." in content
        # Priority: HARNESS before CLAUDE
        assert content.index("Harness rule alpha.") < content.index("Claude rule beta.")

    def test_total_content_capped(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        repo.mkdir(parents=True)
        (repo / "HARNESS.md").write_text("A" * 6000, encoding="utf-8")
        (repo / "CLAUDE.md").write_text("B" * 6000, encoding="utf-8")
        _, content = Orchestrator._load_project_memory(repo)
        assert len(content) <= 8000

    def test_empty_repo_returns_empty(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        repo.mkdir(parents=True)
        assert Orchestrator._load_project_memory(repo) == ("", "")


class TestSkillsUnification:
    def test_discovers_claude_skills_and_commands(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        home = tmp_path / "home"

        skill_dir = repo / ".claude" / "skills" / "claude-qa"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text(
            "---\nname: claude-qa\ndescription: Claude QA skill\n---\nRun QA.\n",
            encoding="utf-8",
        )

        commands_dir = repo / ".claude" / "commands"
        commands_dir.mkdir(parents=True)
        (commands_dir / "deploy.md").write_text(
            "# Deploy the app\n\nRun the deploy script.\n", encoding="utf-8"
        )

        skills = discover_skills(repo_root=repo, home_dir=home)
        by_name = {s["name"]: s for s in skills}
        assert "claude-qa" in by_name
        assert by_name["claude-qa"]["source"] == "claude"
        assert by_name["claude-qa"]["description"] == "Claude QA skill"
        assert "deploy" in by_name
        assert by_name["deploy"]["source"] == "claude"
        assert "Deploy the app" not in by_name["deploy"]["description"]
        assert "Run the deploy script" in by_name["deploy"]["description"]

    def test_existing_first_party_skills_still_win(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        home = tmp_path / "home"

        harness_skill = repo / ".harness" / "skills" / "shared"
        harness_skill.mkdir(parents=True)
        (harness_skill / "SKILL.md").write_text(
            "---\nname: shared\ndescription: Harness version\n---\nH\n", encoding="utf-8"
        )
        claude_skill = repo / ".claude" / "skills" / "shared"
        claude_skill.mkdir(parents=True)
        (claude_skill / "SKILL.md").write_text(
            "---\nname: shared\ndescription: Claude version\n---\nC\n", encoding="utf-8"
        )

        skills = discover_skills(repo_root=repo, home_dir=home)
        shared = [s for s in skills if s["name"] == "shared"]
        assert len(shared) == 1
        assert shared[0]["source"] == "workspace"
        assert shared[0]["description"] == "Harness version"
