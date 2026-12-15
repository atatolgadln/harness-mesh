"""Tests for P1B: Cost & Budget Guardrail, Smart Model Router, Diff Inline Review Comments, GitHub PR Status Sync."""

from __future__ import annotations

import json
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from harness_mesh.core.budget import (
    compute_task_budget_status,
    estimate_cost_usd,
    suggest_model_route,
)
from harness_mesh.core.models import AgentConfig, Message, TaskCard
from harness_mesh.server import api as api_module
from harness_mesh.server.api import create_app

FAKE_GHP = "ghp_" + "TestOnlyFakeToken0123456789abcdefghij"


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "README.md").write_text("# Test Repo\n", encoding="utf-8")
    _git(repo, "init")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "init")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    _init_git_repo(path)
    return path


def _py_exit(code: int) -> str:
    return f'"{sys.executable}" -c "import sys; sys.exit({code})"'


# ---------------------------------------------------------------------------
# 1. Budget Core Functions
# ---------------------------------------------------------------------------


class TestEstimateCostUsd:
    def test_gemini_known_model(self) -> None:
        cost = estimate_cost_usd("gemini-4-neon-medium", 1_000_000, 1_000_000)
        # input: 0.15, output: 0.60 per 1M
        assert cost == 0.75

    def test_claude_known_model(self) -> None:
        cost = estimate_cost_usd("claude-sonnet-4", 1_000_000, 1_000_000)
        # input: 3.00, output: 15.00 per 1M
        assert cost == 18.00

    def test_nvidia_nim_free(self) -> None:
        cost = estimate_cost_usd("nvidia-nim/nvidia/nemotron-3-ultra-550b-a55b", 1_000_000, 1_000_000)
        assert cost == 0.00

    def test_amd_token_lab_free(self) -> None:
        cost = estimate_cost_usd("amd-token-lab/Qwen3.8-27B", 1_000_000, 1_000_000)
        assert cost == 0.00

    def test_ollama_free(self) -> None:
        cost = estimate_cost_usd("ollama/llama3.1", 1_000_000, 1_000_000)
        assert cost == 0.00

    def test_mock_free(self) -> None:
        cost = estimate_cost_usd("mock-coder", 1_000_000, 1_000_000)
        assert cost == 0.00

    def test_unknown_model_fallback(self) -> None:
        cost = estimate_cost_usd("some-unknown-cloud-model", 1_000_000, 1_000_000)
        # default fallback: 0.50 + 1.50
        assert cost == 2.00

    def test_rounding(self) -> None:
        cost = estimate_cost_usd("gemini-4-neon-medium", 123456, 78901)
        # Should be rounded to 6 decimal places
        assert isinstance(cost, float)
        assert round(cost, 6) == cost


class TestComputeTaskBudgetStatus:
    def _make_task(self, budget_config: dict | None = None) -> TaskCard:
        metadata = {}
        if budget_config:
            metadata["budget"] = budget_config
        return TaskCard(
            id="task-123",
            title="Test Task",
            description="Test",
            metadata=metadata,
        )

    def _make_message(
        self,
        sender: str,
        input_tokens: int,
        output_tokens: int,
        duration_s: float = 1.0,
    ) -> Message:
        return Message(
            task_id="task-123",
            sender=sender,
            recipients=["user"],
            content="test",
            metadata={
                "usage": {
                    "input_tokens": input_tokens,
                    "output_tokens": output_tokens,
                    "total_tokens": input_tokens + output_tokens,
                    "duration_s": duration_s,
                }
            },
        )

    def test_no_budget_no_messages(self) -> None:
        task = self._make_task()
        status = compute_task_budget_status(task, [], {})
        assert status["total_tokens"] == 0
        assert status["estimated_cost_usd"] == 0.0
        assert status["exceeded"] is False
        assert status["remaining_usd"] is None
        assert status["remaining_tokens"] is None

    def test_with_messages_sums_correctly(self) -> None:
        task = self._make_task()
        messages = [
            self._make_message("coder", 1000, 500, 2.0),
            self._make_message("reviewer", 2000, 1000, 3.0),
        ]
        agent_models = {"coder": "gemini-4-neon-medium", "reviewer": "gemini-4-neon-high"}
        status = compute_task_budget_status(task, messages, agent_models)
        # coder: 1000 in, 500 out @ gemini-4-neon-medium (0.15/0.60) = 0.00015 + 0.0003 = 0.00045
        # reviewer: 2000 in, 1000 out @ gemini-4-neon-high (0.35/1.40) = 0.0007 + 0.0014 = 0.0021
        # total = 0.00255
        assert status["input_tokens"] == 3000
        assert status["output_tokens"] == 1500
        assert status["total_tokens"] == 4500
        assert status["total_duration_s"] == 5.0
        assert round(status["estimated_cost_usd"], 6) == 0.00255
        assert "coder" in status["per_agent"]
        assert "reviewer" in status["per_agent"]

    def test_budget_exceeded_usd(self) -> None:
        task = self._make_task({"max_budget_usd": 0.001})
        messages = [self._make_message("coder", 10000, 10000)]  # cost > 0.001
        agent_models = {"coder": "gemini-4-neon-medium"}
        status = compute_task_budget_status(task, messages, agent_models)
        assert status["exceeded"] is True
        assert status["remaining_usd"] is not None
        assert status["remaining_usd"] < 0

    def test_budget_exceeded_tokens(self) -> None:
        task = self._make_task({"max_tokens": 1000})
        messages = [self._make_message("coder", 2000, 0)]
        agent_models = {"coder": "gemini-4-neon-medium"}
        status = compute_task_budget_status(task, messages, agent_models)
        assert status["exceeded"] is True
        assert status["remaining_tokens"] is not None
        assert status["remaining_tokens"] < 0

    def test_budget_not_exceeded(self) -> None:
        task = self._make_task({"max_budget_usd": 10.0, "max_tokens": 100000})
        messages = [self._make_message("coder", 1000, 500)]
        agent_models = {"coder": "gemini-4-neon-medium"}
        status = compute_task_budget_status(task, messages, agent_models)
        assert status["exceeded"] is False
        assert status["remaining_usd"] is not None
        assert status["remaining_usd"] > 0
        assert status["remaining_tokens"] is not None
        assert status["remaining_tokens"] > 0


class TestSuggestModelRoute:
    def _make_agents(self) -> list[dict]:
        return [
            {
                "id": "opencode",
                "name": "OpenCode",
                "model": "nvidia-nim/nvidia/nemotron-3-ultra-550b-a55b",
                "permission_profile": "read_only",
            },
            {
                "id": "antigravity",
                "name": "Antigravity",
                "model": "gemini-4-neon-xhigh",
                "permission_profile": "read_only",
            },
            {
                "id": "copilot",
                "name": "GitHub Copilot",
                "model": "gpt-5",
                "permission_profile": "read_only",
            },
            {
                "id": "claude",
                "name": "Claude Code",
                "model": "claude-sonnet-4",
                "permission_profile": "read_only",
            },
        ]

    def test_trivial_task_prefers_local_fast(self) -> None:
        agents = self._make_agents()
        result = suggest_model_route("fix typo in README", agents)
        assert result["tier"] == "local_fast"
        assert result["recommended_agent"] in ("opencode", "antigravity")
        assert "trivial" in result["reason"]

    def test_quick_question_prefers_local_fast(self) -> None:
        agents = self._make_agents()
        result = suggest_model_route("how do I run tests?", agents)
        assert result["tier"] == "local_fast"

    def test_review_task_prefers_balanced(self) -> None:
        agents = self._make_agents()
        result = suggest_model_route("review this pull request for bugs", agents)
        assert result["tier"] == "balanced"
        assert result["recommended_agent"] in ("copilot", "opencode", "antigravity")

    def test_security_task_prefers_balanced(self) -> None:
        agents = self._make_agents()
        result = suggest_model_route("security audit for SQL injection", agents)
        assert result["tier"] == "balanced"

    def test_architecture_task_prefers_frontier(self) -> None:
        agents = self._make_agents()
        result = suggest_model_route("design a new microservices architecture", agents)
        assert result["tier"] == "frontier"
        assert result["recommended_agent"] in ("antigravity", "claude")

    def test_complex_task_prefers_frontier(self) -> None:
        agents = self._make_agents()
        prompt = "implement a full user authentication system with JWT tokens, refresh tokens, and OAuth2 integration across multiple services"
        result = suggest_model_route(prompt, agents)
        assert result["tier"] == "frontier"

    def test_budget_pressure_downshifts_frontier_to_local(self) -> None:
        agents = self._make_agents()
        budget_status = {
            "max_budget_usd": 1.0,
            "estimated_cost_usd": 0.85,  # 85% spent
        }
        result = suggest_model_route("design a new system architecture", agents, budget_status)
        assert result["tier"] == "local_fast"
        assert "downshifted" in result["reason"]


# ---------------------------------------------------------------------------
# 2. API Endpoints
# ---------------------------------------------------------------------------


class TestBudgetEndpoints:
    def test_get_budget_not_found(self, repo: Path) -> None:
        app = create_app(repo_path=repo, demo=True)
        with TestClient(app) as client:
            resp = client.get("/api/tasks/nonexistent/budget")
            assert resp.status_code == 404

    def test_get_budget_success(self, repo: Path) -> None:
        app = create_app(repo_path=repo, demo=True)
        with TestClient(app) as client:
            # Get active task
            state = client.get("/api/state").json()
            task_id = state["active_task"]["id"]

            resp = client.get(f"/api/tasks/{task_id}/budget")
            assert resp.status_code == 200
            data = resp.json()
            assert data["task_id"] == task_id
            assert "estimated_cost_usd" in data
            assert "per_agent" in data

    def test_put_budget_updates_limits(self, repo: Path) -> None:
        app = create_app(repo_path=repo, demo=True)
        with TestClient(app) as client:
            state = client.get("/api/state").json()
            task_id = state["active_task"]["id"]

            resp = client.put(f"/api/tasks/{task_id}/budget", json={"max_budget_usd": 5.0, "max_tokens": 10000})
            assert resp.status_code == 200
            data = resp.json()
            assert data["max_budget_usd"] == 5.0
            assert data["max_tokens"] == 10000

    def test_put_budget_validation(self, repo: Path) -> None:
        app = create_app(repo_path=repo, demo=True)
        with TestClient(app) as client:
            state = client.get("/api/state").json()
            task_id = state["active_task"]["id"]

            resp = client.put(f"/api/tasks/{task_id}/budget", json={"max_budget_usd": -1})
            assert resp.status_code == 422  # validation error


class TestRouterSuggestEndpoint:
    def test_router_suggest_without_task(self, repo: Path) -> None:
        app = create_app(repo_path=repo, demo=True)
        with TestClient(app) as client:
            resp = client.post("/api/router/suggest", json={"prompt": "fix a typo"})
            assert resp.status_code == 200
            data = resp.json()
            assert "recommended_agent" in data
            assert "recommended_model" in data
            assert "tier" in data
            assert "reason" in data

    def test_router_suggest_with_task(self, repo: Path) -> None:
        app = create_app(repo_path=repo, demo=True)
        with TestClient(app) as client:
            state = client.get("/api/state").json()
            task_id = state["active_task"]["id"]

            resp = client.post("/api/router/suggest", json={"prompt": "refactor the codebase", "task_id": task_id})
            assert resp.status_code == 200
            data = resp.json()
            assert data["tier"] in ("local_fast", "balanced", "frontier")


class TestDiffCommentsEndpoints:
    def _register_writer(self, client: TestClient, repo: Path) -> str:
        orchestrator = api_module._orchestrator
        assert orchestrator is not None
        from harness_mesh.core.models import PermissionProfile
        from harness_mesh.core.adapters.mock import MockAdapter

        cfg = AgentConfig(
            id="writer",
            name="Writer",
            role="writer",
            permission_profile=PermissionProfile.WORKTREE_WRITE,
        )

        async def register() -> None:
            await orchestrator.register_agent(cfg, MockAdapter(cfg, response_delay=0, enable_file_ops=False))

        client.portal.call(register)
        reg = orchestrator.get_agent("writer")
        assert reg is not None and reg.workdir
        return reg.workdir

    def test_get_comments_empty(self, repo: Path) -> None:
        app = create_app(repo_path=repo, demo=True)
        with TestClient(app) as client:
            self._register_writer(client, repo)
            resp = client.get("/api/worktree/writer/comments")
            assert resp.status_code == 200
            data = resp.json()
            assert data["agent_id"] == "writer"
            assert data["comments"] == []

    def test_create_comment(self, repo: Path) -> None:
        app = create_app(repo_path=repo, demo=True)
        with TestClient(app) as client:
            self._register_writer(client, repo)
            resp = client.post("/api/worktree/writer/comments", json={"file": "src/main.py", "line": 42, "body": "Please fix this"})
            assert resp.status_code == 200
            data = resp.json()
            assert data["comment"]["file"] == "src/main.py"
            assert data["comment"]["line"] == 42
            assert data["comment"]["body"] == "Please fix this"
            assert data["comment"]["resolved"] is False
            assert "id" in data["comment"]

            # Verify it appears in GET
            resp2 = client.get("/api/worktree/writer/comments")
            assert len(resp2.json()["comments"]) == 1

    def test_create_comment_validation(self, repo: Path) -> None:
        app = create_app(repo_path=repo, demo=True)
        with TestClient(app) as client:
            self._register_writer(client, repo)
            resp = client.post("/api/worktree/writer/comments", json={"file": "", "line": 1, "body": "test"})
            assert resp.status_code == 422
            resp = client.post("/api/worktree/writer/comments", json={"file": "a.py", "line": 0, "body": "test"})
            assert resp.status_code == 422
            resp = client.post("/api/worktree/writer/comments", json={"file": "a.py", "line": 1, "body": ""})
            assert resp.status_code == 422

    def test_delete_comment(self, repo: Path) -> None:
        app = create_app(repo_path=repo, demo=True)
        with TestClient(app) as client:
            self._register_writer(client, repo)
            create = client.post("/api/worktree/writer/comments", json={"file": "a.py", "line": 1, "body": "test"})
            comment_id = create.json()["comment"]["id"]

            resp = client.delete(f"/api/worktree/writer/comments/{comment_id}")
            assert resp.status_code == 200

            resp2 = client.get("/api/worktree/writer/comments")
            assert len(resp2.json()["comments"]) == 0

    def test_delete_nonexistent_comment(self, repo: Path) -> None:
        app = create_app(repo_path=repo, demo=True)
        with TestClient(app) as client:
            self._register_writer(client, repo)
            resp = client.delete("/api/worktree/writer/comments/nonexistent")
            assert resp.status_code == 404

    def test_fix_comments_no_comments(self, repo: Path) -> None:
        app = create_app(repo_path=repo, demo=True)
        with TestClient(app) as client:
            self._register_writer(client, repo)
            resp = client.post("/api/worktree/writer/fix-comments")
            assert resp.status_code == 400
            assert "No unresolved comments" in resp.json()["detail"]

    def test_fix_comments_dispatches(self, repo: Path) -> None:
        app = create_app(repo_path=repo, demo=True)
        with TestClient(app) as client:
            self._register_writer(client, repo)
            client.post("/api/worktree/writer/comments", json={"file": "a.py", "line": 1, "body": "fix 1"})
            client.post("/api/worktree/writer/comments", json={"file": "b.py", "line": 2, "body": "fix 2"})

            resp = client.post("/api/worktree/writer/fix-comments")
            assert resp.status_code == 200
            data = resp.json()
            assert data["status"] == "dispatched"
            assert data["count"] == 2
            assert data["agent_id"] == "writer"

            # Comments should now be resolved
            resp2 = client.get("/api/worktree/writer/comments")
            assert all(c["resolved"] for c in resp2.json()["comments"])


class TestPRStatusEndpoint:
    def test_pr_status_graceful_fallback(self, repo: Path) -> None:
        """Test PR status returns 200 with available=False when gh unavailable or no PR."""
        app = create_app(repo_path=repo, demo=True)
        with TestClient(app) as client:
            resp = client.get("/api/workspace/pr/status")
            assert resp.status_code == 200
            data = resp.json()
            assert "available" in data
            # Should never 500, always return gracefully
            if not data["available"]:
                assert "reason" in data
                assert isinstance(data["reason"], str)
            else:
                assert "pr" in data
                assert "number" in data["pr"]


# ---------------------------------------------------------------------------
# 3. Integration: Budget persisted in task metadata
# ---------------------------------------------------------------------------


class TestBudgetPersistence:
    def test_budget_persists_across_task_select(self, repo: Path) -> None:
        app = create_app(repo_path=repo, demo=True)
        with TestClient(app) as client:
            state = client.get("/api/state").json()
            task_id = state["active_task"]["id"]

            # Set budget
            client.put(f"/api/tasks/{task_id}/budget", json={"max_budget_usd": 7.5})

            # Create a new task to switch away
            client.post("/api/tasks", json={"title": "Second Session"})
            state2 = client.get("/api/state").json()
            task_id2 = state2["active_task"]["id"]

            # Switch back to original task
            client.post(f"/api/tasks/{task_id}/select")

            # Budget should still be there
            budget = client.get(f"/api/tasks/{task_id}/budget").json()
            assert budget["max_budget_usd"] == 7.5