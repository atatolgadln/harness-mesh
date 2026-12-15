"""Lifecycle hooks and permissions router (GET /api/hooks, PUT /api/hooks, POST /api/hooks/always-allow)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from harness_mesh.core.hooks import (
    load_hooks_config,
    save_hooks_config,
    evaluate_tool_permission,
    PERMISSION_KINDS,
)

router = APIRouter(prefix="/api", tags=["hooks"])


class HooksConfigResponse(BaseModel):
    """Current lifecycle hooks + permissions config (.harness/hooks.json)."""
    hooks: dict[str, list[dict[str, str]]]
    permissions: dict[str, list[str]]


class HooksConfigRequest(BaseModel):
    """Raw hooks config payload for PUT /api/hooks."""
    hooks: dict[str, list[Any]] | None = None
    permissions: dict[str, list[str]] | None = None


class AlwaysAllowRequest(BaseModel):
    """Request for POST /api/hooks/always-allow."""
    tool: str = Field(..., min_length=1, max_length=120)
    path_pattern: str | None = Field(default=None, max_length=500)


class AlwaysAllowResponse(BaseModel):
    """Response for POST /api/hooks/always-allow."""
    status: str
    rule_added: str
    config: HooksConfigResponse


from fastapi import Request

async def get_repo_root(request: Request) -> Path:
    """Get the repository root from app state."""
    repo_path = getattr(request.app.state, "repo_path", None)
    if repo_path is None:
        raise HTTPException(status_code=503, detail="Server not initialized")
    return repo_path


@router.get("/hooks", response_model=HooksConfigResponse)
async def get_hooks_config(request: Request) -> HooksConfigResponse:
    """Return the current lifecycle hooks + permissions config (.harness/hooks.json)."""
    repo_root = await get_repo_root(request)
    return HooksConfigResponse(**load_hooks_config(repo_root))


@router.put("/hooks", response_model=HooksConfigResponse)
async def put_hooks_config(request: Request, body: HooksConfigRequest) -> HooksConfigResponse:
    """Validate and persist lifecycle hooks + permissions config to .harness/hooks.json."""
    repo_root = await get_repo_root(request)

    current = load_hooks_config(repo_root)
    merged: dict[str, Any] = {
        "hooks": {**current["hooks"], **(body.hooks or {})},
        "permissions": {**current["permissions"], **(body.permissions or {})},
    }
    try:
        save_hooks_config(repo_root, merged)
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"Failed to save hooks config: {exc}")
    return HooksConfigResponse(**load_hooks_config(repo_root))


@router.post("/hooks/always-allow", response_model=AlwaysAllowResponse)
async def add_always_allow_rule(request: Request, body: AlwaysAllowRequest) -> AlwaysAllowResponse:
    """Append a safe allow rule to .harness/hooks.json and reload hook engine.

    Accepts {'tool': str, 'path_pattern': str | None}.
    Creates a rule like 'Tool(*)' or 'Tool(path_pattern)' in the allow list.
    """
    repo_root = await get_repo_root(request)

    # Validate tool name
    tool = body.tool.strip()
    if not tool:
        raise HTTPException(status_code=400, detail="Tool name cannot be empty")

    # Build the rule string
    if body.path_pattern and body.path_pattern.strip():
        pattern = body.path_pattern.strip()
        rule = f"{tool}({pattern})"
    else:
        rule = f"{tool}(*)"

    # Load current config
    current = load_hooks_config(repo_root)

    # Add to allow list if not already present
    allow_rules = current["permissions"].get("allow", [])
    rule_exists = rule in allow_rules
    if not rule_exists:
        allow_rules.append(rule)
        current["permissions"]["allow"] = allow_rules
        save_hooks_config(repo_root, current)

    # Return updated config
    updated_config = load_hooks_config(repo_root)
    return AlwaysAllowResponse(
        status="added" if not rule_exists else "already_exists",
        rule_added=rule,
        config=HooksConfigResponse(**updated_config),
    )