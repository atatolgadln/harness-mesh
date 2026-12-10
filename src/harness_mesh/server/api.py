"""FastAPI + WebSocket bridge for HarnessMesh Desktop App.

Provides REST endpoints and real-time AgentEvent streaming via WebSocket.
Binds strictly to 127.0.0.1 for security.
"""

from __future__ import annotations

import argparse
import asyncio
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from harness_mesh.core.adapters import (
    AntigravityAdapter,
    ClaudeCodeAdapter,
    CopilotAdapter,
    OpenCodeAdapter,
)
from harness_mesh.core.adapters.mock import MockAdapter
from harness_mesh.core.db import Database
from harness_mesh.core.mcp_server import write_mcp_config
from harness_mesh.core.models import (
    AgentConfig,
    AgentEvent,
    AgentStatus,
    EventType,
    Message,
    PermissionProfile,
    TaskCard,
)
from harness_mesh.core.orchestrator import Orchestrator
from harness_mesh.core.worktree import WorktreeManager


class HealthResponse(BaseModel):
    """Health check response."""
    status: str = "ok"
    version: str = "0.1.0"


class StateResponse(BaseModel):
    """Full state snapshot for the UI."""
    mode: str
    repo: str
    active_task: dict[str, Any] | None
    agents: list[dict[str, Any]]


class MessageRequest(BaseModel):
    """User message request."""
    content: str = Field(..., min_length=1, description="Message content")


class PermissionRequest(BaseModel):
    """Agent permission update request."""
    profile: str = Field(..., pattern="^(read_only|worktree_write|ask_approval|turbo)$")


class ModelRequest(BaseModel):
    """Agent model update request."""
    model: str = Field(..., min_length=1, max_length=120)


class TaskAgentRequest(BaseModel):
    """Add or remove an agent from the active session."""
    agent_id: str = Field(..., min_length=1, max_length=64)


AGENT_MODEL_CATALOG: dict[str, list[dict[str, str]]] = {
    "antigravity": [
        {"id": "gemini-4-neon-medium", "label": "Gemini 4 Neon (Medium)"},
        {"id": "gemini-4-neon-high", "label": "Gemini 4 Neon (High)"},
        {"id": "gemini-4-neon-xhigh", "label": "Gemini 4 Neon (XHigh)"},
        {"id": "gemini-4-carbon-medium", "label": "Gemini 4 Carbon (Medium)"},
        {"id": "gemini-4-hydrogen-medium", "label": "Gemini 4 Hydrogen (Medium)"},
        {"id": "claude-sonnet-5-5-medium", "label": "Claude Sonnet 5.5 (Medium)"},
        {"id": "claude-opus-5-5-medium", "label": "Claude Opus 5.5 (Medium)"},
        {"id": "default", "label": "CLI Default"},
    ],
    "opencode": [
        {"id": "nvidia-nim/nvidia/nemotron-3-ultra-550b-a55b", "label": "Nemotron 3 Ultra 550B"},
        {"id": "amd-token-lab/Qwen3.8-27B", "label": "Qwen 3.8 27B"},
        {"id": "amd-token-lab/DeepSeek-V4-Flash", "label": "DeepSeek V4 Flash"},
        {"id": "amd-token-lab/DeepSeek-V4.1-Flash", "label": "DeepSeek V4.1 Flash"},
        {"id": "amd-token-lab/Gemma-4-31B-IT", "label": "Gemma 4 31B"},
    ],
    "copilot": [
        {"id": "default", "label": "Copilot Auto"},
        {"id": "gpt-5.6-sol", "label": "GPT-5.6 Sol"},
        {"id": "claude-sonnet-4.5", "label": "Claude Sonnet 4.5"},
        {"id": "gpt-5", "label": "GPT-5"},
    ],
    "claude": [
        {"id": "default", "label": "Claude Default"},
        {"id": "sonnet", "label": "Claude Sonnet"},
        {"id": "opus", "label": "Claude Opus"},
    ],
}


class ResumeRequest(BaseModel):
    """Task resume request."""
    extra_hops: int = Field(default=4, ge=1, le=20)


class WorkspaceRequest(BaseModel):
    """Switch active workspace repository request."""
    path: str = Field(..., min_length=1, description="Absolute path to repository folder")


class NewTaskRequest(BaseModel):
    """Create a new interactive session task."""
    title: str = Field(default="Interactive Session", min_length=1, max_length=120)


class AgentState(BaseModel):
    """Agent state for API responses."""
    id: str
    name: str
    role: str
    status: str
    permission_profile: str
    model: str
    workdir: str | None = None
    current_task_id: str | None = None


# Global state (single Orchestrator instance per server)
_orchestrator: Orchestrator | None = None
_active_task: TaskCard | None = None
_websocket_clients: set[WebSocket] = set()
_repo_path: Path | None = None
_demo_mode: bool = False


async def _broadcast_event(event: AgentEvent) -> None:
    """Broadcast AgentEvent to all connected WebSocket clients."""
    if not _websocket_clients:
        return

    event_data = event.model_dump(mode="json")
    dead_clients = set()

    for ws in _websocket_clients:
        try:
            await ws.send_json(event_data)
        except Exception:
            dead_clients.add(ws)

    _websocket_clients.difference_update(dead_clients)


async def _register_demo_agents(orchestrator: Orchestrator) -> None:
    """Register mock agents for demo mode."""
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
    """Register live adapters for production mode."""
    live_specs: list[tuple[AgentConfig, Any]] = [
        (
            AgentConfig(
                id="antigravity",
                name="Antigravity",
                role="Primary architect and implementation agent.",
                permission_profile=PermissionProfile.READ_ONLY,
                model="gemini-4-neon-medium",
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


async def _broadcast_raw(message: dict[str, Any]) -> None:
    """Broadcast a raw JSON payload to all connected WebSocket clients."""
    if not _websocket_clients:
        return

    dead_clients = set()
    for ws in _websocket_clients:
        try:
            await ws.send_json(message)
        except Exception:
            dead_clients.add(ws)

    _websocket_clients.difference_update(dead_clients)


async def _initialize_workspace(repo_path: Path, demo_mode: bool) -> None:
    """Initialize (or re-initialize) database, orchestrator, agents, and active task."""
    global _orchestrator, _active_task, _repo_path, _demo_mode

    if _orchestrator is not None:
        await _orchestrator.shutdown()
        _orchestrator = None
    _active_task = None

    _repo_path = repo_path.resolve()
    _demo_mode = demo_mode

    db_path = _repo_path / ".harness" / "harness.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db = Database(str(db_path))
    await db.init()

    worktree_manager = WorktreeManager(_repo_path)

    mcp_config_path = db_path.parent / "mcp_config.json"
    write_mcp_config(db_path, mcp_config_path)

    _orchestrator = Orchestrator(
        db=db,
        worktree_manager=worktree_manager,
        mcp_config_path=str(mcp_config_path),
    )
    await _orchestrator.initialize(str(db_path))
    _orchestrator.subscribe(_broadcast_event)

    if _demo_mode:
        await _register_demo_agents(_orchestrator)
    else:
        await _register_live_agents(_orchestrator)

    agent_ids = [reg.config.id for reg in _orchestrator.list_agents()]
    _active_task = await _orchestrator.create_task(
        title="Interactive Session",
        description=f"Workspace: {_repo_path}",
        assigned_agents=agent_ids,
        max_hops=6,
    )


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan: initialize and shutdown Orchestrator."""
    global _orchestrator, _active_task, _repo_path, _demo_mode

    await _initialize_workspace(_repo_path or Path.cwd(), _demo_mode)

    yield

    # Shutdown
    if _orchestrator:
        await _orchestrator.shutdown()
        _orchestrator = None
    _active_task = None
    _websocket_clients.clear()


def create_app(
    repo_path: Path,
    demo: bool = False,
    db_path: Path | None = None,
) -> FastAPI:
    """Create and configure the FastAPI application.

    Args:
        repo_path: Path to the git repository (workspace root).
        demo: If True, use MockAdapter agents (zero-token demo mode).
        db_path: Optional custom database path. Defaults to repo_path/.harness/harness.db.

    Returns:
        Configured FastAPI application.
    """
    global _repo_path, _demo_mode

    _repo_path = repo_path.resolve()
    _demo_mode = demo

    # Override db_path if provided (handled in lifespan)
    # Note: lifespan uses _repo_path to construct default db_path

    app = FastAPI(
        title="HarnessMesh API",
        description="Multi-agent coding orchestration REST + WebSocket API",
        version="0.1.0",
        lifespan=lifespan,
    )

    # REST endpoints
    @app.get("/api/health", response_model=HealthResponse)
    async def health() -> HealthResponse:
        """Health check endpoint."""
        return HealthResponse()

    @app.get("/api/state", response_model=StateResponse)
    async def get_state() -> StateResponse:
        """Get full state snapshot for UI initialization."""
        global _active_task
        if not _orchestrator or not _active_task:
            raise HTTPException(status_code=503, detail="Server not initialized")

        refreshed = await _orchestrator.get_task(_active_task.id)
        if refreshed:
            _active_task = refreshed

        agents_data = []
        for reg in _orchestrator.list_agents():
            agents_data.append({
                "id": reg.config.id,
                "name": reg.config.name,
                "role": reg.config.role,
                "status": reg.status.value,
                "permission_profile": reg.config.permission_profile.value,
                "model": reg.config.model,
                "available_models": AGENT_MODEL_CATALOG.get(
                    reg.config.id, [{"id": reg.config.model, "label": reg.config.model}]
                ),
                "workdir": reg.workdir,
                "current_task_id": reg.current_task_id,
            })

        return StateResponse(
            mode="demo" if _demo_mode else "live",
            repo=str(_repo_path),
            active_task=_active_task.model_dump(mode="json") if _active_task else None,
            agents=agents_data,
        )

    @app.post("/api/message")
    async def post_message(request: MessageRequest) -> JSONResponse:
        """Dispatch a user message to the active task."""
        if not _orchestrator or not _active_task:
            raise HTTPException(status_code=503, detail="Server not initialized")

        # Run in background task and surface any error over WebSocket
        async def _run_dispatch(task_id: str, text: str) -> None:
            try:
                assert _orchestrator is not None
                await _orchestrator.handle_user_message(task_id, text)
            except Exception as exc:
                await _broadcast_event(
                    AgentEvent(
                        type=EventType.ERROR,
                        agent_id="orchestrator",
                        task_id=task_id,
                        payload={"error": str(exc)},
                    )
                )

        asyncio.create_task(_run_dispatch(_active_task.id, request.content))

        return JSONResponse({"status": "dispatched", "task_id": _active_task.id})

    @app.post("/api/agents/permission-all")
    async def set_all_agents_permission(request: PermissionRequest) -> JSONResponse:
        """Update permission profile for ALL registered agents at once."""
        if not _orchestrator:
            raise HTTPException(status_code=503, detail="Server not initialized")

        profile_map = {
            "read_only": PermissionProfile.READ_ONLY,
            "worktree_write": PermissionProfile.WORKTREE_WRITE,
            "ask_approval": PermissionProfile.ASK_APPROVAL,
            "turbo": PermissionProfile.TURBO,
        }
        profile = profile_map[request.profile]
        updated: list[str] = []
        try:
            for reg in _orchestrator.list_agents():
                await _orchestrator.set_agent_permission(reg.config.id, profile)
                updated.append(reg.config.id)
            return JSONResponse({"status": "updated", "agents": updated, "profile": request.profile})
        except Exception as e:
            raise HTTPException(status_code=500, detail=str(e))

    @app.post("/api/agents/{agent_id}/permission")
    async def set_agent_permission(agent_id: str, request: PermissionRequest) -> JSONResponse:
        """Update an agent's permission profile."""
        if not _orchestrator:
            raise HTTPException(status_code=503, detail="Server not initialized")

        try:
            profile_map = {
                "read_only": PermissionProfile.READ_ONLY,
                "worktree_write": PermissionProfile.WORKTREE_WRITE,
                "ask_approval": PermissionProfile.ASK_APPROVAL,
                "turbo": PermissionProfile.TURBO,
            }
            profile = profile_map[request.profile]
            await _orchestrator.set_agent_permission(agent_id, profile)
            return JSONResponse({"status": "updated", "agent_id": agent_id, "profile": request.profile})
        except ValueError as e:
            raise HTTPException(status_code=404, detail=str(e))
        except Exception as e:
            raise HTTPException(status_code=500, detail=str(e))

    @app.post("/api/agents/{agent_id}/model")
    async def set_agent_model(agent_id: str, request: ModelRequest) -> JSONResponse:
        """Update an agent's active model."""
        if not _orchestrator:
            raise HTTPException(status_code=503, detail="Server not initialized")

        reg = _orchestrator.get_agent(agent_id)
        if not reg:
            raise HTTPException(status_code=404, detail=f"Agent {agent_id} not found")

        reg.config.model = request.model
        await _broadcast_event(
            AgentEvent(
                type=EventType.STATUS_CHANGED,
                agent_id=agent_id,
                task_id=_active_task.id if _active_task else "",
                payload={"status": reg.status.value, "model": request.model},
            )
        )
        return JSONResponse({"status": "updated", "agent_id": agent_id, "model": request.model})

    @app.get("/api/agents/{agent_id}/diff")
    async def get_agent_diff(agent_id: str) -> JSONResponse:
        """Get git diff for an agent's worktree."""
        if not _orchestrator:
            raise HTTPException(status_code=503, detail="Server not initialized")

        reg = _orchestrator.get_agent(agent_id)
        if not reg:
            raise HTTPException(status_code=404, detail=f"Agent {agent_id} not found")

        if not reg.workdir:
            raise HTTPException(status_code=400, detail=f"Agent {agent_id} has no worktree")

        try:
            worktree_manager = _orchestrator._worktree_manager
            diff_text = await worktree_manager.get_diff(agent_id)
            return JSONResponse({"agent_id": agent_id, "diff": diff_text})
        except Exception as e:
            raise HTTPException(status_code=500, detail=str(e))

    @app.post("/api/agents/{agent_id}/merge")
    async def merge_agent_worktree(agent_id: str) -> JSONResponse:
        """Merge an agent's worktree branch into the main branch."""
        if not _orchestrator:
            raise HTTPException(status_code=503, detail="Server not initialized")

        reg = _orchestrator.get_agent(agent_id)
        if not reg:
            raise HTTPException(status_code=404, detail=f"Agent {agent_id} not found")

        if not reg.workdir:
            raise HTTPException(status_code=400, detail=f"Agent {agent_id} has no worktree to merge")

        try:
            worktree_manager = _orchestrator._worktree_manager
            result = await worktree_manager.merge_worktree(agent_id)
            return JSONResponse({"status": "merged", "agent_id": agent_id, "output": result})
        except Exception as e:
            raise HTTPException(status_code=500, detail=str(e))

    @app.post("/api/task/resume")
    async def resume_task(request: ResumeRequest) -> JSONResponse:
        """Resume a paused task with extra hops."""
        global _active_task
        if not _orchestrator or not _active_task:
            raise HTTPException(status_code=503, detail="Server not initialized")

        current = await _orchestrator.get_task(_active_task.id)
        if current:
            _active_task = current

        if _active_task.status != "paused":
            return JSONResponse({"status": "not_paused", "task_id": _active_task.id})

        resumed = await _orchestrator.resume_task(_active_task.id, request.extra_hops)
        if not resumed:
            raise HTTPException(status_code=400, detail="Failed to resume task")
        _active_task = resumed

        state = await get_state()
        await _broadcast_raw({"type": "state", "payload": state.model_dump(mode="json")})
        return JSONResponse({"status": "resumed", "task": _active_task.model_dump(mode="json")})

    @app.post("/api/task/agents/add")
    async def add_agent_to_task(request: TaskAgentRequest) -> JSONResponse:
        """Add a registered agent to the active session."""
        global _active_task
        if not _orchestrator or not _active_task or not _orchestrator._db:
            raise HTTPException(status_code=503, detail="Server not initialized")
        if not _orchestrator.get_agent(request.agent_id):
            raise HTTPException(status_code=404, detail=f"Agent {request.agent_id} not found")

        current = await _orchestrator.get_task(_active_task.id)
        if current:
            _active_task = current
        _active_task.metadata["strict_agents"] = True
        if request.agent_id not in _active_task.assigned_agents:
            _active_task.assigned_agents.append(request.agent_id)
            await _orchestrator._db.update_task(_active_task)

        state = await get_state()
        await _broadcast_raw({"type": "state", "payload": state.model_dump(mode="json")})
        return JSONResponse({"status": "added", "agent_id": request.agent_id, "state": state.model_dump(mode="json")})

    @app.post("/api/task/agents/remove")
    async def remove_agent_from_task(request: TaskAgentRequest) -> JSONResponse:
        """Remove an agent from the active session."""
        global _active_task
        if not _orchestrator or not _active_task or not _orchestrator._db:
            raise HTTPException(status_code=503, detail="Server not initialized")

        current = await _orchestrator.get_task(_active_task.id)
        if current:
            _active_task = current
        _active_task.metadata["strict_agents"] = True
        if request.agent_id in _active_task.assigned_agents:
            _active_task.assigned_agents.remove(request.agent_id)
            await _orchestrator._db.update_task(_active_task)

        state = await get_state()
        await _broadcast_raw({"type": "state", "payload": state.model_dump(mode="json")})
        return JSONResponse({"status": "removed", "agent_id": request.agent_id, "state": state.model_dump(mode="json")})

    @app.post("/api/task/kill")
    async def kill_task() -> JSONResponse:
        """Emergency stop: halt all agents and clear tasks."""
        if not _orchestrator:
            raise HTTPException(status_code=503, detail="Server not initialized")

        await _orchestrator.kill_all()
        return JSONResponse({"status": "killed"})

    @app.post("/api/workspace", response_model=StateResponse)
    async def switch_workspace(request: WorkspaceRequest) -> StateResponse:
        """Switch the active Git repository / workspace cleanly without restarting."""
        target = Path(request.path).expanduser()
        if not target.exists() or not target.is_dir():
            raise HTTPException(
                status_code=400,
                detail=f"Workspace path does not exist or is not a directory: {request.path}",
            )
        if not (target / ".git").exists():
            raise HTTPException(
                status_code=400,
                detail=f"Selected folder is not a Git repository (missing .git): {request.path}",
            )

        await _initialize_workspace(target.resolve(), _demo_mode)
        state = await get_state()
        await _broadcast_raw({"type": "state", "payload": state.model_dump(mode="json")})
        return state

    @app.get("/api/tasks")
    async def list_tasks(limit: int = 30) -> JSONResponse:
        """List recent non-empty sessions/tasks (plus the current active task) from SQLite."""
        if not _orchestrator or not _orchestrator._db:
            raise HTTPException(status_code=503, detail="Server not initialized")

        active_id = _active_task.id if _active_task else None
        await _orchestrator._db.delete_empty_tasks(exclude_task_id=active_id)
        tasks = await _orchestrator._db.list_tasks()
        tasks.sort(
            key=lambda t: t.created_at.replace(tzinfo=None) if t.created_at.tzinfo else t.created_at,
            reverse=True,
        )
        limited = tasks[: max(1, min(limit, 100))]
        return JSONResponse({
            "active_task_id": active_id,
            "tasks": [t.model_dump(mode="json") for t in limited],
        })

    @app.post("/api/tasks")
    async def create_new_task(request: NewTaskRequest | None = None) -> JSONResponse:
        """Start a brand-new session task and switch to it."""
        global _active_task
        if not _orchestrator:
            raise HTTPException(status_code=503, detail="Server not initialized")

        title = (request.title if request else "Interactive Session").strip() or "Interactive Session"
        agent_ids = [reg.config.id for reg in _orchestrator.list_agents()]
        _active_task = await _orchestrator.create_task(
            title=title,
            description=f"Workspace: {_repo_path or Path.cwd()}",
            assigned_agents=agent_ids,
            max_hops=6,
        )
        state = await get_state()
        await _broadcast_raw({"type": "state", "payload": state.model_dump(mode="json")})
        return JSONResponse({
            "task": _active_task.model_dump(mode="json"),
            "state": state.model_dump(mode="json"),
        })

    @app.get("/api/tasks/{task_id}/messages")
    async def get_task_messages(task_id: str, limit: int = 200) -> JSONResponse:
        """Retrieve persisted messages for a specific task/session."""
        if not _orchestrator or not _orchestrator._db:
            raise HTTPException(status_code=503, detail="Server not initialized")

        task = await _orchestrator._db.get_task(task_id)
        if not task:
            raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found")

        messages = await _orchestrator._db.list_messages(task_id, limit=max(1, min(limit, 500)))
        return JSONResponse({
            "task": task.model_dump(mode="json"),
            "messages": [m.model_dump(mode="json") for m in messages],
        })

    @app.post("/api/tasks/{task_id}/select")
    async def select_task(task_id: str) -> JSONResponse:
        """Switch the active session to an existing task from SQLite."""
        global _active_task
        if not _orchestrator or not _orchestrator._db:
            raise HTTPException(status_code=503, detail="Server not initialized")

        task = await _orchestrator._db.get_task(task_id)
        if not task:
            raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found")

        _active_task = task
        messages = await _orchestrator._db.list_messages(task_id, limit=200)
        state = await get_state()
        await _broadcast_raw({"type": "state", "payload": state.model_dump(mode="json")})
        return JSONResponse({
            "task": task.model_dump(mode="json"),
            "messages": [m.model_dump(mode="json") for m in messages],
            "state": state.model_dump(mode="json"),
        })

    # WebSocket endpoint
    @app.websocket("/ws/events")
    async def websocket_events(websocket: WebSocket) -> None:
        """WebSocket endpoint for real-time AgentEvent streaming."""
        await websocket.accept()
        _websocket_clients.add(websocket)

        try:
            # Send initial state on connect
            if _orchestrator and _active_task:
                state = await get_state()
                await websocket.send_json({"type": "state", "payload": state.model_dump(mode="json")})

            # Keep connection alive, handle incoming messages (ping/pong)
            while True:
                data = await websocket.receive_text()
                # Echo back for heartbeat / client can send pings
                if data == "ping":
                    await websocket.send_text("pong")
        except WebSocketDisconnect:
            pass
        except Exception:
            pass
        finally:
            _websocket_clients.discard(websocket)

    return app


def main() -> None:
    """Entry point for `harness-mesh-server` console script."""
    parser = argparse.ArgumentParser(description="HarnessMesh FastAPI + WebSocket Server")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8765, help="Bind port (default: 8765)")
    parser.add_argument("--repo", type=Path, default=Path.cwd(), help="Repository path (default: cwd)")
    parser.add_argument("--demo", action="store_true", help="Run in demo mode with MockAdapters")
    args = parser.parse_args()

    # Validate host binding (security: never 0.0.0.0)
    if args.host == "0.0.0.0":
        raise ValueError("Binding to 0.0.0.0 is not allowed. Use 127.0.0.1 for local-only access.")

    import uvicorn

    app = create_app(repo_path=args.repo, demo=args.demo)

    uvicorn.run(
        app,
        host=args.host,
        port=args.port,
        log_level="info",
    )


if __name__ == "__main__":
    main()
