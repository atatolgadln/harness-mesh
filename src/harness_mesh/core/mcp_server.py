"""MCP Server for HarnessMesh.

Provides a local MCP server exposing database operations as tools
for integration with Copilot CLI, Claude Code CLI, and other MCP clients.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from mcp.server import MCPServer

from harness_mesh.core.db import Database
from harness_mesh.core.hooks import (
    evaluate_tool_permission,
    load_hooks_config,
    run_lifecycle_hooks,
)
from harness_mesh.core.models import Message, TaskCard
from harness_mesh.core.worktree import WorktreeManager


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

    # DEDUPLICATION: Check last 3 messages for identical (sender, sorted(recipients), content.strip())
    # sent within the last 30 seconds
    recent_messages = await db.list_messages(task_id, limit=3)
    content_stripped = content.strip()
    sorted_recipients = sorted(recipients)
    current_time = time.time()

    for recent_msg in recent_messages:
        if (
            recent_msg.sender == sender
            and sorted(recent_msg.recipients) == sorted_recipients
            and recent_msg.content.strip() == content_stripped
        ):
            # Check if within 30 seconds
            msg_time = recent_msg.created_at.timestamp()
            if current_time - msg_time <= 30:
                return {
                    "success": True,
                    "deduplicated": True,
                    "message": {
                        "id": recent_msg.id,
                        "task_id": recent_msg.task_id,
                        "sender": recent_msg.sender,
                        "recipients": recent_msg.recipients,
                        "content": recent_msg.content,
                        "hop_count": recent_msg.hop_count,
                        "created_at": recent_msg.created_at.isoformat(),
                    },
                }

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
async def read_scratchpad(task_id: str) -> dict[str, Any]:
    """Read the shared scratchpad for a task.

    Args:
        task_id: The task ID to read the scratchpad from.

    Returns:
        Dictionary with the scratchpad content.
    """
    db = get_db()

    task = await db.get_task(task_id)
    if not task:
        return {"error": f"Task {task_id} not found", "success": False}

    scratchpad = task.metadata.get("scratchpad", "")
    return {
        "success": True,
        "task_id": task_id,
        "scratchpad": scratchpad,
    }


@mcp.tool()
async def update_scratchpad(
    task_id: str,
    content: str,
    append: bool = False,
) -> dict[str, Any]:
    """Update or append to the shared scratchpad for a task.

    Args:
        task_id: The task ID to update the scratchpad for.
        content: The content to write or append.
        append: If True, append to existing scratchpad; otherwise replace.

    Returns:
        Dictionary with the updated scratchpad.
    """
    db = get_db()

    task = await db.get_task(task_id)
    if not task:
        return {"error": f"Task {task_id} not found", "success": False}

    if append:
        existing = task.metadata.get("scratchpad", "")
        task.metadata["scratchpad"] = existing + ("\n\n" if existing else "") + content
    else:
        task.metadata["scratchpad"] = content

    task.updated_at = __import__("datetime").datetime.now(__import__("datetime").UTC)
    await db.update_task(task)

    return {
        "success": True,
        "task_id": task_id,
        "scratchpad": task.metadata["scratchpad"],
    }


@mcp.tool()
async def update_plan_steps(
    task_id: str,
    steps: list[dict[str, str]],
) -> dict[str, Any]:
    """Update the plan steps for a task (validates structure).

    Args:
        task_id: The task ID to update plan steps for.
        steps: List of step dicts, each with 'title' (str) and 'status' (str: 'pending'|'in_progress'|'done').

    Returns:
        Dictionary with the updated plan steps.
    """
    db = get_db()

    task = await db.get_task(task_id)
    if not task:
        return {"error": f"Task {task_id} not found", "success": False}

    # Validate steps structure
    valid_statuses = {"pending", "in_progress", "done"}
    for i, step in enumerate(steps):
        if not isinstance(step, dict):
            return {"error": f"Step {i} must be a dict", "success": False}
        if "title" not in step or not isinstance(step["title"], str):
            return {"error": f"Step {i} missing required 'title' (str)", "success": False}
        if "status" not in step or step["status"] not in valid_statuses:
            return {"error": f"Step {i} missing or invalid 'status' (must be one of {valid_statuses})", "success": False}

    task.metadata["plan_steps"] = steps
    task.updated_at = __import__("datetime").datetime.now(__import__("datetime").UTC)
    await db.update_task(task)

    return {
        "success": True,
        "task_id": task_id,
        "plan_steps": steps,
    }


@mcp.tool()
async def ask_user_question(
    agent_id: str,
    task_id: str,
    question: str,
    options: list[str] | None = None,
    multiple: bool = False,
) -> dict[str, Any]:
    """Ask the human user a structured (multiple-choice) question.

    The question is persisted as a message so the UI renders an interactive
    question card. The user's answer arrives as a normal ``@<agent_id>``
    message that wakes this agent so it can continue.

    Args:
        agent_id: The agent ID asking the question.
        task_id: The task ID this question belongs to.
        question: The question text shown to the user.
        options: Optional list of answer choices (labels).
        multiple: Whether the user may select more than one option.

    Returns:
        Dictionary with the created message details.
    """
    db = get_db()

    task = await db.get_task(task_id)
    if not task:
        return {"error": f"Task {task_id} not found", "success": False}

    if not str(question or "").strip():
        return {"error": "Question text must not be empty", "success": False}

    options = options or []
    questions = [
        {
            "question": question,
            "options": [{"label": str(o)} for o in options],
            "multiple": bool(multiple),
        }
    ]

    message = Message(
        task_id=task_id,
        sender=agent_id,
        recipients=["user"],
        content=question,
        hop_count=task.hop_count,
        metadata={"interactive_question": True, "questions": questions},
    )
    await db.add_message(message)

    return {
        "success": True,
        "message_id": message.id,
        "message": {
            "id": message.id,
            "task_id": message.task_id,
            "sender": message.sender,
            "recipients": message.recipients,
            "content": message.content,
            "hop_count": message.hop_count,
            "created_at": message.created_at.isoformat(),
            "metadata": message.metadata,
        },
    }


@mcp.tool()
async def get_worktree_diff(
    agent_id: str,
    repo_path: str | None = None,
) -> dict[str, Any]:
    """Get the git diff for an agent's worktree.

    Args:
        agent_id: The agent ID whose worktree to diff.
        repo_path: Optional path to the repo root. If omitted, derived from DB path.

    Returns:
        Dictionary with the diff output.
    """
    db = get_db()

    # Derive repo_root from db_path if not provided
    if repo_path is None:
        repo_root = Path(db.db_path).parent.parent
    else:
        repo_root = Path(repo_path)

    try:
        wt_manager = WorktreeManager(repo_root=repo_root)
        diff = await wt_manager.get_diff(agent_id)
        return {
            "success": True,
            "agent_id": agent_id,
            "diff": diff,
        }
    except Exception as e:
        return {"error": str(e), "success": False}


@mcp.tool()
async def run_verify(
    command: str | None = None,
    workdir: str | None = None,
    timeout: float = 60.0,
) -> dict[str, Any]:
    """Run a verification command (tests, linters) with 60s timeout.

    Args:
        command: Command to run. If None, auto-detects (pytest -q, npm test, ruff check .).
        workdir: Working directory. If None, uses repo root derived from DB path.

    Returns:
        Dictionary with pass/fail, exit code, command, and output (capped at 8000 chars).
    """
    db = get_db()

    # Derive workspace root from db_path when DB lives inside a repo (.harness/harness.db)
    db_path_obj = Path(db.db_path).resolve()
    in_repo = (
        db_path_obj.parent.name == ".harness"
        or (db_path_obj.parent.parent / ".git").exists()
    )
    workspace_root: Path | None = db_path_obj.parent.parent.resolve() if in_repo else None

    if workdir is None:
        work_dir = workspace_root if workspace_root is not None else db_path_obj.parent.parent.resolve()
    else:
        work_dir = Path(workdir).resolve()
        if workspace_root is not None and not work_dir.is_relative_to(workspace_root):
            return {
                "success": False,
                "passed": False,
                "exit_code": -1,
                "command": command or "",
                "error": f"workdir '{work_dir}' is outside workspace root '{workspace_root}'",
                "output": f"[ERROR] workdir '{work_dir}' is outside workspace root '{workspace_root}'",
            }

    # Auto-detect command if not provided
    if command is None:
        if (work_dir / "package.json").exists():
            command = "npm test"
        elif (work_dir / "pytest.ini").exists() or (work_dir / "pyproject.toml").exists() or list(work_dir.glob("test_*.py")):
            command = "pytest -q"
        elif (work_dir / "ruff.toml").exists() or (work_dir / "pyproject.toml").exists():
            command = "ruff check ."
        else:
            command = "pytest -q"

    hooks_root = workspace_root if workspace_root is not None else work_dir
    perm = evaluate_tool_permission(
        "Bash",
        command,
        config=load_hooks_config(hooks_root),
    )
    if perm.get("decision") == "deny":
        return {
            "success": False,
            "passed": False,
            "exit_code": -1,
            "command": command,
            "error": f"Command denied by permission rule: {perm.get('matched_rule')}",
            "output": f"[DENIED] Command denied by permission rule: {perm.get('matched_rule')}",
        }

    try:
        proc = await asyncio.create_subprocess_shell(
            command,
            cwd=work_dir,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        try:
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.communicate()
            return {
                "success": False,
                "passed": False,
                "exit_code": -1,
                "command": command,
                "output": "[TIMEOUT] Command exceeded 60 second limit",
            }

        output = stdout.decode("utf-8", errors="replace") if stdout else ""
        if len(output) > 8000:
            output = output[:8000] + "\n... [truncated]"

        return {
            "success": True,
            "passed": proc.returncode == 0,
            "exit_code": proc.returncode,
            "command": command,
            "output": output,
        }
    except Exception as e:
        return {
            "success": False,
            "passed": False,
            "exit_code": -1,
            "command": command,
            "output": f"[ERROR] {e}",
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


@mcp.tool()
async def merge_worktree(
    agent_id: str,
    files: list[str] | None = None,
    repo_path: str | None = None,
) -> dict[str, Any]:
    """Merge an agent's worktree into the base branch.

    Args:
        agent_id: The agent ID whose worktree to merge.
        files: Optional list of specific relative file paths to merge.
               If omitted, merges the entire worktree branch.
        repo_path: Optional path to the repo root. If omitted, derived from DB path.

    Returns:
        Dictionary with merge result (status, merged_files, errors).
    """
    db = get_db()

    # Derive repo_root from db_path if not provided
    if repo_path is None:
        repo_root = Path(db.db_path).parent.parent
    else:
        repo_root = Path(repo_path)

    try:
        wt_manager = WorktreeManager(repo_root=repo_root)

        # Validate agent_id format and check if worktree exists
        wt_manager._validate_agent_id(agent_id)
        worktree_path = wt_manager._get_worktree_path(agent_id)
        if not worktree_path.exists():
            return {
                "success": False,
                "error": f"Worktree not found for agent: {agent_id}",
                "agent_id": agent_id,
            }

        hook_res = await run_lifecycle_hooks(
            "PreMerge",
            repo_root,
            cwd=repo_root,
            context={"agent_id": agent_id, "source": "mcp"},
        )
        if not hook_res.get("passed", True):
            return {
                "success": False,
                "error": "Merge aborted by PreMerge lifecycle hook",
                "hook_results": hook_res.get("results", []),
                "agent_id": agent_id,
            }

        if files:
            # Merge specific files
            result = await wt_manager.merge_files(agent_id, files)
            return {
                "success": True,
                "agent_id": agent_id,
                "merged_files": result.get("merged_files", []),
                "errors": result.get("errors", []),
                "status": result.get("status", "completed"),
            }
        else:
            # Full worktree merge
            branch_name = wt_manager._get_branch_name(agent_id)

            # Get the base branch
            _, base_branch_out, _ = await wt_manager._run_git(["rev-parse", "--abbrev-ref", "HEAD"], check=False)
            base_branch = base_branch_out.strip() or "main"

            # Switch to target branch in main repo
            await wt_manager._run_git(["checkout", base_branch])

            # Merge
            args = ["merge", "--no-ff", "-m", f"Merge {branch_name} into {base_branch}", branch_name]
            _, stdout, stderr = await wt_manager._run_git(args, check=False)

            if "CONFLICT" in stdout or "CONFLICT" in stderr:
                return {
                    "success": False,
                    "error": f"Merge conflict detected:\n{stdout}\n{stderr}",
                    "agent_id": agent_id,
                }

            return {
                "success": True,
                "agent_id": agent_id,
                "output": stdout,
                "status": "merged",
            }

    except Exception as e:
        return {"error": str(e), "success": False}


def write_mcp_config(
    db_path: Path,
    output_path: Path,
    python_executable: str | None = None,
    include_ui_qa: bool | None = None,
) -> Path:
    """Write a standard MCP JSON config file.

    Args:
        db_path: Path to the SQLite database file.
        output_path: Path where the config file should be written.
        python_executable: Python executable to use. Defaults to sys.executable.
        include_ui_qa: Whether to include the ``harness-mesh-ui-qa`` server.
            Defaults to ``os.environ.get("HARNESS_ENABLE_UI_QA_MCP") == "1"``.

    Returns:
        The path to the written config file.
    """
    is_frozen = python_executable is None and getattr(sys, "frozen", False)
    if python_executable is None:
        python_executable = sys.executable

    enable_ui_qa = (
        os.environ.get("HARNESS_ENABLE_UI_QA_MCP") == "1"
        if include_ui_qa is None
        else bool(include_ui_qa)
    )

    # Resolve absolute path for the database
    db_path = db_path.resolve()

    args = (
        ["--mcp", "--db", str(db_path)]
        if is_frozen
        else ["-m", "harness_mesh.core.mcp_server", "--db", str(db_path)]
    )

    mcp_servers: dict[str, Any] = {
        "harness-mesh": {
            "command": python_executable,
            "args": args,
            "env": {},
        },
    }
    if enable_ui_qa:
        # Dedicated UI QA server (Electron CDP audit / screenshots sweep), opt-in only.
        mcp_servers["harness-mesh-ui-qa"] = {
            "command": python_executable,
            "args": ["-m", "harness_mesh.ui_qa_mcp"],
            "env": {},
        }

    config = {"mcpServers": mcp_servers}

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(config, indent=2))

    return output_path


def main(argv: list[str] | None = None) -> None:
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
    args = parser.parse_args(argv)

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