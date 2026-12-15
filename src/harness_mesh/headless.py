"""Headless JSONL IPC for HarnessMesh.

Runs the Orchestrator headlessly, reading newline-delimited JSON commands from stdin
and writing newline-delimited JSON events/responses to stdout.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any

from harness_mesh.core.adapters import (
    AntigravityAdapter,
    ClaudeCodeAdapter,
    CopilotAdapter,
    OpenCodeAdapter,
)
from harness_mesh.core.adapters.mock import MockAdapter
from harness_mesh.core.db import Database, get_database
from harness_mesh.core.models import (
    AgentConfig,
    AgentEvent,
    AgentStatus,
    EventType,
    PermissionProfile,
    TaskCard,
)
from harness_mesh.core.mcp_server import write_mcp_config
from harness_mesh.core.orchestrator import Orchestrator
from harness_mesh.core.skills import discover_skills
from harness_mesh.core.worktree import WorktreeError, WorktreeManager


async def process_ipc_command(
    orchestrator: Orchestrator,
    active_task: TaskCard,
    cmd_obj: dict[str, Any],
) -> dict[str, Any]:
    """Process a single IPC command and return a response dict.

    Args:
        orchestrator: The running Orchestrator instance.
        active_task: The currently active TaskCard.
        cmd_obj: Parsed JSON command object.

    Returns:
        A response dict (never raises; errors are encoded in the response).
    """
    if not isinstance(cmd_obj, dict):
        return {"ok": False, "error": "Invalid command: expected JSON object"}

    cmd = cmd_obj.get("cmd")
    if not isinstance(cmd, str):
        return {"ok": False, "error": "Missing or invalid 'cmd' field"}

    # ping
    if cmd == "ping":
        return {"ok": True, "type": "pong"}

    # state
    if cmd == "state":
        agents_data = []
        for reg in orchestrator.list_agents():
            agents_data.append({
                "id": reg.config.id,
                "name": reg.config.name,
                "role": reg.config.role,
                "status": reg.status.value,
                "permission_profile": reg.config.permission_profile.value,
                "model": reg.config.model,
                "workdir": reg.workdir,
                "current_task_id": reg.current_task_id,
            })
        return {
            "ok": True,
            "type": "state",
            "task": active_task.model_dump(mode="json") if active_task else None,
            "agents": agents_data,
        }

    # send
    if cmd == "send":
        content = cmd_obj.get("content")
        if not isinstance(content, str) or not content.strip():
            return {"ok": False, "error": "Missing or empty 'content' field"}
        try:
            msg = await orchestrator.handle_user_message(active_task.id, content.strip())
            if msg:
                return {"ok": True, "type": "sent", "message_id": msg.id}
            return {"ok": False, "error": "Message dispatch returned None"}
        except Exception as exc:
            return {"ok": False, "error": f"Dispatch failed: {exc}"}

    # perm
    if cmd == "perm":
        agent_id = cmd_obj.get("agent")
        profile_str = cmd_obj.get("profile")
        if not isinstance(agent_id, str) or not isinstance(profile_str, str):
            return {"ok": False, "error": "Missing 'agent' or 'profile' field"}
        profile_map = {
            "read_only": PermissionProfile.READ_ONLY,
            "worktree_write": PermissionProfile.WORKTREE_WRITE,
            "ask_approval": PermissionProfile.ASK_APPROVAL,
            "turbo": PermissionProfile.TURBO,
        }
        if profile_str not in profile_map:
            return {"ok": False, "error": f"Invalid profile: {profile_str}"}
        try:
            await orchestrator.set_agent_permission(agent_id, profile_map[profile_str])
            return {"ok": True, "type": "perm", "agent": agent_id, "profile": profile_str}
        except Exception as exc:
            return {"ok": False, "error": f"Permission update failed: {exc}"}

    # skills
    if cmd == "skills":
        repo_root = Path.cwd()
        if orchestrator._worktree_manager:
            repo_root = orchestrator._worktree_manager.repo_root
        skills = discover_skills(repo_root)
        return {"ok": True, "type": "skills", "skills": skills}

    # diff
    if cmd == "diff":
        agent_id = cmd_obj.get("agent")
        if not isinstance(agent_id, str):
            return {"ok": False, "error": "Missing 'agent' field"}
        if not orchestrator._worktree_manager:
            return {"ok": False, "error": "Worktree manager not available"}
        reg = orchestrator.get_agent(agent_id)
        if not reg:
            return {"ok": False, "error": f"Agent '{agent_id}' not found"}
        if not reg.workdir:
            return {"ok": False, "error": f"Agent '{agent_id}' has no worktree"}
        try:
            diff_text = await orchestrator._worktree_manager.get_diff(agent_id)
            return {"ok": True, "type": "diff", "agent": agent_id, "diff": diff_text}
        except Exception as exc:
            return {"ok": False, "error": f"Diff failed: {exc}"}

    # quit
    if cmd == "quit":
        return {"ok": True, "type": "bye"}

    # Unknown command
    return {"ok": False, "error": f"Unknown command: {cmd}"}


async def _register_demo_agents(orchestrator: Orchestrator) -> None:
    """Register two MockAdapter agents for zero-token demos."""
    coder_cfg = AgentConfig(
        id="coder",
        name="Coder (Mock)",
        role="Implement features cleanly and ask @reviewer for review.",
        permission_profile=PermissionProfile.READ_ONLY,
        model="mock-coder",
    )
    reviewer_cfg = AgentConfig(
        id="reviewer",
        name="Reviewer (Mock)",
        role="Review code changes and reply to @coder with feedback.",
        permission_profile=PermissionProfile.READ_ONLY,
        model="mock-reviewer",
    )
    await orchestrator.register_agent(
        coder_cfg,
        MockAdapter(coder_cfg, response_delay=0.01, enable_file_ops=False),
    )
    await orchestrator.register_agent(
        reviewer_cfg,
        MockAdapter(reviewer_cfg, response_delay=0.01, enable_file_ops=False),
    )


async def _register_live_agents(orchestrator: Orchestrator) -> None:
    """Register official adapters (Antigravity, Copilot, OpenCode, Claude Code)."""
    live_specs: list[tuple[AgentConfig, Any]] = [
        (
            AgentConfig(
                id="antigravity",
                name="Antigravity",
                role="Primary architect and implementation agent.",
                permission_profile=PermissionProfile.READ_ONLY,
                model="antigravity",
            ),
            AntigravityAdapter,
        ),
        (
            AgentConfig(
                id="copilot",
                name="GitHub Copilot",
                role="Code reviewer, test writer, and implementation assistant.",
                permission_profile=PermissionProfile.READ_ONLY,
                model="copilot",
            ),
            CopilotAdapter,
        ),
        (
            AgentConfig(
                id="opencode",
                name="OpenCode",
                role="Multi-model assistant via OpenCode CLI (Nemotron/Qwen/Ollama).",
                permission_profile=PermissionProfile.READ_ONLY,
                model="nvidia-nim/nvidia/nemotron-3-ultra-550b-a55b",
            ),
            OpenCodeAdapter,
        ),
        (
            AgentConfig(
                id="claude",
                name="Claude Code",
                role="Plugin-ready Claude Code agent.",
                permission_profile=PermissionProfile.READ_ONLY,
                model="claude-code",
            ),
            ClaudeCodeAdapter,
        ),
    ]
    for cfg, adapter_cls in live_specs:
        await orchestrator.register_agent(cfg, adapter_cls(cfg))


async def run_headless(
    repo_path: Path,
    demo: bool,
    db_path: Path | None,
) -> None:
    """Main headless event loop.

    Reads JSONL from stdin, processes commands, writes JSONL to stdout.
    """
    db_path = db_path or (repo_path / ".harness" / "harness.db")
    db_path.parent.mkdir(parents=True, exist_ok=True)

    mcp_config_path = db_path.parent / "mcp_config.json"
    write_mcp_config(db_path, mcp_config_path)

    worktree_manager: WorktreeManager | None
    try:
        worktree_manager = WorktreeManager(repo_path)
    except WorktreeError:
        worktree_manager = None

    db = Database(str(db_path))
    await db.init()

    orchestrator = Orchestrator(
        db=db,
        worktree_manager=worktree_manager,
        mcp_config_path=str(mcp_config_path),
    )
    await orchestrator.initialize(str(db_path))

    if demo:
        await _register_demo_agents(orchestrator)
    else:
        await _register_live_agents(orchestrator)

    agent_ids = [reg.config.id for reg in orchestrator.list_agents()]
    active_task = await orchestrator.create_task(
        title="Headless Session",
        description=f"Workspace: {repo_path}",
        assigned_agents=agent_ids,
        max_hops=6,
    )

    # Subscribe to events and stream them as JSONL
    async def event_streamer(event: AgentEvent) -> None:
        out = {
            "type": "event",
            "event": event.model_dump(mode="json"),
        }
        sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
        sys.stdout.flush()

    orchestrator.subscribe(event_streamer)

    # Main stdin loop
    reader = asyncio.StreamReader()
    protocol = asyncio.StreamReaderProtocol(reader)
    await asyncio.get_event_loop().connect_read_pipe(lambda: protocol, sys.stdin)

    try:
        while True:
            line = await reader.readline()
            if not line:
                break  # EOF

            line = line.decode("utf-8").strip()
            if not line:
                continue

            try:
                cmd_obj = json.loads(line)
            except json.JSONDecodeError as exc:
                err_resp = {"ok": False, "error": f"Invalid JSON: {exc}"}
                sys.stdout.write(json.dumps(err_resp, ensure_ascii=False) + "\n")
                sys.stdout.flush()
                continue

            if cmd_obj.get("cmd") == "quit":
                resp = await process_ipc_command(orchestrator, active_task, cmd_obj)
                sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
                sys.stdout.flush()
                break

            resp = await process_ipc_command(orchestrator, active_task, cmd_obj)
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()

            # Refresh active_task in case it was updated
            refreshed = await orchestrator.get_task(active_task.id)
            if refreshed:
                active_task = refreshed

    finally:
        orchestrator.unsubscribe(event_streamer)
        await orchestrator.shutdown()


def main(argv: list[str] | None = None) -> int:
    """Entry point for `harness-headless` console script."""
    parser = argparse.ArgumentParser(
        prog="harness-headless",
        description="HarnessMesh Headless JSONL IPC — runs Orchestrator headlessly over stdin/stdout.",
    )
    parser.add_argument(
        "--repo",
        type=Path,
        default=Path.cwd(),
        help="Path to the target Git repository (defaults to current directory).",
    )
    parser.add_argument(
        "--demo",
        action="store_true",
        help="Start in zero-token demo mode with 2 MockAdapter agents (coder & reviewer).",
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=None,
        help="Custom database path (defaults to repo/.harness/harness.db).",
    )
    args = parser.parse_args(argv)

    try:
        asyncio.run(run_headless(args.repo.resolve(), args.demo, args.db))
        return 0
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        sys.stderr.write(f"Fatal error: {exc}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())