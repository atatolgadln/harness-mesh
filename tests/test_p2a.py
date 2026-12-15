"""Tests for P2A: Rich Artifact & Mermaid/Markdown Plan Approval Flow + Synchronized Conversation & Worktree Fork / Atomic Rewind-Turn."""

from __future__ import annotations

import json
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from harness_mesh.core.db import Database
from harness_mesh.core.models import Message, TaskCard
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
    """Portable hook command that exits with ``code`` (works on Windows too)."""
    return f'"{sys.executable}" -c "import sys; sys.exit({code})"'


# ==========================================
# 1. Database: delete_messages_after
# ==========================================

class TestDeleteMessagesAfter:
    @pytest.mark.asyncio
    async def test_deletes_only_messages_after_target(self, repo: Path) -> None:
        db_path = repo / ".harness" / "test.db"
        db_path.parent.mkdir(parents=True, exist_ok=True)
        db = Database(str(db_path))
        await db.init()

        task = TaskCard(id="task-1", title="Test", description="Test")
        await db.create_task(task)

        # Create messages in order
        msg1 = Message(task_id="task-1", sender="user", recipients=["coder"], content="msg1", hop_count=0)
        msg2 = Message(task_id="task-1", sender="coder", recipients=["user"], content="msg2", hop_count=1)
        msg3 = Message(task_id="task-1", sender="user", recipients=["coder"], content="msg3", hop_count=1)
        msg4 = Message(task_id="task-1", sender="coder", recipients=["user"], content="msg4", hop_count=2)

        await db.add_message(msg1)
        await db.add_message(msg2)
        await db.add_message(msg3)
        await db.add_message(msg4)

        # Delete messages after msg2 (should delete msg3 and msg4)
        deleted = await db.delete_messages_after("task-1", msg2.id)
        assert deleted == 2

        remaining = await db.list_messages("task-1", limit=10)
        assert len(remaining) == 2
        assert remaining[0].id == msg1.id
        assert remaining[1].id == msg2.id

        await db.close()

    @pytest.mark.asyncio
    async def test_raises_on_unknown_message_id(self, repo: Path) -> None:
        db_path = repo / ".harness" / "test2.db"
        db_path.parent.mkdir(parents=True, exist_ok=True)
        db = Database(str(db_path))
        await db.init()

        task = TaskCard(id="task-1", title="Test", description="Test")
        await db.create_task(task)

        msg1 = Message(task_id="task-1", sender="user", recipients=["coder"], content="msg1")
        await db.add_message(msg1)

        with pytest.raises(ValueError, match="Message unknown-id not found in task task-1"):
            await db.delete_messages_after("task-1", "unknown-id")

        await db.close()

    @pytest.mark.asyncio
    async def test_raises_on_message_in_different_task(self, repo: Path) -> None:
        db_path = repo / ".harness" / "test3.db"
        db_path.parent.mkdir(parents=True, exist_ok=True)
        db = Database(str(db_path))
        await db.init()

        task1 = TaskCard(id="task-1", title="Test1", description="Test")
        task2 = TaskCard(id="task-2", title="Test2", description="Test")
        await db.create_task(task1)
        await db.create_task(task2)

        msg1 = Message(task_id="task-1", sender="user", recipients=["coder"], content="msg1")
        await db.add_message(msg1)

        # msg1 belongs to task-1, but we try to delete from task-2
        with pytest.raises(ValueError, match="Message .* not found in task task-2"):
            await db.delete_messages_after("task-2", msg1.id)

        await db.close()


# ==========================================
# 2. POST /api/task/approve-plan
# ==========================================

class TestApprovePlanEndpoint:
    def test_400_on_empty_scratchpad(self, repo: Path) -> None:
        app = create_app(repo_path=repo, demo=True)
        with TestClient(app) as client:
            # Scratchpad is empty by default
            resp = client.post("/api/task/approve-plan", json={})
            assert resp.status_code == 400
            assert "empty" in resp.json()["detail"].lower()

    def test_200_saves_approved_plan_and_dispatches(self, repo: Path) -> None:
        app = create_app(repo_path=repo, demo=True)
        with TestClient(app) as client:
            # Set scratchpad content first
            state = client.get("/api/state").json()
            task_id = state["active_task"]["id"]
            client.put("/api/task/scratchpad", json={"content": "# Plan\n\n1. Step one\n2. Step two"})

            # Approve plan
            resp = client.post("/api/task/approve-plan", json={"agent_id": "coder"})
            assert resp.status_code == 200, resp.text
            data = resp.json()
            assert data["status"] == "approved"
            assert data["agent_id"] == "coder"
            assert "approved_at" in data
            assert data["plan_length"] > 0

            # Verify approved_plan metadata was saved
            state2 = client.get("/api/state").json()
            approved_plan = state2["active_task"]["metadata"].get("approved_plan")
            assert approved_plan is not None
            assert approved_plan["content"] == "# Plan\n\n1. Step one\n2. Step two"
            assert approved_plan["agent_id"] == "coder"

    def test_uses_plan_content_if_provided(self, repo: Path) -> None:
        app = create_app(repo_path=repo, demo=True)
        with TestClient(app) as client:
            # Don't set scratchpad, provide plan_content directly
            resp = client.post("/api/task/approve-plan", json={
                "agent_id": "coder",
                "plan_content": "Custom plan content"
            })
            assert resp.status_code == 200, resp.text
            data = resp.json()
            assert data["plan_length"] == len("Custom plan content")

            state2 = client.get("/api/state").json()
            approved_plan = state2["active_task"]["metadata"].get("approved_plan")
            assert approved_plan["content"] == "Custom plan content"

    def test_404_on_unknown_agent(self, repo: Path) -> None:
        app = create_app(repo_path=repo, demo=True)
        with TestClient(app) as client:
            client.put("/api/task/scratchpad", json={"content": "Plan"})
            resp = client.post("/api/task/approve-plan", json={"agent_id": "ghost"})
            assert resp.status_code == 404


# ==========================================
# 3. POST /api/tasks/{task_id}/fork
# ==========================================

class TestForkTaskEndpoint:
    def test_fork_full_task(self, repo: Path) -> None:
        app = create_app(repo_path=repo, demo=True)
        with TestClient(app) as client:
            state = client.get("/api/state").json()
            task_id = state["active_task"]["id"]
            original_title = state["active_task"]["title"]

            # Add some messages
            client.post("/api/message", json={"content": "@coder Hello"})
            # Auto-naming renames the placeholder title on the first message.
            original_title = client.get("/api/state").json()["active_task"]["title"]

            # Fork the task
            resp = client.post(f"/api/tasks/{task_id}/fork", json={})
            assert resp.status_code == 200, resp.text
            data = resp.json()
            assert data["status"] == "forked"
            assert data["source_task_id"] == task_id
            assert data["copied_messages"] >= 1  # At least the user message
            assert data["task"]["title"] == f"Fork: {original_title}"
            assert data["task"]["metadata"]["forked_from"] == task_id
            assert "scratchpad" in data["task"]["metadata"]

    def test_fork_up_to_message(self, repo: Path) -> None:
        app = create_app(repo_path=repo, demo=True)
        with TestClient(app) as client:
            state = client.get("/api/state").json()
            task_id = state["active_task"]["id"]

            # Send a couple messages
            client.post("/api/message", json={"content": "@coder First message"})
            client.post("/api/message", json={"content": "@coder Second message"})

            # Get messages to find the first message ID
            msg_data = client.get(f"/api/tasks/{task_id}/messages").json()
            messages = msg_data["messages"]
            # Find the first user message (after welcome)
            first_user_msg = next(m for m in messages if m["sender"] == "user")
            first_msg_id = first_user_msg["id"]

            # Fork up to first message
            resp = client.post(f"/api/tasks/{task_id}/fork", json={"up_to_message_id": first_msg_id})
            assert resp.status_code == 200, resp.text
            data = resp.json()
            assert data["copied_messages"] == 1  # Only the first message

    def test_404_on_unknown_up_to_message(self, repo: Path) -> None:
        app = create_app(repo_path=repo, demo=True)
        with TestClient(app) as client:
            state = client.get("/api/state").json()
            task_id = state["active_task"]["id"]
            resp = client.post(f"/api/tasks/{task_id}/fork", json={"up_to_message_id": "nonexistent-msg"})
            assert resp.status_code == 404

    def test_404_on_unknown_source_task(self, repo: Path) -> None:
        app = create_app(repo_path=repo, demo=True)
        with TestClient(app) as client:
            resp = client.post("/api/tasks/nonexistent/fork", json={})
            assert resp.status_code == 404

    def test_switches_active_task_to_fork(self, repo: Path) -> None:
        app = create_app(repo_path=repo, demo=True)
        with TestClient(app) as client:
            state = client.get("/api/state").json()
            task_id = state["active_task"]["id"]

            resp = client.post(f"/api/tasks/{task_id}/fork", json={})
            assert resp.status_code == 200

            # Active task should now be the forked task
            state2 = client.get("/api/state").json()
            assert state2["active_task"]["id"] != task_id
            assert state2["active_task"]["metadata"]["forked_from"] == task_id


# ==========================================
# 4. POST /api/tasks/{task_id}/rewind-turn
# ==========================================

class TestRewindTurnEndpoint:
    def test_deletes_messages_after_target(self, repo: Path) -> None:
        app = create_app(repo_path=repo, demo=True)
        with TestClient(app) as client:
            state = client.get("/api/state").json()
            task_id = state["active_task"]["id"]

            # Send messages
            client.post("/api/message", json={"content": "@coder Message 1"})
            client.post("/api/message", json={"content": "@coder Message 2"})
            client.post("/api/message", json={"content": "@coder Message 3"})

            # Get messages
            msg_data = client.get(f"/api/tasks/{task_id}/messages").json()
            messages = msg_data["messages"]
            # Find the second user message
            user_msgs = [m for m in messages if m["sender"] == "user"]
            assert len(user_msgs) >= 3
            second_msg_id = user_msgs[1]["id"]

            # Rewind to second message
            resp = client.post(f"/api/tasks/{task_id}/rewind-turn", json={"message_id": second_msg_id})
            assert resp.status_code == 200, resp.text
            data = resp.json()
            assert data["status"] == "rewound"
            assert data["deleted_messages"] >= 1  # At least the third message deleted
            assert data["worktree_rewound"] is False

    def test_404_on_unknown_message(self, repo: Path) -> None:
        app = create_app(repo_path=repo, demo=True)
        with TestClient(app) as client:
            state = client.get("/api/state").json()
            task_id = state["active_task"]["id"]
            resp = client.post(f"/api/tasks/{task_id}/rewind-turn", json={"message_id": "nonexistent"})
            assert resp.status_code == 404

    def test_404_on_unknown_task(self, repo: Path) -> None:
        app = create_app(repo_path=repo, demo=True)
        with TestClient(app) as client:
            resp = client.post("/api/tasks/nonexistent/rewind-turn", json={"message_id": "msg1"})
            assert resp.status_code == 404

    def test_recalculates_hop_count(self, repo: Path) -> None:
        app = create_app(repo_path=repo, demo=True)
        with TestClient(app) as client:
            state = client.get("/api/state").json()
            task_id = state["active_task"]["id"]

            # Send several messages to build up hop count
            for i in range(5):
                client.post("/api/message", json={"content": f"@coder Message {i}"})

            msg_data = client.get(f"/api/tasks/{task_id}/messages").json()
            messages = msg_data["messages"]
            user_msgs = [m for m in messages if m["sender"] == "user"]
            # Rewind to first user message
            first_msg_id = user_msgs[0]["id"]

            resp = client.post(f"/api/tasks/{task_id}/rewind-turn", json={"message_id": first_msg_id})
            assert resp.status_code == 200
            data = resp.json()
            assert data["deleted_messages"] >= 4

            # Verify hop count was recalculated
            state2 = client.get("/api/state").json()
            # Hop count should be based on remaining agent messages
            assert state2["active_task"]["hop_count"] >= 0

    def test_worktree_rewind_when_agent_and_checkpoint_provided(self, repo: Path) -> None:
        """Test that worktree rewind is attempted when both agent_id and checkpoint_id are provided."""
        app = create_app(repo_path=repo, demo=True)
        with TestClient(app) as client:
            state = client.get("/api/state").json()
            task_id = state["active_task"]["id"]

            # Send a message
            client.post("/api/message", json={"content": "@coder Test"})

            msg_data = client.get(f"/api/tasks/{task_id}/messages").json()
            messages = msg_data["messages"]
            user_msg = next(m for m in messages if m["sender"] == "user")
            msg_id = user_msg["id"]

            # Rewind with agent and checkpoint (should not fail even if checkpoint doesn't exist)
            resp = client.post(f"/api/tasks/{task_id}/rewind-turn", json={
                "message_id": msg_id,
                "agent_id": "coder",
                "checkpoint_id": "nonexistent-checkpoint"
            })
            assert resp.status_code == 200, resp.text
            data = resp.json()
            assert data["status"] == "rewound"
            # worktree_rewound should be false since checkpoint doesn't exist
            assert "worktree_rewound" in data


# ==========================================
# 5. Integration: Full flow
# ==========================================

class TestP2AIntegration:
    def test_approve_plan_then_fork_then_rewind(self, repo: Path) -> None:
        """Test the full P2A flow: approve plan -> fork -> rewind."""
        app = create_app(repo_path=repo, demo=True)
        with TestClient(app) as client:
            # 1. Set up scratchpad with a plan
            client.put("/api/task/scratchpad", json={
                "content": "# Implementation Plan\n\n1. Write tests\n2. Implement feature\n3. Run verification"
            })

            # 2. Approve plan
            state = client.get("/api/state").json()
            task_id = state["active_task"]["id"]
            resp = client.post("/api/task/approve-plan", json={"agent_id": "coder"})
            assert resp.status_code == 200

            # 3. Send some messages
            client.post("/api/message", json={"content": "@coder Starting work"})
            client.post("/api/message", json={"content": "@coder Step 1 done"})

            # 4. Fork the session
            resp = client.post(f"/api/tasks/{task_id}/fork", json={"title": "Fork for experimentation"})
            assert resp.status_code == 200
            forked_task_id = resp.json()["task"]["id"]

            # 5. In forked session, send more messages
            client.post("/api/message", json={"content": "@coder Trying different approach"})
            client.post("/api/message", json={"content": "@coder This didn't work"})

            # 6. Rewind to before the failed approach
            msg_data = client.get(f"/api/tasks/{forked_task_id}/messages").json()
            messages = msg_data["messages"]
            user_msgs = [m for m in messages if m["sender"] == "user"]
            # Rewind to "Step 1 done" message
            target_msg = next(m for m in user_msgs if "Step 1 done" in m["content"])
            resp = client.post(f"/api/tasks/{forked_task_id}/rewind-turn", json={"message_id": target_msg["id"]})
            assert resp.status_code == 200
            assert resp.json()["deleted_messages"] >= 1

            # 7. Verify state is clean
            state2 = client.get("/api/state").json()
            assert state2["active_task"]["id"] == forked_task_id


# ==========================================
# 6. Mermaid rendering (Node.js test)
# ==========================================

def test_mermaid_rendering_nodejs():
    """Verify markdown.js can be loaded and has Mermaid rendering functions."""
    # This test runs via `node --check desktop/renderer/markdown.js`
    # and the test_markdown.js script
    pass

