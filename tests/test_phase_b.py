"""Tests for Phase B Backend: Worktree ops, MCP merge_worktree, Goal list/stop, and _sync_app_state."""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from harness_mesh.core.mcp_server import (
    init_db,
    close_db,
    merge_worktree,
    send_message,
)
from harness_mesh.core.worktree import WorktreeManager, WorktreeValidationError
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
        (repo_path / "src").mkdir()
        (repo_path / "src" / "main.py").write_text("def hello():\n    return 'world'\n")
        subprocess.run(["git", "add", "."], cwd=repo_path, check=True)
        subprocess.run(["git", "commit", "-m", "Initial commit"], cwd=repo_path, check=True)
        yield repo_path


@pytest.fixture
def client(temp_repo):
    """Create a TestClient with demo mode enabled."""
    app = create_app(repo_path=temp_repo, demo=True)
    with TestClient(app) as client:
        yield client


@pytest.fixture
async def temp_db():
    """Create a temporary database for MCP testing."""
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        db_path = Path(f.name)

    from harness_mesh.core.db import Database
    db = Database(db_path)
    await db.init()

    # Create a test task
    from harness_mesh.core.models import TaskCard
    task = TaskCard(
        id="test-task-1",
        title="Test Task",
        description="A test task for MCP server",
        status="active",
        assigned_agents=["agent-1", "agent-2"],
    )
    await db.create_task(task)

    await init_db(db_path)

    yield db_path

    await close_db()
    await db.close()
    db_path.unlink(missing_ok=True)


class TestWorktreeCore:
    """Tests for core worktree operations (merge_files, revert_files, apply_hunk_patch)."""

    @pytest.mark.asyncio
    async def test_merge_files_success(self, temp_repo):
        """Test merge_files merges specific files from agent branch to main."""
        wt_manager = WorktreeManager(temp_repo)
        agent_id = "testagent"

        # Create worktree
        await wt_manager.ensure_worktree(agent_id)
        worktree_path = wt_manager._get_worktree_path(agent_id)

        # Modify a file in the worktree
        test_file = worktree_path / "src" / "main.py"
        test_file.write_text("def hello():\n    return 'modified'\n")

        # Stage and commit
        await wt_manager._run_git(["add", "src/main.py"], cwd=worktree_path)
        await wt_manager._run_git(["commit", "-m", "Modify main"], cwd=worktree_path)

        # Merge the file back to main
        result = await wt_manager.merge_files(agent_id, ["src/main.py"])

        assert result["status"] in ("completed", "partial")
        assert "src/main.py" in result["merged_files"]
        assert result["errors"] == []

        # Verify the file was merged in main repo
        main_file = temp_repo / "src" / "main.py"
        content = main_file.read_text()
        assert "modified" in content

    @pytest.mark.asyncio
    async def test_merge_files_path_traversal_rejected(self, temp_repo):
        """Test merge_files rejects path traversal attempts."""
        wt_manager = WorktreeManager(temp_repo)
        agent_id = "testagent"
        await wt_manager.ensure_worktree(agent_id)

        result = await wt_manager.merge_files(agent_id, ["../etc/passwd"])
        assert result["status"] == "partial"
        assert result["merged_files"] == []
        assert len(result["errors"]) == 1
        assert "path traversal" in result["errors"][0].lower()

    @pytest.mark.asyncio
    async def test_merge_files_absolute_path_rejected(self, temp_repo):
        """Test merge_files rejects absolute paths."""
        wt_manager = WorktreeManager(temp_repo)
        agent_id = "testagent"
        await wt_manager.ensure_worktree(agent_id)

        result = await wt_manager.merge_files(agent_id, ["/etc/passwd"])
        assert result["status"] == "partial"
        assert result["merged_files"] == []
        assert len(result["errors"]) == 1

    @pytest.mark.asyncio
    async def test_revert_files_success(self, temp_repo):
        """Test revert_files discards uncommitted changes in worktree."""
        wt_manager = WorktreeManager(temp_repo)
        agent_id = "testagent"

        await wt_manager.ensure_worktree(agent_id)
        worktree_path = wt_manager._get_worktree_path(agent_id)

        # Modify a file in the worktree (uncommitted)
        test_file = worktree_path / "src" / "main.py"
        original_content = test_file.read_text()
        test_file.write_text("def hello():\n    return 'modified'\n")

        # Revert the file
        result = await wt_manager.revert_files(agent_id, ["src/main.py"])

        assert result["status"] == "completed"
        assert "src/main.py" in result["reverted_files"]
        assert result["errors"] == []

        # Verify the file was reverted
        reverted_content = test_file.read_text()
        assert reverted_content == original_content

    @pytest.mark.asyncio
    async def test_revert_files_path_traversal_rejected(self, temp_repo):
        """Test revert_files rejects path traversal attempts."""
        wt_manager = WorktreeManager(temp_repo)
        agent_id = "testagent"
        await wt_manager.ensure_worktree(agent_id)

        result = await wt_manager.revert_files(agent_id, ["../../etc/passwd"])
        assert result["status"] == "partial"
        assert result["reverted_files"] == []
        assert len(result["errors"]) == 1
        assert "path traversal" in result["errors"][0].lower()

    @pytest.mark.asyncio
    async def test_apply_hunk_patch_merge_success(self, temp_repo):
        """Test apply_hunk_patch applies a valid unified diff patch."""
        wt_manager = WorktreeManager(temp_repo)
        agent_id = "testagent"

        await wt_manager.ensure_worktree(agent_id)
        worktree_path = wt_manager._get_worktree_path(agent_id)

        # Create a valid patch to add a new function (proper unified diff format)
        # Context lines must start with space, additions with +
        original_content = (worktree_path / "src" / "main.py").read_text()
        lines = original_content.count('\n')
        patch = f"diff --git a/src/main.py b/src/main.py\n--- a/src/main.py\n+++ b/src/main.py\n@@ -1,{lines} +1,{lines+3} @@\n def hello():\n     return 'world'\n+\n+def greet(name):\n+    return f'Hello, {{name}}!'\n"
        
        result = await wt_manager.apply_hunk_patch(agent_id, patch, "merge")

        assert result["status"] == "success"
        assert result["applied"] is True
        assert result["action"] == "merge"

        # Verify the patch was applied
        content = (worktree_path / "src" / "main.py").read_text()
        assert "def greet" in content

    @pytest.mark.asyncio
    async def test_apply_hunk_patch_revert_success(self, temp_repo):
        """Test apply_hunk_patch with action='revert' reverses a patch."""
        wt_manager = WorktreeManager(temp_repo)
        agent_id = "testagent"

        await wt_manager.ensure_worktree(agent_id)
        worktree_path = wt_manager._get_worktree_path(agent_id)

        # Check actual file content
        original_content = (worktree_path / "src" / "main.py").read_text()
        lines = original_content.count('\n')

        # First apply a patch
        patch = f"diff --git a/src/main.py b/src/main.py\n--- a/src/main.py\n+++ b/src/main.py\n@@ -1,{lines} +1,{lines+3} @@\n def hello():\n     return 'world'\n+\n+def greet(name):\n+    return f'Hello, {{name}}!'\n"
        result = await wt_manager.apply_hunk_patch(agent_id, patch, "merge")
        assert result["status"] == "success"

        # Now revert it
        result = await wt_manager.apply_hunk_patch(agent_id, patch, "revert")

        assert result["status"] == "success"
        assert result["applied"] is True
        assert result["action"] == "revert"

        # Verify the patch was reverted
        content = (worktree_path / "src" / "main.py").read_text()
        assert "def greet" not in content

    @pytest.mark.asyncio
    async def test_apply_hunk_patch_invalid_action_rejected(self, temp_repo):
        """Test apply_hunk_patch rejects invalid action."""
        wt_manager = WorktreeManager(temp_repo)
        agent_id = "testagent"
        await wt_manager.ensure_worktree(agent_id)

        with pytest.raises(WorktreeValidationError, match="Invalid action"):
            await wt_manager.apply_hunk_patch(agent_id, "patch", "invalid")

    @pytest.mark.asyncio
    async def test_apply_hunk_patch_invalid_format_rejected(self, temp_repo):
        """Test apply_hunk_patch rejects invalid patch format."""
        wt_manager = WorktreeManager(temp_repo)
        agent_id = "testagent"
        await wt_manager.ensure_worktree(agent_id)

        with pytest.raises(WorktreeValidationError, match="Invalid patch format"):
            await wt_manager.apply_hunk_patch(agent_id, "not a patch", "merge")


class TestWorktreeOpsRouter:
    """Tests for the worktree_ops router endpoints."""

    def test_merge_files_endpoint_nonexistent_agent(self, client):
        """Test POST /api/worktree/{agent_id}/merge-files returns 404 for unknown agent."""
        resp = client.post("/api/worktree/nonexistent/merge-files", json={"files": ["README.md"]})
        print(f"Response: {resp.status_code} - {resp.json()}")
        assert resp.status_code == 404

    def test_revert_files_endpoint_no_worktree(self, client):
        """Test POST /api/worktree/{agent_id}/revert-files returns 400 when agent has no worktree."""
        resp = client.get("/api/state")
        assert resp.status_code == 200
        agents = resp.json()["agents"]
        agent_id = agents[0]["id"]

        # In demo mode, agents don't have worktrees, so should return 400
        resp = client.post(f"/api/worktree/{agent_id}/revert-files", json={"files": ["README.md"]})
        assert resp.status_code == 400
        assert "no worktree" in resp.json()["detail"].lower()

    def test_apply_hunk_endpoint_no_worktree(self, client):
        """Test POST /api/worktree/{agent_id}/apply-hunk returns 400 when agent has no worktree."""
        resp = client.get("/api/state")
        assert resp.status_code == 200
        agents = resp.json()["agents"]
        agent_id = agents[0]["id"]

        patch = "diff --git a/README.md b/README.md\n--- a/README.md\n+++ b/README.md\n@@ -1 +1,2 @@\n # Test Repo\n+New line\n"
        resp = client.post(f"/api/worktree/{agent_id}/apply-hunk", json={"patch": patch, "action": "merge"})
        assert resp.status_code == 400
        assert "no worktree" in resp.json()["detail"].lower()


class TestMCPMergeWorktree:
    """Tests for the MCP merge_worktree tool."""

    @pytest.mark.asyncio
    async def test_merge_worktree_full_merge(self, temp_db, temp_repo):
        """Test merge_worktree merges entire worktree branch."""
        # Create a real worktree for testing
        wt_manager = WorktreeManager(temp_repo)
        agent_id = "agent-1"
        await wt_manager.ensure_worktree(agent_id)
        worktree_path = wt_manager._get_worktree_path(agent_id)

        # Make a change in worktree
        test_file = worktree_path / "src" / "main.py"
        test_file.write_text("def hello():\n    return 'from worktree'\n")
        await wt_manager._run_git(["add", "src/main.py"], cwd=worktree_path)
        await wt_manager._run_git(["commit", "-m", "Worktree change"], cwd=worktree_path)

        # Call merge_worktree via MCP
        result = await merge_worktree(agent_id, repo_path=str(temp_repo))

        assert result["success"] is True
        assert result["status"] == "merged"
        assert result["agent_id"] == agent_id

        # Verify merge happened in main repo
        main_file = temp_repo / "src" / "main.py"
        content = main_file.read_text()
        assert "from worktree" in content

    @pytest.mark.asyncio
    async def test_merge_worktree_specific_files(self, temp_db, temp_repo):
        """Test merge_worktree with specific files list."""
        wt_manager = WorktreeManager(temp_repo)
        agent_id = "agent-1"
        await wt_manager.ensure_worktree(agent_id)
        worktree_path = wt_manager._get_worktree_path(agent_id)

        # Make changes to two files
        (worktree_path / "src" / "main.py").write_text("def hello():\n    return 'modified main'\n")
        (worktree_path / "README.md").write_text("# Modified README\n")
        await wt_manager._run_git(["add", "src/main.py", "README.md"], cwd=worktree_path)
        await wt_manager._run_git(["commit", "-m", "Modify two files"], cwd=worktree_path)

        # Merge only main.py
        result = await merge_worktree(agent_id, files=["src/main.py"], repo_path=str(temp_repo))

        assert result["success"] is True
        assert "src/main.py" in result["merged_files"]
        assert "README.md" not in result["merged_files"]

        # Verify only main.py was merged
        main_file = temp_repo / "src" / "main.py"
        assert "modified main" in main_file.read_text()
        readme_file = temp_repo / "README.md"
        assert "Modified README" not in readme_file.read_text()

    @pytest.mark.asyncio
    async def test_merge_worktree_path_traversal_rejected(self, temp_db, temp_repo):
        """Test merge_worktree rejects path traversal in files list."""
        # Create the agent-1 worktree first so path traversal validation is exercised
        wt_manager = WorktreeManager(temp_repo)
        agent_id = "agent-1"
        await wt_manager.ensure_worktree(agent_id)

        result = await merge_worktree(agent_id, files=["../etc/passwd"], repo_path=str(temp_repo))
        assert result["success"] is True  # merge_files returns partial with errors
        assert "errors" in result
        assert len(result["errors"]) == 1
        assert "path traversal" in result["errors"][0].lower()

    @pytest.mark.asyncio
    async def test_merge_worktree_nonexistent_agent(self, temp_db, temp_repo):
        """Test merge_worktree with non-existent agent."""
        result = await merge_worktree("nonexistent", repo_path=str(temp_repo))
        assert result["success"] is False
        assert "error" in result


class TestGoalWorkflows:
    """Tests for goal workflow list and stop endpoints."""

    def test_list_goals_empty(self, client):
        """Test GET /api/workflows/goals returns empty list initially."""
        resp = client.get("/api/workflows/goals")
        assert resp.status_code == 200
        data = resp.json()
        assert "goals" in data
        assert data["goals"] == []

    def test_list_goals_after_creation(self, client):
        """Test GET /api/workflows/goals lists created goals."""
        # Create a goal
        resp = client.post("/api/workflows/goal", json={
            "prompt": "Fix the tests",
            "max_iterations": 2,
        })
        assert resp.status_code == 200
        goal_id = resp.json()["goal_id"]

        # List goals
        resp = client.get("/api/workflows/goals")
        assert resp.status_code == 200
        data = resp.json()
        assert len(data["goals"]) >= 1
        goal = next((g for g in data["goals"] if g["goal_id"] == goal_id), None)
        assert goal is not None
        assert goal["status"] == "running"
        assert goal["prompt"] == "Fix the tests"
        assert goal["max_iterations"] == 2

    def test_stop_goal_success(self, client):
        """Test POST /api/workflows/goal/{goal_id}/stop stops running goal."""
        # Create a goal
        resp = client.post("/api/workflows/goal", json={
            "prompt": "Test goal",
            "max_iterations": 5,
        })
        assert resp.status_code == 200
        goal_id = resp.json()["goal_id"]

        # Stop the goal
        resp = client.post(f"/api/workflows/goal/{goal_id}/stop")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "stopped"
        assert data["goal_id"] == goal_id

        # Verify goal status is stopped
        resp = client.get(f"/api/workflows/goal/{goal_id}")
        assert resp.status_code == 200
        assert resp.json()["status"] == "stopped"

    def test_stop_nonexistent_goal(self, client):
        """Test POST /api/workflows/goal/{goal_id}/stop returns 404 for unknown goal."""
        resp = client.post("/api/workflows/goal/nonexistent/stop")
        assert resp.status_code == 404

    def test_stop_already_stopped_goal(self, client):
        """Test stopping an already stopped goal returns already_stopped."""
        resp = client.post("/api/workflows/goal", json={"prompt": "Test", "max_iterations": 2})
        goal_id = resp.json()["goal_id"]

        # Stop once
        client.post(f"/api/workflows/goal/{goal_id}/stop")
        # Stop again
        resp = client.post(f"/api/workflows/goal/{goal_id}/stop")
        assert resp.status_code == 200
        assert resp.json()["status"] == "already_stopped"


class TestSyncAppState:
    """Tests for _sync_app_state_to_app across task switches."""

    def test_sync_app_state_on_task_switch(self, client):
        """Test app.state is updated when switching tasks."""
        # Create two tasks
        resp1 = client.post("/api/tasks", json={"title": "Task One"})
        assert resp1.status_code == 200
        task1_id = resp1.json()["task"]["id"]

        resp2 = client.post("/api/tasks", json={"title": "Task Two"})
        assert resp2.status_code == 200
        task2_id = resp2.json()["task"]["id"]

        # Switch to first task
        resp = client.post(f"/api/tasks/{task1_id}/select")
        assert resp.status_code == 200

        # Check state reflects task1
        resp = client.get("/api/state")
        assert resp.status_code == 200
        assert resp.json()["active_task"]["id"] == task1_id

        # Switch to second task
        resp = client.post(f"/api/tasks/{task2_id}/select")
        assert resp.status_code == 200

        # Check state reflects task2
        resp = client.get("/api/state")
        assert resp.status_code == 200
        assert resp.json()["active_task"]["id"] == task2_id

    def test_sync_app_state_on_new_task(self, client):
        """Test app.state is updated when creating new task."""
        # Get initial active task
        resp = client.get("/api/state")
        initial_task_id = resp.json()["active_task"]["id"]

        # Create new task
        resp = client.post("/api/tasks", json={"title": "Brand New Task"})
        assert resp.status_code == 200
        new_task_id = resp.json()["task"]["id"]

        # State should reflect new task
        resp = client.get("/api/state")
        assert resp.status_code == 200
        assert resp.json()["active_task"]["id"] == new_task_id
        assert resp.json()["active_task"]["id"] != initial_task_id

    def test_sync_app_state_on_workspace_switch(self, client, temp_repo):
        """Test app.state is updated when switching workspace."""
        # Create another repo in a sibling directory
        import tempfile
        import subprocess
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
            repo2 = Path(tmpdir)
            subprocess.run(["git", "init"], cwd=repo2, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "test@test.com"], cwd=repo2, check=True)
            subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo2, check=True)
            (repo2 / "README.md").write_text("# Repo 2\n")
            subprocess.run(["git", "add", "."], cwd=repo2, check=True)
            subprocess.run(["git", "commit", "-m", "Initial"], cwd=repo2, check=True)

            # Switch workspace
            resp = client.post("/api/workspace", json={"path": str(repo2)})
            assert resp.status_code == 200
            assert resp.json()["repo"] == str(repo2.resolve())


class TestWorktreeOpsIntegration:
    """Integration tests for worktree merge/revert/hunk operations via API."""

    @pytest.mark.asyncio
    async def test_full_merge_revert_cycle(self, temp_repo):
        """Test complete cycle: create worktree -> modify -> merge -> revert."""
        wt_manager = WorktreeManager(temp_repo)
        agent_id = "integration-agent"

        # Create worktree
        await wt_manager.ensure_worktree(agent_id)
        worktree_path = wt_manager._get_worktree_path(agent_id)

        # Modify file in worktree
        test_file = worktree_path / "src" / "main.py"
        original = test_file.read_text()
        test_file.write_text("# Modified\n" + original)
        await wt_manager._run_git(["add", "src/main.py"], cwd=worktree_path)
        await wt_manager._run_git(["commit", "-m", "Modify"], cwd=worktree_path)

        # Merge file to main
        result = await wt_manager.merge_files(agent_id, ["src/main.py"])
        assert result["status"] == "completed"
        assert "src/main.py" in result["merged_files"]

        # Verify merged in main
        main_content = (temp_repo / "src" / "main.py").read_text()
        assert "# Modified" in main_content

        # Now make another change in worktree (uncommitted)
        test_file.write_text("# Another change\n" + original)
        # Revert it
        result = await wt_manager.revert_files(agent_id, ["src/main.py"])
        assert result["status"] == "completed"
        assert "src/main.py" in result["reverted_files"]

        # Verify reverted to committed state in worktree
        reverted_content = test_file.read_text()
        assert "# Modified" in reverted_content
        assert "# Another change" not in reverted_content


if __name__ == "__main__":
    pytest.main([__file__, "-v"])