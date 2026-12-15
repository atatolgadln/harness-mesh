"""PTY Terminal Router for HarnessMesh.

Exposes REST and WebSocket endpoints for interactive terminal sessions.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, Field

from harness_mesh.core.pty_manager import PTYManager, PTYSession

router = APIRouter(prefix="/api/pty", tags=["pty"])


class CreateSessionRequest(BaseModel):
    """Request for POST /api/pty/sessions."""

    cols: int = Field(default=120, ge=10, le=500)
    rows: int = Field(default=30, ge=5, le=200)
    cwd: str | None = Field(default=None, max_length=500)


class CreateSessionResponse(BaseModel):
    """Response for POST /api/pty/sessions."""

    session_id: str
    backend: str
    cwd: str


class SessionListResponse(BaseModel):
    """Response for GET /api/pty/sessions."""

    sessions: list[dict[str, Any]]


# Global PTY manager instance (set during app initialization)
_pty_manager: PTYManager | None = None


def get_pty_manager(request: Request) -> PTYManager:
    """Get the PTY manager from app state."""
    global _pty_manager
    if _pty_manager is None:
        repo_path = getattr(request.app.state, "repo_path", None)
        if repo_path is None:
            raise HTTPException(status_code=503, detail="Server not initialized")
        _pty_manager = PTYManager(repo_path)
    return _pty_manager


def set_pty_manager(manager: PTYManager) -> None:
    """Set the global PTY manager (called during app initialization)."""
    global _pty_manager
    _pty_manager = manager


@router.post("/sessions", response_model=CreateSessionResponse)
async def create_session(request: Request, body: CreateSessionRequest) -> CreateSessionResponse:
    """Create a new PTY terminal session.

    Returns session_id, backend, and cwd for the created session.
    """
    manager = get_pty_manager(request)
    session = await manager.create_session(
        cols=body.cols,
        rows=body.rows,
        cwd=body.cwd,
    )
    return CreateSessionResponse(
        session_id=session.session_id,
        backend=session.backend,
        cwd=session.cwd,
    )


@router.get("/sessions", response_model=SessionListResponse)
async def list_sessions(request: Request) -> SessionListResponse:
    """List all active PTY sessions."""
    manager = get_pty_manager(request)
    return SessionListResponse(sessions=manager.list_sessions())


@router.delete("/sessions/{session_id}")
async def delete_session(request: Request, session_id: str) -> dict[str, str]:
    """Close and remove a PTY session."""
    manager = get_pty_manager(request)
    success = await manager.close_session(session_id)
    if not success:
        raise HTTPException(status_code=404, detail="Session not found")
    return {"status": "closed", "session_id": session_id}


@router.websocket("/ws/{session_id}")
async def pty_websocket(websocket: WebSocket, session_id: str) -> None:
    """WebSocket endpoint for interactive PTY session.

    Client messages (JSON):
    - {"type": "input", "data": "..."} - Send input to terminal
    - {"type": "resize", "cols": 120, "rows": 30} - Resize terminal

    Server messages (JSON):
    - {"type": "output", "data": "..."} - Terminal output
    - {"type": "exit", "code": 0} - Process exited
    - {"type": "error", "message": "..."} - Error occurred
    """
    from harness_mesh.server.api import is_allowed_ws_origin, is_valid_ws_token

    if not is_allowed_ws_origin(websocket.headers.get("origin")) or not is_valid_ws_token(websocket):
        await websocket.close(code=1008)
        return

    await websocket.accept()

    # Get PTY manager from app state
    manager = getattr(websocket.app.state, "pty_manager", None)
    if manager is None:
        repo_path = getattr(websocket.app.state, "repo_path", None)
        if repo_path is None:
            await websocket.send_json({"type": "error", "message": "Server not initialized"})
            await websocket.close(code=1011)
            return
        manager = PTYManager(repo_path)
        websocket.app.state.pty_manager = manager

    session = manager.get_session(session_id)
    if not session:
        await websocket.send_json({"type": "error", "message": "Session not found"})
        await websocket.close(code=4004)
        return

    # Background task to read PTY output and forward to WebSocket
    async def forward_output() -> None:
        try:
            while not session.is_closed():
                output = await manager.read_output(session_id)
                if output is None:
                    break
                if output:
                    try:
                        await websocket.send_json({
                            "type": "output",
                            "data": output.decode("utf-8", errors="replace"),
                        })
                    except (WebSocketDisconnect, RuntimeError):
                        break
                await asyncio.sleep(0.01)  # Small yield
        except Exception:
            pass
        finally:
            # Check if process exited
            exit_code = await manager.wait_exit(session_id)
            if exit_code is not None:
                try:
                    await websocket.send_json({"type": "exit", "code": exit_code})
                except (WebSocketDisconnect, RuntimeError):
                    pass

    forward_task = asyncio.create_task(forward_output())

    try:
        while True:
            try:
                message = await websocket.receive_json()
            except WebSocketDisconnect:
                break
            except json.JSONDecodeError:
                await websocket.send_json({"type": "error", "message": "Invalid JSON"})
                continue

            msg_type = message.get("type")
            if msg_type == "input":
                data = message.get("data", "")
                if isinstance(data, str):
                    await manager.write_input(session_id, data)
            elif msg_type == "resize":
                cols = message.get("cols")
                rows = message.get("rows")
                if isinstance(cols, int) and isinstance(rows, int):
                    await manager.resize(session_id, cols, rows)
            elif msg_type == "ping":
                await websocket.send_json({"type": "pong"})
            else:
                await websocket.send_json({"type": "error", "message": f"Unknown message type: {msg_type}"})

    except WebSocketDisconnect:
        pass
    except Exception as e:
        try:
            await websocket.send_json({"type": "error", "message": str(e)})
        except (WebSocketDisconnect, RuntimeError):
            pass
    finally:
        forward_task.cancel()
        try:
            await forward_task
        except asyncio.CancelledError:
            pass
        # Note: We don't auto-close the session on WebSocket disconnect
        # The session persists until explicitly deleted via DELETE /api/pty/sessions/{id}