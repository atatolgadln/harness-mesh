"""MCP Server for HarnessMesh.

Provides a local MCP server exposing database operations as tools
for integration with Copilot CLI, Claude Code CLI, and other MCP clients.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from mcp.server import MCPServer

from harness_mesh.core.db import Database
from harness_mesh.core.models import Message, TaskCard


# Create the MCP server instance
mcp = MCPServer("harness-mesh")

# Global database instance
_db: Database | None = None


def get_db() -> Database:
    """Get the global database instance."""
    global _db
    if _db is None:
        raise RuntimeError("Database not initialized. Call init_db() first.")
    return _db


async def init_db(db_path: str | Path) -> None:
    """Initialize the global database connection."""
    global _db
    _db = Database(db_path)
    await _db.init()


async def close_db() -> None:
    """Close the global database connection."""
    global _db
    if _db:
        await _db.close()
        _db = None


@mcp.tool()
async def send_message(
    sender: str,
    recipients: list[str],
    content: str,
    task_id: str,
) -> dict[str, Any]:
    """Send a message to one or more agents in a task.

    Args:
        sender: The agent ID or 'user' sending the message.
        recipients: List of target agent IDs, or ['all'] for broadcast.
        content: The message content.
        task_id: The task ID this message belongs to.

    Returns:
        Dictionary with the created message details.
    """
    db = get_db()

    # Verify task exists
    task = await db.get_task(task_id)
    if not task:
        return {"error": f"Task {task_id} not found", "success": False}

    message = Message(
        task_id=task_id,
        sender=sender,
        recipients=recipients,
        content=content,
        hop_count=task.hop_count,
    )

    await db.add_message(message)

    return {
        "success": True,
        "message": {
            "id": message.id,
            "task_id": message.task_id,
            "sender": message.sender,
            "recipients": message.recipients,
            "content": message.content,
            "hop_count": message.hop_count,
            "created_at": message.created_at.isoformat(),
        },
    }


@mcp.tool()
async def read_inbox(
    agent_id: str,
    task_id: str,
    mark_as_read: bool = True,
) -> list[dict[str, Any]]:
    """Read unread messages for an agent in a task.

    Args:
        agent_id: The agent ID reading the inbox.
        task_id: The task ID to read messages from.
        mark_as_read: Whether to mark messages as read after fetching.

    Returns:
        List of message dictionaries.
    """
    db = get_db()

    # Verify task exists
    task = await db.get_task(task_id)
    if not task:
        return [{"error": f"Task {task_id} not found"}]

    messages = await db.get_unread_messages(agent_id, task_id)

    result = []
    message_ids = []
    for msg in messages:
        message_ids.append(msg.id)
        result.append({
            "id": msg.id,
            "task_id": msg.task_id,
            "sender": msg.sender,
            "recipients": msg.recipients,
            "content": msg.content,
            "hop_count": msg.hop_count,
            "read_by": list(msg.read_by),
            "created_at": msg.created_at.isoformat(),
            "metadata": msg.metadata,
        })

    if mark_as_read and message_ids:
        await db.mark_read(message_ids, agent_id)

    return result


@mcp.tool()
async def list_agents(task_id: str) -> list[str]:
    """List all agent IDs assigned to a task.

    Args:
        task_id: The task ID to list agents for.

    Returns:
        List of agent IDs assigned to the task.
    """
    db = get_db()

    task = await db.get_task(task_id)
    if not task:
        return []

    return task.assigned_agents


@mcp.tool()
async def update_task_status(task_id: str, status: str) -> dict[str, Any]:
    """Update the status of a task.

    Args:
        task_id: The task ID to update.
        status: New status ('active', 'paused', 'completed', 'failed').

    Returns:
        Dictionary with updated task details or error.
    """
    db = get_db()

    valid_statuses = {"active", "paused", "completed", "failed"}
    if status not in valid_statuses:
        return {"error": f"Invalid status. Must be one of: {valid_statuses}", "success": False}

    task = await db.get_task(task_id)
    if not task:
        return {"error": f"Task {task_id} not found", "success": False}

    task.status = status
    await db.update_task(task)

    return {
        "success": True,
        "task": {
            "id": task.id,
            "title": task.title,
            "description": task.description,
            "status": task.status,
            "hop_count": task.hop_count,
            "max_hops": task.max_hops,
            "paused_reason": task.paused_reason,
            "assigned_agents": task.assigned_agents,
            "created_at": task.created_at.isoformat(),
            "updated_at": task.updated_at.isoformat(),
            "metadata": task.metadata,
        },
    }


def write_mcp_config(
    db_path: Path,
    output_path: Path,
    python_executable: str | None = None,
) -> Path:
    """Write a standard MCP JSON config file.

    Args:
        db_path: Path to the SQLite database file.
        output_path: Path where the config file should be written.
        python_executable: Python executable to use. Defaults to sys.executable.

    Returns:
        The path to the written config file.
    """
    if python_executable is None:
        python_executable = sys.executable

    # Resolve absolute path for the database
    db_path = db_path.resolve()

    config = {
        "mcpServers": {
            "harness-mesh": {
                "command": python_executable,
                "args": [
                    "-m",
                    "harness_mesh.core.mcp_server",
                    "--db",
                    str(db_path),
                ],
                "env": {},
            }
        }
    }

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(config, indent=2))

    return output_path


def main() -> None:
    """Main entry point for the MCP server (stdio transport)."""
    parser = argparse.ArgumentParser(description="HarnessMesh MCP Server")
    parser.add_argument(
        "--db",
        type=str,
        default=".harness/harness.db",
        help="Path to SQLite database file (default: .harness/harness.db)",
    )
    parser.add_argument(
        "--env-db",
        action="store_true",
        help="Also check HARNESS_MESH_DB environment variable for DB path",
    )
    args = parser.parse_args()

    import os

    db_path = args.db
    if args.env_db:
        env_db = os.environ.get("HARNESS_MESH_DB")
        if env_db:
            db_path = env_db

    # Initialize database and run server
    import asyncio

    async def run() -> None:
        await init_db(db_path)
        try:
            await mcp.run_stdio_async()
        finally:
            await close_db()

    asyncio.run(run())


if __name__ == "__main__":
    main()