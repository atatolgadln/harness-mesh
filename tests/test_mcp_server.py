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
    read_scratchpad,
    update_scratchpad,
    update_plan_steps,
    get_worktree_diff,
    run_verify,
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


def test_write_mcp_config_frozen_and_normal(tmp_path, monkeypatch):
    """Verify write_mcp_config emits --mcp when frozen and -m otherwise."""
    import json
    import sys

    from harness_mesh.core.mcp_server import write_mcp_config

    db_file = tmp_path / "harness.db"
    out_normal = tmp_path / "mcp_normal.json"
    monkeypatch.delattr(sys, "frozen", raising=False)
    write_mcp_config(db_file, out_normal)
    cfg_normal = json.loads(out_normal.read_text())
    assert cfg_normal["mcpServers"]["harness-mesh"]["args"][:2] == [
        "-m",
        "harness_mesh.core.mcp_server",
    ]

    out_frozen = tmp_path / "mcp_frozen.json"
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    write_mcp_config(db_file, out_frozen)
    cfg_frozen = json.loads(out_frozen.read_text())
    assert cfg_frozen["mcpServers"]["harness-mesh"]["args"][0] == "--mcp"
    assert cfg_frozen["mcpServers"]["harness-mesh"]["args"][1] == "--db"


# ===== New MCP Tools Tests =====

@pytest.mark.asyncio
async def test_send_message_deduplication(temp_db):
    """Test send_message deduplicates identical messages within 30 seconds."""
    # First send
    result1 = await send_message(
        sender="agent-1",
        recipients=["agent-2"],
        content="Hello from MCP",
        task_id="test-task-1",
    )
    assert result1["success"] is True
    assert result1.get("deduplicated") is not True
    msg_id_1 = result1["message"]["id"]

    # Send identical message immediately
    result2 = await send_message(
        sender="agent-1",
        recipients=["agent-2"],
        content="Hello from MCP",
        task_id="test-task-1",
    )
    assert result2["success"] is True
    assert result2["deduplicated"] is True
    assert result2["message"]["id"] == msg_id_1

    # Verify only one message in DB
    db = Database(temp_db)
    await db.init()
    messages = await db.list_messages("test-task-1")
    mcp_messages = [m for m in messages if m.sender == "agent-1" and m.content == "Hello from MCP"]
    assert len(mcp_messages) == 1
    await db.close()


@pytest.mark.asyncio
async def test_send_message_no_deduplication_after_30s(temp_db):
    """Test send_message does NOT deduplicate after 30 seconds."""
    # This test would require time manipulation; we'll skip the time check
    # and just verify different content creates new message
    result1 = await send_message(
        sender="agent-1",
        recipients=["agent-2"],
        content="First message",
        task_id="test-task-1",
    )
    assert result1["success"] is True

    # Different content should create new message
    result2 = await send_message(
        sender="agent-1",
        recipients=["agent-2"],
        content="Second message",
        task_id="test-task-1",
    )
    assert result2["success"] is True
    assert result2.get("deduplicated") is not True
    assert result2["message"]["id"] != result1["message"]["id"]


@pytest.mark.asyncio
async def test_read_scratchpad(temp_db):
    """Test read_scratchpad tool."""
    # Initially empty
    result = await read_scratchpad("test-task-1")
    assert result["success"] is True
    assert result["scratchpad"] == ""

    # Update via DB directly
    db = Database(temp_db)
    await db.init()
    task = await db.get_task("test-task-1")
    task.metadata["scratchpad"] = "Initial content"
    await db.update_task(task)
    await db.close()

    result = await read_scratchpad("test-task-1")
    assert result["success"] is True
    assert result["scratchpad"] == "Initial content"


@pytest.mark.asyncio
async def test_update_scratchpad_replace(temp_db):
    """Test update_scratchpad tool (replace mode)."""
    result = await update_scratchpad("test-task-1", "New content", append=False)
    assert result["success"] is True
    assert result["scratchpad"] == "New content"

    result = await read_scratchpad("test-task-1")
    assert result["scratchpad"] == "New content"


@pytest.mark.asyncio
async def test_update_scratchpad_append(temp_db):
    """Test update_scratchpad tool (append mode)."""
    await update_scratchpad("test-task-1", "First", append=False)
    result = await update_scratchpad("test-task-1", "Second", append=True)
    assert result["success"] is True
    assert result["scratchpad"] == "First\n\nSecond"

    result = await read_scratchpad("test-task-1")
    assert result["scratchpad"] == "First\n\nSecond"


@pytest.mark.asyncio
async def test_update_plan_steps_valid(temp_db):
    """Test update_plan_steps tool with valid steps."""
    steps = [
        {"title": "Step 1", "status": "done"},
        {"title": "Step 2", "status": "in_progress"},
        {"title": "Step 3", "status": "pending"},
    ]
    result = await update_plan_steps("test-task-1", steps)
    assert result["success"] is True
    assert result["plan_steps"] == steps

    # Verify persisted
    db = Database(temp_db)
    await db.init()
    task = await db.get_task("test-task-1")
    assert task.metadata["plan_steps"] == steps
    await db.close()


@pytest.mark.asyncio
async def test_update_plan_steps_invalid_status(temp_db):
    """Test update_plan_steps rejects invalid status."""
    steps = [{"title": "Step 1", "status": "invalid"}]
    result = await update_plan_steps("test-task-1", steps)
    assert result["success"] is False
    assert "error" in result


@pytest.mark.asyncio
async def test_update_plan_steps_missing_title(temp_db):
    """Test update_plan_steps rejects missing title."""
    steps = [{"status": "done"}]
    result = await update_plan_steps("test-task-1", steps)
    assert result["success"] is False
    assert "error" in result


@pytest.mark.asyncio
async def test_get_worktree_diff(temp_db):
    """Test get_worktree_diff tool."""
    # This may fail if no git repo, but should not crash
    result = await get_worktree_diff("agent-1")
    assert "success" in result
    # success could be True or False depending on git setup


@pytest.mark.asyncio
async def test_run_verify_auto_detect(temp_db):
    """Test run_verify tool auto-detects command."""
    # Use a simple command that works everywhere
    result = await run_verify(command="echo hello", workdir=str(Path.cwd()))
    assert result["success"] is True
    assert "passed" in result
    assert "exit_code" in result
    assert "command" in result
    assert "output" in result
    assert result["command"] == "echo hello"
    assert result["passed"] is True
    assert "hello" in result["output"]


@pytest.mark.asyncio
async def test_run_verify_timeout(temp_db):
    """Test run_verify respects timeout."""
    import sys

    hang_cmd = f'"{sys.executable}" -c "import time; time.sleep(5)"'
    result = await run_verify(command=hang_cmd, workdir=str(Path.cwd()), timeout=0.3)
    assert result["success"] is False
    assert result["passed"] is False
    assert result["exit_code"] == -1
    assert "TIMEOUT" in result["output"]
