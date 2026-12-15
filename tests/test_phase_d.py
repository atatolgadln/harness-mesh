"""Tests for HarnessMesh Phase D features: Workflows, Arena, Analytics, and Export."""

from __future__ import annotations

import asyncio
import json
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from harness_mesh.server.api import create_app


@pytest.fixture
def temp_repo():
    """Create a temporary git repository for testing."""
    with tempfile.TemporaryDirectory() as tmpdir:
        repo_path = Path(tmpdir)
        import subprocess
        subprocess.run(["git", "init"], cwd=repo_path, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@test.com"], cwd=repo_path, check=True)
        subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo_path, check=True)
        (repo_path / "README.md").write_text("# Test Repo\n")
        (repo_path / "src").mkdir(exist_ok=True)
        (repo_path / "src" / "main.py").write_text("def hello():\n    print('hello')\n")
        subprocess.run(["git", "add", "."], cwd=repo_path, check=True)
        subprocess.run(["git", "commit", "-m", "Initial commit"], cwd=repo_path, check=True)
        yield repo_path


@pytest.fixture
def client(temp_repo):
    """Create a TestClient with demo mode enabled."""
    app = create_app(repo_path=temp_repo, demo=True)
    with TestClient(app) as client:
        yield client
    # Ensure database connections are closed to avoid Windows file lock issues
    import gc
    gc.collect()


class TestPipelineWorkflow:
    """Tests for /api/workflows/pipeline and /api/workflows/{workflow_id} endpoints."""

    def test_pipeline_requires_prompt(self, client):
        response = client.post("/api/workflows/pipeline", json={"template": "plan_implement_review"})
        assert response.status_code == 422  # Validation error for missing prompt

    def test_pipeline_creates_workflow_id(self, client):
        response = client.post("/api/workflows/pipeline", json={
            "template": "plan_implement_review",
            "prompt": "Build a simple calculator class",
        })
        assert response.status_code == 200
        data = response.json()
        assert "workflow_id" in data
        assert data["workflow_id"]
        assert data["status"] in ("started", "running", "pending")

    def test_pipeline_with_custom_agents(self, client):
        response = client.post("/api/workflows/pipeline", json={
            "template": "plan_implement_review",
            "prompt": "Build a simple calculator class",
            "planner_agent": "coder",
            "implementer_agent": "coder",
            "reviewer_agent": "reviewer",
        })
        assert response.status_code == 200
        data = response.json()
        assert "workflow_id" in data

    def test_pipeline_get_status(self, client):
        # Create pipeline
        create_resp = client.post("/api/workflows/pipeline", json={
            "template": "plan_implement_review",
            "prompt": "Build a simple calculator class",
        })
        assert create_resp.status_code == 200
        workflow_id = create_resp.json()["workflow_id"]

        # Get status
        response = client.get(f"/api/workflows/{workflow_id}")
        assert response.status_code == 200
        data = response.json()
        assert data["workflow_id"] == workflow_id
        assert "status" in data
        assert "stages" in data
        assert len(data["stages"]) == 3  # Plan, Implement, Review
        stage_names = [s["name"] for s in data["stages"]]
        assert "Plan" in stage_names
        assert "Implement" in stage_names
        assert "Review" in stage_names

    def test_pipeline_get_nonexistent_returns_404(self, client):
        response = client.get("/api/workflows/nonexistent-id")
        assert response.status_code == 404


class TestArenaWorkflow:
    """Tests for /api/workflows/arena, /api/workflows/arena/{arena_id}, and /api/workflows/arena/{arena_id}/pick endpoints."""

    def test_arena_requires_at_least_two_agents(self, client):
        response = client.post("/api/workflows/arena", json={
            "prompt": "Write a hello world function",
            "agents": ["coder"],  # Only one agent
        })
        # Pydantic validation returns 422 for min_length constraint
        assert response.status_code in (400, 422)
        data = response.json()
        detail = data.get("detail", "")
        if isinstance(detail, list):
            detail = str(detail)
        assert "at least 2" in detail.lower() or "min_length" in detail.lower() or "ensure this value has at least 2 items" in detail.lower()

    def test_arena_creates_arena_id(self, client):
        response = client.post("/api/workflows/arena", json={
            "prompt": "Write a hello world function in Python",
            "agents": ["coder", "reviewer"],
        })
        assert response.status_code == 200
        data = response.json()
        assert "arena_id" in data
        assert data["arena_id"]
        assert data["status"] in ("started", "running", "pending")

    def test_arena_rejects_unknown_agents(self, client):
        response = client.post("/api/workflows/arena", json={
            "prompt": "Write a hello world function",
            "agents": ["coder", "nonexistent-agent"],
        })
        assert response.status_code == 404

    def test_arena_get_status(self, client):
        create_resp = client.post("/api/workflows/arena", json={
            "prompt": "Write a hello world function in Python",
            "agents": ["coder", "reviewer"],
        })
        assert create_resp.status_code == 200
        arena_id = create_resp.json()["arena_id"]

        response = client.get(f"/api/workflows/arena/{arena_id}")
        assert response.status_code == 200
        data = response.json()
        assert data["arena_id"] == arena_id
        assert "status" in data
        assert "agents" in data
        assert len(data["agents"]) == 2
        agent_ids = {a["agent_id"] for a in data["agents"]}
        assert agent_ids == {"coder", "reviewer"}

    def test_arena_get_nonexistent_returns_404(self, client):
        response = client.get("/api/workflows/arena/nonexistent-id")
        assert response.status_code == 404

    def test_arena_pick_winner(self, client):
        create_resp = client.post("/api/workflows/arena", json={
            "prompt": "Write a hello world function in Python",
            "agents": ["coder", "reviewer"],
        })
        assert create_resp.status_code == 200
        arena_id = create_resp.json()["arena_id"]

        # Wait for arena to complete by polling status
        import time
        for _ in range(10):
            status_resp = client.get(f"/api/workflows/arena/{arena_id}")
            if status_resp.status_code == 200:
                status_data = status_resp.json()
                if status_data.get("status") == "completed":
                    break
            time.sleep(0.3)

        response = client.post(f"/api/workflows/arena/{arena_id}/pick", json={
            "winner_agent": "coder",
            "merge": True,
            "discard_losers": True,
        })
        assert response.status_code == 200
        data = response.json()
        assert data["winner_agent"] == "coder"
        assert "summary" in data


class TestTaskAnalytics:
    """Tests for /api/tasks/{task_id}/analytics endpoint."""

    def test_analytics_returns_handoffs_and_stats(self, client):
        # First get the active task ID
        state_resp = client.get("/api/state")
        assert state_resp.status_code == 200
        task_id = state_resp.json()["active_task"]["id"]

        # Send a message to generate some activity
        client.post("/api/message", json={"content": "@coder Write a simple function"})

        # Get analytics
        response = client.get(f"/api/tasks/{task_id}/analytics")
        assert response.status_code == 200
        data = response.json()

        assert "handoffs" in data
        assert "timeline" in data
        assert "agent_stats" in data
        assert "totals" in data

        # Check handoffs structure
        handoffs = data["handoffs"]
        assert isinstance(handoffs, list)
        for h in handoffs:
            assert "from_agent" in h
            assert "to_agent" in h
            assert "count" in h

        # Check timeline structure
        timeline = data["timeline"]
        assert isinstance(timeline, list)
        for t in timeline:
            assert "index" in t
            assert "sender" in t
            assert "recipient" in t
            assert "timestamp" in t
            assert "preview" in t

        # Check agent_stats structure
        agent_stats = data["agent_stats"]
        assert isinstance(agent_stats, dict)
        for agent_id, stats in agent_stats.items():
            assert "messages" in stats
            assert "total_tokens" in stats
            assert "input_tokens" in stats
            assert "output_tokens" in stats
            assert "duration_s" in stats

        # Check totals structure
        totals = data["totals"]
        assert "total_messages" in totals
        assert "total_hops" in totals
        assert "total_tokens" in totals
        assert "total_duration_s" in totals

    def test_analytics_404_for_nonexistent_task(self, client):
        response = client.get("/api/tasks/nonexistent-id/analytics")
        assert response.status_code == 404


class TestTaskExport:
    """Tests for /api/tasks/{task_id}/export endpoint."""

    def test_export_returns_markdown(self, client):
        state_resp = client.get("/api/state")
        task_id = state_resp.json()["active_task"]["id"]

        response = client.get(f"/api/tasks/{task_id}/export")
        assert response.status_code == 200
        assert response.headers["content-type"] == "text/markdown; charset=utf-8"
        assert f"harness-session-{task_id}.md" in response.headers.get("content-disposition", "")

        content = response.text
        assert "# HarnessMesh Session Export" in content
        assert "**Task:**" in content
        assert "## Analytics Summary" in content
        assert "## Message Transcript" in content

    def test_export_404_for_nonexistent_task(self, client):
        response = client.get("/api/tasks/nonexistent-id/export")
        assert response.status_code == 404


class TestPhaseDIntegration:
    """Integration tests combining Phase D features."""

    def test_full_pipeline_to_analytics_flow(self, client):
        # Create a pipeline workflow
        pipeline_resp = client.post("/api/workflows/pipeline", json={
            "template": "plan_implement_review",
            "prompt": "Create a simple utility function",
        })
        assert pipeline_resp.status_code == 200
        workflow_id = pipeline_resp.json()["workflow_id"]

        # Check pipeline status
        status_resp = client.get(f"/api/workflows/{workflow_id}")
        assert status_resp.status_code == 200

        # Run arena
        arena_resp = client.post("/api/workflows/arena", json={
            "prompt": "Write a fibonacci function",
            "agents": ["coder", "reviewer"],
        })
        assert arena_resp.status_code == 200
        arena_id = arena_resp.json()["arena_id"]

        # Check arena status
        arena_status = client.get(f"/api/workflows/arena/{arena_id}")
        assert arena_status.status_code == 200

        # Get analytics on active task
        state_resp = client.get("/api/state")
        task_id = state_resp.json()["active_task"]["id"]
        analytics = client.get(f"/api/tasks/{task_id}/analytics")
        assert analytics.status_code == 200

        # Export markdown
        export = client.get(f"/api/tasks/{task_id}/export")
        assert export.status_code == 200
        assert "text/markdown" in export.headers["content-type"]


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
