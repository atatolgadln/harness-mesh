"""Tests for Phase A Backend Modularization: Hooks, Budget, Analytics routers."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from harness_mesh.server.api import create_app


@pytest.fixture
def temp_repo():
    """Create a temporary git repository for testing."""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
        repo_path = Path(tmpdir)
        import subprocess
        subprocess.run(["git", "init"], cwd=repo_path, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@test.com"], cwd=repo_path, check=True)
        subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo_path, check=True)
        (repo_path / "README.md").write_text("# Test Repo\n")
        subprocess.run(["git", "add", "README.md"], cwd=repo_path, check=True)
        subprocess.run(["git", "commit", "-m", "Initial commit"], cwd=repo_path, check=True)
        yield repo_path


@pytest.fixture
def client(temp_repo):
    """Create a TestClient with demo mode enabled."""
    app = create_app(repo_path=temp_repo, demo=True)
    with TestClient(app) as client:
        yield client


class TestHooksRouter:
    """Tests for /api/hooks endpoints."""

    def test_get_hooks_config_returns_empty_by_default(self, client):
        """GET /api/hooks returns empty normalized config when no hooks.json exists."""
        response = client.get("/api/hooks")
        assert response.status_code == 200
        data = response.json()
        assert "hooks" in data
        assert "permissions" in data
        assert data["hooks"] == {
            "PreToolUse": [],
            "PostEdit": [],
            "PreMerge": [],
        }
        assert data["permissions"] == {
            "allow": [],
            "ask": [],
            "deny": [],
        }

    def test_put_hooks_config_persists_and_returns_updated(self, client):
        """PUT /api/hooks validates and persists config to .harness/hooks.json."""
        payload = {
            "hooks": {
                "PreToolUse": [{"command": "echo hello", "matcher": "*"}],
                "PostEdit": [],
                "PreMerge": [],
            },
            "permissions": {
                "allow": ["Bash(pytest:*)", "Read(*)"],
                "ask": ["Bash(git push:*)"],
                "deny": ["Write(.env*)"],
            },
        }
        response = client.put("/api/hooks", json=payload)
        assert response.status_code == 200
        data = response.json()
        assert data["hooks"]["PreToolUse"] == [{"command": "echo hello", "matcher": "*"}]
        assert data["permissions"]["allow"] == ["Bash(pytest:*)", "Read(*)"]
        assert data["permissions"]["ask"] == ["Bash(git push:*)"]
        assert data["permissions"]["deny"] == ["Write(.env*)"]

        # Verify file was written
        import os
        hooks_file = os.path.join(os.getcwd(), ".harness", "hooks.json")
        # The file is in the temp repo, not cwd
        # Let's check via GET again
        response2 = client.get("/api/hooks")
        assert response2.status_code == 200
        data2 = response2.json()
        assert data2 == data

    def test_put_hooks_config_partial_update_merges(self, client):
        """PUT /api/hooks with partial payload merges with existing config."""
        # First set some config
        client.put("/api/hooks", json={
            "hooks": {"PreToolUse": [{"command": "first", "matcher": "*"}]},
            "permissions": {"allow": ["Bash(first:*)"]},
        })
        # Then update only permissions
        response = client.put("/api/hooks", json={
            "permissions": {"deny": ["Write(secret.*)"]},
        })
        assert response.status_code == 200
        data = response.json()
        assert data["hooks"]["PreToolUse"] == [{"command": "first", "matcher": "*"}]
        assert data["permissions"]["allow"] == ["Bash(first:*)"]
        assert data["permissions"]["deny"] == ["Write(secret.*)"]

    def test_post_hooks_always_allow_adds_rule(self, client):
        """POST /api/hooks/always-allow appends a safe allow rule."""
        # First reset hooks config to ensure clean state
        client.put("/api/hooks", json={"hooks": {}, "permissions": {"allow": [], "ask": [], "deny": []}})
        
        # Use a unique tool name to avoid collision with other tests
        response = client.post("/api/hooks/always-allow", json={
            "tool": "Bash",
            "path_pattern": "pytest_unique_phase_a:*",
        })
        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "added"
        assert data["rule_added"] == "Bash(pytest_unique_phase_a:*)"
        assert "Bash(pytest_unique_phase_a:*)" in data["config"]["permissions"]["allow"]

    def test_post_hooks_always_allow_without_path_pattern(self, client):
        """POST /api/hooks/always-allow with no path_pattern creates Tool(*) rule."""
        response = client.post("/api/hooks/always-allow", json={
            "tool": "Read",
        })
        assert response.status_code == 200
        data = response.json()
        assert data["rule_added"] == "Read(*)"
        assert "Read(*)" in data["config"]["permissions"]["allow"]

    def test_post_hooks_always_allow_idempotent(self, client):
        """POST /api/hooks/always-allow is idempotent - duplicate returns already_exists."""
        client.post("/api/hooks/always-allow", json={"tool": "Bash", "path_pattern": "test:*"})
        response = client.post("/api/hooks/always-allow", json={"tool": "Bash", "path_pattern": "test:*"})
        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "already_exists"
        # Should only have one entry
        allow_rules = data["config"]["permissions"]["allow"]
        assert allow_rules.count("Bash(test:*)") == 1

    def test_post_hooks_always_allow_rejects_empty_tool(self, client):
        """POST /api/hooks/always-allow rejects empty tool name (Pydantic validation returns 422)."""
        response = client.post("/api/hooks/always-allow", json={"tool": ""})
        assert response.status_code == 422  # Pydantic validation error


class TestBudgetRouter:
    """Tests for /api/budget/recommendations endpoint."""

    def test_get_budget_recommendations_returns_structured_response(self, client):
        """GET /api/budget/recommendations returns budget status, routing, and tooltip."""
        response = client.get("/api/budget/recommendations")
        assert response.status_code == 200
        data = response.json()
        assert "task_id" in data
        assert "budget_status" in data
        assert "model_routing" in data
        assert "tooltip" in data

        # Check budget_status structure
        bs = data["budget_status"]
        assert "task_id" in bs
        assert "input_tokens" in bs
        assert "output_tokens" in bs
        assert "total_tokens" in bs
        assert "estimated_cost_usd" in bs
        assert "per_agent" in bs

        # Check model_routing structure
        mr = data["model_routing"]
        assert "recommended_agent" in mr
        assert "recommended_model" in mr
        assert "tier" in mr
        assert "reason" in mr
        assert "estimated_cost_per_1k_tokens" in mr
        assert "budget_pressure" in mr
        assert "complexity_classification" in mr

        # Check tooltip is a string
        assert isinstance(data["tooltip"], str)
        assert len(data["tooltip"]) > 0

    def test_get_budget_recommendations_tooltip_contains_key_info(self, client):
        """Tooltip contains model, cost, complexity, and budget info."""
        response = client.get("/api/budget/recommendations")
        assert response.status_code == 200
        data = response.json()
        tooltip = data["tooltip"]
        assert "Task classified as:" in tooltip
        assert "Recommended model:" in tooltip
        assert "Estimated cost:" in tooltip
        assert "Routing rationale:" in tooltip


class TestAnalyticsRouter:
    """Tests for /api/tasks/{task_id}/analytics and /api/tasks/{task_id}/export endpoints."""

    def test_get_task_analytics_on_fresh_task(self, client):
        """GET /api/tasks/{task_id}/analytics returns valid response for fresh task."""
        # Create a fresh task
        create_resp = client.post("/api/tasks", json={"title": "Analytics Test Task"})
        assert create_resp.status_code == 200
        task_id = create_resp.json()["task"]["id"]

        response = client.get(f"/api/tasks/{task_id}/analytics")
        assert response.status_code == 200
        data = response.json()

        assert "handoffs" in data
        assert "timeline" in data
        assert "agent_stats" in data
        assert "totals" in data

        assert data["handoffs"] == []
        assert data["timeline"] == []
        assert data["agent_stats"] == {}

        totals = data["totals"]
        assert totals["total_messages"] == 0
        assert totals["total_hops"] == 0
        assert totals["total_tokens"] == 0
        assert totals["total_duration_s"] == 0.0

    def test_get_task_analytics_returns_404_for_nonexistent(self, client):
        """GET /api/tasks/{task_id}/analytics returns 404 for unknown task."""
        response = client.get("/api/tasks/nonexistent-id/analytics")
        assert response.status_code == 404

    def test_export_task_markdown_on_fresh_task(self, client):
        """GET /api/tasks/{task_id}/export returns valid markdown for fresh task."""
        create_resp = client.post("/api/tasks", json={"title": "Export Test Task"})
        assert create_resp.status_code == 200
        task_id = create_resp.json()["task"]["id"]

        response = client.get(f"/api/tasks/{task_id}/export")
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/markdown")
        assert f'harness-session-{task_id}.md' in response.headers["content-disposition"]

        content = response.text
        assert "# HarnessMesh Session Export" in content
        assert "**Task:** Export Test Task" in content
        assert "**Status:** active" in content
        assert "## Message Transcript" in content

    def test_export_task_markdown_returns_404_for_nonexistent(self, client):
        """GET /api/tasks/{task_id}/export returns 404 for unknown task."""
        response = client.get("/api/tasks/nonexistent-id/export")
        assert response.status_code == 404

    def test_analytics_after_messages(self, client):
        """Analytics reflects messages after conversation."""
        # Create task and send a message
        create_resp = client.post("/api/tasks", json={"title": "Conversation Task"})
        task_id = create_resp.json()["task"]["id"]

        # Send a message (will be processed by mock agents)
        client.post("/api/message", json={"content": "@coder hello"})

        # Wait a bit for processing
        import time
        time.sleep(0.5)

        # Get analytics
        response = client.get(f"/api/tasks/{task_id}/analytics")
        assert response.status_code == 200
        data = response.json()

        # Should have at least the user message
        assert data["totals"]["total_messages"] >= 1

    def test_export_includes_analytics_summary(self, client):
        """Export markdown includes analytics summary table."""
        create_resp = client.post("/api/tasks", json={"title": "Export With Analytics"})
        task_id = create_resp.json()["task"]["id"]

        response = client.get(f"/api/tasks/{task_id}/export")
        assert response.status_code == 200
        content = response.text

        assert "## Analytics Summary" in content
        assert "| Agent | Messages | Input Tokens | Output Tokens | Total Tokens | Duration (s) |" in content


class TestModularRouterIntegration:
    """Tests verifying routers are properly integrated into main app."""

    def test_all_routers_mounted(self, client):
        """All three routers are accessible via their prefixes."""
        # Hooks router
        r1 = client.get("/api/hooks")
        assert r1.status_code == 200

        # Budget router
        r2 = client.get("/api/budget/recommendations")
        assert r2.status_code == 200

        # Analytics router (need a task first)
        create_resp = client.post("/api/tasks", json={"title": "Router Test"})
        task_id = create_resp.json()["task"]["id"]
        r3 = client.get(f"/api/tasks/{task_id}/analytics")
        assert r3.status_code == 200
        r4 = client.get(f"/api/tasks/{task_id}/export")
        assert r4.status_code == 200

    def test_existing_routes_still_work(self, client):
        """Existing routes from api.py still work after modularization."""
        # Health
        r = client.get("/api/health")
        assert r.status_code == 200

        # State
        r = client.get("/api/state")
        assert r.status_code == 200
        assert r.json()["mode"] == "demo"

        # Workspace hooks (legacy endpoints still work)
        r = client.get("/api/workspace/hooks")
        assert r.status_code == 200

        # Tasks list
        r = client.get("/api/tasks")
        assert r.status_code == 200

    def test_hooks_legacy_and_new_endpoints_coexist(self, client):
        """Both /api/workspace/hooks (legacy) and /api/hooks (new) work."""
        # Set via new endpoint
        client.put("/api/hooks", json={
            "permissions": {"allow": ["Bash(new:*)"]},
        })
        # Read via legacy endpoint
        r1 = client.get("/api/workspace/hooks")
        assert "Bash(new:*)" in r1.json()["permissions"]["allow"]

        # Set via legacy endpoint
        client.put("/api/workspace/hooks", json={
            "permissions": {"allow": ["Bash(legacy:*)"]},
        })
        # Read via new endpoint
        r2 = client.get("/api/hooks")
        assert "Bash(legacy:*)" in r2.json()["permissions"]["allow"]


class TestHooksConfigPersistence:
    """Tests for hooks.json file persistence across requests."""

    def test_hooks_config_survives_requests(self, client):
        """Config written via PUT persists and is readable via GET."""
        # Write config
        payload = {
            "hooks": {
                "PreToolUse": [{"command": "pytest", "matcher": "Bash"}],
                "PostEdit": [{"command": "ruff check", "matcher": "Edit"}],
                "PreMerge": [],
            },
            "permissions": {
                "allow": ["Bash(pytest:*)", "Edit(*)"],
                "ask": ["Bash(git push:*)"],
                "deny": ["Write(.env*)", "Write(*.pem)"],
            },
        }
        client.put("/api/hooks", json=payload)

        # Read back
        response = client.get("/api/hooks")
        assert response.status_code == 200
        data = response.json()
        assert data["hooks"]["PreToolUse"] == [{"command": "pytest", "matcher": "Bash"}]
        assert data["hooks"]["PostEdit"] == [{"command": "ruff check", "matcher": "Edit"}]
        assert data["permissions"]["allow"] == ["Bash(pytest:*)", "Edit(*)"]
        assert data["permissions"]["ask"] == ["Bash(git push:*)"]
        assert data["permissions"]["deny"] == ["Write(.env*)", "Write(*.pem)"]

    def test_hooks_always_allow_persists_to_file(self, client):
        """Rule added via always-allow persists in hooks.json."""
        client.post("/api/hooks/always-allow", json={"tool": "Bash", "path_pattern": "ruff:*"})
        client.post("/api/hooks/always-allow", json={"tool": "Edit"})

        response = client.get("/api/hooks")
        allow = response.json()["permissions"]["allow"]
        assert "Bash(ruff:*)" in allow
        assert "Edit(*)" in allow


if __name__ == "__main__":
    pytest.main([__file__, "-v"])