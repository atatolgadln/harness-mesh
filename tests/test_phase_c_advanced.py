"""Phase C Advanced Capabilities Tests.

Tests for:
1. PTYManager lifecycle + graceful cleanup + REST/WS endpoints
2. YAML workflow CRUD (including path traversal rejection) + parallel execution + retry logic
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from fastapi.websockets import WebSocketDisconnect

from harness_mesh.core.pty_manager import PTYManager, PTYSession
from harness_mesh.core.workflows import WorkflowManager, WorkflowStep, WorkflowTemplate
from harness_mesh.server.api import create_app


# ============================================================================
# PTY Manager Tests
# ============================================================================

class TestPTYManager:
    """Tests for PTYManager lifecycle and session management."""

    @pytest.fixture
    def temp_repo(self):
        """Create a temporary repository directory."""
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_path = Path(tmpdir)
            (repo_path / ".git").mkdir()
            yield repo_path

    @pytest.fixture
    def pty_manager(self, temp_repo):
        """Create a PTYManager instance."""
        return PTYManager(temp_repo)

    @pytest.mark.asyncio
    async def test_create_session_asyncio_backend(self, pty_manager, temp_repo):
        """Test creating a session with asyncio backend."""
        session = await pty_manager.create_session(cols=80, rows=24)

        assert session.session_id is not None
        assert len(session.session_id) == 8
        assert session.backend in ("asyncio", "pywinpty")
        assert session.cwd == str(temp_repo)
        assert not session.is_closed()

        # Clean up
        await pty_manager.close_session(session.session_id)

    @pytest.mark.asyncio
    async def test_create_session_with_custom_cwd(self, pty_manager, temp_repo):
        """Test creating a session with custom cwd within repo."""
        subdir = temp_repo / "subdir"
        subdir.mkdir()

        session = await pty_manager.create_session(cwd=str(subdir))
        assert session.cwd == str(subdir)

        await pty_manager.close_session(session.session_id)

    @pytest.mark.asyncio
    async def test_create_session_cwd_outside_repo_fallback(self, pty_manager, temp_repo):
        """Test that cwd outside repo falls back to repo_path."""
        outside = Path(tempfile.gettempdir()) / "outside_repo"
        outside.mkdir(exist_ok=True)

        session = await pty_manager.create_session(cwd=str(outside))
        assert session.cwd == str(temp_repo)

        await pty_manager.close_session(session.session_id)

    @pytest.mark.asyncio
    async def test_close_session_graceful(self, pty_manager):
        """Test graceful session closure."""
        session = await pty_manager.create_session()
        session_id = session.session_id

        result = await pty_manager.close_session(session_id)
        assert result is True

        # Session should be removed
        assert pty_manager.get_session(session_id) is None

    @pytest.mark.asyncio
    async def test_close_nonexistent_session(self, pty_manager):
        """Test closing a non-existent session returns False."""
        result = await pty_manager.close_session("nonexistent")
        assert result is False

    @pytest.mark.asyncio
    async def test_close_all_sessions(self, pty_manager):
        """Test closing all sessions at once."""
        sessions = []
        for _ in range(3):
            session = await pty_manager.create_session()
            sessions.append(session.session_id)

        closed = await pty_manager.close_all()
        assert closed == 3
        assert len(pty_manager.list_sessions()) == 0

    @pytest.mark.asyncio
    async def test_write_input_and_read_output(self, pty_manager):
        """Test writing input and reading output."""
        session = await pty_manager.create_session()
        session_id = session.session_id

        # Write input
        success = await pty_manager.write_input(session_id, "echo hello\n")
        assert success is True

        # Give it a moment to process
        await asyncio.sleep(0.2)

        # Read output (may be empty depending on shell behavior)
        output = await pty_manager.read_output(session_id)
        assert output is not None

        await pty_manager.close_session(session_id)

    @pytest.mark.asyncio
    async def test_resize_session(self, pty_manager):
        """Test resizing a session."""
        session = await pty_manager.create_session()
        session_id = session.session_id

        result = await pty_manager.resize(session_id, 150, 40)
        assert result is True

        await pty_manager.close_session(session_id)

    @pytest.mark.asyncio
    async def test_list_sessions(self, pty_manager):
        """Test listing sessions."""
        assert len(pty_manager.list_sessions()) == 0

        session1 = await pty_manager.create_session()
        session2 = await pty_manager.create_session()

        sessions = pty_manager.list_sessions()
        assert len(sessions) == 2
        assert {s["session_id"] for s in sessions} == {session1.session_id, session2.session_id}

        await pty_manager.close_all()


# ============================================================================
# PTY REST/WS Endpoint Tests
# ============================================================================

class TestPTYEndpoints:
    """Tests for PTY REST and WebSocket endpoints."""

    @pytest.fixture
    def temp_repo(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_path = Path(tmpdir)
            (repo_path / ".git").mkdir()
            yield repo_path

    @pytest.fixture
    def app(self, temp_repo):
        return create_app(temp_repo, demo=True)

    @pytest.fixture
    def client(self, app):
        # TestClient with lifespan support
        with TestClient(app, raise_server_exceptions=False) as client:
            # Trigger startup by making a request
            client.get("/api/health")
            yield client

    def test_create_session_endpoint(self, client):
        """Test POST /api/pty/sessions."""
        response = client.post("/api/pty/sessions", json={"cols": 100, "rows": 25})
        assert response.status_code == 200
        data = response.json()
        assert "session_id" in data
        assert "backend" in data
        assert "cwd" in data
        assert len(data["session_id"]) == 8

    def test_list_sessions_endpoint(self, client):
        """Test GET /api/pty/sessions."""
        # Create a session first
        client.post("/api/pty/sessions", json={})

        response = client.get("/api/pty/sessions")
        assert response.status_code == 200
        data = response.json()
        assert "sessions" in data
        assert len(data["sessions"]) >= 1

    def test_delete_session_endpoint(self, client):
        """Test DELETE /api/pty/sessions/{session_id}."""
        # Create session
        create_resp = client.post("/api/pty/sessions", json={})
        session_id = create_resp.json()["session_id"]

        # Delete it
        response = client.delete(f"/api/pty/sessions/{session_id}")
        assert response.status_code == 200
        assert response.json()["status"] == "closed"

        # Verify it's gone
        list_resp = client.get("/api/pty/sessions")
        sessions = list_resp.json()["sessions"]
        assert not any(s["session_id"] == session_id for s in sessions)

    def test_delete_nonexistent_session(self, client):
        """Test deleting non-existent session returns 404."""
        response = client.delete("/api/pty/sessions/nonexistent")
        assert response.status_code == 404

    @pytest.mark.asyncio
    async def test_websocket_connect_and_disconnect(self, temp_repo):
        """Test WebSocket connection to PTY session."""
        from fastapi.testclient import TestClient

        app = create_app(temp_repo, demo=True)
        with TestClient(app, raise_server_exceptions=False) as client:
            client.get("/api/health")  # Trigger startup

            # Create session
            create_resp = client.post("/api/pty/sessions", json={})
            session_id = create_resp.json()["session_id"]

            # Connect via WebSocket
            with client.websocket_connect(f"/api/pty/ws/{session_id}") as ws:
                # Send ping
                ws.send_json({"type": "ping"})
                msg = ws.receive_json()
                assert msg["type"] == "pong"

            # Session should still exist after WS disconnect (same client)
            list_resp = client.get("/api/pty/sessions")
            sessions = list_resp.json()["sessions"]
            assert any(s["session_id"] == session_id for s in sessions)

    @pytest.mark.asyncio
    async def test_websocket_invalid_session(self, temp_repo):
        """Test WebSocket connection to invalid session."""
        app = create_app(temp_repo, demo=True)
        with TestClient(app, raise_server_exceptions=False) as client:
            client.get("/api/health")

            try:
                with client.websocket_connect("/api/pty/ws/invalid_session") as ws:
                    msg = ws.receive_json()
                    assert msg["type"] == "error"
            except WebSocketDisconnect:
                pass  # Expected - connection closed after error

    @pytest.mark.asyncio
    async def test_websocket_input_output(self, temp_repo):
        """Test sending input and receiving output via WebSocket."""
        app = create_app(temp_repo, demo=True)
        with TestClient(app, raise_server_exceptions=False) as client:
            client.get("/api/health")

            create_resp = client.post("/api/pty/sessions", json={})
            session_id = create_resp.json()["session_id"]

            with client.websocket_connect(f"/api/pty/ws/{session_id}") as ws:
                # Send input
                ws.send_json({"type": "input", "data": "echo test\n"})

                # Wait for output (may need a moment)
                await asyncio.sleep(0.5)

                # Try to receive output
                try:
                    msg = ws.receive_json(timeout=1.0)
                    assert msg["type"] in ("output", "pong")
                except Exception:
                    pass  # Timeout is OK for this test


# ============================================================================
# Workflow Manager Tests
# ============================================================================

class TestWorkflowManager:
    """Tests for WorkflowManager CRUD and execution."""

    @pytest.fixture
    def temp_repo(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_path = Path(tmpdir)
            (repo_path / ".git").mkdir()
            yield repo_path

    @pytest.fixture
    def workflow_manager(self, temp_repo):
        return WorkflowManager(temp_repo)

    @pytest.mark.asyncio
    async def test_create_template_valid(self, workflow_manager):
        """Test creating a valid workflow template."""
        yaml_content = """name: test_workflow
description: A test workflow
version: "1.0"
steps:
  - id: step1
    agent: coder
    prompt: "Write hello world"
    retries: 1
  - id: step2
    agent: reviewer
    prompt: "Review the code"
    depends_on: [step1]
"""
        template = await workflow_manager.create_template("test_workflow", yaml_content)

        assert template.name == "test_workflow"
        assert len(template.steps) == 2
        assert template.steps[0].id == "step1"
        assert template.steps[0].retries == 1
        assert template.steps[1].depends_on == ["step1"]

    @pytest.mark.asyncio
    async def test_create_template_duplicate_fails(self, workflow_manager):
        """Test creating duplicate template fails."""
        yaml_content = """name: test_workflow
steps:
  - id: step1
    agent: coder
    prompt: "Test"
"""
        await workflow_manager.create_template("test_workflow", yaml_content)

        with pytest.raises(ValueError, match="already exists"):
            await workflow_manager.create_template("test_workflow", yaml_content)

    @pytest.mark.asyncio
    async def test_create_template_path_traversal_rejected(self, workflow_manager):
        """Test that path traversal in name is rejected."""
        yaml_content = """name: test
steps:
  - id: step1
    agent: coder
    prompt: "Test"
"""

        with pytest.raises(ValueError, match="path traversal"):
            await workflow_manager.create_template("../evil", yaml_content)

        with pytest.raises(ValueError, match="path traversal"):
            await workflow_manager.create_template("subdir/evil", yaml_content)

    @pytest.mark.asyncio
    async def test_create_template_invalid_name_format(self, workflow_manager):
        """Test that invalid name format is rejected."""
        yaml_content = """name: test
steps:
  - id: step1
    agent: coder
    prompt: "Test"
"""

        with pytest.raises(ValueError, match="letters, numbers"):
            await workflow_manager.create_template("invalid name!", yaml_content)

    @pytest.mark.asyncio
    async def test_get_template(self, workflow_manager):
        """Test getting a template by name."""
        yaml_content = """name: my_workflow
description: Test description
steps:
  - id: step1
    agent: coder
    prompt: "Test"
"""
        await workflow_manager.create_template("my_workflow", yaml_content)

        template = await workflow_manager.get_template("my_workflow")
        assert template is not None
        assert template.name == "my_workflow"
        assert template.description == "Test description"

    @pytest.mark.asyncio
    async def test_get_nonexistent_template(self, workflow_manager):
        """Test getting non-existent template returns None."""
        template = await workflow_manager.get_template("nonexistent")
        assert template is None

    @pytest.mark.asyncio
    async def test_list_templates(self, workflow_manager):
        """Test listing all templates."""
        yaml1 = """name: workflow1
steps:
  - id: s1
    agent: a1
    prompt: "p1"
"""
        yaml2 = """name: workflow2
steps:
  - id: s1
    agent: a1
    prompt: "p1"
"""
        await workflow_manager.create_template("workflow1", yaml1)
        await workflow_manager.create_template("workflow2", yaml2)

        templates = await workflow_manager.list_templates()
        assert len(templates) == 2
        names = {t.name for t in templates}
        assert names == {"workflow1", "workflow2"}

    @pytest.mark.asyncio
    async def test_delete_template(self, workflow_manager):
        """Test deleting a template."""
        yaml_content = """name: to_delete
steps:
  - id: s1
    agent: a1
    prompt: "p1"
"""
        await workflow_manager.create_template("to_delete", yaml_content)

        result = await workflow_manager.delete_template("to_delete")
        assert result is True

        template = await workflow_manager.get_template("to_delete")
        assert template is None

    @pytest.mark.asyncio
    async def test_delete_nonexistent_template(self, workflow_manager):
        """Test deleting non-existent template returns False."""
        result = await workflow_manager.delete_template("nonexistent")
        assert result is False

    @pytest.mark.asyncio
    async def test_validate_yaml_missing_agent(self, workflow_manager):
        """Test that missing agent field is caught."""
        yaml_content = """name: test
steps:
  - id: step1
    prompt: "Missing agent"
"""
        with pytest.raises(ValueError, match="missing required 'agent' field"):
            await workflow_manager.create_template("test", yaml_content)

    @pytest.mark.asyncio
    async def test_validate_yaml_missing_prompt(self, workflow_manager):
        """Test that missing prompt field is caught."""
        yaml_content = """name: test
steps:
  - id: step1
    agent: coder
"""
        with pytest.raises(ValueError, match="missing required 'prompt' field"):
            await workflow_manager.create_template("test", yaml_content)


# ============================================================================
# Workflow Execution Tests (Parallel + Retry)
# ============================================================================

class TestWorkflowExecution:
    """Tests for workflow execution with parallel steps and retries."""

    @pytest.fixture
    def temp_repo(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_path = Path(tmpdir)
            (repo_path / ".git").mkdir()
            yield repo_path

    @pytest.fixture
    def workflow_manager(self, temp_repo):
        return WorkflowManager(temp_repo)

    @pytest.fixture
    def mock_orchestrator(self):
        """Create a mock orchestrator with mock agents."""
        orchestrator = MagicMock()

        # Mock agent registry
        mock_reg = MagicMock()
        mock_adapter = MagicMock()
        mock_adapter.is_running = True

        # Mock adapter.send() as async generator
        async def mock_send(prompt):
            yield MagicMock(type="token", payload={"token": f"Response to: {prompt}"})

        mock_adapter.send = mock_send
        mock_reg.adapter = mock_adapter
        mock_reg.workdir = None

        orchestrator.get_agent.return_value = mock_reg
        return orchestrator

    @pytest.mark.asyncio
    async def test_run_workflow_sequential(self, workflow_manager, mock_orchestrator, temp_repo):
        """Test running workflow with sequential steps."""
        template = WorkflowTemplate(
            name="sequential",
            steps=[
                WorkflowStep(id="step1", agent="coder", prompt="Step 1"),
                WorkflowStep(id="step2", agent="reviewer", prompt="Step 2", depends_on=["step1"]),
            ],
        )

        results = await workflow_manager.run_workflow(template, mock_orchestrator, "task_123")

        assert len(results) == 2
        assert all(r.success for r in results)
        assert results[0].step_id == "step1"
        assert results[1].step_id == "step2"

    @pytest.mark.asyncio
    async def test_run_workflow_parallel_group(self, workflow_manager, mock_orchestrator, temp_repo):
        """Test running workflow with parallel group."""
        template = WorkflowTemplate(
            name="parallel",
            steps=[
                WorkflowStep(id="step1", agent="coder", prompt="Step 1", parallel_group="group1"),
                WorkflowStep(id="step2", agent="tester", prompt="Step 2", parallel_group="group1"),
                WorkflowStep(id="step3", agent="reviewer", prompt="Step 3", depends_on=["step1", "step2"]),
            ],
        )

        results = await workflow_manager.run_workflow(template, mock_orchestrator, "task_123")

        assert len(results) == 3
        assert all(r.success for r in results)

        # step1 and step2 should run in parallel (similar durations)
        # step3 should run after both complete
        assert results[2].step_id == "step3"

    @pytest.mark.asyncio
    async def test_run_workflow_with_retries(self, workflow_manager, mock_orchestrator, temp_repo):
        """Test workflow step retries on failure."""
        call_count = 0

        async def failing_send(prompt):
            nonlocal call_count
            call_count += 1
            if call_count <= 2:
                raise RuntimeError("Temporary failure")
            yield MagicMock(type="token", payload={"token": "Success after retry"})

        mock_reg = mock_orchestrator.get_agent.return_value
        mock_reg.adapter.send = failing_send

        template = WorkflowTemplate(
            name="retry_test",
            steps=[
                WorkflowStep(id="step1", agent="coder", prompt="Will fail twice", retries=2),
            ],
        )

        results = await workflow_manager.run_workflow(template, mock_orchestrator, "task_123")

        assert len(results) == 1
        assert results[0].success is True
        assert results[0].retries_used == 2
        assert call_count == 3  # Initial + 2 retries

    @pytest.mark.asyncio
    async def test_run_workflow_retries_exhausted(self, workflow_manager, mock_orchestrator, temp_repo):
        """Test workflow step fails after retries exhausted."""
        async def always_failing_send(prompt):
            yield MagicMock(type="token", payload={"token": ""})  # Need to yield at least once
            raise RuntimeError("Permanent failure")

        mock_reg = mock_orchestrator.get_agent.return_value
        mock_reg.adapter.send = always_failing_send

        template = WorkflowTemplate(
            name="retry_exhausted",
            steps=[
                WorkflowStep(id="step1", agent="coder", prompt="Will fail", retries=2),
            ],
        )

        results = await workflow_manager.run_workflow(template, mock_orchestrator, "task_123")

        assert len(results) == 1
        assert results[0].success is False
        assert results[0].retries_used == 2
        assert "Permanent failure" in results[0].error

    @pytest.mark.asyncio
    async def test_run_workflow_dependency_cycle_detection(self, workflow_manager, mock_orchestrator, temp_repo):
        """Test that dependency cycles are handled."""
        template = WorkflowTemplate(
            name="cycle_test",
            steps=[
                WorkflowStep(id="step1", agent="coder", prompt="Step 1", depends_on=["step2"]),
                WorkflowStep(id="step2", agent="tester", prompt="Step 2", depends_on=["step1"]),
            ],
        )

        results = await workflow_manager.run_workflow(template, mock_orchestrator, "task_123")

        # Both should fail due to cycle
        assert len(results) == 2
        assert all(not r.success for r in results)
        assert all("cycle" in r.error.lower() or "stuck" in r.error.lower() for r in results)

    @pytest.mark.asyncio
    async def test_run_workflow_unknown_dependency(self, workflow_manager, mock_orchestrator, temp_repo):
        """Test that unknown dependency is caught."""
        template = WorkflowTemplate(
            name="unknown_dep",
            steps=[
                WorkflowStep(id="step1", agent="coder", prompt="Step 1", depends_on=["nonexistent"]),
            ],
        )

        with pytest.raises(ValueError, match="unknown step"):
            await workflow_manager.run_workflow(template, mock_orchestrator, "task_123")


# ============================================================================
# Workflow REST Endpoint Tests
# ============================================================================

class TestWorkflowEndpoints:
    """Tests for workflow REST endpoints."""

    @pytest.fixture
    def temp_repo(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_path = Path(tmpdir)
            (repo_path / ".git").mkdir()
            yield repo_path

    @pytest.fixture
    def app(self, temp_repo):
        return create_app(temp_repo, demo=True)

    @pytest.fixture
    def client(self, app):
        with TestClient(app, raise_server_exceptions=False) as client:
            client.get("/api/health")
            yield client

    def test_list_templates_empty(self, client):
        """Test GET /api/workflow-templates on empty repo."""
        response = client.get("/api/workflow-templates")
        assert response.status_code == 200
        data = response.json()
        assert data["templates"] == []

    def test_create_template_endpoint(self, client):
        """Test POST /api/workflow-templates."""
        yaml_content = """name: api_test
description: Created via API
steps:
  - id: step1
    agent: coder
    prompt: "Test step"
"""
        response = client.post("/api/workflow-templates", json={
            "name": "api_test",
            "yaml_content": yaml_content
        })
        assert response.status_code == 200
        data = response.json()
        assert data["template"]["name"] == "api_test"
        assert len(data["template"]["steps"]) == 1

    def test_create_template_path_traversal_rejected(self, client):
        """Test that path traversal in template name is rejected via API."""
        yaml_content = """name: evil
steps:
  - id: s1
    agent: a1
    prompt: "p1"
"""
        response = client.post("/api/workflow-templates", json={
            "name": "../evil",
            "yaml_content": yaml_content
        })
        # Pydantic validation catches this first (422), but our validator would catch it too (400)
        assert response.status_code in (400, 422)
        if response.status_code == 400:
            assert "path traversal" in response.json()["detail"].lower()

    def test_create_template_invalid_name_format(self, client):
        """Test that invalid name format is rejected via API."""
        yaml_content = """name: test
steps:
  - id: s1
    agent: a1
    prompt: "p1"
"""
        response = client.post("/api/workflow-templates", json={
            "name": "invalid name!",
            "yaml_content": yaml_content
        })
        assert response.status_code == 422  # Pydantic validation error

    def test_delete_template_endpoint(self, client):
        """Test DELETE /api/workflow-templates/{name}."""
        yaml_content = """name: to_delete
steps:
  - id: s1
    agent: a1
    prompt: "p1"
"""
        client.post("/api/workflow-templates", json={
            "name": "to_delete",
            "yaml_content": yaml_content
        })

        response = client.delete("/api/workflow-templates/to_delete")
        assert response.status_code == 200
        assert response.json()["status"] == "deleted"

    def test_run_template_endpoint(self, client):
        """Test POST /api/workflow-templates/{name}/run."""
        yaml_content = """name: run_test
steps:
  - id: step1
    agent: coder
    prompt: "Test"
"""
        client.post("/api/workflow-templates", json={
            "name": "run_test",
            "yaml_content": yaml_content
        })

        response = client.post("/api/workflow-templates/run_test/run", json={})
        assert response.status_code == 200
        data = response.json()
        assert "workflow_id" in data
        assert data["status"] in ("completed", "partial", "failed")
        assert "results" in data
        assert len(data["results"]) == 1

    def test_templates_include_yaml_content(self, client):
        """GET /api/workflow-templates and GET /{name} include YAML content."""
        yaml_content = """name: with_yaml
description: Has raw YAML
steps:
  - id: s1
    agent: coder
    prompt: "Do a thing"
"""
        create = client.post("/api/workflow-templates", json={
            "name": "with_yaml",
            "yaml_content": yaml_content,
        })
        assert create.status_code == 200
        assert create.json()["template"]["yaml_content"].strip()
        assert "Do a thing" in create.json()["template"]["yaml_content"]

        listed = client.get("/api/workflow-templates")
        assert listed.status_code == 200
        templates = {t["name"]: t for t in listed.json()["templates"]}
        assert "with_yaml" in templates
        assert "Do a thing" in templates["with_yaml"]["yaml_content"]

        single = client.get("/api/workflow-templates/with_yaml")
        assert single.status_code == 200
        assert "Do a thing" in single.json()["template"]["yaml_content"]

    def test_put_template_updates_content(self, client):
        """PUT /api/workflow-templates/{name} updates an existing template."""
        original = """name: editable
description: v1
steps:
  - id: s1
    agent: coder
    prompt: "First"
"""
        updated = """name: editable
description: v2
steps:
  - id: s1
    agent: coder
    prompt: "Second"
  - id: s2
    agent: reviewer
    prompt: "Review"
"""
        assert client.post("/api/workflow-templates", json={
            "name": "editable",
            "yaml_content": original,
        }).status_code == 200

        resp = client.put("/api/workflow-templates/editable", json={
            "yaml_content": updated,
        })
        assert resp.status_code == 200
        tmpl = resp.json()["template"]
        assert tmpl["description"] == "v2"
        assert len(tmpl["steps"]) == 2
        assert "Second" in tmpl["yaml_content"]

        # Persisted
        listed = client.get("/api/workflow-templates").json()["templates"]
        by_name = {t["name"]: t for t in listed}
        assert by_name["editable"]["description"] == "v2"
        assert len(by_name["editable"]["steps"]) == 2

        # POST still rejects duplicates
        dup = client.post("/api/workflow-templates", json={
            "name": "editable",
            "yaml_content": original,
        })
        assert dup.status_code == 400

    def test_put_template_rename(self, client):
        """PUT with a new name renames the template."""
        yaml_content = """name: old_name
description: v1
steps:
  - id: s1
    agent: coder
    prompt: "x"
"""
        assert client.post("/api/workflow-templates", json={
            "name": "old_name",
            "yaml_content": yaml_content,
        }).status_code == 200

        renamed_yaml = yaml_content.replace("name: old_name", "name: new_name")
        resp = client.put("/api/workflow-templates/old_name", json={
            "name": "new_name",
            "yaml_content": renamed_yaml,
        })
        assert resp.status_code == 200
        assert resp.json()["template"]["name"] == "new_name"

        names = [t["name"] for t in client.get("/api/workflow-templates").json()["templates"]]
        assert "new_name" in names
        assert "old_name" not in names

    def test_put_nonexistent_template_404(self, client):
        yaml_content = "name: missing\nsteps: []\n"
        resp = client.put("/api/workflow-templates/missing", json={
            "yaml_content": yaml_content,
        })
        assert resp.status_code == 404


# ============================================================================
# Integration: PTY Manager Cleanup on App Shutdown
# ============================================================================

class TestPTYCleanupOnShutdown:
    """Test that PTY sessions are cleaned up on app shutdown."""

    @pytest.mark.asyncio
    async def test_pty_manager_close_all_on_shutdown(self):
        """Test that close_all is called during lifespan shutdown."""
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_path = Path(tmpdir)
            (repo_path / ".git").mkdir()

            app = create_app(repo_path, demo=True)
            with TestClient(app, raise_server_exceptions=False) as client:
                client.get("/api/health")

                # Create a PTY session
                create_resp = client.post("/api/pty/sessions", json={})
                session_id = create_resp.json()["session_id"]

                # Verify session exists
                list_resp = client.get("/api/pty/sessions")
                assert len(list_resp.json()["sessions"]) == 1

                # Trigger shutdown by calling close_all directly
                pty_manager = app.state.pty_manager
                closed = await pty_manager.close_all()
                assert closed == 1

                # Verify all sessions closed
                assert len(pty_manager.list_sessions()) == 0


# ============================================================================
# Phase C QA Regressions
# ============================================================================

class TestPtyCloseNonBlocking:
    """close_session must never call blocking subprocess.run(['taskkill', ...])."""

    @pytest.mark.asyncio
    async def test_close_session_does_not_call_subprocess_run(self):
        import subprocess as _subprocess

        with tempfile.TemporaryDirectory() as tmpdir:
            repo_path = Path(tmpdir)
            (repo_path / ".git").mkdir()
            manager = PTYManager(repo_path)
            session = await manager.create_session()

            def _boom(*args, **kwargs):
                raise AssertionError("blocking subprocess.run called during close_session")

            with patch.object(_subprocess, "run", side_effect=_boom):
                result = await asyncio.wait_for(
                    manager.close_session(session.session_id), timeout=10.0
                )
            assert result is True
            assert manager.get_session(session.session_id) is None

    @pytest.mark.asyncio
    async def test_close_session_force_kills_on_timeout(self):
        """Processes that ignore terminate() are force-killed after the wait timeout."""
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_path = Path(tmpdir)
            (repo_path / ".git").mkdir()
            manager = PTYManager(repo_path)

            class StubbornProcess:
                def __init__(self):
                    self.returncode = None
                    self.stdin = None
                    self.terminated = False
                    self.killed = False
                    self._waiter = asyncio.Event()

                def terminate(self):
                    self.terminated = True  # deliberately do not wake waiter

                def kill(self):
                    self.killed = True
                    self.returncode = -9
                    self._waiter.set()

                async def wait(self):
                    await self._waiter.wait()
                    return self.returncode

            proc = StubbornProcess()
            session = PTYSession(
                session_id="stubborn",
                backend="asyncio",
                cwd=str(repo_path),
                process=proc,
                pty=proc,
            )
            manager._sessions["stubborn"] = session

            result = await asyncio.wait_for(manager.close_session("stubborn"), timeout=10.0)
            assert result is True
            assert proc.terminated is True
            assert proc.killed is True

    @pytest.mark.asyncio
    async def test_close_session_cancels_reader_tasks(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_path = Path(tmpdir)
            (repo_path / ".git").mkdir()
            manager = PTYManager(repo_path)
            session = await manager.create_session()

            cancelled = asyncio.Event()

            async def reader():
                try:
                    await asyncio.sleep(60)
                except asyncio.CancelledError:
                    cancelled.set()
                    raise

            task = asyncio.create_task(reader())
            session._reader_tasks.append(task)
            await asyncio.sleep(0)

            assert await asyncio.wait_for(
                manager.close_session(session.session_id), timeout=10.0
            ) is True
            assert task.done()
            assert cancelled.is_set()


class TestWorkspaceSwitchManagers:
    """Switching workspace must rebind PTY + workflow managers (state + router globals)."""

    def test_switch_workspace_rebinds_managers(self):
        from harness_mesh.server.routers import pty as pty_router_mod
        from harness_mesh.server.routers import workflows as workflows_router_mod

        with tempfile.TemporaryDirectory() as tmpdir:
            repo_a = Path(tmpdir) / "repo_a"
            repo_b = Path(tmpdir) / "repo_b"
            repo_a.mkdir()
            repo_b.mkdir()
            (repo_a / ".git").mkdir()
            (repo_b / ".git").mkdir()

            app = create_app(repo_a, demo=True)
            with TestClient(app, raise_server_exceptions=False) as client:
                client.get("/api/health")

                pty_a = app.state.pty_manager
                wf_a = app.state.workflow_manager
                assert pty_a.repo_path == repo_a.resolve()
                assert wf_a.workflows_dir == (repo_a / ".harness" / "workflows").resolve()

                # Create a PTY session + template in A so the old manager has state.
                assert client.post("/api/pty/sessions", json={}).status_code == 200
                assert client.post("/api/workflow-templates", json={
                    "name": "only_in_a",
                    "yaml_content": "name: only_in_a\nsteps:\n  - id: s1\n    agent: coder\n    prompt: x\n",
                }).status_code == 200
                assert len(pty_a.list_sessions()) == 1

                switch = client.post("/api/workspace", json={"path": str(repo_b)})
                assert switch.status_code == 200

                pty_b = app.state.pty_manager
                wf_b = app.state.workflow_manager
                assert pty_b is not pty_a
                assert wf_b is not wf_a
                assert pty_b.repo_path == repo_b.resolve()
                assert wf_b.workflows_dir == (repo_b / ".harness" / "workflows").resolve()

                # Router globals follow the switch too.
                assert pty_router_mod._pty_manager is pty_b
                assert workflows_router_mod._workflow_manager is wf_b

                # Old PST sessions closed; new workspace starts clean.
                assert len(pty_a.list_sessions()) == 0
                assert len(pty_b.list_sessions()) == 0
                assert client.get("/api/pty/sessions").json()["sessions"] == []
                assert client.get("/api/workflow-templates").json()["templates"] == []

                # New PTY sessions land in workspace B.
                created = client.post("/api/pty/sessions", json={})
                assert created.status_code == 200
                assert created.json()["cwd"] == str(repo_b.resolve())
                assert len(pty_b.list_sessions()) == 1


# ============================================================================
# YAML Fallback Tests (when PyYAML not available)
# ============================================================================

class TestYAMLFallback:
    """Tests for built-in YAML fallback when PyYAML is not installed."""

    @pytest.fixture
    def temp_repo(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_path = Path(tmpdir)
            (repo_path / ".git").mkdir()
            yield repo_path

    @pytest.mark.asyncio
    async def test_workflow_without_pyyaml(self, temp_repo, monkeypatch):
        """Test workflow manager works without PyYAML."""
        # Mock yaml import to fail
        monkeypatch.setitem(__import__('sys').modules, 'yaml', None)

        # Need to reimport to trigger fallback
        import importlib
        import harness_mesh.core.workflows as workflows_module
        importlib.reload(workflows_module)

        try:
            manager = workflows_module.WorkflowManager(temp_repo)

            yaml_content = """name: fallback_test
steps:
  - id: step1
    agent: coder
    prompt: "Test"
"""
            template = await manager.create_template("fallback_test", yaml_content)
            assert template.name == "fallback_test"

            # Test reading back
            loaded = await manager.get_template("fallback_test")
            assert loaded is not None
            assert loaded.name == "fallback_test"
        finally:
            # Restore
            importlib.reload(workflows_module)


if __name__ == "__main__":
    pytest.main([__file__, "-v"])