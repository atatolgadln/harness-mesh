"""Tests for Phase D Evolution: Sliding Window, Context Fidelity, Compact-to-Memory, Progress Guardrail, Hunk Context."""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from harness_mesh.core.guardrails import GuardrailEngine, ProgressCheckResult
from harness_mesh.core.models import Message, TaskCard
from harness_mesh.core.orchestrator import Orchestrator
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
    import gc
    gc.collect()


class TestSlidingWindowContext:
    """Tests for token-aware sliding window in _build_inbox_prompt."""

    @pytest.mark.asyncio
    async def test_build_inbox_prompt_includes_compacted_summary(self, temp_repo):
        """Test that compacted summary is included in prompt when available."""
        from harness_mesh.core.db import Database
        from harness_mesh.core.models import AgentConfig, PermissionProfile
        from harness_mesh.core.adapters.mock import MockAdapter
        
        db_path = temp_repo / ".harness" / "test.db"
        db_path.parent.mkdir(parents=True, exist_ok=True)
        db = Database(str(db_path))
        await db.init()
        
        orchestrator = Orchestrator(db=db)
        await orchestrator.initialize()
        
        # Register a mock agent
        cfg = AgentConfig(
            id="test-agent",
            name="Test Agent",
            role="Test role",
            permission_profile=PermissionProfile.READ_ONLY,
            model="mock-test",
        )
        await orchestrator.register_agent(cfg, MockAdapter(cfg))
        
        # Create task with compacted summary
        task = await orchestrator.create_task(
            title="Test Task",
            description="Test description",
            assigned_agents=["test-agent"],
        )
        task.metadata["compacted_summary"] = "## Previous Summary\n- User asked for feature X\n- Agent implemented it"
        await db.update_task(task)
        
        prompt = await orchestrator._build_inbox_prompt(cfg, task, "test-agent")
        
        assert "Compacted Session Context" in prompt
        assert "Previous Summary" in prompt
        assert "feature X" in prompt
        
        await orchestrator.shutdown()
        await db.close()

    @pytest.mark.asyncio
    async def test_build_inbox_prompt_sliding_window_token_budget(self, temp_repo):
        """Test that sliding window respects token budget."""
        from harness_mesh.core.db import Database
        from harness_mesh.core.models import AgentConfig, PermissionProfile
        from harness_mesh.core.adapters.mock import MockAdapter
        from datetime import UTC, datetime
        import uuid
        
        db_path = temp_repo / ".harness" / "test2.db"
        db_path.parent.mkdir(parents=True, exist_ok=True)
        db = Database(str(db_path))
        await db.init()
        
        orchestrator = Orchestrator(db=db)
        await orchestrator.initialize()
        
        cfg = AgentConfig(
            id="test-agent",
            name="Test Agent",
            role="Test role",
            permission_profile=PermissionProfile.READ_ONLY,
            model="mock-test",
        )
        await orchestrator.register_agent(cfg, MockAdapter(cfg))
        
        task = await orchestrator.create_task(
            title="Test Task",
            description="Test description",
            assigned_agents=["test-agent"],
        )
        
        # Add many prior messages to exceed token budget
        for i in range(30):
            msg = Message(
                id=str(uuid.uuid4()),
                task_id=task.id,
                sender="user" if i % 2 == 0 else "test-agent",
                recipients=["test-agent"] if i % 2 == 0 else ["user"],
                content=f"Message {i} " + "x" * 500,  # Long messages
                hop_count=i,
                created_at=datetime.now(UTC),
            )
            await db.add_message(msg)
        
        prompt = await orchestrator._build_inbox_prompt(cfg, task, "test-agent")
        
        # Should include compacted history section for older messages
        assert "Compacted History" in prompt or "Recent Conversation Thread" in prompt
        # Should not exceed reasonable length
        assert len(prompt) < 50000  # Sanity check
        
        await orchestrator.shutdown()
        await db.close()


class TestContextFidelityMeter:
    """Tests for GET /api/tasks/{task_id}/context endpoint."""

    def test_context_fidelity_endpoint_exists(self, client):
        """Test that context fidelity endpoint returns valid structure."""
        # Get active task
        state_resp = client.get("/api/state")
        assert state_resp.status_code == 200
        task_id = state_resp.json()["active_task"]["id"]
        
        # Call context endpoint
        resp = client.get(f"/api/tasks/{task_id}/context")
        assert resp.status_code == 200
        data = resp.json()
        
        assert "task_id" in data
        assert data["task_id"] == task_id
        assert "overall_pct" in data
        assert isinstance(data["overall_pct"], float)
        assert "agents" in data
        assert isinstance(data["agents"], dict)
        
        for agent_id, info in data["agents"].items():
            assert "used_tokens" in info
            assert "limit_tokens" in info
            assert "pct" in info
            assert "level" in info
            assert info["level"] in ("ok", "warn", "danger")

    def test_context_fidelity_404_for_nonexistent(self, client):
        """Test 404 for nonexistent task."""
        resp = client.get("/api/tasks/nonexistent-id/context")
        assert resp.status_code == 404


class TestCompactToMemory:
    """Tests for POST /api/tasks/{task_id}/compact with save_to_memory."""

    def test_compact_with_save_to_memory(self, client, temp_repo):
        """Test compact endpoint saves to .harness/memory.md when save_to_memory=true."""
        state_resp = client.get("/api/state")
        task_id = state_resp.json()["active_task"]["id"]
        
        # Send a message first to have something to compact
        client.post("/api/message", json={"content": "@coder Write a hello world function"})
        
        # Compact with save_to_memory=true (default)
        resp = client.post(f"/api/tasks/{task_id}/compact", json={"save_to_memory": True})
        assert resp.status_code == 200
        data = resp.json()
        
        assert data["status"] == "compacted"
        assert data["saved_to_memory"] is True
        assert "summary" in data
        assert len(data["summary"]) > 0
        
        # Check memory file was created
        memory_file = temp_repo / ".harness" / "memory.md"
        assert memory_file.exists()
        content = memory_file.read_text()
        assert "Compacted Session" in content

    def test_compact_without_save_to_memory(self, client):
        """Test compact endpoint with save_to_memory=false."""
        state_resp = client.get("/api/state")
        task_id = state_resp.json()["active_task"]["id"]
        
        client.post("/api/message", json={"content": "@coder Write a test"})
        
        resp = client.post(f"/api/tasks/{task_id}/compact", json={"save_to_memory": False})
        assert resp.status_code == 200
        data = resp.json()
        
        assert data["status"] == "compacted"
        assert data["saved_to_memory"] is False


class TestProgressSignatureGuardrail:
    """Tests for progress signature guardrail (check_progress)."""

    def test_check_progress_detects_file_changes(self):
        """Test that check_progress returns has_progress=True when files changed."""
        engine = GuardrailEngine(progress_window=3)
        messages = []
        
        result = engine.check_progress(
            messages=messages,
            agent_id="agent-1",
            changed_files_count=2,
            plan_progress_count=0,
        )
        
        assert isinstance(result, ProgressCheckResult)
        assert result.has_progress is True
        assert "file changes" in result.reason.lower()
        assert result.guidance is None

    def test_check_progress_detects_plan_progress(self):
        """Test that check_progress returns has_progress=True when plan steps advanced."""
        engine = GuardrailEngine(progress_window=3)
        messages = []
        
        result = engine.check_progress(
            messages=messages,
            agent_id="agent-1",
            changed_files_count=0,
            plan_progress_count=3,
        )
        
        assert result.has_progress is True
        assert "plan steps" in result.reason.lower()

    def test_check_progress_detects_novel_content(self):
        """Test that check_progress detects novel token ratio for substantial messages."""
        engine = GuardrailEngine(progress_window=3)
        # Need substantial messages (>10 words) for novel token check
        messages = [
            Message(
                task_id="task-1",
                sender="agent-1",
                recipients=["user"],
                content="I will implement the user authentication module with JWT tokens and password hashing and secure storage.",
                hop_count=1,
            ),
            Message(
                task_id="task-1",
                sender="agent-1",
                recipients=["user"],
                content="The authentication module now includes OAuth2 integration and refresh tokens and rate limiting and monitoring.",
                hop_count=2,
            ),
        ]
        
        result = engine.check_progress(
            messages=messages,
            agent_id="agent-1",
            changed_files_count=0,
            plan_progress_count=0,
        )
        
        # Should have progress indicators
        assert result.progress_indicators is not None
        assert "novel_token_ratio" in result.progress_indicators

    def test_check_progress_guidance_after_window(self):
        """Test that 'consolidate' guidance is returned after N turns without progress."""
        engine = GuardrailEngine(progress_window=2)
        # Use short messages that won't trigger novel token detection
        messages = [
            Message(
                task_id="task-1",
                sender="agent-1",
                recipients=["user"],
                content="Working.",
                hop_count=1,
            ),
            Message(
                task_id="task-1",
                sender="agent-1",
                recipients=["user"],
                content="Still working.",
                hop_count=2,
            ),
            Message(
                task_id="task-1",
                sender="agent-1",
                recipients=["user"],
                content="Continuing.",
                hop_count=3,
            ),
        ]
        
        # First call - no progress, turn 1/2 (first message = has_progress=True but no progress counted)
        result1 = engine.check_progress(messages[:1], "agent-1", 0, 0)
        assert result1.has_progress is True  # First message
        assert result1.guidance is None
        
        # Second call - no progress, turn 1/2 (no file changes, no plan progress, short message)
        result2 = engine.check_progress(messages[:2], "agent-1", 0, 0)
        assert result2.has_progress is False
        assert result2.guidance is None
        
        # Third call - no progress, should trigger guidance (turn 2/2)
        result3 = engine.check_progress(messages, "agent-1", 0, 0)
        assert result3.has_progress is False
        assert result3.guidance == "consolidate"

    def test_check_progress_resets_on_real_progress(self):
        """Test that progress counter resets when real progress detected."""
        engine = GuardrailEngine(progress_window=2)
        messages = [
            Message(task_id="task-1", sender="agent-1", recipients=["user"], content="Working on task", hop_count=1),
            Message(task_id="task-1", sender="agent-1", recipients=["user"], content="Still going", hop_count=2),
        ]
        
        # First turn - has_progress=True (first message)
        result1 = engine.check_progress(messages[:1], "agent-1", 0, 0)
        assert result1.has_progress is True
        
        # Second turn - no progress, turn 1/2
        result2 = engine.check_progress(messages[:2], "agent-1", 0, 0)
        assert result2.has_progress is False
        assert result2.guidance is None  # Not yet at window
        
        # Now with file changes - should reset and show progress
        messages_with_progress = messages + [
            Message(task_id="task-1", sender="agent-1", recipients=["user"], content="Done with file changes", hop_count=3),
        ]
        result3 = engine.check_progress(messages_with_progress, "agent-1", changed_files_count=1, plan_progress_count=0)
        assert result3.has_progress is True
        assert result3.guidance is None
        
        # Counter should be reset, so next no-progress turn starts at 1
        messages_no_progress = messages_with_progress + [
            Message(task_id="task-1", sender="agent-1", recipients=["user"], content="Continuing work", hop_count=4),
        ]
        result4 = engine.check_progress(messages_no_progress, "agent-1", 0, 0)
        assert result4.has_progress is False  # No progress this turn
        assert result4.guidance is None  # Reset to 1/2


class TestHunkContextAPI:
    """Tests for POST /api/worktree/{agent_id}/hunk-context endpoint."""

    def test_hunk_context_endpoint_exists(self, client):
        """Test that hunk-context endpoint returns valid response structure."""
        state_resp = client.get("/api/state")
        agents = state_resp.json()["agents"]
        agent_id = agents[0]["id"]
        
        # In demo mode, agents don't have worktrees, but endpoint should still work for context lookup
        resp = client.post(f"/api/worktree/{agent_id}/hunk-context", json={
            "file": "src/main.py",
            "hunk_header": "@@ -1,3 +1,5 @@ def hello():",
            "hunk_text": "@@ -1,3 +1,5 @@ def hello():\n     return 'world'\n+\n+def greet(name):\n+    return f'Hello, {name}!'",
        })
        
        # Should return 200 with valid structure even if no context found
        assert resp.status_code == 200
        data = resp.json()
        
        assert "found" in data
        assert "summary" in data
        assert "score" in data
        assert isinstance(data["score"], (int, float))

    def test_hunk_context_404_for_unknown_agent(self, client):
        """Test 404 for unknown agent."""
        resp = client.post("/api/worktree/nonexistent/hunk-context", json={
            "file": "src/main.py",
            "hunk_header": "",
            "hunk_text": "",
        })
        assert resp.status_code == 404


class TestPhaseDEvolutionIntegration:
    """Integration tests combining Phase D features."""

    def test_full_flow_compact_context_hunk(self, client, temp_repo):
        """Test compact -> context -> hunk context flow."""
        state_resp = client.get("/api/state")
        task_id = state_resp.json()["active_task"]["id"]
        agents = state_resp.json()["agents"]
        agent_id = agents[0]["id"]
        
        # Generate some conversation
        client.post("/api/message", json={"content": "@coder Create a calculator class with add/subtract"})
        
        # Compact with memory save
        compact_resp = client.post(f"/api/tasks/{task_id}/compact", json={"save_to_memory": True})
        assert compact_resp.status_code == 200
        assert compact_resp.json()["saved_to_memory"] is True
        
        # Check context fidelity
        context_resp = client.get(f"/api/tasks/{task_id}/context")
        assert context_resp.status_code == 200
        context_data = context_resp.json()
        assert context_data["overall_pct"] >= 0
        
        # Check hunk context (will likely return not found in demo mode, but should not error)
        hunk_resp = client.post(f"/api/worktree/{agent_id}/hunk-context", json={
            "file": "src/calculator.py",
            "hunk_header": "@@ -0,0 +1,10 @@",
            "hunk_text": "class Calculator:\n    def add(self, a, b):\n        return a + b",
        })
        assert hunk_resp.status_code == 200


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
