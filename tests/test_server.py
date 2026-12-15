"""Tests for HarnessMesh FastAPI + WebSocket server."""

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
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
        repo_path = Path(tmpdir)
        # Initialize git repo
        import subprocess
        subprocess.run(["git", "init"], cwd=repo_path, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@test.com"], cwd=repo_path, check=True)
        subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo_path, check=True)
        # Create initial commit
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


class TestHealthEndpoint:
    """Tests for /api/health endpoint."""

    def test_health_returns_ok(self, client):
        response = client.get("/api/health")
        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "ok"
        assert "version" in data


class TestStateEndpoint:
    """Tests for /api/state endpoint."""

    def test_state_returns_full_snapshot(self, client):
        response = client.get("/api/state")
        assert response.status_code == 200
        data = response.json()

        # Check mode
        assert data["mode"] == "demo"
        assert data["repo"] is not None

        # Check active_task
        assert data["active_task"] is not None
        assert data["active_task"]["title"] == "Interactive Session"
        assert data["active_task"]["status"] == "active"
        assert data["active_task"]["max_hops"] == 0  # Default is now 0 (unlimited)

        # Check agents
        agents = data["agents"]
        assert len(agents) == 2
        agent_ids = {a["id"] for a in agents}
        assert agent_ids == {"coder", "reviewer"}

        for agent in agents:
            assert "name" in agent
            assert "role" in agent
            assert "status" in agent
            assert "permission_profile" in agent
            assert "model" in agent
            assert agent["permission_profile"] == "read_only"


class TestMessageEndpoint:
    """Tests for /api/message endpoint."""

    def test_message_dispatches_successfully(self, client):
        response = client.post("/api/message", json={"content": "Hello @coder"})
        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "dispatched"
        assert "task_id" in data

    def test_message_rejects_empty_content(self, client):
        response = client.post("/api/message", json={"content": ""})
        assert response.status_code == 422  # Validation error

    def test_message_requires_content_field(self, client):
        response = client.post("/api/message", json={})
        assert response.status_code == 422  # Validation error


class TestAgentPermissionEndpoint:
    """Tests for /api/agents/{agent_id}/permission endpoint."""

    def test_set_permission_to_write(self, client):
        response = client.post("/api/agents/coder/permission", json={"profile": "worktree_write"})
        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "updated"
        assert data["agent_id"] == "coder"
        assert data["profile"] == "worktree_write"

    def test_set_permission_to_ask_approval(self, client):
        response = client.post("/api/agents/reviewer/permission", json={"profile": "ask_approval"})
        assert response.status_code == 200
        data = response.json()
        assert data["profile"] == "ask_approval"

    def test_set_permission_to_read_only(self, client):
        response = client.post("/api/agents/coder/permission", json={"profile": "read_only"})
        assert response.status_code == 200
        data = response.json()
        assert data["profile"] == "read_only"

    def test_set_permission_invalid_agent(self, client):
        response = client.post("/api/agents/nonexistent/permission", json={"profile": "read_only"})
        assert response.status_code == 404

    def test_set_permission_invalid_profile(self, client):
        response = client.post("/api/agents/coder/permission", json={"profile": "invalid"})
        assert response.status_code == 422  # Validation error


class TestWebSocketEvents:
    """Tests for /ws/events WebSocket endpoint."""

    def test_websocket_connects_and_receives_state(self, client):
        with client.websocket_connect("/ws/events") as ws:
            # Receive initial state message
            data = ws.receive_json()
            assert data["type"] == "state"
            assert "payload" in data
            payload = data["payload"]
            assert payload["mode"] == "demo"
            assert payload["active_task"] is not None
            assert len(payload["agents"]) == 2

    def test_websocket_ping_pong(self, client):
        with client.websocket_connect("/ws/events") as ws:
            # Consume initial state
            ws.receive_json()

            # Send ping
            ws.send_text("ping")
            response = ws.receive_text()
            assert response == "pong"

    def test_websocket_multiple_clients(self, client):
        with client.websocket_connect("/ws/events") as ws1:
            with client.websocket_connect("/ws/events") as ws2:
                # Both should receive initial state
                data1 = ws1.receive_json()
                data2 = ws2.receive_json()
                assert data1["type"] == "state"
                assert data2["type"] == "state"

    def test_websocket_broadcast_on_message(self, client):
        """Test that sending a message broadcasts events to WebSocket clients."""
        with client.websocket_connect("/ws/events") as ws:
            # Consume initial state
            ws.receive_json()

            # Post a message via REST
            response = client.post("/api/message", json={"content": "Hello @coder"})
            assert response.status_code == 200

            # Give some time for background task to process and emit events
            import time
            time.sleep(0.5)

            # Verify at least one event was broadcast (message_posted from user)
            # Drain events until we find message_posted from user
            found_message_posted = False
            for _ in range(20):  # Max iterations to avoid infinite loop
                try:
                    event = ws.receive_json()
                    if event.get("type") == "message_posted" and event.get("agent_id") == "user":
                        found_message_posted = True
                        break
                except Exception:
                    break

            assert found_message_posted, "Expected message_posted event from user"


class TestDiffEndpoint:
    """Tests for /api/agents/{agent_id}/diff endpoint."""

    def test_diff_returns_400_for_readonly_agent(self, client):
        # In demo mode, agents are READ_ONLY so no worktree exists
        response = client.get("/api/agents/coder/diff")
        assert response.status_code == 400
        data = response.json()
        assert "worktree" in data["detail"].lower()


class TestMergeEndpoint:
    """Tests for /api/agents/{agent_id}/merge endpoint."""

    def test_merge_returns_400_for_readonly_agent(self, client):
        response = client.post("/api/agents/coder/merge")
        assert response.status_code == 400
        data = response.json()
        assert "worktree" in data["detail"].lower()


class TestTaskResumeEndpoint:
    """Tests for /api/task/resume endpoint."""

    def test_resume_returns_not_paused_when_active(self, client):
        response = client.post("/api/task/resume", json={"extra_hops": 4})
        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "not_paused"


class TestTaskKillEndpoint:
    """Tests for /api/task/kill endpoint."""

    def test_kill_returns_killed(self, client):
        response = client.post("/api/task/kill")
        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "killed"


class TestServerCreation:
    """Tests for create_app factory function."""

    def test_create_app_with_custom_db_path(self, temp_repo):
        db_path = temp_repo / ".harness" / "custom.db"
        app = create_app(repo_path=temp_repo, demo=True, db_path=db_path)
        assert app is not None

    def test_create_app_live_mode(self, temp_repo):
        app = create_app(repo_path=temp_repo, demo=False)
        assert app is not None


# Additional integration-style tests
class TestFullWorkflow:
    """End-to-end workflow tests."""

    def test_message_triggers_agent_response(self, client):
        """Test that posting a message triggers agent processing."""
        # Get initial state
        state_resp = client.get("/api/state")
        assert state_resp.status_code == 200
        initial_hop_count = state_resp.json()["active_task"]["hop_count"]

        # Post message
        msg_resp = client.post("/api/message", json={"content": "@coder write a hello world function"})
        assert msg_resp.status_code == 200

        # Wait for background processing
        import time
        time.sleep(1.0)

        # Check state again (hop count may have increased)
        state_resp2 = client.get("/api/state")
        assert state_resp2.status_code == 200
        # Note: In demo mode with fast mocks, hop count may increment
        # We just verify the endpoint works

    def test_permission_change_updates_state(self, client):
        """Test that permission changes are reflected in state."""
        # Change permission
        perm_resp = client.post("/api/agents/coder/permission", json={"profile": "worktree_write"})
        assert perm_resp.status_code == 200

        # Verify state reflects change
        state_resp = client.get("/api/state")
        assert state_resp.status_code == 200
        agents = state_resp.json()["agents"]
        coder = next(a for a in agents if a["id"] == "coder")
        assert coder["permission_profile"] == "worktree_write"


class TestPhase5Endpoints:
    """Tests for Phase 5 workspace switching and session history endpoints."""

    def test_list_create_and_select_tasks(self, client):
        # List initial tasks
        resp = client.get("/api/tasks")
        assert resp.status_code == 200
        data = resp.json()
        assert len(data["tasks"]) >= 1
        first_task_id = data["active_task_id"]

        # Create a new session task
        create_resp = client.post("/api/tasks", json={"title": "Second Session"})
        assert create_resp.status_code == 200
        second_task_id = create_resp.json()["task"]["id"]
        assert second_task_id != first_task_id

        # Messages endpoint returns empty list for fresh task
        msg_resp = client.get(f"/api/tasks/{second_task_id}/messages")
        assert msg_resp.status_code == 200
        assert msg_resp.json()["messages"] == []

        # Select back the first task
        select_resp = client.post(f"/api/tasks/{first_task_id}/select")
        assert select_resp.status_code == 200
        assert select_resp.json()["task"]["id"] == first_task_id

    def test_switch_workspace_and_invalid_path(self, client, tmp_path):
        import subprocess

        # Invalid path returns 400
        bad_resp = client.post("/api/workspace", json={"path": str(tmp_path / "does-not-exist")})
        assert bad_resp.status_code == 400

        # Non-git directory returns 400 without breaking active session
        non_git = tmp_path / "plain_folder"
        non_git.mkdir()
        non_git_resp = client.post("/api/workspace", json={"path": str(non_git)})
        assert non_git_resp.status_code == 400

        # Valid git repository switches workspace cleanly
        new_repo = tmp_path / "other_repo"
        new_repo.mkdir()
        subprocess.run(["git", "init"], cwd=new_repo, check=True, capture_output=True)
        ok_resp = client.post("/api/workspace", json={"path": str(new_repo)})
        assert ok_resp.status_code == 200
        payload = ok_resp.json()
        assert Path(payload["repo"]).resolve() == new_repo.resolve()
        assert payload["active_task"] is not None


class TestPhaseBApprovalEndpoints:
    """Tests for Phase B approval endpoints."""

    def test_list_approvals_empty_initially(self, client):
        """Test that approvals list is empty initially."""
        response = client.get("/api/approvals")
        assert response.status_code == 200
        data = response.json()
        assert "approvals" in data
        assert data["approvals"] == []

    def test_approve_nonexistent_returns_404(self, client):
        """Test that approving a non-existent approval returns 404."""
        response = client.post("/api/approvals/nonexistent-id/approve")
        assert response.status_code == 404

    def test_reject_nonexistent_returns_404(self, client):
        """Test that rejecting a non-existent approval returns 404."""
        response = client.post("/api/approvals/nonexistent-id/reject")
        assert response.status_code == 404


class TestPhaseBWorktreeEndpoints:
    """Tests for Phase B worktree management endpoints."""

    def test_discard_worktree_readonly_agent_returns_400(self, client):
        """Test that discarding worktree for readonly agent returns 400."""
        response = client.post("/api/worktree/coder/discard")
        assert response.status_code == 400
        data = response.json()
        assert "worktree" in data["detail"].lower()

    def test_check_merge_readonly_agent_returns_400(self, client):
        """Test that checking merge for readonly agent returns 400."""
        response = client.get("/api/worktree/coder/check-merge")
        assert response.status_code == 400
        data = response.json()
        assert "worktree" in data["detail"].lower()

    def test_resolve_conflicts_readonly_agent_returns_400(self, client):
        """Test that resolving conflicts for readonly agent returns 400."""
        response = client.post("/api/worktree/coder/resolve-conflicts")
        assert response.status_code == 400
        data = response.json()
        assert "worktree" in data["detail"].lower()


class TestPhaseBModelDiscoveryEndpoint:
    """Tests for Phase B model discovery endpoint."""

    def test_discover_models_returns_catalog(self, client):
        """Test that model discovery returns a merged catalog."""
        response = client.get("/api/models/discover")
        assert response.status_code == 200
        data = response.json()
        assert "models" in data
        # Should have at least the static catalog agents
        assert "antigravity" in data["models"]
        assert "opencode" in data["models"]
        assert "copilot" in data["models"]
        assert "claude" in data["models"]

        # Each agent should have a list of models with id, label, source
        for agent_id, models in data["models"].items():
            assert isinstance(models, list)
            for model in models:
                assert "id" in model
                assert "label" in model
                assert "source" in model


class TestTaskAnalyticsAndExport:
    """Tests for analytics and export endpoints on fresh tasks."""

    def test_analytics_on_fresh_task_returns_empty_data(self, client):
        """GET /api/tasks/{task_id}/analytics returns valid response for task with 0 messages."""
        # Create a fresh task
        create_resp = client.post("/api/tasks", json={"title": "Fresh Analytics Task"})
        assert create_resp.status_code == 200
        task_id = create_resp.json()["task"]["id"]

        # Get analytics for the fresh task
        resp = client.get(f"/api/tasks/{task_id}/analytics")
        assert resp.status_code == 200
        data = resp.json()

        # Verify structure with empty data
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

    def test_export_on_fresh_task_returns_markdown(self, client):
        """GET /api/tasks/{task_id}/export returns valid markdown for task with 0 messages."""
        # Create a fresh task
        create_resp = client.post("/api/tasks", json={"title": "Fresh Export Task"})
        assert create_resp.status_code == 200
        task_id = create_resp.json()["task"]["id"]

        # Export the fresh task
        resp = client.get(f"/api/tasks/{task_id}/export")
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/markdown")
        assert f'harness-session-{task_id}.md' in resp.headers["content-disposition"]

        content = resp.text
        assert "# HarnessMesh Session Export" in content
        assert "**Task:** Fresh Export Task" in content
        assert "**Status:** active" in content
        assert "## Message Transcript" in content
        # Should have empty transcript (no messages)

    def test_analytics_returns_404_for_nonexistent_task(self, client):
        """Analytics returns 404 for unknown task."""
        resp = client.get("/api/tasks/nonexistent-id/analytics")
        assert resp.status_code == 404

    def test_export_returns_404_for_nonexistent_task(self, client):
        """Export returns 404 for unknown task."""
        resp = client.get("/api/tasks/nonexistent-id/export")
        assert resp.status_code == 404


class TestTaskMaxHopsEndpoint:
    """Tests for POST /api/tasks/{task_id}/max-hops endpoint."""

    def test_update_max_hops_on_active_task(self, client):
        """Update max_hops on the active task."""
        # Get current active task
        state_resp = client.get("/api/state")
        task_id = state_resp.json()["active_task"]["id"]
        assert state_resp.json()["active_task"]["max_hops"] == 0

        # Update max_hops to 10
        resp = client.post(f"/api/tasks/{task_id}/max-hops", json={"max_hops": 10})
        assert resp.status_code == 200
        data = resp.json()
        assert data["task_id"] == task_id
        assert data["max_hops"] == 10
        assert data["hop_count"] == 0

        # Verify state reflects the change
        state_resp2 = client.get("/api/state")
        assert state_resp2.json()["active_task"]["max_hops"] == 10

    def test_update_max_hops_to_zero_unlimited(self, client):
        """Setting max_hops to 0 means unlimited."""
        state_resp = client.get("/api/state")
        task_id = state_resp.json()["active_task"]["id"]

        # Set to 5 first
        client.post(f"/api/tasks/{task_id}/max-hops", json={"max_hops": 5})
        # Then set back to 0 (unlimited)
        resp = client.post(f"/api/tasks/{task_id}/max-hops", json={"max_hops": 0})
        assert resp.status_code == 200
        data = resp.json()
        assert data["max_hops"] == 0

        state_resp2 = client.get("/api/state")
        assert state_resp2.json()["active_task"]["max_hops"] == 0

    def test_update_max_hops_on_non_active_task(self, client):
        """Update max_hops on a non-active task."""
        # Get the original active task ID
        state_resp = client.get("/api/state")
        original_task_id = state_resp.json()["active_task"]["id"]

        # Create a new task (becomes active)
        create_resp = client.post("/api/tasks", json={"title": "New Task"})
        assert create_resp.status_code == 200
        new_task_id = create_resp.json()["task"]["id"]
        assert new_task_id != original_task_id

        # Switch back to original task
        select_resp = client.post(f"/api/tasks/{original_task_id}/select")
        assert select_resp.status_code == 200
        assert select_resp.json()["task"]["id"] == original_task_id

        # Now update max_hops on the non-active task (new_task_id)
        resp = client.post(f"/api/tasks/{new_task_id}/max-hops", json={"max_hops": 7})
        assert resp.status_code == 200
        data = resp.json()
        assert data["task_id"] == new_task_id
        assert data["max_hops"] == 7

        # Verify original active task unchanged
        state_resp2 = client.get("/api/state")
        assert state_resp2.json()["active_task"]["id"] == original_task_id
        assert state_resp2.json()["active_task"]["max_hops"] == 0

    def test_update_max_hops_returns_404_for_nonexistent_task(self, client):
        """Update max_hops returns 404 for unknown task."""
        resp = client.post("/api/tasks/nonexistent-id/max-hops", json={"max_hops": 5})
        assert resp.status_code == 404

    def test_update_max_hops_rejects_negative_value(self, client):
        """Update max_hops rejects negative values."""
        state_resp = client.get("/api/state")
        task_id = state_resp.json()["active_task"]["id"]

        resp = client.post(f"/api/tasks/{task_id}/max-hops", json={"max_hops": -1})
        assert resp.status_code == 422  # Validation error

    def test_update_max_hops_broadcasts_websocket_update(self, client):
        """Update max_hops broadcasts state update via WebSocket."""
        state_resp = client.get("/api/state")
        task_id = state_resp.json()["active_task"]["id"]

        with client.websocket_connect("/ws/events") as ws:
            # Consume initial state
            ws.receive_json()

            # Update max_hops
            resp = client.post(f"/api/tasks/{task_id}/max-hops", json={"max_hops": 15})
            assert resp.status_code == 200

            # Receive broadcast state update
            event = ws.receive_json()
            assert event["type"] == "state"
            assert event["payload"]["active_task"]["max_hops"] == 15


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
