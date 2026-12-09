"""Async pytest tests for the MCP server."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

import pytest

from harness_mesh.core.db import Database
from harness_mesh.core.mcp_server import (
    init_db,
    close_db,
    send_message,
    read_inbox,
    list_agents,
    update_task_status,
    write_mcp_config,
)
from harness_mesh.core.models import TaskCard


@pytest.fixture
async def temp_db():
    """Create a temporary database for testing."""
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        db_path = Path(f.name)

    db = Database(db_path)
    await db.init()

    # Create a test task
    task = TaskCard(
        id="test-task-1",
        title="Test Task",
        description="A test task for MCP server",
        status="active",
        assigned_agents=["agent-1", "agent-2", "agent-3"],
    )
    await db.create_task(task)

    # Initialize the global DB for MCP tools
    await init_db(db_path)

    yield db_path

    # Cleanup - close both database connections
    await close_db()
    await db.close()
    db_path.unlink(missing_ok=True)


@pytest.mark.asyncio
async def test_write_mcp_config():
    """Test writing MCP config file."""
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "test.db"
        output_path = Path(tmpdir) / "mcp_config.json"

        result = write_mcp_config(db_path, output_path)

        assert result == output_path
        assert output_path.exists()

        config = json.loads(output_path.read_text())
        assert "mcpServers" in config
        assert "harness-mesh" in config["mcpServers"]
        server_config = config["mcpServers"]["harness-mesh"]
        # command is sys.executable (full path) by default
        import sys
        assert server_config["command"] == sys.executable
        assert "-m" in server_config["args"]
        assert "harness_mesh.core.mcp_server" in server_config["args"]
        assert "--db" in server_config["args"]
        assert str(db_path.resolve()) in server_config["args"]


@pytest.mark.asyncio
async def test_send_message(temp_db):
    """Test send_message tool."""
    result = await send_message(
        sender="user",
        recipients=["agent-1", "agent-2"],
        content="Hello agents!",
        task_id="test-task-1",
    )

    assert result["success"] is True
    assert "message" in result
    msg = result["message"]
    assert msg["sender"] == "user"
    assert msg["recipients"] == ["agent-1", "agent-2"]
    assert msg["content"] == "Hello agents!"
    assert msg["task_id"] == "test-task-1"


@pytest.mark.asyncio
async def test_send_message_invalid_task(temp_db):
    """Test send_message with non-existent task."""
    result = await send_message(
        sender="user",
        recipients=["agent-1"],
        content="Hello",
        task_id="non-existent-task",
    )

    assert result["success"] is False
    assert "error" in result
    assert "not found" in result["error"]


@pytest.mark.asyncio
async def test_read_inbox(temp_db):
    """Test read_inbox tool."""
    # First send some messages
    await send_message("user", ["agent-1"], "Message 1", "test-task-1")
    await send_message("user", ["agent-1"], "Message 2", "test-task-1")
    await send_message("agent-2", ["agent-1"], "Message from agent-2", "test-task-1")

    # Read inbox for agent-1
    messages = await read_inbox("agent-1", "test-task-1", mark_as_read=True)

    assert len(messages) == 3
    for msg in messages:
        assert "id" in msg
        assert "sender" in msg
        assert "content" in msg
        assert msg["task_id"] == "test-task-1"


@pytest.mark.asyncio
async def test_read_inbox_mark_as_read(temp_db):
    """Test read_inbox marks messages as read."""
    await send_message("user", ["agent-1"], "Test message", "test-task-1")

    # Read with mark_as_read=True
    messages1 = await read_inbox("agent-1", "test-task-1", mark_as_read=True)
    assert len(messages1) == 1

    # Read again - should be empty since marked as read
    messages2 = await read_inbox("agent-1", "test-task-1", mark_as_read=True)
    assert len(messages2) == 0


@pytest.mark.asyncio
async def test_read_inbox_no_mark_as_read(temp_db):
    """Test read_inbox without marking as read."""
    await send_message("user", ["agent-1"], "Test message", "test-task-1")

    # Read without marking as read
    messages1 = await read_inbox("agent-1", "test-task-1", mark_as_read=False)
    assert len(messages1) == 1

    # Read again - should still be there
    messages2 = await read_inbox("agent-1", "test-task-1", mark_as_read=False)
    assert len(messages2) == 1


@pytest.mark.asyncio
async def test_read_inbox_invalid_task(temp_db):
    """Test read_inbox with non-existent task."""
    messages = await read_inbox("agent-1", "non-existent-task")

    assert len(messages) == 1
    assert "error" in messages[0]
    assert "not found" in messages[0]["error"]


@pytest.mark.asyncio
async def test_list_agents(temp_db):
    """Test list_agents tool."""
    agents = await list_agents("test-task-1")

    assert agents == ["agent-1", "agent-2", "agent-3"]


@pytest.mark.asyncio
async def test_list_agents_invalid_task(temp_db):
    """Test list_agents with non-existent task."""
    agents = await list_agents("non-existent-task")
    assert agents == []


@pytest.mark.asyncio
async def test_update_task_status(temp_db):
    """Test update_task_status tool."""
    result = await update_task_status("test-task-1", "completed")

    assert result["success"] is True
    assert result["task"]["status"] == "completed"
    assert result["task"]["id"] == "test-task-1"


@pytest.mark.asyncio
async def test_update_task_status_invalid_status(temp_db):
    """Test update_task_status with invalid status."""
    result = await update_task_status("test-task-1", "invalid-status")

    assert result["success"] is False
    assert "error" in result
    assert "Invalid status" in result["error"]


@pytest.mark.asyncio
async def test_update_task_status_invalid_task(temp_db):
    """Test update_task_status with non-existent task."""
    result = await update_task_status("non-existent-task", "completed")

    assert result["success"] is False
    assert "error" in result
    assert "not found" in result["error"]


@pytest.mark.asyncio
async def test_update_task_status_all_valid_statuses(temp_db):
    """Test all valid status transitions."""
    for status in ["active", "paused", "completed", "failed"]:
        result = await update_task_status("test-task-1", status)
        assert result["success"] is True
        assert result["task"]["status"] == status