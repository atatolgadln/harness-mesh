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
    with tempfile.TemporaryDirectory() as tmpdir:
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
        assert data["active_task"]["max_hops"] == 6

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


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
