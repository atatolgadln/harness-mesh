"""FastAPI + WebSocket bridge for HarnessMesh Desktop App.

Provides REST endpoints and real-time AgentEvent streaming via WebSocket.
Binds strictly to 127.0.0.1 for security.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import hmac
import ipaddress
import json
import os
import re
import subprocess
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from harness_mesh.core.adapters import (
    AntigravityAdapter,
    ClaudeCodeAdapter,
    CopilotAdapter,
    OpenCodeAdapter,
)
from harness_mesh.core.adapters.mock import MockAdapter
from harness_mesh.core.db import Database
from harness_mesh.core.hooks import (
    evaluate_tool_permission,
    load_hooks_config,
    run_lifecycle_hooks,
    save_hooks_config,
)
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
from harness_mesh.core.security_scan import high_severity_findings, scan_text_for_secrets
from harness_mesh.core.session_index import (
    DEFAULT_TITLE_PLACEHOLDERS,
    generate_auto_title,
    get_grouped_sessions,
    remove_task_from_index,
    sync_project_tasks,
)
from harness_mesh.core.skills import discover_skills
from harness_mesh.core.worktree import WorktreeError, WorktreeManager
from harness_mesh.core.budget import (
    compute_task_budget_status,
    estimate_cost_usd,
    suggest_model_route,
)
from harness_mesh.core.pty_manager import PTYManager
from harness_mesh.core.workflows import WorkflowManager, create_workflow_manager
from harness_mesh.server.routers import (
    hooks_router,
    budget_router,
    analytics_router,
    worktree_ops_router,
    pty_router,
    workflows_router,
)


class HealthResponse(BaseModel):
    """Health check response."""
    status: str = "ok"
    version: str = "0.2.0"


class AgentInfo(BaseModel):
    """Agent summary exposed to the UI."""

    id: str
    name: str
    role: str
    status: str
    permission_profile: str
    model: str
    adapter: str = "mock"
    available_models: list[dict[str, str]] = Field(default_factory=list)
    workdir: str | None = None
    current_task_id: str | None = None


# Friendly adapter names for the UI (class name -> adapter slug)
ADAPTER_NAME_MAP: dict[str, str] = {
    "OpenCodeAdapter": "opencode",
    "AntigravityAdapter": "antigravity",
    "CopilotAdapter": "copilot",
    "ClaudeCodeAdapter": "claude",
    "MockAdapter": "mock",
}


def _adapter_slug(reg: Any) -> str:
    """Return the adapter slug (``opencode``, ``antigravity``, ...) for a registration."""
    name = type(getattr(reg, "adapter", None)).__name__
    return ADAPTER_NAME_MAP.get(name, "mock")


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


class ResumeRequest(BaseModel):
    """Task resume request."""
    extra_hops: int = Field(default=4, ge=1, le=20)


class WorkspaceRequest(BaseModel):
    """Switch active workspace repository request."""
    path: str = Field(..., min_length=1, description="Absolute path to repository folder")


class NewTaskRequest(BaseModel):
    """Create a new interactive session task."""
    title: str = Field(default="Interactive Session", min_length=1, max_length=120)


class TaskTitleRequest(BaseModel):
    """Rename an existing session task."""
    title: str = Field(..., min_length=1, max_length=120)


class MaxHopsRequest(BaseModel):
    """Request to update task max_hops."""
    max_hops: int = Field(..., ge=0, description="Maximum hops (0 = unlimited)")


class ApprovalActionRequest(BaseModel):
    """Approve/reject an approval request."""
    pass  # No body needed, action is in the URL


class WorktreeDiscardResponse(BaseModel):
    """Response for worktree discard."""
    status: str
    agent_id: str
    message: str


class MergeCheckResponse(BaseModel):
    """Response for merge conflict check."""
    has_conflicts: bool
    conflicting_files: list[str]
    summary: str


class ResolveConflictsRequest(BaseModel):
    """Request to ask agent to resolve conflicts."""
    message: str | None = None


class ModelInfo(BaseModel):
    """Model information."""
    id: str
    label: str
    source: str = "static"  # static, opencode, ollama


class ModelsDiscoverResponse(BaseModel):
    """Response for model discovery."""
    models: dict[str, list[ModelInfo]]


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


# --- Phase C Models ---

class WorkspaceFilesResponse(BaseModel):
    """Response for workspace file listing."""
    files: list[str]
    count: int


class AttachmentUploadRequest(BaseModel):
    """Request to upload an attachment."""
    filename: str = Field(..., min_length=1, max_length=255)
    content_base64: str = Field(..., min_length=1, description="Base64-encoded file content")


class AttachmentUploadResponse(BaseModel):
    """Response for attachment upload."""
    path: str
    relative_path: str
    size: int


class ScratchpadRequest(BaseModel):
    """Request to update scratchpad."""
    content: str = Field(default="", description="Markdown content for shared scratchpad")


class ScratchpadResponse(BaseModel):
    """Response for scratchpad get/update."""
    content: str


class VerifyRequest(BaseModel):
    """Request to run verification command."""
    command: str | None = Field(default=None, description="Command to run (auto-detected if None)")


class VerifyResponse(BaseModel):
    """Response for verification gate."""
    passed: bool
    exit_code: int
    command: str
    output: str


class WorkspaceStatusResponse(BaseModel):
    """Response for git workspace status."""
    branch: str
    files: list[dict[str, str]]


class CommitRequest(BaseModel):
    """Request to commit selected files."""
    files: list[str] | None = Field(default=None, description="Files to stage (None = all)")
    message: str = Field(..., min_length=1, max_length=500)
    allow_secrets: bool = Field(default=False, description="Allow committing even if high-severity secrets are detected")


class CommitResponse(BaseModel):
    """Response for commit."""
    commit_hash: str
    summary: str


class SecretScanResponse(BaseModel):
    """Response for the pre-commit secret/PII scanner."""
    clean: bool
    high_count: int
    findings: list[dict[str, Any]]


class PRRequest(BaseModel):
    """Request to create a PR."""
    title: str = Field(..., min_length=1, max_length=200)
    body: str = Field(default="", max_length=5000)
    base: str | None = Field(default=None, description="Base branch (default: repo default)")


class PRResponse(BaseModel):
    """Response for PR creation."""
    url: str
    number: int


class AgentPreset(BaseModel):
    """Built-in agent preset."""
    id: str
    name: str
    role: str
    default_model: str
    recommended_permission: str


class AgentPresetsResponse(BaseModel):
    """Response for agent presets."""
    presets: list[AgentPreset]


class CustomAgentRequest(BaseModel):
    """Request to create a custom agent."""
    id: str = Field(..., min_length=1, max_length=64, pattern="^[a-z0-9_-]+$")
    name: str = Field(..., min_length=1, max_length=100)
    adapter: str = Field(..., pattern="^(antigravity|opencode|copilot|claude|mock)$")
    model: str = Field(..., min_length=1, max_length=120)
    role: str = Field(..., min_length=1, max_length=500)
    permission: str = Field(default="read_only", pattern="^(read_only|worktree_write|ask_approval|turbo)$")


class CustomAgentResponse(BaseModel):
    """Response for custom agent creation."""
    agent_id: str
    name: str
    status: str


# --- Phase D Models ---

# --- Wave 2 Models ---

class WorkspaceFileResponse(BaseModel):
    """Response for workspace file preview."""
    path: str
    content: str
    lines: int
    size: int


class ExecRequest(BaseModel):
    """Request to execute a command in workspace."""
    command: str = Field(..., min_length=1, max_length=2000)
    target: str = Field(default="repo", description="Target: 'repo' or agent ID")


class ExecResponse(BaseModel):
    """Response for command execution."""
    command: str
    cwd: str
    exit_code: int
    output: str
    duration_s: float


class PipelineRequest(BaseModel):
    """Request to start a Plan → Implement → Review pipeline workflow."""
    template: str = Field(default="plan_implement_review", pattern="^plan_implement_review$")
    prompt: str = Field(..., min_length=1, max_length=5000)
    planner_agent: str | None = Field(default=None, max_length=64)
    implementer_agent: str | None = Field(default=None, max_length=64)
    reviewer_agent: str | None = Field(default=None, max_length=64)


class PipelineStage(BaseModel):
    """A stage in the pipeline workflow."""
    name: str
    agent_id: str
    agent_name: str
    status: str  # pending, running, completed, failed
    prompt: str | None = None
    response: str | None = None
    started_at: str | None = None
    completed_at: str | None = None
    error: str | None = None


class PipelineResponse(BaseModel):
    """Response for pipeline creation."""
    workflow_id: str
    status: str
    stages: list[PipelineStage]


class PipelineStatusResponse(BaseModel):
    """Response for pipeline status check."""
    workflow_id: str
    status: str  # running, completed, failed
    stages: list[PipelineStage]
    created_at: str
    updated_at: str


class ArenaRequest(BaseModel):
    """Request to start an Arena (Best-of-N) workflow."""
    prompt: str = Field(..., min_length=1, max_length=5000)
    agents: list[str] = Field(..., min_length=2, max_length=8, description="At least 2 registered agent IDs")


class ArenaAgentResult(BaseModel):
    """Result from a single agent in an arena run."""
    agent_id: str
    agent_name: str
    status: str  # pending, running, completed, failed
    response: str | None = None
    duration_s: float | None = None
    tokens: int | None = None
    diff: str | None = None
    error: str | None = None


class ArenaResponse(BaseModel):
    """Response for arena creation."""
    arena_id: str
    status: str
    agents: list[ArenaAgentResult]


class ArenaStatusResponse(BaseModel):
    """Response for arena status check."""
    arena_id: str
    status: str  # running, completed, failed
    agents: list[ArenaAgentResult]
    winner_agent: str | None = None
    created_at: str
    updated_at: str


class ArenaPickRequest(BaseModel):
    """Request to pick a winner in an arena run."""
    winner_agent: str = Field(..., min_length=1, max_length=64)
    merge: bool = Field(default=True, description="Merge winner's worktree if exists")
    discard_losers: bool = Field(default=True, description="Discard losing agents' worktrees")


class ArenaPickResponse(BaseModel):
    """Response for arena winner pick."""
    arena_id: str
    winner_agent: str
    merged: bool
    discarded: list[str]
    summary: str


class GoalRequest(BaseModel):
    """Request to start an autonomous verify-until-pass /goal loop."""
    prompt: str = Field(..., min_length=1, max_length=5000)
    agent_id: str | None = Field(default=None, max_length=64)
    verify_command: str | None = Field(default=None, max_length=2000)
    max_iterations: int = Field(default=3, ge=1, le=8)


class GoalStatusResponse(BaseModel):
    """Status of an autonomous /goal run."""
    goal_id: str
    status: str  # running, completed, failed
    agent_id: str
    iterations: list[dict[str, Any]]
    passed: bool
    max_iterations: int
    verify_command: str | None = None


class HandoffEntry(BaseModel):
    """A handoff between two agents."""
    from_agent: str
    to_agent: str
    count: int


class TimelineEntry(BaseModel):
    """A chronological hop in the conversation."""
    index: int
    sender: str
    recipient: str
    timestamp: str
    preview: str


class AgentStats(BaseModel):
    """Per-agent usage statistics."""
    messages: int
    total_tokens: int
    input_tokens: int
    output_tokens: int
    duration_s: float


class AnalyticsTotals(BaseModel):
    """Aggregate totals for the task."""
    total_messages: int
    total_hops: int
    total_tokens: int
    total_duration_s: float


class AnalyticsResponse(BaseModel):
    """Response for task analytics."""
    handoffs: list[HandoffEntry]
    timeline: list[TimelineEntry]
    agent_stats: dict[str, AgentStats]
    totals: AnalyticsTotals


# --- End Phase D Models ---

# --- Wave 1A Models ---

class ProjectMemoryResponse(BaseModel):
    """Response for project memory GET."""
    filename: str = ""
    exists: bool = False
    content: str = ""


class ProjectMemoryRequest(BaseModel):
    """Request for project memory PUT."""
    content: str
    filename: str = "HARNESS.md"


class CommandInfo(BaseModel):
    """Slash command information."""
    name: str
    description: str
    source: str  # "builtin", "custom", or "skill"
    template: str | None = None  # For custom commands / skills


class CommandsResponse(BaseModel):
    """Response for GET /api/commands."""
    commands: list[CommandInfo]


class SkillInfo(BaseModel):
    """Discovered SKILL.md metadata."""
    name: str
    description: str
    source: str
    path: str


class SkillsResponse(BaseModel):
    """Response for GET /api/skills."""
    skills: list[SkillInfo]
    active_skills: list[str]


class SkillToggleRequest(BaseModel):
    """Request for POST /api/skills/toggle."""
    name: str = Field(..., min_length=1, max_length=120)
    enabled: bool | None = None


class SkillToggleResponse(BaseModel):
    """Response for POST /api/skills/toggle."""
    active_skills: list[str]


class CompactRequest(BaseModel):
    """Request for task compaction."""
    save_to_memory: bool = Field(default=True, description="Append summary to .harness/memory.md (or task scratchpad)")


class CompactResponse(BaseModel):
    """Response for task compaction."""
    status: str
    task_id: str
    compacted_messages: int
    summary: str
    estimated_tokens_saved: int
    saved_to_memory: bool = False


class StopAgentResponse(BaseModel):
    """Response for agent stop."""
    status: str
    agent_id: str


class RetryMessageRequest(BaseModel):
    """Request for message retry."""
    content: str | None = None  # Optional override for edit & re-run


class RetryMessageResponse(BaseModel):
    """Response for message retry."""
    status: str
    message_id: str
    deleted_messages: int = 0
    messages: list[dict[str, Any]] = Field(default_factory=list)


class CheckpointInfo(BaseModel):
    """Checkpoint information."""
    id: str
    agent_id: str
    sha: str
    label: str
    created_at: str


class CheckpointsResponse(BaseModel):
    """Response for listing checkpoints."""
    agent_id: str
    checkpoints: list[CheckpointInfo]


class CreateCheckpointRequest(BaseModel):
    """Request to create a checkpoint."""
    label: str = "manual"


class CreateCheckpointResponse(BaseModel):
    """Response for creating a checkpoint."""
    id: str
    agent_id: str
    sha: str
    label: str
    created_at: str


class RewindCheckpointRequest(BaseModel):
    """Request to rewind to a checkpoint."""
    checkpoint_id: str


class RewindCheckpointResponse(BaseModel):
    """Response for rewinding to a checkpoint."""
    status: str
    agent_id: str
    checkpoint_id: str
    sha: str


# --- End Wave 1A Models ---

# --- P1A Models (Hooks, Permissions, Shadow Review, Council) ---

class HooksConfigResponse(BaseModel):
    """Current lifecycle hooks + permissions config (.harness/hooks.json)."""
    hooks: dict[str, list[dict[str, str]]]
    permissions: dict[str, list[str]]


class HooksConfigRequest(BaseModel):
    """Raw hooks config payload for PUT /api/workspace/hooks."""
    hooks: dict[str, list[Any]] | None = None
    permissions: dict[str, list[str]] | None = None


class HookEvaluateRequest(BaseModel):
    """Request for POST /api/workspace/hooks/evaluate."""
    tool: str = Field(..., min_length=1, max_length=120)
    target: str = Field(default="", max_length=2000)


class HookEvaluateResponse(BaseModel):
    """Granular permission decision for a single tool invocation."""
    decision: str  # deny | ask | allow | default
    matched_rule: str | None = None
    descriptor: str


class ShadowReviewRequest(BaseModel):
    """Request for POST /api/workflows/shadow-review."""
    agent_id: str = Field(..., min_length=1, max_length=64)
    reviewer_agent: str | None = Field(default=None, max_length=64)


class ShadowReviewResponse(BaseModel):
    """Result of a shadow review run."""
    agent_id: str
    reviewer_agent: str
    diff_lines: int
    secret_findings: list[dict[str, Any]]
    review: str
    has_issues: bool


class CouncilRequest(BaseModel):
    """Request for POST /api/workflows/council."""
    prompt: str = Field(..., min_length=1, max_length=5000)
    agents: list[str] | None = Field(default=None, description="Agent IDs (defaults to up to 4 registered agents)")
    synthesizer_agent: str | None = Field(default=None, max_length=64)


class CouncilOpinion(BaseModel):
    """A single agent's opinion in a council run."""
    agent_id: str
    agent_name: str
    opinion: str
    duration_s: float


class CouncilStatusResponse(BaseModel):
    """Status + results of a council run."""
    council_id: str
    status: str  # running, completed, failed
    prompt: str
    opinions: list[CouncilOpinion]
    synthesis: str
    created_at: str


# --- P1B Models (Budget, Router, Diff Comments, PR Status) ---

class BudgetConfig(BaseModel):
    """Budget configuration for a task."""
    max_budget_usd: float | None = Field(default=None, ge=0, description="Maximum budget in USD")
    max_tokens: int | None = Field(default=None, ge=0, description="Maximum total tokens")


class BudgetStatusResponse(BaseModel):
    """Response for GET /api/tasks/{task_id}/budget."""
    task_id: str
    input_tokens: int
    output_tokens: int
    total_tokens: int
    total_duration_s: float
    estimated_cost_usd: float
    max_budget_usd: float | None
    max_tokens: int | None
    exceeded: bool
    remaining_usd: float | None
    remaining_tokens: int | None
    per_agent: dict[str, dict[str, Any]]


class BudgetUpdateRequest(BaseModel):
    """Request for PUT /api/tasks/{task_id}/budget."""
    max_budget_usd: float | None = Field(default=None, ge=0)
    max_tokens: int | None = Field(default=None, ge=0)


class RouterSuggestRequest(BaseModel):
    """Request for POST /api/router/suggest."""
    prompt: str = Field(..., min_length=1, max_length=5000)
    task_id: str | None = Field(default=None, max_length=64)


class RouterSuggestResponse(BaseModel):
    """Response for POST /api/router/suggest."""
    recommended_agent: str
    recommended_model: str
    tier: str  # "local_fast" | "balanced" | "frontier"
    reason: str


class DiffComment(BaseModel):
    """A single inline review comment on a diff."""
    id: str
    file: str
    line: int
    body: str
    resolved: bool = False
    created_at: str


class DiffCommentsResponse(BaseModel):
    """Response for GET /api/worktree/{agent_id}/comments."""
    agent_id: str
    comments: list[DiffComment]


class DiffCommentCreateRequest(BaseModel):
    """Request for POST /api/worktree/{agent_id}/comments."""
    file: str = Field(..., min_length=1)
    line: int = Field(..., ge=1)
    body: str = Field(..., min_length=1)


class DiffCommentCreateResponse(BaseModel):
    """Response for POST /api/worktree/{agent_id}/comments."""
    comment: DiffComment


class FixCommentsResponse(BaseModel):
    """Response for POST /api/worktree/{agent_id}/fix-comments."""
    status: str  # "dispatched" | "no_comments"
    count: int
    agent_id: str


class PRStatusResponse(BaseModel):
    """Response for GET /api/workspace/pr/status."""
    available: bool
    reason: str | None = None
    pr: dict[str, Any] | None = None


# --- End P1B Models ---

# --- P2A Models (Plan Approval, Fork, Rewind) ---

class ApprovePlanRequest(BaseModel):
    """Request to approve the scratchpad content as the execution plan."""
    agent_id: str | None = Field(default=None, max_length=64, description="Target agent ID (defaults to first assigned agent)")
    plan_content: str | None = Field(default=None, description="Plan content to approve (uses scratchpad if not provided)")


class ApprovePlanResponse(BaseModel):
    """Response for plan approval."""
    status: str
    agent_id: str
    approved_at: str
    plan_length: int


class ForkTaskRequest(BaseModel):
    """Request to fork a task up to a specific message."""
    up_to_message_id: str | None = Field(default=None, description="Fork up to and including this message ID")
    title: str | None = Field(default=None, max_length=120, description="Title for the forked task")


class ForkTaskResponse(BaseModel):
    """Response for task fork."""
    status: str
    source_task_id: str
    task: dict[str, Any]
    copied_messages: int


class RewindTurnRequest(BaseModel):
    """Request to rewind conversation to a specific message."""
    message_id: str = Field(..., description="Message ID to rewind to (messages after this are deleted)")
    agent_id: str | None = Field(default=None, max_length=64, description="Optional agent ID for worktree rewind")
    checkpoint_id: str | None = Field(default=None, description="Optional checkpoint ID for worktree rewind")


class RewindTurnResponse(BaseModel):
    """Response for conversation rewind."""
    status: str
    task_id: str
    deleted_messages: int
    worktree_rewound: bool


class MaxHopsResponse(BaseModel):
    """Response for max_hops update."""
    task_id: str
    max_hops: int
    hop_count: int


# --- End P2A Models ---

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

# Built-in agent presets for Phase C
AGENT_PRESETS = [
    AgentPreset(
        id="reviewer",
        name="Code Reviewer",
        role="Review code changes for correctness, style, security, and maintainability. Provide constructive feedback and approve or request changes.",
        default_model="gemini-4-neon-medium",
        recommended_permission="read_only",
    ),
    AgentPreset(
        id="security",
        name="Security Auditor",
        role="Analyze code for security vulnerabilities including injection flaws, authentication issues, data exposure, and insecure patterns. Report findings with severity and remediation guidance.",
        default_model="gemini-4-neon-high",
        recommended_permission="read_only",
    ),
    AgentPreset(
        id="tester",
        name="Test Writer",
        role="Write comprehensive unit, integration, and edge-case tests for the codebase. Follow project testing conventions and ensure good coverage.",
        default_model="gemini-4-neon-medium",
        recommended_permission="worktree_write",
    ),
    AgentPreset(
        id="architect",
        name="Software Architect",
        role="Design system architecture, evaluate trade-offs, create technical specs, and guide implementation decisions. Think holistically about scalability, maintainability, and team velocity.",
        default_model="gemini-4-neon-xhigh",
        recommended_permission="read_only",
    ),
]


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


async def _sync_app_state() -> None:
    """Synchronize app.state with current global state.

    Ensures modular routers (hooks, budget, analytics, worktree_ops) never
    read stale state from app.state. Call this after any state mutation.
    """
    # This function is called from within the create_app() scope where `app` is available.
    # We'll set app.state attributes directly when called from lifespan/initialize.
    pass  # Implementation moved to lifespan/_initialize_workspace where app is accessible


async def _sync_session_index() -> None:
    """Refresh the cross-project session index for the active workspace.

    Best-effort: index persistence must never break a request. When the
    database is unavailable the in-memory active task is still indexed so the
    sidebar can render it.
    """
    if _repo_path is None:
        return
    tasks: list[TaskCard] = []
    try:
        if _orchestrator is not None and _orchestrator._db is not None:
            tasks = await _orchestrator._db.list_tasks()
    except Exception:
        tasks = []
    if _active_task is not None and not any(t.id == _active_task.id for t in tasks):
        tasks = [*tasks, _active_task]
    try:
        sync_project_tasks(_repo_path, tasks)
    except Exception:
        # Never fail a request because the index could not be written.
        return


async def _initialize_workspace(repo_path: Path, demo_mode: bool, app: FastAPI | None = None) -> None:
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

    worktree_manager: WorktreeManager | None
    try:
        worktree_manager = WorktreeManager(_repo_path)
    except WorktreeError:
        worktree_manager = None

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
        max_hops=0,
    )
    await _sync_session_index()

    # Re-initialize PTY and Workflow managers for the new workspace.
    await _reinitialize_workspace_managers(app, _repo_path)


async def _reinitialize_workspace_managers(app: FastAPI | None, repo_path: Path) -> None:
    """(Re)create PTY + Workflow managers for ``repo_path`` and rebind globals/routers.

    Closes the previous PTY manager first when switching workspaces.
    """
    from harness_mesh.server.routers.pty import set_pty_manager
    from harness_mesh.server.routers.workflows import set_workflow_manager

    old_pty_manager = getattr(app.state, "pty_manager", None) if app is not None else None
    if old_pty_manager is not None:
        try:
            await old_pty_manager.close_all()
        except Exception:
            pass

    pty_manager = PTYManager(repo_path)
    workflow_manager = await create_workflow_manager(repo_path)

    set_pty_manager(pty_manager)
    set_workflow_manager(workflow_manager)

    if app is not None:
        app.state.pty_manager = pty_manager
        app.state.workflow_manager = workflow_manager
        _sync_app_state_to_app(app)


def _sync_app_state_to_app(app: FastAPI) -> None:
    """Update app.state with current global state for router access."""
    app.state.orchestrator = _orchestrator
    app.state.active_task = _active_task
    app.state.repo_path = _repo_path
    app.state.demo_mode = _demo_mode


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan: initialize and shutdown Orchestrator."""
    global _orchestrator, _active_task, _repo_path, _demo_mode

    await _initialize_workspace(_repo_path or Path.cwd(), _demo_mode, app)

    yield

    # Shutdown
    pty_manager = getattr(app.state, "pty_manager", None)
    if pty_manager is not None:
        await pty_manager.close_all()
    if _orchestrator:
        await _orchestrator.shutdown()
        _orchestrator = None
    _active_task = None
    _websocket_clients.clear()


def _load_custom_agents_config(repo_path: Path) -> list[dict[str, Any]]:
    """Load custom agent profiles from .harness/agents.yaml or .harness/agents.json."""
    agents_yaml = repo_path / ".harness" / "agents.yaml"
    agents_json = repo_path / ".harness" / "agents.json"

    # Try YAML first (if pyyaml available)
    if agents_yaml.exists():
        try:
            import yaml
            with open(agents_yaml, "r", encoding="utf-8") as f:
                data = yaml.safe_load(f)
                if isinstance(data, list):
                    return data
        except Exception:
            pass  # Fall through to JSON or minimal parser

    # Try JSON
    if agents_json.exists():
        try:
            with open(agents_json, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, list):
                    return data
        except Exception:
            pass

    return []


def _save_custom_agents_config(repo_path: Path, agents: list[dict[str, Any]]) -> None:
    """Save custom agent profiles to .harness/agents.json (primary) and .yaml (if pyyaml available)."""
    harness_dir = repo_path / ".harness"
    harness_dir.mkdir(parents=True, exist_ok=True)

    # Always save JSON (no external deps)
    agents_json = harness_dir / "agents.json"
    with open(agents_json, "w", encoding="utf-8") as f:
        json.dump(agents, f, indent=2)

    # Also save YAML if pyyaml is available
    try:
        import yaml
        agents_yaml = harness_dir / "agents.yaml"
        with open(agents_yaml, "w", encoding="utf-8") as f:
            yaml.safe_dump(agents, f, sort_keys=False, allow_unicode=True)
    except Exception:
        pass  # YAML save is optional


def _validate_safe_filename(filename: str) -> str:
    """Validate and sanitize filename for attachment upload.
    Returns safe filename or raises ValueError.
    """
    # Reject path traversal attempts
    if ".." in filename or filename.startswith(".") or "/" in filename or "\\" in filename:
        raise ValueError("Invalid filename: path traversal not allowed")

    # Strip path components (extra safety)
    safe_name = os.path.basename(filename)

    # Limit length
    if len(safe_name) > 255:
        name, ext = os.path.splitext(safe_name)
        safe_name = name[:255 - len(ext)] + ext

    # Must not be empty after sanitization
    if not safe_name or safe_name.startswith("."):
        raise ValueError("Invalid filename")

    return safe_name


def _detect_verify_command(repo_path: Path) -> str:
    """Auto-detect verification command based on repo contents."""
    # Python project
    if (repo_path / "pyproject.toml").exists() or (repo_path / "pytest.ini").exists() or (repo_path / "tests").exists():
        return "pytest -q"
    # Node.js project
    if (repo_path / "package.json").exists():
        return "npm test"
    # Rust project
    if (repo_path / "Cargo.toml").exists():
        return "cargo test"
    # Go project
    if (repo_path / "go.mod").exists():
        return "go test ./..."
    # Generic lint fallback
    if (repo_path / ".ruff.toml").exists() or (repo_path / "ruff.toml").exists() or (repo_path / "pyproject.toml").exists():
        return "ruff check ."
    # Default fallback
    return "echo 'No test command detected' && exit 1"


def _relative_to_root(path: Path, root: Path) -> Path | None:
    """Best-effort relative decomposition of ``path`` from ``root``."""
    try:
        return path.resolve().relative_to(root.resolve())
    except ValueError:
        return None


def _scan_diff_texts(diff_texts: list[str]) -> list[dict[str, Any]]:
    """Scan one or more unified diffs and aggregate de-duplicated findings.

    Added lines are scanned for secrets/PII. Each finding is enriched with the
    file path (and the new-file line number when recoverable) so the caller can
    report redacted locations.
    """
    findings: list[dict[str, Any]] = []
    seen: set[tuple[str, int, str, str]] = set()

    for diff_text in diff_texts:
        if not diff_text:
            continue
        current_file = ""
        new_line: int | None = None
        for raw_line in diff_text.splitlines():
            if raw_line.startswith("+++ "):
                target = raw_line[4:].strip()
                if target.startswith("b/"):
                    target = target[2:]
                current_file = "" if target == "/dev/null" else target
                continue
            if raw_line.startswith("@@"):
                match = re.search(r"\+(\d+)", raw_line)
                new_line = int(match.group(1)) if match else None
                continue
            if new_line is None or current_file == "":
                continue
            if raw_line.startswith("+") and not raw_line.startswith("+++"):
                content = raw_line[1:]
                for item in scan_text_for_secrets(content):
                    key = (current_file, new_line, item["type"], item["severity"])
                    if key in seen:
                        continue
                    seen.add(key)
                    findings.append({**item, "file": current_file, "line": new_line})
                new_line += 1
            elif raw_line.startswith(" "):
                new_line += 1

    return findings


_LOCALHOST_ORIGIN_RE = re.compile(
    r"^https?://(127\.0\.0\.1|localhost|\[::1\])(?::\d{1,5})?$",
    re.IGNORECASE,
)


def _is_allowed_origin(origin: str) -> bool:
    """Return True if an HTTP Origin header is local/Electron-safe."""
    if origin == "null" or origin == "file://" or origin.startswith("file:///"):
        return True
    return bool(_LOCALHOST_ORIGIN_RE.match(origin))


def is_allowed_ws_origin(origin: str | None) -> bool:
    """Validate a WebSocket Origin header (allows CLI, Electron file://, and loopback origins)."""
    if not origin:
        return True
    if origin == "null" or origin == "file://" or origin.startswith("file:///"):
        return True
    return bool(_LOCALHOST_ORIGIN_RE.match(origin))


def is_valid_ws_token(websocket: WebSocket) -> bool:
    """Validate optional API bearer/query token on a WebSocket handshake."""
    expected = getattr(websocket.app.state, "api_token", None)
    if not expected:
        return True
    auth_header = websocket.headers.get("authorization", "")
    if auth_header[:7].lower() == "bearer ":
        token = auth_header[7:]
        if hmac.compare_digest(token, expected):
            return True
    query_token = websocket.query_params.get("token")
    if query_token and hmac.compare_digest(query_token, expected):
        return True
    return False


def _validate_loopback_host(host: str) -> None:
    """Ensure the server binds strictly to localhost or a loopback IP address."""
    if host.lower() == "localhost":
        return
    try:
        addr = ipaddress.ip_address(host)
    except ValueError as exc:
        raise ValueError(
            f"Binding to '{host}' is not allowed. Use 127.0.0.1 or localhost for local-only access."
        ) from exc
    if not addr.is_loopback:
        raise ValueError(
            f"Binding to '{host}' is not allowed. Use 127.0.0.1 or localhost for local-only access."
        )


async def _git_diff(repo_path: Path, staged: bool, *, strict: bool = False) -> str:
    """Return ``git diff`` output for the repo, optionally only the staged diff."""
    args = ["git", "diff", "--cached"] if staged else ["git", "diff"]
    try:
        proc = await asyncio.create_subprocess_exec(
            *args,
            cwd=str(repo_path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await proc.communicate()
        if strict and proc.returncode != 0:
            err_msg = stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"git diff failed (exit {proc.returncode}): {err_msg}")
        return stdout.decode("utf-8", errors="replace")
    except (FileNotFoundError, OSError) as exc:
        if strict:
            raise RuntimeError(f"git diff failed: {exc}") from exc
        return ""


async def _git_untracked_diffs(repo_path: Path, *, limit: int = 500) -> list[str]:
    """Return synthetic diffs for untracked (not yet added) files.

    Uses ``git diff --no-index /dev/null <file>`` per file so the scanner can
    report staged *and* working-tree additions. Exit code ``1`` means "differences
    found" and is expected.
    """
    try:
        proc = await asyncio.create_subprocess_exec(
            "git", "ls-files", "--others", "--exclude-standard",
            cwd=str(repo_path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await proc.communicate()
    except (FileNotFoundError, OSError):
        return []

    paths = [
        p for p in stdout.decode("utf-8", errors="replace").splitlines()
        if p.strip() and not p.strip().startswith((".harness/", "node_modules/"))
    ][:limit]

    diffs: list[str] = []
    for rel in paths:
        try:
            proc = await asyncio.create_subprocess_exec(
                "git", "diff", "--no-index", "--", "/dev/null", rel,
                cwd=str(repo_path),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            out, _ = await proc.communicate()
            if out:
                diffs.append(out.decode("utf-8", errors="replace"))
        except (FileNotFoundError, OSError):
            continue
    return diffs


async def _scan_workspace_diff(
    repo_path: Path, *, staged_only: bool = False, strict: bool | None = None
) -> list[dict[str, Any]]:
    """Scan the workspace working-tree (and staged) diff for secrets/PII."""
    use_strict = staged_only if strict is None else strict
    diffs: list[str] = []
    if staged_only:
        diffs.append(await _git_diff(repo_path, staged=True, strict=use_strict))
    else:
        diffs.append(await _git_diff(repo_path, staged=False, strict=use_strict))
        diffs.append(await _git_diff(repo_path, staged=True, strict=use_strict))
        diffs.extend(await _git_untracked_diffs(repo_path))
    return _scan_diff_texts(diffs)


def _format_secret_block_detail(findings: list[dict[str, Any]]) -> str:
    """Build a clear, human-readable rejection message listing findings."""
    high = high_severity_findings(findings)
    lines = [
        f"Commit blocked: {len(high)} high-severity secret(s) detected in staged changes.",
        "Remove them or re-run with allow_secrets=true to override.",
        "",
    ]
    for f in high[:25]:
        location = f"{f.get('file', '?')}:{f.get('line', '?')}"
        lines.append(
            f"  - [{f.get('type', 'secret')}] {location} -> {f.get('snippet', '[REDACTED]')}"
        )
    if len(high) > 25:
        lines.append(f"  ... and {len(high) - 25} more")
    return "\n".join(lines)


def _format_hook_block_detail(event_name: str, hook_res: dict[str, Any]) -> str:
    """Build a clear rejection message for a failing blocking lifecycle hook."""
    failed = [r for r in hook_res.get("results", []) if r.get("exit_code") != 0]
    lines = [
        f"{event_name} hook blocked the operation: {len(failed)} hook(s) exited non-zero.",
        "",
    ]
    for result in failed[:10]:
        lines.append(f"  - $ {result.get('command', '?')} (exit {result.get('exit_code', '?')})")
        output = str(result.get("output", "")).strip()
        if output:
            for out_line in output.splitlines()[:25]:
                lines.append(f"      {out_line}")
    return "\n".join(lines)


async def _run_premerge_hooks(agent_id: str, cwd: Path | None) -> dict[str, Any]:
    """Run the ``PreMerge`` lifecycle hooks for an agent before merging its worktree."""
    repo_root = _repo_path or Path.cwd()
    return await run_lifecycle_hooks(
        "PreMerge",
        repo_root,
        cwd=cwd or repo_root,
        context={"agent_id": agent_id, "target": str(cwd) if cwd else "", "repo": str(repo_root)},
    )


async def _call_agent_directly(agent_id: str, prompt: str, timeout: float = 120.0) -> str:
    """Invoke a registered agent's adapter directly and return its accumulated text.

    Collects ``TOKEN`` events from the adapter's stream so single-shot workflows
    (shadow review, council opinions, synthesis) can consult an agent without
    mutating the shared session transcript.
    """
    if not _orchestrator:
        raise RuntimeError("Server not initialized")

    reg = _orchestrator.get_agent(agent_id)
    if reg is None:
        raise RuntimeError(f"Agent '{agent_id}' not found")

    adapter = reg.adapter
    if not adapter.is_running:
        workdir = reg.workdir or (_repo_path or Path.cwd())
        await adapter.start(str(workdir))

    chunks: list[str] = []
    event_iter = adapter.send(prompt)
    while True:
        try:
            event = await asyncio.wait_for(event_iter.__anext__(), timeout=timeout)
        except StopAsyncIteration:
            break
        event_type = getattr(event, "type", None)
        payload = getattr(event, "payload", {}) or {}
        if not isinstance(payload, dict):
            continue
        if event_type == EventType.TOKEN:
            token = payload.get("token")
            if isinstance(token, str):
                chunks.append(token)

    return "".join(chunks).strip()


async def _safe_call_agent_directly(agent_id: str, prompt: str, timeout: float = 120.0) -> str:
    """Best-effort wrapper around :func:`_call_agent_directly` (never raises)."""
    try:
        return await _call_agent_directly(agent_id, prompt, timeout=timeout)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - adapters raise many exception types
        return f"(agent error: {exc})"


def create_app(
    repo_path: Path,
    demo: bool = False,
    db_path: Path | None = None,
    api_token: str | None = None,
) -> FastAPI:
    """Create and configure the FastAPI application.

    Args:
        repo_path: Path to the git repository (workspace root).
        demo: If True, use MockAdapter agents (zero-token demo mode).
        db_path: Optional custom database path. Defaults to repo_path/.harness/harness.db.
        api_token: Optional bearer token for /api/* and WebSocket auth. Falls back to
            HARNESS_API_TOKEN environment variable when omitted.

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

    effective_token = api_token if api_token is not None else os.environ.get("HARNESS_API_TOKEN")
    app.state.api_token = effective_token

    @app.middleware("http")
    async def security_middleware(request: Request, call_next: Any) -> Any:
        if request.method.upper() in ("POST", "PUT", "DELETE", "PATCH"):
            origin = request.headers.get("origin")
            if origin is not None and not _is_allowed_origin(origin):
                return JSONResponse(
                    {"detail": "Cross-origin request blocked"},
                    status_code=403,
                )

        token = getattr(app.state, "api_token", None)
        if token and request.url.path.startswith("/api/"):
            auth_header = request.headers.get("authorization", "")
            if auth_header[:7].lower() != "bearer " or not hmac.compare_digest(auth_header[7:], token):
                return JSONResponse(
                    {"detail": "Unauthorized"},
                    status_code=401,
                )

        return await call_next(request)

    app.add_middleware(
        TrustedHostMiddleware,
        allowed_hosts=["127.0.0.1", "localhost", "::1", "[::1]", "testserver"],
    )

    # Include modular routers
    app.include_router(hooks_router)
    app.include_router(budget_router)
    app.include_router(analytics_router)
    app.include_router(worktree_ops_router)
    app.include_router(pty_router)
    app.include_router(workflows_router)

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
            agent_adapter = _adapter_slug(reg)
            catalog = AGENT_MODEL_CATALOG.get(
                agent_adapter,
                AGENT_MODEL_CATALOG.get(
                    reg.config.id, [{"id": reg.config.model, "label": reg.config.model}]
                ),
            )
            available_models = list(catalog)
            # Always include the agent's exact current model so the dropdown shows it
            if not any(m.get("id") == reg.config.model for m in available_models):
                available_models.insert(
                    0, {"id": reg.config.model, "label": reg.config.model}
                )
            agents_data.append({
                "id": reg.config.id,
                "name": reg.config.name,
                "role": reg.config.role,
                "status": reg.status.value,
                "permission_profile": reg.config.permission_profile.value,
                "model": reg.config.model,
                "adapter": agent_adapter,
                "available_models": available_models,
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

        # Auto-name the session from the first real message when the title is
        # still a placeholder (Claude Code / Antigravity style).
        if (_active_task.title or "").strip() in DEFAULT_TITLE_PLACEHOLDERS and _orchestrator._db:
            auto_title = generate_auto_title(request.content)
            if auto_title and auto_title not in DEFAULT_TITLE_PLACEHOLDERS:
                _active_task.title = auto_title
                await _orchestrator._db.update_task(_active_task)
                await _sync_session_index()
                state = await get_state()
                await _broadcast_raw({"type": "state", "payload": state.model_dump(mode="json")})

        # Run in background task and surface any error over WebSocket
        async def _run_dispatch(task_id: str, text: str) -> None:
            try:
                assert _orchestrator is not None
                await _orchestrator.handle_user_message(task_id, text)
            except asyncio.CancelledError:
                return
            except Exception as exc:
                await _broadcast_event(
                    AgentEvent(
                        type=EventType.ERROR,
                        agent_id="orchestrator",
                        task_id=task_id,
                        payload={"error": str(exc)},
                    )
                )

        bg_task = asyncio.create_task(_run_dispatch(_active_task.id, request.content))
        _orchestrator.track_background_task(bg_task)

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

        hook_res = await _run_premerge_hooks(agent_id, Path(reg.workdir))
        if not hook_res["passed"]:
            raise HTTPException(
                status_code=400,
                detail=_format_hook_block_detail("PreMerge", hook_res),
            )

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

        _sync_app_state_to_app(app)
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
        from harness_mesh.server.routers import pty as pty_router_mod

        pty_mgr = getattr(app.state, "pty_manager", None) or getattr(pty_router_mod, "_pty_manager", None)
        if pty_mgr is not None:
            await pty_mgr.close_all()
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

        await _initialize_workspace(target.resolve(), _demo_mode, app)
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
            max_hops=0,
        )
        await _sync_session_index()
        _sync_app_state_to_app(app)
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
        await _sync_session_index()
        _sync_app_state_to_app(app)
        messages = await _orchestrator._db.list_messages(task_id, limit=200)
        state = await get_state()
        await _broadcast_raw({"type": "state", "payload": state.model_dump(mode="json")})
        return JSONResponse({
            "task": task.model_dump(mode="json"),
            "messages": [m.model_dump(mode="json") for m in messages],
            "state": state.model_dump(mode="json"),
        })

    @app.patch("/api/tasks/{task_id}")
    async def rename_task(task_id: str, request: TaskTitleRequest) -> JSONResponse:
        """Rename an existing session task and refresh the session index."""
        global _active_task
        if not _orchestrator or not _orchestrator._db:
            raise HTTPException(status_code=503, detail="Server not initialized")

        task = await _orchestrator._db.get_task(task_id)
        if not task:
            raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found")

        new_title = request.title.strip()
        if not new_title:
            raise HTTPException(status_code=422, detail="Title must not be empty")

        task.title = new_title
        await _orchestrator._db.update_task(task)
        if _active_task is not None and _active_task.id == task_id:
            _active_task.title = new_title
            _active_task.updated_at = task.updated_at

        await _sync_session_index()
        state = await get_state()
        await _broadcast_raw({"type": "state", "payload": state.model_dump(mode="json")})
        return JSONResponse({
            "task": task.model_dump(mode="json"),
            "state": state.model_dump(mode="json"),
        })

    @app.delete("/api/tasks/{task_id}")
    async def delete_task(task_id: str) -> JSONResponse:
        """Delete a session task; if it was active, switch to the newest remaining."""
        global _active_task
        if not _orchestrator or not _orchestrator._db:
            raise HTTPException(status_code=503, detail="Server not initialized")

        was_active = _active_task is not None and _active_task.id == task_id
        deleted = await _orchestrator._db.delete_task(task_id)
        if not deleted:
            raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found")

        if _repo_path is not None:
            remove_task_from_index(_repo_path, task_id)

        if was_active:
            remaining = await _orchestrator._db.list_tasks()
            remaining.sort(
                key=lambda t: t.created_at.replace(tzinfo=None) if t.created_at.tzinfo else t.created_at,
                reverse=True,
            )
            if remaining:
                _active_task = remaining[0]
            else:
                agent_ids = [reg.config.id for reg in _orchestrator.list_agents()]
                _active_task = await _orchestrator.create_task(
                    title="Interactive Session",
                    description=f"Workspace: {_repo_path or Path.cwd()}",
                    assigned_agents=agent_ids,
                    max_hops=0,
                )

        await _sync_session_index()
        _sync_app_state_to_app(app)
        state = await get_state()
        await _broadcast_raw({"type": "state", "payload": state.model_dump(mode="json")})
        return JSONResponse({
            "status": "deleted",
            "task_id": task_id,
            "active_task_id": _active_task.id if _active_task else None,
            "state": state.model_dump(mode="json"),
        })

    @app.post("/api/tasks/{task_id}/max-hops", response_model=MaxHopsResponse)
    async def update_task_max_hops(task_id: str, request: MaxHopsRequest) -> MaxHopsResponse:
        """Update the maximum number of hops for a task (0 = unlimited)."""
        global _active_task
        if not _orchestrator or not _orchestrator._db:
            raise HTTPException(status_code=503, detail="Server not initialized")

        task = await _orchestrator._db.update_task_max_hops(task_id, request.max_hops)
        if not task:
            raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found")

        # Update active task reference if this is the active task
        if _active_task is not None and _active_task.id == task_id:
            _active_task.max_hops = task.max_hops
            _active_task.updated_at = task.updated_at

        # Broadcast updated state to WebSocket clients
        await _sync_session_index()
        state = await get_state()
        await _broadcast_raw({"type": "state", "payload": state.model_dump(mode="json")})

        return MaxHopsResponse(
            task_id=task.id,
            max_hops=task.max_hops,
            hop_count=task.hop_count,
        )

    @app.get("/api/sessions/grouped")
    async def grouped_sessions() -> JSONResponse:
        """List sessions grouped by project across all known workspaces."""
        if not _orchestrator or not _orchestrator._db or _repo_path is None:
            raise HTTPException(status_code=503, detail="Server not initialized")

        tasks = await _orchestrator._db.list_tasks()
        return JSONResponse(
            get_grouped_sessions(
                _repo_path,
                tasks,
                _active_task.id if _active_task else None,
            )
        )

    # ==========================================
    # P2A: PLAN APPROVAL, FORK, REWIND ENDPOINTS
    # ==========================================
    @app.post("/api/task/approve-plan", response_model=ApprovePlanResponse)
    async def approve_plan(request: ApprovePlanRequest) -> ApprovePlanResponse:
        """Approve the scratchpad content as the execution plan and dispatch to target agent."""
        global _active_task
        if not _orchestrator or not _active_task or not _orchestrator._db:
            raise HTTPException(status_code=503, detail="Server not initialized")

        # Determine plan content
        content = request.plan_content
        if content is None:
            content = _active_task.metadata.get("scratchpad", "")
        if not content or not content.strip():
            raise HTTPException(status_code=400, detail="No plan content available (scratchpad is empty)")

        content = content.strip()

        # Determine target agent
        target_agent = request.agent_id
        if not target_agent:
            if _active_task.assigned_agents:
                target_agent = _active_task.assigned_agents[0]
            else:
                raise HTTPException(status_code=400, detail="No target agent specified and no agents assigned to task")

        if target_agent not in _orchestrator._agents:
            raise HTTPException(status_code=404, detail=f"Agent '{target_agent}' not found")

        # Save approved plan
        approved_at = datetime.now(UTC).isoformat()
        _active_task.metadata["scratchpad"] = content
        _active_task.metadata["approved_plan"] = {
            "content": content,
            "approved_at": approved_at,
            "agent_id": target_agent,
        }
        await _orchestrator._db.update_task(_active_task)

        # Dispatch execution prompt to target agent
        execution_prompt = f"@{target_agent} Execute the approved plan in the Shared Task Spec / Scratchpad step by step and report progress."
        bg_task = asyncio.create_task(_orchestrator.handle_user_message(_active_task.id, execution_prompt))
        _orchestrator.track_background_task(bg_task)

        # Broadcast updated state
        state = await get_state()
        await _broadcast_raw({"type": "state", "payload": state.model_dump(mode="json")})

        return ApprovePlanResponse(
            status="approved",
            agent_id=target_agent,
            approved_at=approved_at,
            plan_length=len(content),
        )

    @app.post("/api/tasks/{task_id}/fork", response_model=ForkTaskResponse)
    async def fork_task(task_id: str, request: ForkTaskRequest) -> ForkTaskResponse:
        """Fork a task, optionally up to a specific message, and switch to the forked task."""
        global _active_task
        if not _orchestrator or not _orchestrator._db:
            raise HTTPException(status_code=503, detail="Server not initialized")

        # Load source task
        source_task = await _orchestrator._db.get_task(task_id)
        if not source_task:
            raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found")

        # Load messages
        all_messages = await _orchestrator._db.list_messages(task_id, limit=500)
        
        # Slice messages if up_to_message_id provided
        if request.up_to_message_id:
            # Find the cutoff message
            cutoff_idx = None
            for idx, msg in enumerate(all_messages):
                if msg.id == request.up_to_message_id:
                    cutoff_idx = idx
                    break
            if cutoff_idx is None:
                raise HTTPException(status_code=404, detail=f"Message '{request.up_to_message_id}' not found in task '{task_id}'")
            # Include messages up to and including the cutoff
            sliced_messages = all_messages[:cutoff_idx + 1]
        else:
            sliced_messages = all_messages

        # Create new forked task
        forked_metadata = {**source_task.metadata, "forked_from": task_id}
        # Ensure scratchpad is copied (or initialized empty)
        forked_metadata["scratchpad"] = source_task.metadata.get("scratchpad", "")
        
        new_task = TaskCard(
            title=request.title or f"Fork: {source_task.title}",
            description=source_task.description,
            max_hops=source_task.max_hops,
            assigned_agents=source_task.assigned_agents.copy(),
            metadata=forked_metadata,
        )

        await _orchestrator._db.create_task(new_task)

        # Copy sliced messages to new task with new IDs
        for msg in sliced_messages:
            new_msg = Message(
                id=str(uuid.uuid4()),
                task_id=new_task.id,
                sender=msg.sender,
                recipients=msg.recipients,
                content=msg.content,
                hop_count=msg.hop_count,
                read_by=msg.read_by,
                created_at=msg.created_at,
                metadata=msg.metadata,
            )
            await _orchestrator._db.add_message(new_msg)

        # Create lightweight checkpoints on active agent worktrees
        if _orchestrator._worktree_manager:
            for agent_id in new_task.assigned_agents:
                reg = _orchestrator.get_agent(agent_id)
                if reg and reg.workdir:
                    try:
                        await _orchestrator._worktree_manager.create_checkpoint(
                            agent_id, label=f"fork-{new_task.id[:8]}"
                        )
                    except Exception:
                        # Never fail fork on checkpoint issues
                        pass

        # Switch to forked task
        _active_task = new_task
        await _sync_session_index()
        _sync_app_state_to_app(app)
        state = await get_state()
        await _broadcast_raw({"type": "state", "payload": state.model_dump(mode="json")})

        return ForkTaskResponse(
            status="forked",
            source_task_id=task_id,
            task=new_task.model_dump(mode="json"),
            copied_messages=len(sliced_messages),
        )

    @app.post("/api/tasks/{task_id}/rewind-turn", response_model=RewindTurnResponse)
    async def rewind_turn(task_id: str, request: RewindTurnRequest) -> RewindTurnResponse:
        """Rewind conversation by deleting messages after a specific message, optionally rewinding worktree."""
        global _active_task
        if not _orchestrator or not _orchestrator._db:
            raise HTTPException(status_code=503, detail="Server not initialized")

        # Validate task exists
        task = await _orchestrator._db.get_task(task_id)
        if not task:
            raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found")

        # Delete messages after the specified message
        try:
            deleted = await _orchestrator._db.delete_messages_after(task_id, request.message_id)
        except ValueError as e:
            raise HTTPException(status_code=404, detail=str(e))

        # Optionally rewind worktree checkpoint
        worktree_rewound = False
        if request.agent_id and request.checkpoint_id and _orchestrator._worktree_manager:
            reg = _orchestrator.get_agent(request.agent_id)
            if reg and reg.workdir:
                try:
                    await _orchestrator._worktree_manager.rewind_checkpoint(request.agent_id, request.checkpoint_id)
                    worktree_rewound = True
                except Exception:
                    # Don't fail the rewind if worktree rewind fails
                    pass

        # Recalculate hop_count based on remaining agent messages
        remaining_messages = await _orchestrator._db.list_messages(task_id, limit=500)
        agent_msg_count = sum(1 for m in remaining_messages if m.sender != "user")
        task.hop_count = max(0, agent_msg_count)
        task.updated_at = datetime.now(UTC)
        await _orchestrator._db.update_task(task)

        # If this is the active task, update _active_task reference
        if _active_task and _active_task.id == task_id:
            _active_task = task

        _sync_app_state_to_app(app)

        # Broadcast updated state
        state = await get_state()
        await _broadcast_raw({"type": "state", "payload": state.model_dump(mode="json")})

        return RewindTurnResponse(
            status="rewound",
            task_id=task_id,
            deleted_messages=deleted,
            worktree_rewound=worktree_rewound,
        )

    # ==========================================
    # P1B: BUDGET & ROUTER ENDPOINTS
    # ==========================================
    @app.get("/api/tasks/{task_id}/budget", response_model=BudgetStatusResponse)
    async def get_task_budget(task_id: str) -> BudgetStatusResponse:
        """Get budget status for a task."""
        if not _orchestrator or not _orchestrator._db:
            raise HTTPException(status_code=503, detail="Server not initialized")

        task = await _orchestrator._db.get_task(task_id)
        if not task:
            raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found")

        messages = await _orchestrator._db.list_messages(task_id, limit=500)
        agent_models = {reg.config.id: reg.config.model for reg in _orchestrator.list_agents()}
        status = compute_task_budget_status(task, messages, agent_models)
        return BudgetStatusResponse(**status)

    @app.put("/api/tasks/{task_id}/budget", response_model=BudgetStatusResponse)
    async def update_task_budget(task_id: str, request: BudgetUpdateRequest) -> BudgetStatusResponse:
        """Update budget limits for a task."""
        if not _orchestrator or not _orchestrator._db:
            raise HTTPException(status_code=503, detail="Server not initialized")

        task = await _orchestrator._db.get_task(task_id)
        if not task:
            raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found")

        budget = task.metadata.get("budget", {})
        if request.max_budget_usd is not None:
            budget["max_budget_usd"] = request.max_budget_usd
        if request.max_tokens is not None:
            budget["max_tokens"] = request.max_tokens
        task.metadata["budget"] = budget
        await _orchestrator._db.update_task(task)

        messages = await _orchestrator._db.list_messages(task_id, limit=500)
        agent_models = {reg.config.id: reg.config.model for reg in _orchestrator.list_agents()}
        status = compute_task_budget_status(task, messages, agent_models)

        await _broadcast_raw({"type": "state", "payload": (await get_state()).model_dump(mode="json")})
        return BudgetStatusResponse(**status)

    @app.post("/api/router/suggest", response_model=RouterSuggestResponse)
    async def suggest_model_route_endpoint(request: RouterSuggestRequest) -> RouterSuggestResponse:
        """Suggest the best agent/model for a given prompt."""
        if not _orchestrator:
            raise HTTPException(status_code=503, detail="Server not initialized")

        agents = [
            {
                "id": reg.config.id,
                "name": reg.config.name,
                "model": reg.config.model,
                "permission_profile": reg.config.permission_profile.value,
            }
            for reg in _orchestrator.list_agents()
        ]

        budget_status = None
        task_id = request.task_id or (_active_task.id if _active_task else None)
        if task_id:
            task = await _orchestrator._db.get_task(task_id)
            if task:
                messages = await _orchestrator._db.list_messages(task_id, limit=500)
                agent_models = {reg.config.id: reg.config.model for reg in _orchestrator.list_agents()}
                budget_status = compute_task_budget_status(task, messages, agent_models)

        suggestion = suggest_model_route(request.prompt, agents, budget_status)
        return RouterSuggestResponse(**suggestion)

    # ==========================================
    # APPROVAL ENDPOINTS (Phase B - Live Approval Flow)
    # ==========================================
    @app.get("/api/approvals")
    async def list_pending_approvals() -> JSONResponse:
        """Get all pending approval requests."""
        if not _orchestrator:
            raise HTTPException(status_code=503, detail="Server not initialized")

        pending = _orchestrator.get_pending_approvals()
        return JSONResponse({
            "approvals": [a.model_dump(mode="json") for a in pending]
        })

    @app.post("/api/approvals/{request_id}/approve")
    async def approve_approval(request_id: str) -> JSONResponse:
        """Approve a pending approval request."""
        if not _orchestrator:
            raise HTTPException(status_code=503, detail="Server not initialized")

        success = await _orchestrator.resolve_approval(request_id, approved=True, resolved_by="user")
        if not success:
            raise HTTPException(status_code=404, detail=f"Approval request {request_id} not found")

        return JSONResponse({"status": "approved", "request_id": request_id})

    @app.post("/api/approvals/{request_id}/reject")
    async def reject_approval(request_id: str) -> JSONResponse:
        """Reject a pending approval request."""
        if not _orchestrator:
            raise HTTPException(status_code=503, detail="Server not initialized")

        success = await _orchestrator.resolve_approval(request_id, approved=False, resolved_by="user")
        if not success:
            raise HTTPException(status_code=404, detail=f"Approval request {request_id} not found")

        return JSONResponse({"status": "rejected", "request_id": request_id})

    # ==========================================
    # WORKTREE MANAGEMENT ENDPOINTS (Phase B)
    # ==========================================
    @app.post("/api/worktree/{agent_id}/discard", response_model=WorktreeDiscardResponse)
    async def discard_worktree(agent_id: str) -> WorktreeDiscardResponse:
        """Discard all changes (uncommitted and committed) on an agent's worktree, resetting to base branch HEAD."""
        if not _orchestrator:
            raise HTTPException(status_code=503, detail="Server not initialized")

        reg = _orchestrator.get_agent(agent_id)
        if not reg:
            raise HTTPException(status_code=404, detail=f"Agent {agent_id} not found")

        if not reg.workdir:
            raise HTTPException(status_code=400, detail=f"Agent {agent_id} has no worktree")

        try:
            worktree_manager = _orchestrator._worktree_manager
            message = await worktree_manager.discard_worktree(agent_id)
            return WorktreeDiscardResponse(status="discarded", agent_id=agent_id, message=message)
        except WorktreeError as e:
            raise HTTPException(status_code=500, detail=str(e))
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Failed to discard worktree: {str(e)}")

    @app.get("/api/worktree/{agent_id}/check-merge", response_model=MergeCheckResponse)
    async def check_merge_conflicts(agent_id: str) -> MergeCheckResponse:
        """Check for merge conflicts between an agent's worktree branch and the base branch (non-destructive)."""
        if not _orchestrator:
            raise HTTPException(status_code=503, detail="Server not initialized")

        reg = _orchestrator.get_agent(agent_id)
        if not reg:
            raise HTTPException(status_code=404, detail=f"Agent {agent_id} not found")

        if not reg.workdir:
            raise HTTPException(status_code=400, detail=f"Agent {agent_id} has no worktree")

        try:
            worktree_manager = _orchestrator._worktree_manager
            result = await worktree_manager.check_merge_conflicts(agent_id)
            return MergeCheckResponse(**result)
        except WorktreeError as e:
            raise HTTPException(status_code=500, detail=str(e))
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Failed to check merge conflicts: {str(e)}")

    @app.post("/api/worktree/{agent_id}/resolve-conflicts")
    async def resolve_conflicts(agent_id: str, request: ResolveConflictsRequest | None = None) -> JSONResponse:
        """Send a targeted prompt to the agent listing conflicting files and asking it to rebase/resolve cleanly."""
        if not _orchestrator or not _active_task:
            raise HTTPException(status_code=503, detail="Server not initialized")

        reg = _orchestrator.get_agent(agent_id)
        if not reg:
            raise HTTPException(status_code=404, detail=f"Agent {agent_id} not found")

        if not reg.workdir:
            raise HTTPException(status_code=400, detail=f"Agent {agent_id} has no worktree")

        # First check conflicts to get the list
        worktree_manager = _orchestrator._worktree_manager
        conflict_result = await worktree_manager.check_merge_conflicts(agent_id)

        if not conflict_result["has_conflicts"]:
            return JSONResponse({"status": "no_conflicts", "message": "No conflicts to resolve"})

        # Build a prompt for the agent to resolve conflicts
        conflict_files = conflict_result["conflicting_files"]
        default_message = (
            f"Your worktree branch has merge conflicts with the base branch.\n"
            f"Conflicting files:\n" + "\n".join(f"  - {f}" for f in conflict_files) + "\n\n"
            f"Please resolve these conflicts cleanly (e.g., rebase onto base branch, fix conflicts, and commit)."
        )
        message = request.message if request and request.message else default_message

        # Send the message to the agent via the orchestrator
        # We'll use handle_user_message with a mention to the specific agent
        await _orchestrator.handle_user_message(_active_task.id, f"@{agent_id} {message}")

        return JSONResponse({
            "status": "prompt_sent",
            "agent_id": agent_id,
            "conflicting_files": conflict_files,
            "message": "Agent prompted to resolve conflicts"
        })

    # ==========================================
    # P1B: DIFF INLINE REVIEW COMMENTS & FIX-COMMENTS
    # ==========================================
    @app.get("/api/worktree/{agent_id}/comments", response_model=DiffCommentsResponse)
    async def get_diff_comments(agent_id: str) -> DiffCommentsResponse:
        """Get inline review comments for an agent's worktree diff."""
        if not _orchestrator or not _active_task:
            raise HTTPException(status_code=503, detail="Server not initialized")

        reg = _orchestrator.get_agent(agent_id)
        if not reg:
            raise HTTPException(status_code=404, detail=f"Agent {agent_id} not found")

        comments_data = _active_task.metadata.get("diff_comments", {}).get(agent_id, [])
        comments = [DiffComment(**c) for c in comments_data]
        return DiffCommentsResponse(agent_id=agent_id, comments=comments)

    @app.post("/api/worktree/{agent_id}/comments", response_model=DiffCommentCreateResponse)
    async def create_diff_comment(agent_id: str, request: DiffCommentCreateRequest) -> DiffCommentCreateResponse:
        """Create a new inline review comment on an agent's worktree diff."""
        if not _orchestrator or not _active_task or not _orchestrator._db:
            raise HTTPException(status_code=503, detail="Server not initialized")

        reg = _orchestrator.get_agent(agent_id)
        if not reg:
            raise HTTPException(status_code=404, detail=f"Agent {agent_id} not found")

        comment = DiffComment(
            id=str(uuid.uuid4()),
            file=request.file,
            line=request.line,
            body=request.body,
            resolved=False,
            created_at=datetime.now(UTC).isoformat(),
        )

        diff_comments = _active_task.metadata.setdefault("diff_comments", {})
        agent_comments = diff_comments.setdefault(agent_id, [])
        agent_comments.append(comment.model_dump(mode="json"))

        await _orchestrator._db.update_task(_active_task)

        await _broadcast_raw({"type": "state", "payload": (await get_state()).model_dump(mode="json")})
        return DiffCommentCreateResponse(comment=comment)

    @app.delete("/api/worktree/{agent_id}/comments/{comment_id}")
    async def delete_diff_comment(agent_id: str, comment_id: str) -> JSONResponse:
        """Delete an inline review comment."""
        if not _orchestrator or not _active_task or not _orchestrator._db:
            raise HTTPException(status_code=503, detail="Server not initialized")

        reg = _orchestrator.get_agent(agent_id)
        if not reg:
            raise HTTPException(status_code=404, detail=f"Agent {agent_id} not found")

        diff_comments = _active_task.metadata.get("diff_comments", {})
        agent_comments = diff_comments.get(agent_id, [])
        original_len = len(agent_comments)
        agent_comments[:] = [c for c in agent_comments if c["id"] != comment_id]

        if len(agent_comments) == original_len:
            raise HTTPException(status_code=404, detail=f"Comment {comment_id} not found")

        await _orchestrator._db.update_task(_active_task)

        await _broadcast_raw({"type": "state", "payload": (await get_state()).model_dump(mode="json")})
        return JSONResponse({"status": "deleted", "comment_id": comment_id})

    @app.post("/api/worktree/{agent_id}/fix-comments", response_model=FixCommentsResponse)
    async def fix_diff_comments(agent_id: str) -> FixCommentsResponse:
        """Collect all unresolved comments and dispatch them to the agent for fixing."""
        global _active_task
        if not _orchestrator or not _active_task or not _orchestrator._db:
            raise HTTPException(status_code=503, detail="Server not initialized")

        reg = _orchestrator.get_agent(agent_id)
        if not reg:
            raise HTTPException(status_code=404, detail=f"Agent {agent_id} not found")

        # Get fresh task from DB to ensure we have latest metadata
        current_task = await _orchestrator.get_task(_active_task.id)
        if not current_task:
            raise HTTPException(status_code=404, detail="Active task not found")
        _active_task = current_task

        diff_comments = _active_task.metadata.get("diff_comments", {})
        agent_comments = diff_comments.get(agent_id, [])
        unresolved = [c for c in agent_comments if not c.get("resolved", False)]

        if not unresolved:
            raise HTTPException(status_code=400, detail="No unresolved comments to fix")

        # Ensure agent is in the task's assigned_agents (persist before sending message)
        if agent_id not in _active_task.assigned_agents:
            _active_task.assigned_agents.append(agent_id)
            await _orchestrator._db.update_task(_active_task)

        # Format structured prompt listing each file:line — comment
        lines = [f"Review comments to address in your worktree:"]
        for c in unresolved:
            lines.append(f"  - {c['file']}:{c['line']} — {c['body']}")
        prompt = "\n".join(lines)

        # Send to agent via orchestrator
        await _orchestrator.handle_user_message(_active_task.id, f"@{agent_id} {prompt}")

        # Mark comments as resolved (on the current _active_task which is the fresh one)
        for c in agent_comments:
            if not c.get("resolved", False):
                c["resolved"] = True

        await _orchestrator._db.update_task(_active_task)

        await _broadcast_raw({"type": "state", "payload": (await get_state()).model_dump(mode="json")})
        return FixCommentsResponse(status="dispatched", count=len(unresolved), agent_id=agent_id)

    # ==========================================
    # MODEL DISCOVERY ENDPOINT (Phase B)
    # ==========================================
    @app.get("/api/models/discover", response_model=ModelsDiscoverResponse)
    async def discover_models() -> ModelsDiscoverResponse:
        """Discover available models dynamically from OpenCode CLI and local Ollama, merged with static catalog."""
        # Start with static catalog as fallback
        discovered: dict[str, list[ModelInfo]] = {}
        for agent_id, models in AGENT_MODEL_CATALOG.items():
            discovered[agent_id] = [ModelInfo(id=m["id"], label=m["label"], source="static") for m in models]

        # Try to discover OpenCode models via CLI (with 3s timeout)
        try:
            proc = await asyncio.create_subprocess_exec(
                "opencode", "models", "--json",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=3.0)
                if proc.returncode == 0 and stdout:
                    opencode_models = json.loads(stdout.decode("utf-8"))
                    # opencode models returns a list of objects with id, name, etc.
                    if isinstance(opencode_models, list):
                        for agent_key in ("opencode",):
                            if agent_key not in discovered:
                                discovered[agent_key] = []
                            for m in opencode_models:
                                model_id = m.get("id") or m.get("model_id") or m.get("name")
                                label = m.get("label") or m.get("name") or model_id
                                if model_id:
                                    # Avoid duplicates
                                    existing_ids = {mi.id for mi in discovered[agent_key]}
                                    if model_id not in existing_ids:
                                        discovered[agent_key].append(ModelInfo(id=model_id, label=label, source="opencode"))
            except asyncio.TimeoutError:
                proc.kill()
                await proc.communicate()
        except (FileNotFoundError, OSError, json.JSONDecodeError):
            pass  # OpenCode CLI not available or output not parseable

        # Try to discover local Ollama models (with 3s timeout)
        try:
            async with httpx.AsyncClient(timeout=3.0) as client:
                resp = await client.get("http://127.0.0.1:11434/api/tags")
                if resp.status_code == 200:
                    data = resp.json()
                    models = data.get("models", [])
                    for agent_key in ("opencode",):
                        if agent_key not in discovered:
                            discovered[agent_key] = []
                        for m in models:
                            name = m.get("name", "")
                            if name:
                                model_id = f"ollama/{name}"
                                existing_ids = {mi.id for mi in discovered[agent_key]}
                                if model_id not in existing_ids:
                                    discovered[agent_key].append(ModelInfo(id=model_id, label=f"Ollama: {name}", source="ollama"))
        except (httpx.RequestError, httpx.TimeoutException, json.JSONDecodeError):
            pass  # Ollama not running or not reachable

        return ModelsDiscoverResponse(models=discovered)

    # ==========================================
    # PHASE C ENDPOINTS
    # ==========================================

    @app.get("/api/workspace/files", response_model=WorkspaceFilesResponse)
    async def list_workspace_files() -> WorkspaceFilesResponse:
        """Return relative file paths in the active workspace (excluding common ignore dirs, capped at 1000)."""
        if not _repo_path:
            raise HTTPException(status_code=503, detail="Server not initialized")

        ignore_dirs = {".git", "node_modules", ".venv", ".harness", "__pycache__", "dist", "build", ".idea", ".vscode", "target", "vendor"}
        files: list[str] = []

        try:
            for root, dirs, filenames in os.walk(_repo_path):
                # Modify dirs in-place to skip ignored directories
                dirs[:] = [d for d in dirs if d not in ignore_dirs and not d.startswith(".")]

                for fname in filenames:
                    if fname.startswith("."):
                        continue
                    full_path = Path(root) / fname
                    try:
                        rel_path = full_path.relative_to(_repo_path).as_posix()
                        files.append(rel_path)
                        if len(files) >= 1000:
                            break
                    except ValueError:
                        continue
                if len(files) >= 1000:
                    break
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Failed to list files: {str(e)}")

        files.sort()
        return WorkspaceFilesResponse(files=files, count=len(files))

    # ==========================================
    # WAVE 2 ENDPOINTS
    # ==========================================

    @app.get("/api/workspace/file", response_model=WorkspaceFileResponse)
    async def get_workspace_file(path: str) -> WorkspaceFileResponse:
        """Preview a single file from the workspace.
        
        Args:
            path: Relative path to the file within the repository.
            
        Returns:
            File content with metadata (lines, size).
            
        Raises:
            400: Path traversal attempt, file too large (>512KB), or binary file.
            404: File not found or path is a directory.
        """
        if not _repo_path:
            raise HTTPException(status_code=503, detail="Server not initialized")

        # Reject .git internals
        if path.startswith(".git") or "/.git/" in path:
            raise HTTPException(status_code=400, detail="Access to .git internals is not allowed")

        # Resolve and validate path
        target = (_repo_path / path).resolve()
        try:
            rel = target.relative_to(_repo_path.resolve())
        except ValueError:
            raise HTTPException(status_code=400, detail="Path traversal not allowed")
        if any(part.lower() == ".git" for part in rel.parts):
            raise HTTPException(status_code=403, detail="Access to .git internals is not allowed")

        if not target.exists():
            raise HTTPException(status_code=404, detail=f"File not found: {path}")
        if target.is_dir():
            raise HTTPException(status_code=400, detail=f"Path is a directory: {path}")

        # Check size limit (512 KB)
        size = target.stat().st_size
        if size > 512 * 1024:
            raise HTTPException(status_code=400, detail=f"File too large: {size} bytes (max 512 KB)")

        # Read first 8KB to check for binary content (null bytes)
        try:
            with open(target, "rb") as f:
                sample = f.read(8192)
                if b"\x00" in sample:
                    raise HTTPException(status_code=400, detail="Binary file cannot be previewed")
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Failed to read file: {str(e)}")

        # Read full file as text
        try:
            content = target.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            raise HTTPException(status_code=400, detail="Binary file cannot be previewed")
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Failed to read file: {str(e)}")

        lines = content.count("\n") + (1 if content else 0)
        return WorkspaceFileResponse(path=path, content=content, lines=lines, size=size)

    @app.post("/api/workspace/exec", response_model=ExecResponse)
    async def exec_workspace_command(request: ExecRequest) -> ExecResponse:
        """Execute a shell command in the workspace or agent's worktree.
        
        Args:
            command: Shell command to execute (max 2000 chars).
            target: "repo" for main repository, or agent ID for agent's worktree.
            
        Returns:
            Command execution result with exit code, output, and duration.
            
        Raises:
            400: Empty command, command too long, or agent has no worktree.
            404: Unknown agent ID.
            500: Execution failed.
        """
        if not _orchestrator:
            raise HTTPException(status_code=503, detail="Server not initialized")

        command = request.command.strip()
        if not command:
            raise HTTPException(status_code=400, detail="Command cannot be empty")
        if len(command) > 2000:
            raise HTTPException(status_code=400, detail="Command too long (max 2000 characters)")

        # Determine working directory
        target = (request.target or "repo").strip().lower()
        if target == "repo" or target == "":
            cwd = _repo_path
        else:
            reg = _orchestrator.get_agent(target)
            if not reg:
                raise HTTPException(status_code=404, detail=f"Agent '{target}' not found")
            if not reg.workdir:
                raise HTTPException(status_code=400, detail=f"Agent '{target}' has no worktree")
            cwd = Path(reg.workdir)

        # Run command with 60-second timeout
        start_time = asyncio.get_event_loop().time()
        try:
            proc = await asyncio.create_subprocess_shell(
                command,
                cwd=str(cwd),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                limit=2 * 1024 * 1024,  # 2 MB buffer
            )
            try:
                stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=60.0)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.communicate()
                elapsed = asyncio.get_event_loop().time() - start_time
                output = (stdout or b"").decode("utf-8", errors="replace")
                if len(output) > 16000:
                    output = output[:16000] + "\n... [truncated]"
                return ExecResponse(
                    command=command,
                    cwd=str(cwd),
                    exit_code=-1,
                    output=f"Command timed out after 60 seconds\n$ {command}\n{output}",
                    duration_s=round(elapsed, 2),
                )

            elapsed = asyncio.get_event_loop().time() - start_time
            output = stdout.decode("utf-8", errors="replace")
            if len(output) > 16000:
                output = output[:16000] + "\n... [truncated]"

            return ExecResponse(
                command=command,
                cwd=str(cwd),
                exit_code=proc.returncode,
                output=output,
                duration_s=round(elapsed, 2),
            )
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Failed to execute command: {str(e)}")

    @app.post("/api/workspace/attachments", response_model=AttachmentUploadResponse)
    async def upload_attachment(request: AttachmentUploadRequest) -> AttachmentUploadResponse:
        """Accept filename + base64 content, validate, save to .harness/attachments/, return metadata."""
        if not _repo_path:
            raise HTTPException(status_code=503, detail="Server not initialized")

        # Validate filename (no path traversal)
        try:
            safe_name = _validate_safe_filename(request.filename)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

        # Decode base64 content
        try:
            content = base64.b64decode(request.content_base64)
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Invalid base64 content: {str(e)}")

        # Check size limit (10 MB)
        max_size = 10 * 1024 * 1024
        if len(content) > max_size:
            raise HTTPException(status_code=413, detail=f"File too large: {len(content)} bytes (max 10 MB)")

        # Ensure attachments directory exists
        attachments_dir = _repo_path / ".harness" / "attachments"
        attachments_dir.mkdir(parents=True, exist_ok=True)

        # Handle filename collisions by appending a counter
        target_path = attachments_dir / safe_name
        counter = 1
        stem = target_path.stem
        suffix = target_path.suffix
        while target_path.exists():
            target_path = attachments_dir / f"{stem}_{counter}{suffix}"
            counter += 1

        # Write file
        try:
            target_path.write_bytes(content)
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Failed to write attachment: {str(e)}")

        relative_path = target_path.relative_to(_repo_path).as_posix()
        return AttachmentUploadResponse(
            path=str(target_path),
            relative_path=relative_path,
            size=len(content),
        )

    @app.get("/api/task/scratchpad", response_model=ScratchpadResponse)
    async def get_scratchpad() -> ScratchpadResponse:
        """Get the shared task scratchpad content."""
        if not _orchestrator or not _active_task:
            raise HTTPException(status_code=503, detail="Server not initialized")

        content = _active_task.metadata.get("scratchpad", "")
        return ScratchpadResponse(content=content)

    @app.put("/api/task/scratchpad", response_model=ScratchpadResponse)
    async def update_scratchpad(request: ScratchpadRequest) -> ScratchpadResponse:
        """Update the shared task scratchpad content (persisted via DB)."""
        global _active_task
        if not _orchestrator or not _active_task or not _orchestrator._db:
            raise HTTPException(status_code=503, detail="Server not initialized")

        current = await _orchestrator.get_task(_active_task.id)
        if current:
            _active_task = current

        _active_task.metadata["scratchpad"] = request.content
        await _orchestrator._db.update_task(_active_task)

        # Broadcast state update
        state = await get_state()
        await _broadcast_raw({"type": "state", "payload": state.model_dump(mode="json")})

        return ScratchpadResponse(content=request.content)

    @app.post("/api/worktree/{agent_id}/verify", response_model=VerifyResponse)
    async def verify_worktree(agent_id: str, request: VerifyRequest) -> VerifyResponse:
        """Run verification command in agent's worktree directory."""
        if not _orchestrator:
            raise HTTPException(status_code=503, detail="Server not initialized")

        reg = _orchestrator.get_agent(agent_id)
        if not reg:
            raise HTTPException(status_code=404, detail=f"Agent {agent_id} not found")

        if not reg.workdir:
            raise HTTPException(status_code=400, detail=f"Agent {agent_id} has no worktree")

        worktree_path = Path(reg.workdir)

        # Determine command
        if request.command:
            command = request.command
        else:
            command = _detect_verify_command(worktree_path)

        # Run command with 120s timeout
        try:
            proc = await asyncio.create_subprocess_shell(
                command,
                cwd=str(worktree_path),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=120.0)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.communicate()
                return VerifyResponse(
                    passed=False,
                    exit_code=-1,
                    command=command,
                    output=f"Command timed out after 120 seconds\n$ {command}",
                )

            output = stdout.decode("utf-8", errors="replace") + stderr.decode("utf-8", errors="replace")
            passed = proc.returncode == 0

            return VerifyResponse(
                passed=passed,
                exit_code=proc.returncode,
                command=command,
                output=output.strip(),
            )
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Failed to run verification: {str(e)}")

    @app.get("/api/workspace/status", response_model=WorkspaceStatusResponse)
    async def get_workspace_status() -> WorkspaceStatusResponse:
        """Run git status --porcelain in active repo and return branch + file statuses."""
        if not _repo_path:
            raise HTTPException(status_code=503, detail="Server not initialized")

        try:
            # Get current branch
            proc = await asyncio.create_subprocess_exec(
                "git", "rev-parse", "--abbrev-ref", "HEAD",
                cwd=str(_repo_path),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await proc.communicate()
            branch = stdout.decode("utf-8", errors="replace").strip() or "HEAD"

            # Get status
            proc = await asyncio.create_subprocess_exec(
                "git", "status", "--porcelain",
                cwd=str(_repo_path),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await proc.communicate()
            status_output = stdout.decode("utf-8", errors="replace").strip()

            files = []
            for line in status_output.splitlines():
                if not line:
                    continue
                # Format: "XY PATH" where X=index status, Y=worktree status
                status_code = line[:2]
                path = line[3:].strip()
                files.append({"path": path, "status": status_code})

            return WorkspaceStatusResponse(branch=branch, files=files)
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Failed to get workspace status: {str(e)}")

    @app.get("/api/workspace/scan-secrets", response_model=SecretScanResponse)
    async def scan_workspace_secrets() -> SecretScanResponse:
        """Scan the current working-tree and staged diffs for leaked secrets/PII.

        Returns findings with file, line, type, severity and a *redacted*
        snippet. ``clean`` is true only when there are no high-severity hits.
        """
        if not _repo_path:
            raise HTTPException(status_code=503, detail="Server not initialized")

        try:
            findings = await _scan_workspace_diff(_repo_path)
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"Failed to scan workspace: {exc}")

        high_count = len(high_severity_findings(findings))
        return SecretScanResponse(
            clean=high_count == 0,
            high_count=high_count,
            findings=findings,
        )

    @app.get("/api/workspace/hooks", response_model=HooksConfigResponse)
    async def get_hooks_config() -> HooksConfigResponse:
        """Return the current lifecycle hooks + permissions config (.harness/hooks.json)."""
        if not _repo_path:
            raise HTTPException(status_code=503, detail="Server not initialized")
        return HooksConfigResponse(**load_hooks_config(_repo_path))

    @app.put("/api/workspace/hooks", response_model=HooksConfigResponse)
    async def put_hooks_config(request: HooksConfigRequest) -> HooksConfigResponse:
        """Validate and persist lifecycle hooks + permissions config to .harness/hooks.json."""
        if not _repo_path:
            raise HTTPException(status_code=503, detail="Server not initialized")

        current = load_hooks_config(_repo_path)
        merged: dict[str, Any] = {
            "hooks": {**current["hooks"], **(request.hooks or {})},
            "permissions": {**current["permissions"], **(request.permissions or {})},
        }
        try:
            save_hooks_config(_repo_path, merged)
        except OSError as exc:
            raise HTTPException(status_code=500, detail=f"Failed to save hooks config: {exc}")
        return HooksConfigResponse(**load_hooks_config(_repo_path))

    @app.post("/api/workspace/hooks/evaluate", response_model=HookEvaluateResponse)
    async def evaluate_hooks_permission(request: HookEvaluateRequest) -> HookEvaluateResponse:
        """Evaluate granular allow / ask / deny permissions for a tool invocation."""
        if not _repo_path:
            raise HTTPException(status_code=503, detail="Server not initialized")
        return HookEvaluateResponse(
            **evaluate_tool_permission(request.tool, request.target, repo_root=_repo_path)
        )

    @app.post("/api/workspace/commit", response_model=CommitResponse)
    async def commit_workspace(request: CommitRequest) -> CommitResponse:
        """Stage selected files (or all if None) and commit with message."""
        if not _repo_path:
            raise HTTPException(status_code=503, detail="Server not initialized")

        try:
            # Stage files
            if request.files:
                # Validate paths stay inside repo and cannot inject git flags
                for f in request.files:
                    if f.startswith("-"):
                        raise HTTPException(status_code=400, detail="Invalid file path")
                    full_path = (_repo_path / f).resolve()
                    try:
                        full_path.relative_to(_repo_path.resolve())
                    except ValueError:
                        raise HTTPException(status_code=400, detail=f"Path escapes repository: {f}")

                proc = await asyncio.create_subprocess_exec(
                    "git", "add", "--", *request.files,
                    cwd=str(_repo_path),
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                await proc.communicate()
                if proc.returncode != 0:
                    raise HTTPException(status_code=500, detail="Failed to stage files")
            else:
                proc = await asyncio.create_subprocess_exec(
                    "git", "add", "-A",
                    cwd=str(_repo_path),
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                await proc.communicate()
                if proc.returncode != 0:
                    raise HTTPException(status_code=500, detail="Failed to stage all files")

            # Pre-commit secret/PII scan of the staged diff.
            if not request.allow_secrets:
                try:
                    staged_findings = await _scan_workspace_diff(
                        _repo_path, staged_only=True, strict=True
                    )
                except Exception as exc:
                    raise HTTPException(
                        status_code=500,
                        detail="Pre-commit secret scan failed; commit aborted",
                    ) from exc
                blocker = high_severity_findings(staged_findings)
                if blocker:
                    raise HTTPException(
                        status_code=400,
                        detail=_format_secret_block_detail(staged_findings),
                    )

            # Commit
            proc = await asyncio.create_subprocess_exec(
                "git", "commit", "-m", request.message,
                cwd=str(_repo_path),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await proc.communicate()
            output = stdout.decode("utf-8", errors="replace") + stderr.decode("utf-8", errors="replace")

            if proc.returncode != 0:
                # Check if nothing to commit
                if "nothing to commit" in output.lower() or "working tree clean" in output.lower():
                    raise HTTPException(status_code=400, detail="No changes to commit")
                raise HTTPException(status_code=500, detail=f"Commit failed: {output}")

            # Extract commit hash
            commit_hash = ""
            for line in output.splitlines():
                # Format: [branch hash] message
                match = re.search(r"\[[^\]]+\s+([a-f0-9]+)\]", line)
                if match:
                    commit_hash = match.group(1)
                    break
                # Fallback: look for commit hash in line
                if not commit_hash and "commit" in line.lower():
                    match = re.search(r"([a-f0-9]{7,})", line)
                    if match:
                        commit_hash = match.group(1)
                        break

            return CommitResponse(commit_hash=commit_hash or "unknown", summary=output.strip())
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Commit failed: {str(e)}")

    @app.post("/api/workspace/pr", response_model=PRResponse)
    async def create_pr(request: PRRequest) -> PRResponse:
        """Create a PR using gh CLI."""
        if not _repo_path:
            raise HTTPException(status_code=503, detail="Server not initialized")

        # Check if gh is available
        try:
            proc = await asyncio.create_subprocess_exec(
                "gh", "--version",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            await proc.communicate()
            if proc.returncode != 0:
                raise HTTPException(status_code=400, detail="GitHub CLI (gh) not installed or not in PATH")
        except FileNotFoundError:
            raise HTTPException(status_code=400, detail="GitHub CLI (gh) not installed. Install from https://cli.github.com/")

        # Check auth
        try:
            proc = await asyncio.create_subprocess_exec(
                "gh", "auth", "status",
                cwd=str(_repo_path),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            await proc.communicate()
            if proc.returncode != 0:
                raise HTTPException(status_code=400, detail="GitHub CLI not authenticated. Run 'gh auth login'")
        except Exception:
            raise HTTPException(status_code=400, detail="Failed to verify GitHub CLI authentication")

        # Create PR
        try:
            args = ["gh", "pr", "create", "--title", request.title, "--body", request.body]
            if request.base:
                args.extend(["--base", request.base])
            proc = await asyncio.create_subprocess_exec(
                *args,
                cwd=str(_repo_path),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await proc.communicate()
            output = stdout.decode("utf-8", errors="replace").strip()
            error_output = stderr.decode("utf-8", errors="replace").strip()

            if proc.returncode != 0:
                raise HTTPException(status_code=400, detail=f"PR creation failed: {error_output or output}")

            # Parse PR URL and number from output
            pr_url = ""
            pr_number = 0
            for line in output.splitlines():
                if "github.com" in line and "/pull/" in line:
                    pr_url = line.strip()
                    match = re.search(r"/pull/(\d+)", line)
                    if match:
                        pr_number = int(match.group(1))
                    break

            return PRResponse(url=pr_url, number=pr_number)
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"PR creation failed: {str(e)}")

    @app.get("/api/workspace/pr/status", response_model=PRStatusResponse)
    async def get_pr_status() -> PRStatusResponse:
        """Get GitHub PR status for the current branch using gh CLI.

        Returns HTTP 200 with available=False if gh is not installed, not authenticated,
        or no PR exists for the current branch. Never returns 500.
        """
        if not _repo_path:
            raise HTTPException(status_code=503, detail="Server not initialized")

        try:
            # Check if gh is available
            proc = await asyncio.create_subprocess_exec(
                "gh", "--version",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            await proc.communicate()
            if proc.returncode != 0:
                return PRStatusResponse(available=False, reason="GitHub CLI (gh) not installed or not in PATH")

            # Check auth
            proc = await asyncio.create_subprocess_exec(
                "gh", "auth", "status",
                cwd=str(_repo_path),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            await proc.communicate()
            if proc.returncode != 0:
                return PRStatusResponse(available=False, reason="GitHub CLI not authenticated")

            # Get current branch
            proc = await asyncio.create_subprocess_exec(
                "git", "rev-parse", "--abbrev-ref", "HEAD",
                cwd=str(_repo_path),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, _ = await proc.communicate()
            branch = stdout.decode("utf-8", errors="replace").strip()
            if not branch or branch == "HEAD":
                return PRStatusResponse(available=False, reason="No branch (detached HEAD)")

            # Check for PR on this branch with 8s timeout
            try:
                proc = await asyncio.create_subprocess_exec(
                    "gh", "pr", "view", "--json", "number,title,state,url,reviewDecision,statusCheckRollup",
                    cwd=str(_repo_path),
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                try:
                    stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=8.0)
                except asyncio.TimeoutError:
                    proc.kill()
                    await proc.communicate()
                    return PRStatusResponse(available=False, reason="gh pr view timed out (8s)")

                if proc.returncode != 0:
                    error_msg = stderr.decode("utf-8", errors="replace").strip()
                    if "no pull requests found" in error_msg.lower() or "could not resolve" in error_msg.lower():
                        return PRStatusResponse(available=False, reason="No PR found for current branch")
                    return PRStatusResponse(available=False, reason=f"gh pr view failed: {error_msg}")

                output = stdout.decode("utf-8", errors="replace").strip()
                if not output:
                    return PRStatusResponse(available=False, reason="No PR data returned")

                import json
                pr_data = json.loads(output)
                return PRStatusResponse(available=True, pr=pr_data)

            except FileNotFoundError:
                return PRStatusResponse(available=False, reason="GitHub CLI (gh) not found")
            except json.JSONDecodeError:
                return PRStatusResponse(available=False, reason="Failed to parse gh output")

        except Exception as e:
            return PRStatusResponse(available=False, reason=f"Unexpected error: {str(e)}")

    @app.get("/api/agents/presets", response_model=AgentPresetsResponse)
    async def get_agent_presets() -> AgentPresetsResponse:
        """Return built-in agent presets with recommended role prompts and default models."""
        return AgentPresetsResponse(presets=AGENT_PRESETS)

    @app.post("/api/agents/custom", response_model=CustomAgentResponse)
    async def create_custom_agent(request: CustomAgentRequest) -> CustomAgentResponse:
        """Create a custom agent profile, register it live, persist to .harness/agents.json."""
        if not _orchestrator or not _repo_path:
            raise HTTPException(status_code=503, detail="Server not initialized")

        # Validate agent ID is unique
        if _orchestrator.get_agent(request.id):
            raise HTTPException(status_code=400, detail=f"Agent '{request.id}' already exists")

        # Map adapter string to class
        adapter_map = {
            "antigravity": AntigravityAdapter,
            "opencode": OpenCodeAdapter,
            "copilot": CopilotAdapter,
            "claude": ClaudeCodeAdapter,
            "mock": MockAdapter,
        }
        adapter_cls = adapter_map.get(request.adapter)
        if not adapter_cls:
            raise HTTPException(status_code=400, detail=f"Unknown adapter: {request.adapter}")

        # Map permission string
        permission_map = {
            "read_only": PermissionProfile.READ_ONLY,
            "worktree_write": PermissionProfile.WORKTREE_WRITE,
            "ask_approval": PermissionProfile.ASK_APPROVAL,
            "turbo": PermissionProfile.TURBO,
        }
        permission = permission_map[request.permission]

        # Create agent config
        cfg = AgentConfig(
            id=request.id,
            name=request.name,
            role=request.role,
            permission_profile=permission,
            model=request.model,
        )

        # Register agent live (register_agent starts the adapter in its own workdir,
        # so multiple OpenCode agents run independently in parallel with separate
        # worktrees & sessions).
        try:
            await _orchestrator.register_agent(cfg, adapter_cls(cfg))
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Failed to register agent: {str(e)}")

        # Add to active task
        global _active_task
        if _active_task and _orchestrator._db:
            current = await _orchestrator.get_task(_active_task.id)
            if current:
                _active_task = current
            if request.id not in _active_task.assigned_agents:
                _active_task.assigned_agents.append(request.id)
                await _orchestrator._db.update_task(_active_task)

        # Persist to .harness/agents.json and refresh the session index
        custom_agents = _load_custom_agents_config(_repo_path)
        # Remove any existing with same ID
        custom_agents = [a for a in custom_agents if a.get("id") != request.id]
        custom_agents.append({
            "id": request.id,
            "name": request.name,
            "adapter": request.adapter,
            "model": request.model,
            "role": request.role,
            "permission": request.permission,
        })
        _save_custom_agents_config(_repo_path, custom_agents)
        await _sync_session_index()

        # Broadcast updated state
        state = await get_state()
        await _broadcast_raw({"type": "state", "payload": state.model_dump(mode="json")})

        return CustomAgentResponse(
            agent_id=request.id,
            name=request.name,
            status="registered",
        )

    # ==========================================
    # PHASE D: WORKFLOWS (Pipeline & Arena)
    # ==========================================

    # In-memory storage for workflow runs
    _pipeline_runs: dict[str, dict[str, Any]] = {}
    _arena_runs: dict[str, dict[str, Any]] = {}

    @app.post("/api/workflows/pipeline", response_model=PipelineResponse)
    async def create_pipeline_workflow(request: PipelineRequest) -> PipelineResponse:
        """Start a Plan → Implement → Review pipeline workflow."""
        if not _orchestrator or not _active_task:
            raise HTTPException(status_code=503, detail="Server not initialized")

        # Get available agents
        agents = {reg.config.id: reg for reg in _orchestrator.list_agents()}
        if not agents:
            raise HTTPException(status_code=400, detail="No agents registered")

        # Resolve agent IDs (use defaults if not specified)
        planner_id = request.planner_agent
        implementer_id = request.implementer_agent
        reviewer_id = request.reviewer_agent

        # Default to first available agents if not specified
        agent_ids = list(agents.keys())
        if not planner_id:
            planner_id = agent_ids[0]
        if not implementer_id:
            implementer_id = agent_ids[0] if len(agent_ids) == 1 else agent_ids[1] if len(agent_ids) > 1 else agent_ids[0]
        if not reviewer_id:
            reviewer_id = agent_ids[2] if len(agent_ids) > 2 else (agent_ids[1] if len(agent_ids) > 1 else agent_ids[0])

        # Validate all agents exist
        for aid, label in [(planner_id, "planner"), (implementer_id, "implementer"), (reviewer_id, "reviewer")]:
            if aid not in agents:
                raise HTTPException(status_code=404, detail=f"{label.capitalize()} agent '{aid}' not found")

        workflow_id = str(uuid.uuid4())
        now = datetime.now(UTC).isoformat()

        # Initialize pipeline stages
        stages = [
            PipelineStage(
                name="Plan",
                agent_id=planner_id,
                agent_name=agents[planner_id].config.name,
                status="pending",
                prompt=f"Create a detailed implementation plan for: {request.prompt}\n\nOutput a clear, step-by-step plan with file names, function signatures, and key considerations.",
            ),
            PipelineStage(
                name="Implement",
                agent_id=implementer_id,
                agent_name=agents[implementer_id].config.name,
                status="pending",
                prompt=None,  # Will be filled after Plan stage
            ),
            PipelineStage(
                name="Review",
                agent_id=reviewer_id,
                agent_name=agents[reviewer_id].config.name,
                status="pending",
                prompt=None,  # Will be filled after Implement stage
            ),
        ]

        _pipeline_runs[workflow_id] = {
            "workflow_id": workflow_id,
            "status": "running",
            "stages": stages,
            "created_at": now,
            "updated_at": now,
            "task_id": _active_task.id,
            "original_prompt": request.prompt,
        }

        # Start pipeline execution in background
        asyncio.create_task(_run_pipeline_workflow(workflow_id, request.prompt))

        return PipelineResponse(
            workflow_id=workflow_id,
            status="running",
            stages=stages,
        )

    async def _run_pipeline_workflow(workflow_id: str, original_prompt: str) -> None:
        """Execute the pipeline workflow stages sequentially."""
        if workflow_id not in _pipeline_runs:
            return

        run = _pipeline_runs[workflow_id]
        task_id = run["task_id"]
        stages = run["stages"]

        try:
            # Stage 1: Plan
            plan_stage = stages[0]
            plan_stage.status = "running"
            plan_stage.started_at = datetime.now(UTC).isoformat()
            run["updated_at"] = datetime.now(UTC).isoformat()
            await _broadcast_raw({"type": "workflow_stage", "payload": {"workflow_id": workflow_id, "stage": plan_stage.model_dump(mode="json")}})

            plan_prompt = plan_stage.prompt or original_prompt
            plan_message = await _orchestrator.handle_user_message(task_id, f"@{plan_stage.agent_id} {plan_prompt}")
            # Wait for response (poll messages)
            await asyncio.sleep(0.5)
            plan_response = await _get_latest_agent_message(task_id, plan_stage.agent_id)
            plan_stage.response = plan_response
            plan_stage.status = "completed" if plan_response else "failed"
            plan_stage.completed_at = datetime.now(UTC).isoformat()
            run["updated_at"] = datetime.now(UTC).isoformat()
            await _broadcast_raw({"type": "workflow_stage", "payload": {"workflow_id": workflow_id, "stage": plan_stage.model_dump(mode="json")}})

            if not plan_response:
                run["status"] = "failed"
                return

            # Stage 2: Implement
            impl_stage = stages[1]
            impl_stage.prompt = f"Implement the following plan:\n\n{plan_response}\n\nWrite clean, complete code. Output only the implementation."
            impl_stage.status = "running"
            impl_stage.started_at = datetime.now(UTC).isoformat()
            run["updated_at"] = datetime.now(UTC).isoformat()
            await _broadcast_raw({"type": "workflow_stage", "payload": {"workflow_id": workflow_id, "stage": impl_stage.model_dump(mode="json")}})

            impl_message = await _orchestrator.handle_user_message(task_id, f"@{impl_stage.agent_id} {impl_stage.prompt}")
            await asyncio.sleep(0.5)
            impl_response = await _get_latest_agent_message(task_id, impl_stage.agent_id)
            impl_stage.response = impl_response
            impl_stage.status = "completed" if impl_response else "failed"
            impl_stage.completed_at = datetime.now(UTC).isoformat()
            run["updated_at"] = datetime.now(UTC).isoformat()
            await _broadcast_raw({"type": "workflow_stage", "payload": {"workflow_id": workflow_id, "stage": impl_stage.model_dump(mode="json")}})

            if not impl_response:
                run["status"] = "failed"
                return

            # Stage 3: Review
            review_stage = stages[2]
            review_stage.prompt = f"Review the following implementation:\n\n{impl_response}\n\nProvide feedback on correctness, style, security, and maintainability. Approve or request changes."
            review_stage.status = "running"
            review_stage.started_at = datetime.now(UTC).isoformat()
            run["updated_at"] = datetime.now(UTC).isoformat()
            await _broadcast_raw({"type": "workflow_stage", "payload": {"workflow_id": workflow_id, "stage": review_stage.model_dump(mode="json")}})

            review_message = await _orchestrator.handle_user_message(task_id, f"@{review_stage.agent_id} {review_stage.prompt}")
            await asyncio.sleep(0.5)
            review_response = await _get_latest_agent_message(task_id, review_stage.agent_id)
            review_stage.response = review_response
            review_stage.status = "completed" if review_response else "failed"
            review_stage.completed_at = datetime.now(UTC).isoformat()
            run["updated_at"] = datetime.now(UTC).isoformat()
            await _broadcast_raw({"type": "workflow_stage", "payload": {"workflow_id": workflow_id, "stage": review_stage.model_dump(mode="json")}})

            run["status"] = "completed"
            run["updated_at"] = datetime.now(UTC).isoformat()
            await _broadcast_raw({"type": "workflow_complete", "payload": {"workflow_id": workflow_id, "status": "completed"}})

        except Exception as exc:
            run["status"] = "failed"
            run["updated_at"] = datetime.now(UTC).isoformat()
            for stage in stages:
                if stage.status == "running":
                    stage.status = "failed"
                    stage.error = str(exc)
            await _broadcast_raw({"type": "workflow_complete", "payload": {"workflow_id": workflow_id, "status": "failed", "error": str(exc)}})

    async def _get_latest_agent_message(task_id: str, agent_id: str) -> str | None:
        """Get the latest message from a specific agent in a task."""
        if not _orchestrator or not _orchestrator._db:
            return None
        messages = await _orchestrator._db.list_messages(task_id, limit=50)
        for msg in reversed(messages):  # Most recent first
            if msg.sender == agent_id:
                return msg.content
        return None

    @app.post("/api/workflows/arena", response_model=ArenaResponse)
    async def create_arena_workflow(request: ArenaRequest) -> ArenaResponse:
        """Start an Arena (Best-of-N) workflow running the same prompt on multiple agents in parallel."""
        if not _orchestrator or not _active_task:
            raise HTTPException(status_code=503, detail="Server not initialized")

        # Validate agents exist
        agents = {reg.config.id: reg for reg in _orchestrator.list_agents()}
        for agent_id in request.agents:
            if agent_id not in agents:
                raise HTTPException(status_code=404, detail=f"Agent '{agent_id}' not found")

        if len(request.agents) < 2:
            raise HTTPException(status_code=400, detail="Arena requires at least 2 agents")

        arena_id = str(uuid.uuid4())
        now = datetime.now(UTC).isoformat()

        arena_agents = []
        for agent_id in request.agents:
            reg = agents[agent_id]
            arena_agents.append(ArenaAgentResult(
                agent_id=agent_id,
                agent_name=reg.config.name,
                status="pending",
            ))

        _arena_runs[arena_id] = {
            "arena_id": arena_id,
            "status": "running",
            "agents": arena_agents,
            "winner_agent": None,
            "created_at": now,
            "updated_at": now,
            "task_id": _active_task.id,
            "prompt": request.prompt,
        }

        # Start arena execution in background
        asyncio.create_task(_run_arena_workflow(arena_id, request.prompt, request.agents))

        return ArenaResponse(
            arena_id=arena_id,
            status="running",
            agents=arena_agents,
        )

    async def _run_arena_workflow(arena_id: str, prompt: str, agent_ids: list[str]) -> None:
        """Execute the arena workflow - run prompt on all agents in parallel."""
        if arena_id not in _arena_runs:
            return

        run = _arena_runs[arena_id]
        task_id = run["task_id"]
        arena_agents = run["agents"]

        async def run_agent(agent_idx: int, agent_id: str) -> None:
            agent_result = arena_agents[agent_idx]
            agent_result.status = "running"
            run["updated_at"] = datetime.now(UTC).isoformat()
            await _broadcast_raw({"type": "arena_update", "payload": {"arena_id": arena_id, "agent": agent_result.model_dump(mode="json")}})

            start_time = asyncio.get_event_loop().time()
            try:
                # Send prompt to agent
                await _orchestrator.handle_user_message(task_id, f"@{agent_id} {prompt}")
                # Wait for response
                await asyncio.sleep(0.5)
                response = await _get_latest_agent_message(task_id, agent_id)
                end_time = asyncio.get_event_loop().time()

                if response:
                    agent_result.response = response
                    agent_result.duration_s = round(end_time - start_time, 2)
                    agent_result.status = "completed"
                    # Get diff if worktree exists
                    reg = _orchestrator.get_agent(agent_id)
                    if reg and reg.workdir:
                        try:
                            wm = _orchestrator._worktree_manager
                            if wm:
                                diff_text = await wm.get_diff(agent_id)
                                if diff_text:
                                    agent_result.diff = diff_text
                        except Exception:
                            pass
                    # Estimate tokens (rough approximation)
                    agent_result.tokens = int(len(response.split()) * 1.3)  # rough estimate
                else:
                    agent_result.status = "failed"
                    agent_result.error = "No response received"
            except Exception as exc:
                agent_result.status = "failed"
                agent_result.error = str(exc)
            finally:
                run["updated_at"] = datetime.now(UTC).isoformat()
                await _broadcast_raw({"type": "arena_update", "payload": {"arena_id": arena_id, "agent": agent_result.model_dump(mode="json")}})

        # Run all agents in parallel
        await asyncio.gather(*[run_agent(i, aid) for i, aid in enumerate(agent_ids)])

        run["status"] = "completed"
        run["updated_at"] = datetime.now(UTC).isoformat()
        await _broadcast_raw({"type": "arena_complete", "payload": {"arena_id": arena_id, "status": "completed"}})

    @app.get("/api/workflows/arena/{arena_id}", response_model=ArenaStatusResponse)
    async def get_arena_status(arena_id: str) -> ArenaStatusResponse:
        """Get the status of an arena workflow."""
        if arena_id not in _arena_runs:
            raise HTTPException(status_code=404, detail=f"Arena '{arena_id}' not found")
        run = _arena_runs[arena_id]
        return ArenaStatusResponse(**run)

    @app.post("/api/workflows/arena/{arena_id}/pick", response_model=ArenaPickResponse)
    async def pick_arena_winner(arena_id: str, request: ArenaPickRequest) -> ArenaPickResponse:
        """Pick a winner in an arena run and optionally merge/discard worktrees."""
        if arena_id not in _arena_runs:
            raise HTTPException(status_code=404, detail=f"Arena '{arena_id}' not found")

        run = _arena_runs[arena_id]
        if run["status"] != "completed":
            raise HTTPException(status_code=400, detail="Arena not yet completed")

        # Validate winner is one of the participants
        winner_found = False
        for agent_result in run["agents"]:
            if agent_result.agent_id == request.winner_agent:
                winner_found = True
                break
        if not winner_found:
            raise HTTPException(status_code=400, detail=f"Winner agent '{request.winner_agent}' not in arena participants")

        run["winner_agent"] = request.winner_agent
        merged = False
        discarded: list[str] = []

        # Handle worktree operations
        if request.merge:
            reg = _orchestrator.get_agent(request.winner_agent)
            if reg and reg.workdir:
                try:
                    wm = _orchestrator._worktree_manager
                    if wm:
                        hook_res = await _run_premerge_hooks(request.winner_agent, Path(reg.workdir))
                        if not hook_res["passed"]:
                            raise HTTPException(
                                status_code=400,
                                detail=_format_hook_block_detail("PreMerge", hook_res),
                            )
                        await wm.merge_worktree(request.winner_agent)
                        merged = True
                except HTTPException:
                    raise
                except Exception as exc:
                    # Log but don't fail the pick
                    pass

        if request.discard_losers:
            for agent_result in run["agents"]:
                if agent_result.agent_id != request.winner_agent:
                    reg = _orchestrator.get_agent(agent_result.agent_id)
                    if reg and reg.workdir:
                        try:
                            wm = _orchestrator._worktree_manager
                            if wm:
                                await wm.discard_worktree(agent_result.agent_id)
                                discarded.append(agent_result.agent_id)
                        except Exception:
                            pass

        run["updated_at"] = datetime.now(UTC).isoformat()
        await _broadcast_raw({"type": "arena_pick", "payload": {"arena_id": arena_id, "winner": request.winner_agent, "merged": merged, "discarded": discarded}})

        summary = f"Winner: {request.winner_agent}"
        if merged:
            summary += " (worktree merged)"
        if discarded:
            summary += f"; discarded: {', '.join(discarded)}"

        return ArenaPickResponse(
            arena_id=arena_id,
            winner_agent=request.winner_agent,
            merged=merged,
            discarded=discarded,
            summary=summary,
        )

    # ==========================================
    # AUTONOMOUS /goal (Verify-Until-Pass Loop)
    # ==========================================

    # In-memory storage for goal runs
    _goal_runs: dict[str, dict[str, Any]] = {}

    def _goal_payload(run: dict[str, Any]) -> dict[str, Any]:
        """Serialize a goal run for API/WebSocket responses."""
        return {
            "goal_id": run["goal_id"],
            "status": run["status"],
            "agent_id": run["agent_id"],
            "iterations": list(run["iterations"]),
            "passed": run["passed"],
            "max_iterations": run["max_iterations"],
            "verify_command": run.get("verify_command"),
            "prompt": run.get("prompt"),
        }

    async def _run_goal_loop(goal_id: str) -> None:
        """Drive an autonomous verify-until-pass loop until tests pass or budget is exhausted."""
        run = _goal_runs.get(goal_id)
        if run is None or not _orchestrator or not _active_task:
            return

        agent_id: str = run["agent_id"]
        task_id: str = run["task_id"]
        prompt: str = run["prompt"]
        max_iterations: int = run["max_iterations"]

        # Resolve the verification command once, relative to the agent's worktree (if any).
        reg = _orchestrator.get_agent(agent_id)
        cwd = Path(reg.workdir) if reg and reg.workdir else (_repo_path or Path.cwd())

        async def finish(status: str, passed: bool) -> None:
            run["status"] = status
            run["passed"] = passed
            run["updated_at"] = datetime.now(UTC).isoformat()
            await _broadcast_raw({"type": "goal_update", "payload": _goal_payload(run)})

        try:
            try:
                command = run["verify_command"] or _detect_verify_command(cwd)
            except Exception as exc:  # pragma: no cover - defensive
                run["iterations"].append(
                    {
                        "iteration": 1,
                        "passed": False,
                        "exit_code": -1,
                        "command": run["verify_command"] or "",
                        "output_preview": f"[preflight error] {exc}",
                    }
                )
                await finish("failed", False)
                return

            last_command = command
            for iteration in range(1, max_iterations + 1):
                # Check if goal was stopped externally before each iteration
                if run.get("status") != "running":
                    return
                
                # 1. Dispatch the goal prompt (or the failing verification output to fix).
                if iteration == 1:
                    content = f"@{agent_id} /goal {prompt}"
                else:
                    prev = run["iterations"][-1] if run["iterations"] else {}
                    prev_output = str(prev.get("output_preview", ""))
                    content = (
                        f"@{agent_id} /goal Verification failed on the previous iteration "
                        f"(exit code {prev.get('exit_code', '?')}). "
                        f"Fix the code so the checks pass.\n\n"
                        f"Command: {last_command}\n"
                        f"Output:\n{prev_output}"
                    )

                dispatch_error: str | None = None
                try:
                    await _orchestrator.handle_user_message(task_id, content)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    dispatch_error = str(exc)

                # Give the adapter a moment to flush its response before verifying.
                await asyncio.sleep(0.2)

                # Check if goal was stopped during dispatch/sleep
                if run.get("status") != "running":
                    return

                # 2. Run the verification command with a 60s timeout.
                exit_code = -1
                output = ""
                try:
                    proc = await asyncio.create_subprocess_shell(
                        last_command,
                        cwd=str(cwd),
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.STDOUT,
                        limit=2 * 1024 * 1024,
                    )
                    try:
                        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=60.0)
                        exit_code = proc.returncode if proc.returncode is not None else -1
                        output = (stdout or b"").decode("utf-8", errors="replace")
                    except asyncio.TimeoutError:
                        proc.kill()
                        await proc.communicate()
                        exit_code = -1
                        output = f"Command timed out after 60 seconds\n$ {last_command}"
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    exit_code = -1
                    output = f"[preflight error] {exc}"

                output_stripped = output.strip()
                output_preview = output_stripped[:1500] if output_stripped else "(no output)"
                passed = exit_code == 0 and dispatch_error is None
                if dispatch_error:
                    output_preview = f"[dispatch error] {dispatch_error}\n{output_preview}"

                # 3. Record evidence.
                run["iterations"].append(
                    {
                        "iteration": iteration,
                        "passed": passed,
                        "exit_code": exit_code,
                        "command": last_command,
                        "output_preview": output_preview,
                    }
                )

                # Persist latest evidence into the active task metadata.
                try:
                    if _active_task is not None and _orchestrator._db is not None:
                        current = await _orchestrator.get_task(_active_task.id)
                        if current is not None:
                            current.metadata["goal_evidence"] = {
                                "goal_id": goal_id,
                                "iteration": iteration,
                                "passed": passed,
                                "exit_code": exit_code,
                                "command": last_command,
                                "output_preview": output_preview,
                            }
                            await _orchestrator._db.update_task(current)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    pass

                # Check if goal was stopped before broadcasting/finishing
                if run.get("status") != "running":
                    return

                # 4. Broadcast live update.
                run["updated_at"] = datetime.now(UTC).isoformat()
                await _broadcast_raw({"type": "goal_update", "payload": _goal_payload(run)})

                # 5. Stop as soon as verification passes.
                if passed:
                    await finish("completed", True)
                    return

            # Final check before marking as failed
            if run.get("status") == "running":
                await finish("failed", False)
        except asyncio.CancelledError:
            if run.get("status") == "running":
                run["status"] = "failed"
                run["updated_at"] = datetime.now(UTC).isoformat()
            raise

    @app.post("/api/workflows/goal", response_model=GoalStatusResponse)
    async def create_goal_workflow(request: GoalRequest) -> GoalStatusResponse:
        """Start an autonomous verify-until-pass loop for the given prompt."""
        if not _orchestrator or not _active_task:
            raise HTTPException(status_code=503, detail="Server not initialized")

        agents = {reg.config.id: reg for reg in _orchestrator.list_agents()}
        if not agents:
            raise HTTPException(status_code=400, detail="No agents registered")

        agent_id = request.agent_id or next(iter(agents))
        if agent_id not in agents:
            raise HTTPException(status_code=404, detail=f"Agent '{agent_id}' not found")

        goal_id = str(uuid.uuid4())
        now = datetime.now(UTC).isoformat()
        _goal_runs[goal_id] = {
            "goal_id": goal_id,
            "status": "running",
            "agent_id": agent_id,
            "iterations": [],
            "passed": False,
            "max_iterations": request.max_iterations,
            "verify_command": request.verify_command,
            "created_at": now,
            "updated_at": now,
            "task_id": _active_task.id,
            "prompt": request.prompt,
        }

        bg_task = asyncio.create_task(_run_goal_loop(goal_id))
        _orchestrator.track_background_task(bg_task)

        return GoalStatusResponse(**_goal_payload(_goal_runs[goal_id]))

    @app.get("/api/workflows/goals")
    async def list_goals() -> JSONResponse:
        """List all recent/active goal runs."""
        runs = []
        for run in _goal_runs.values():
            runs.append(_goal_payload(run))
        # Sort by created_at descending (newest first)
        runs.sort(key=lambda r: r.get("created_at", ""), reverse=True)
        return JSONResponse({"goals": runs})

    @app.get("/api/workflows/goal/{goal_id}", response_model=GoalStatusResponse)
    async def get_goal_status(goal_id: str) -> GoalStatusResponse:
        """Get the status and iteration evidence of a goal run."""
        run = _goal_runs.get(goal_id)
        if run is None:
            raise HTTPException(status_code=404, detail=f"Goal '{goal_id}' not found")
        return GoalStatusResponse(**_goal_payload(run))

    @app.post("/api/workflows/goal/{goal_id}/stop")
    async def stop_goal(goal_id: str) -> JSONResponse:
        """Stop a running goal loop and broadcast goal_update with status='stopped'."""
        run = _goal_runs.get(goal_id)
        if run is None:
            raise HTTPException(status_code=404, detail=f"Goal '{goal_id}' not found")

        if run["status"] != "running":
            return JSONResponse({"status": "already_stopped", "goal_id": goal_id, "current_status": run["status"]})

        run["status"] = "stopped"
        run["passed"] = False
        run["updated_at"] = datetime.now(UTC).isoformat()
        await _broadcast_raw({"type": "goal_update", "payload": _goal_payload(run)})

        return JSONResponse({"status": "stopped", "goal_id": goal_id})

    @app.get("/api/workflows/{workflow_id}", response_model=PipelineStatusResponse)
    async def get_pipeline_status(workflow_id: str) -> PipelineStatusResponse:
        """Get the status of a pipeline workflow."""
        if workflow_id not in _pipeline_runs:
            raise HTTPException(status_code=404, detail=f"Workflow '{workflow_id}' not found")
        run = _pipeline_runs[workflow_id]
        return PipelineStatusResponse(**run)

    # ==========================================
    # P1A: SHADOW REVIEW & COUNCIL MODE
    # ==========================================

    @app.post("/api/workflows/shadow-review", response_model=ShadowReviewResponse)
    async def shadow_review(request: ShadowReviewRequest) -> ShadowReviewResponse:
        """Run a silent bug/security/edge-case review on an agent's current diff."""
        if not _orchestrator:
            raise HTTPException(status_code=503, detail="Server not initialized")

        agents = {reg.config.id: reg for reg in _orchestrator.list_agents()}
        target_reg = agents.get(request.agent_id)
        if target_reg is None:
            raise HTTPException(status_code=404, detail=f"Agent '{request.agent_id}' not found")

        if request.reviewer_agent:
            if request.reviewer_agent not in agents:
                raise HTTPException(
                    status_code=404, detail=f"Reviewer agent '{request.reviewer_agent}' not found"
                )
            reviewer_id = request.reviewer_agent
        else:
            reviewer_id = next((aid for aid in agents if aid != request.agent_id), request.agent_id)

        # Fetch the agent's worktree diff, or the current repo git diff when it has none.
        diff_text = ""
        if target_reg.workdir and _orchestrator._worktree_manager:
            try:
                diff_text = await _orchestrator._worktree_manager.get_diff(request.agent_id)
            except Exception:
                diff_text = ""
        if not diff_text:
            repo_root = _repo_path or Path.cwd()
            diff_text = await _git_diff(repo_root, staged=False)
            if not diff_text:
                diff_text = "\n".join(await _git_untracked_diffs(repo_root))

        secret_findings = scan_text_for_secrets(diff_text)
        diff_lines = len(diff_text.splitlines())

        review = ""
        capped_diff = diff_text[:6000] if diff_text else "(empty diff)"
        if diff_text.strip() and reviewer_id in agents:
            prompt = (
                "You are a silent shadow reviewer. Review the following unified diff for "
                "bugs, security issues, and edge cases only. Be concise: list at most 5 "
                "findings, each as '- <severity>: <file:line-ish> <issue>'. If the diff "
                "looks safe, reply 'No issues found.'\n\n"
                "```diff\n"
                f"{capped_diff}\n"
                "```"
            )
            review = await _safe_call_agent_directly(reviewer_id, prompt)
        elif not diff_text.strip():
            review = "No changes to review."

        lowered = review.lower()
        clean_markers = ("no issues found", "no issues", "looks good", "lgtm")
        review_ok = any(lowered.strip().startswith(m) for m in clean_markers) or (
            not review.strip()
        )
        has_secrets = len(high_severity_findings(secret_findings)) > 0
        has_issues = has_secrets or (bool(diff_text.strip()) and not review_ok)

        return ShadowReviewResponse(
            agent_id=request.agent_id,
            reviewer_agent=reviewer_id,
            diff_lines=diff_lines,
            secret_findings=secret_findings,
            review=review.strip() or "(no review produced)",
            has_issues=has_issues,
        )

    _council_runs: dict[str, dict[str, Any]] = {}

    def _resolve_council_agents(requested: list[str] | None, available: list[str]) -> list[str]:
        """Resolve the participating agent IDs for a council run (>= 2 when possible)."""
        if requested:
            selected: list[str] = []
            for aid in requested:
                if aid not in available:
                    raise HTTPException(status_code=404, detail=f"Agent '{aid}' not found")
                if aid not in selected:
                    selected.append(aid)
            if len(selected) < 2:
                raise HTTPException(status_code=400, detail="Council requires at least 2 agents")
            return selected[:4]
        if len(available) >= 2:
            return available[:4]
        return available * 2 if available else []

    def _build_council_synthesis(prompt: str, opinions: list[dict[str, Any]]) -> str:
        """Produce a structured markdown synthesis combining agent key points."""
        lines = ["## Council Synthesis", "", f"**Question:** {prompt}", ""]
        lines.append(f"{len(opinions)} agent(s) contributed. Key points:")
        lines.append("")
        for op in opinions:
            first_lines = [ln.strip() for ln in str(op["opinion"]).splitlines() if ln.strip()][:2]
            gist = " ".join(first_lines)[:280] or "(no opinion)"
            lines.append(f"- **{op['agent_name']}**: {gist}")
        lines.append("")
        if len(opinions) == 1:
            lines.append("**Recommendation:** Adopt the single available opinion; seek a second perspective when possible.")
        else:
            lines.append(
                "**Recommendation:** Converge on overlapping points above; where agents disagree, "
                "favor the option favored by the majority and validate risky assumptions with tests."
            )
        return "\n".join(lines)

    @app.post("/api/workflows/council", response_model=CouncilStatusResponse)
    async def create_council(request: CouncilRequest) -> CouncilStatusResponse:
        """Ask multiple agents the same prompt in parallel and synthesize a recommendation."""
        if not _orchestrator:
            raise HTTPException(status_code=503, detail="Server not initialized")

        agents = {reg.config.id: reg for reg in _orchestrator.list_agents()}
        if not agents:
            raise HTTPException(status_code=400, detail="No agents registered")

        selected = _resolve_council_agents(request.agents, list(agents.keys()))
        if len(selected) < 2 and not request.agents:
            raise HTTPException(status_code=400, detail="Council requires at least 2 agents")

        synthesizer = request.synthesizer_agent
        if synthesizer is not None and synthesizer not in agents:
            raise HTTPException(status_code=404, detail=f"Synthesizer agent '{synthesizer}' not found")
        if synthesizer is None:
            synthesizer = next((aid for aid in selected if aid in agents), None)

        council_id = str(uuid.uuid4())
        now = datetime.now(UTC).isoformat()
        _council_runs[council_id] = {
            "council_id": council_id,
            "status": "running",
            "prompt": request.prompt,
            "opinions": [],
            "synthesis": "",
            "created_at": now,
        }
        await _broadcast_raw({"type": "council_update", "payload": {"council_id": council_id, "status": "running"}})

        async def ask(agent_id: str) -> dict[str, Any]:
            start = asyncio.get_event_loop().time()
            opinion = await _safe_call_agent_directly(
                agent_id,
                f"Council question: {request.prompt}\n\n"
                "Give a concise architectural opinion: your recommendation, rationale, "
                "and the main risk in 4-6 sentences.",
            )
            elapsed = asyncio.get_event_loop().time() - start
            return {
                "agent_id": agent_id,
                "agent_name": agents[agent_id].config.name,
                "opinion": opinion.strip(),
                "duration_s": round(elapsed, 2),
            }

        opinions = list(await asyncio.gather(*(ask(aid) for aid in selected)))

        opinions_text = "\n\n".join(
            f"### {op['agent_name']} ({op['agent_id']})\n{op['opinion']}" for op in opinions
        )
        synthesis = ""
        if synthesizer and synthesizer in agents:
            synthesis = await _safe_call_agent_directly(
                synthesizer,
                "You are the council synthesizer. Combine these agent opinions into a "
                "concise unified architectural recommendation (max 8 bullet points, end "
                "with a single clear 'Recommendation:' line).\n\n"
                f"Question: {request.prompt}\n\n{opinions_text}",
            )
        if not synthesis.strip() or synthesis.strip().startswith("(agent error"):
            synthesis = _build_council_synthesis(request.prompt, opinions)

        _council_runs[council_id].update(
            {
                "status": "completed",
                "opinions": [CouncilOpinion(**op) for op in opinions],
                "synthesis": synthesis.strip(),
            }
        )
        await _broadcast_raw(
            {
                "type": "council_update",
                "payload": {
                    "council_id": council_id,
                    "status": "completed",
                    "synthesis": _council_runs[council_id]["synthesis"],
                },
            }
        )
        return CouncilStatusResponse(**_council_runs[council_id])

    @app.get("/api/workflows/council/{council_id}", response_model=CouncilStatusResponse)
    async def get_council_status(council_id: str) -> CouncilStatusResponse:
        """Get the status, opinions and synthesis of a council run."""
        run = _council_runs.get(council_id)
        if run is None:
            raise HTTPException(status_code=404, detail=f"Council '{council_id}' not found")
        return CouncilStatusResponse(**run)

    # ==========================================
    # WAVE 1A: Project Memory, Slash Commands, Context Compaction,
    # Per-Agent Stop/Retry, Worktree Checkpoints/Rewind
    # ==========================================

    @app.get("/api/workspace/memory", response_model=ProjectMemoryResponse)
    async def get_project_memory() -> ProjectMemoryResponse:
        """Get project memory (HARNESS.md or AGENTS.md) content."""
        if not _repo_path:
            raise HTTPException(status_code=503, detail="Server not initialized")

        repo_root = _repo_path.resolve()
        for filename in ("HARNESS.md", "AGENTS.md"):
            path = _repo_path / filename
            if path.is_symlink():
                continue
            try:
                path.resolve().relative_to(repo_root)
            except ValueError:
                continue
            if path.exists():
                try:
                    content = path.read_text(encoding="utf-8")
                    if len(content) > 8000:
                        content = content[:8000] + "\n... [truncated]"
                    return ProjectMemoryResponse(filename=filename, exists=True, content=content)
                except Exception:
                    continue

        return ProjectMemoryResponse(filename="", exists=False, content="")

    @app.put("/api/workspace/memory", response_model=dict)
    async def put_project_memory(request: ProjectMemoryRequest) -> dict:
        """Save project memory (HARNESS.md or AGENTS.md). Strictly allows only these two filenames."""
        if not _repo_path:
            raise HTTPException(status_code=503, detail="Server not initialized")

        # Validate filename - strictly allow only HARNESS.md or AGENTS.md
        if request.filename not in ("HARNESS.md", "AGENTS.md"):
            raise HTTPException(status_code=400, detail="Invalid filename: must be HARNESS.md or AGENTS.md")

        # Reject any path traversal attempts
        if ".." in request.filename or "/" in request.filename or "\\" in request.filename:
            raise HTTPException(status_code=400, detail="Path traversal not allowed")

        target_path = _repo_path / request.filename
        try:
            target_path.write_text(request.content, encoding="utf-8")
            return {"status": "saved", "filename": request.filename, "size": len(request.content)}
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Failed to write project memory: {str(e)}")

    @app.get("/api/commands", response_model=CommandsResponse)
    async def get_commands() -> CommandsResponse:
        """Get all available slash commands (built-in + custom from .harness/commands/*.md)."""
        if not _repo_path:
            raise HTTPException(status_code=503, detail="Server not initialized")

        # Built-in commands
        builtin_commands = [
            CommandInfo(name="/plan", description="Draft a step-by-step plan before editing code", source="builtin"),
            CommandInfo(name="/review", description="Review current worktree/repo diff for bugs and improvements", source="builtin"),
            CommandInfo(name="/test", description="Run the Verification Gate test/lint command", source="builtin"),
            CommandInfo(name="/compact", description="Summarize and compact session history to save context tokens", source="builtin"),
            CommandInfo(name="/clear", description="Start a fresh session with 0 hops", source="builtin"),
            CommandInfo(name="/diff", description="Toggle the Diff & Verification drawer", source="builtin"),
            CommandInfo(name="/split", description="Toggle 2-column side-by-side agent split view", source="builtin"),
            CommandInfo(name="/memory", description="Open Project Rules (HARNESS.md) & Scratchpad editor", source="builtin"),
            CommandInfo(name="/cost", description="Open Session Analytics & Token Usage", source="builtin"),
            CommandInfo(name="/goal", description="Run autonomous verify-until-pass loop until tests pass", source="builtin"),
            CommandInfo(name="/council", description="Ask multiple agents in parallel and synthesize a unified architectural decision", source="builtin"),
            CommandInfo(name="/shadow-review", description="Run silent bug & security scan on current worktree diff", source="builtin"),
            CommandInfo(name="/help", description="Show available slash commands and keyboard shortcuts", source="builtin"),
        ]

        # Custom commands from .harness/commands/*.md
        repo_root = _repo_path.resolve()
        commands_dir = _repo_path / ".harness" / "commands"
        custom_commands = []
        if commands_dir.exists() and commands_dir.is_dir() and not commands_dir.is_symlink():
            for md_file in sorted(commands_dir.glob("*.md")):
                if md_file.is_symlink():
                    continue
                try:
                    md_file.resolve().relative_to(repo_root)
                except ValueError:
                    continue
                try:
                    content = md_file.read_text(encoding="utf-8")
                    # First non-empty line stripped of # as description
                    description = ""
                    for line in content.splitlines():
                        line = line.strip()
                        if line:
                            if line.startswith("#"):
                                description = line.lstrip("# ").strip()
                            else:
                                description = line
                            break
                    if not description:
                        description = md_file.stem
                    custom_commands.append(CommandInfo(
                        name=f"/{md_file.stem}",
                        description=description,
                        source="custom",
                        template=content,
                    ))
                except Exception:
                    pass  # Skip unreadable files

        # Discovered skills as /skill:<name> commands
        skill_commands = [
            CommandInfo(
                name=f"/skill:{skill['name']}",
                description=skill["description"] or f"Activate skill {skill['name']}",
                source="skill",
                template=f"Apply the `{skill['name']}` skill guidelines to this task.",
            )
            for skill in discover_skills(_repo_path)
        ]

        return CommandsResponse(commands=builtin_commands + custom_commands + skill_commands)

    @app.get("/api/skills", response_model=SkillsResponse)
    async def get_skills() -> SkillsResponse:
        """Discover available workspace and Antigravity/Gemini skills."""
        if not _repo_path:
            raise HTTPException(status_code=503, detail="Server not initialized")

        raw_skills = discover_skills(_repo_path)
        active: list[str] = []
        if _active_task and isinstance(_active_task.metadata.get("active_skills"), list):
            active = [str(s) for s in _active_task.metadata["active_skills"] if isinstance(s, str)]

        return SkillsResponse(
            skills=[SkillInfo(**s) for s in raw_skills],
            active_skills=active,
        )

    @app.post("/api/skills/toggle", response_model=SkillToggleResponse)
    async def toggle_skill(request: SkillToggleRequest) -> SkillToggleResponse:
        """Enable, disable, or toggle an active skill on the current task."""
        global _active_task
        if not _orchestrator or not _active_task or not _orchestrator._db:
            raise HTTPException(status_code=503, detail="Server not initialized")

        current = await _orchestrator.get_task(_active_task.id)
        if current:
            _active_task = current

        active_raw = _active_task.metadata.get("active_skills")
        active: list[str] = (
            [str(s) for s in active_raw if isinstance(s, str)]
            if isinstance(active_raw, list)
            else []
        )

        name = request.name.strip()
        if request.enabled is True:
            if name not in active:
                active.append(name)
        elif request.enabled is False:
            active = [s for s in active if s != name]
        else:
            if name in active:
                active = [s for s in active if s != name]
            else:
                active.append(name)

        _active_task.metadata["active_skills"] = active
        await _orchestrator._db.update_task(_active_task)

        state = await get_state()
        await _broadcast_raw({"type": "state", "payload": state.model_dump(mode="json")})
        return SkillToggleResponse(active_skills=active)

    @app.post("/api/tasks/{task_id}/compact", response_model=CompactResponse)
    async def compact_task(task_id: str, request: CompactRequest | None = None) -> CompactResponse:
        """Summarize and compact session history to save context tokens.
        
        Args:
            task_id: The task to compact.
            request: Optional request with save_to_memory flag (default: True).
                    When true, appends a concise summary entry to .harness/memory.md.
        """
        if not _orchestrator or not _orchestrator._db:
            raise HTTPException(status_code=503, detail="Server not initialized")

        task = await _orchestrator._db.get_task(task_id)
        if not task:
            raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found")

        messages = await _orchestrator._db.list_messages(task_id, limit=500)
        if not messages:
            return CompactResponse(
                status="compacted",
                task_id=task_id,
                compacted_messages=0,
                summary="(no messages to compact)",
                estimated_tokens_saved=0,
            )

        # Build a concise structured summary
        summary_parts = []
        summary_parts.append(f"## Compacted Session Summary (Task: {task.title})")
        summary_parts.append(f"**Total messages:** {len(messages)}")
        summary_parts.append(f"**Hops:** {task.hop_count}/{task.max_hops}")
        summary_parts.append("")

        # Key user prompts
        user_messages = [m for m in messages if m.sender == "user"]
        if user_messages:
            summary_parts.append("### Key User Prompts")
            for msg in user_messages[-5:]:  # Last 5 user messages
                preview = msg.content[:200] + ("..." if len(msg.content) > 200 else "")
                summary_parts.append(f"- {preview}")
            summary_parts.append("")

        # Agent conclusions (last message from each agent)
        agent_messages: dict[str, Message] = {}
        for msg in messages:
            if msg.sender != "user":
                agent_messages[msg.sender] = msg

        if agent_messages:
            summary_parts.append("### Agent Conclusions")
            for agent_id, msg in agent_messages.items():
                preview = msg.content[:300] + ("..." if len(msg.content) > 300 else "")
                summary_parts.append(f"**{agent_id}:** {preview}")
            summary_parts.append("")

        # Files/diffs mentioned (extract from tool calls in metadata)
        files_mentioned = set()
        for msg in messages:
            metadata = msg.metadata or {}
            if "tool" in metadata and metadata["tool"] in ("write_file", "edit_file", "read_file", "bash"):
                # Try to extract file paths from metadata
                if "file" in metadata:
                    files_mentioned.add(metadata["file"])
                if "path" in metadata:
                    files_mentioned.add(metadata["path"])
            if "files" in metadata and isinstance(metadata["files"], list):
                for f in metadata["files"]:
                    files_mentioned.add(f)

        if files_mentioned:
            summary_parts.append("### Files Touched")
            for f in sorted(files_mentioned)[:20]:
                summary_parts.append(f"- {f}")
            if len(files_mentioned) > 20:
                summary_parts.append(f"- ... and {len(files_mentioned) - 20} more")
            summary_parts.append("")

        summary = "\n".join(summary_parts)
        if len(summary) > 3000:
            summary = summary[:3000] + "\n... [truncated]"

        # Store in task metadata
        raw_chars = sum(len(m.content) for m in messages)
        task.metadata["compacted_summary"] = summary
        task.metadata["compacted_message_count"] = len(messages)
        task.updated_at = datetime.now(UTC)
        await _orchestrator._db.update_task(task)

        # Optionally save to project memory file (.harness/memory.md)
        saved_to_memory = False
        save_to_memory = request.save_to_memory if request else True
        if save_to_memory and _repo_path:
            try:
                memory_dir = _repo_path / ".harness"
                memory_dir.mkdir(parents=True, exist_ok=True)
                memory_file = memory_dir / "memory.md"
                
                # Append with timestamp (using module-level imports)
                timestamp = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")
                entry = f"\n\n---\n### Compacted Session: {task.title} ({timestamp})\n{summary}\n"
                
                existing = ""
                if memory_file.exists():
                    existing = memory_file.read_text(encoding="utf-8")
                memory_file.write_text(existing + entry, encoding="utf-8")
                saved_to_memory = True
            except Exception:
                # Never fail compaction on memory save error
                pass

        # Broadcast updated state
        state = await get_state()
        await _broadcast_raw({"type": "state", "payload": state.model_dump(mode="json")})

        estimated_tokens_saved = max(0, (raw_chars - len(summary)) // 4)
        return CompactResponse(
            status="compacted",
            task_id=task_id,
            compacted_messages=len(messages),
            summary=summary,
            estimated_tokens_saved=estimated_tokens_saved,
            saved_to_memory=saved_to_memory,
        )

    @app.post("/api/agent/{agent_id}/stop", response_model=StopAgentResponse)
    async def stop_agent(agent_id: str) -> StopAgentResponse:
        """Stop/cancel an agent's current turn and reset its adapter."""
        if not _orchestrator:
            raise HTTPException(status_code=503, detail="Server not initialized")

        if not _orchestrator.get_agent(agent_id):
            raise HTTPException(status_code=404, detail=f"Agent '{agent_id}' not found")

        success = await _orchestrator.stop_agent(agent_id)
        if not success:
            raise HTTPException(status_code=404, detail=f"Agent '{agent_id}' not found")

        # Broadcast state update
        state = await get_state()
        await _broadcast_raw({"type": "state", "payload": state.model_dump(mode="json")})

        return StopAgentResponse(status="stopped", agent_id=agent_id)

    @app.post("/api/message/{message_id}/retry", response_model=RetryMessageResponse)
    async def retry_message(message_id: str, request: RetryMessageRequest | None = None) -> RetryMessageResponse:
        """Retry a message in-place (optionally with edited content for edit & re-run).

        Updates the target message in-place, deletes messages after it, broadcasts
        the updated state, and dispatches target agents in the background without
        inserting a duplicate user message.
        """
        global _active_task
        if not _orchestrator or not _active_task or not _orchestrator._db:
            raise HTTPException(status_code=503, detail="Server not initialized")

        new_content = request.content if request and request.content is not None else None
        try:
            updated_msg, deleted = await _orchestrator.replay_user_message(
                _active_task.id,
                message_id,
                new_content=new_content,
            )
        except ValueError as e:
            detail = str(e)
            status_code = 404 if "not found" in detail.lower() else 400
            raise HTTPException(status_code=status_code, detail=detail)

        # Refresh active task reference & collect remaining messages
        refreshed_task = await _orchestrator._db.get_task(_active_task.id)
        if refreshed_task:
            _active_task = refreshed_task

        remaining = await _orchestrator._db.list_messages(_active_task.id, limit=500)
        serialized_messages = [m.model_dump(mode="json") for m in remaining]

        # Broadcast updated state immediately so UI refreshes before new replies stream
        state = await get_state()
        await _broadcast_raw({"type": "state", "payload": state.model_dump(mode="json")})

        # Dispatch agents in background so HTTP response returns immediately
        async def _run_replay_dispatch(task_id: str, msg: Any) -> None:
            try:
                assert _orchestrator is not None
                await _orchestrator.dispatch_message(task_id, msg)
            except asyncio.CancelledError:
                return
            except Exception as exc:
                await _broadcast_event(
                    AgentEvent(
                        type=EventType.ERROR,
                        agent_id="orchestrator",
                        task_id=task_id,
                        payload={"error": str(exc)},
                    )
                )

        bg_task = asyncio.create_task(_run_replay_dispatch(_active_task.id, updated_msg))
        _orchestrator.track_background_task(bg_task)

        return RetryMessageResponse(
            status="retried",
            message_id=updated_msg.id,
            deleted_messages=deleted,
            messages=serialized_messages,
        )

    @app.get("/api/worktree/{agent_id}/checkpoints", response_model=CheckpointsResponse)
    async def list_worktree_checkpoints(agent_id: str) -> CheckpointsResponse:
        """List all checkpoints for an agent's worktree."""
        if not _orchestrator:
            raise HTTPException(status_code=503, detail="Server not initialized")

        reg = _orchestrator.get_agent(agent_id)
        if not reg:
            raise HTTPException(status_code=404, detail=f"Agent '{agent_id}' not found")

        if not reg.workdir or not _orchestrator._worktree_manager:
            raise HTTPException(status_code=400, detail=f"Agent '{agent_id}' has no worktree")

        try:
            checkpoints = await _orchestrator._worktree_manager.list_checkpoints(agent_id)
            return CheckpointsResponse(
                agent_id=agent_id,
                checkpoints=[CheckpointInfo(**cp) for cp in checkpoints],
            )
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Failed to list checkpoints: {str(e)}")

    @app.post("/api/worktree/{agent_id}/checkpoints", response_model=CreateCheckpointResponse)
    async def create_worktree_checkpoint(agent_id: str, request: CreateCheckpointRequest) -> CreateCheckpointResponse:
        """Create a manual checkpoint for an agent's worktree."""
        if not _orchestrator:
            raise HTTPException(status_code=503, detail="Server not initialized")

        reg = _orchestrator.get_agent(agent_id)
        if not reg:
            raise HTTPException(status_code=404, detail=f"Agent '{agent_id}' not found")

        if not reg.workdir or not _orchestrator._worktree_manager:
            raise HTTPException(status_code=400, detail=f"Agent '{agent_id}' has no worktree")

        try:
            checkpoint = await _orchestrator._worktree_manager.create_checkpoint(agent_id, request.label)
            return CreateCheckpointResponse(**checkpoint)
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Failed to create checkpoint: {str(e)}")

    @app.post("/api/worktree/{agent_id}/rewind", response_model=RewindCheckpointResponse)
    async def rewind_worktree_checkpoint(agent_id: str, request: RewindCheckpointRequest) -> RewindCheckpointResponse:
        """Rewind an agent's worktree to a specific checkpoint."""
        if not _orchestrator:
            raise HTTPException(status_code=503, detail="Server not initialized")

        reg = _orchestrator.get_agent(agent_id)
        if not reg:
            raise HTTPException(status_code=404, detail=f"Agent '{agent_id}' not found")

        if not reg.workdir or not _orchestrator._worktree_manager:
            raise HTTPException(status_code=400, detail=f"Agent '{agent_id}' has no worktree")

        try:
            result = await _orchestrator._worktree_manager.rewind_checkpoint(agent_id, request.checkpoint_id)
            return RewindCheckpointResponse(**result)
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Failed to rewind checkpoint: {str(e)}")

    # WebSocket endpoint
    @app.websocket("/ws/events")
    async def websocket_events(websocket: WebSocket) -> None:
        """WebSocket endpoint for real-time AgentEvent streaming."""
        if not is_allowed_ws_origin(websocket.headers.get("origin")) or not is_valid_ws_token(websocket):
            await websocket.close(code=1008)
            return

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

    # Validate host binding (security: loopback only)
    _validate_loopback_host(args.host)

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