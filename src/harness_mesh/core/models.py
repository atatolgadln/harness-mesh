"""Pydantic v2 models for HarnessMesh core domain.

Defines all data structures used across the orchestration system
including agents, tasks, messages, events, and guardrail results.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator


class PermissionProfile(str, Enum):
    """Permission levels for agents interacting with the workspace."""

    READ_ONLY = "read_only"
    WORKTREE_WRITE = "worktree_write"
    ASK_APPROVAL = "ask_approval"
    TURBO = "turbo"


class AgentStatus(str, Enum):
    """Current operational status of an agent."""

    IDLE = "idle"
    WORKING = "working"
    WAITING_APPROVAL = "waiting_approval"
    PAUSED = "paused"
    ERROR = "error"


class EventType(str, Enum):
    """Types of events emitted by agents and the orchestrator."""

    TOKEN = "token"
    THOUGHT = "thought"
    TOOL_CALL = "tool_call"
    MESSAGE_POSTED = "message_posted"
    GUARDRAIL_TRIGGERED = "guardrail_triggered"
    APPROVAL_REQUIRED = "approval_required"
    STATUS_CHANGED = "status_changed"
    ERROR = "error"


class AgentConfig(BaseModel):
    """Configuration for an agent instance."""

    id: str = Field(..., description="Unique agent identifier")
    name: str = Field(..., description="Human-readable agent name")
    role: str = Field(..., description="System prompt / role definition")
    permission_profile: PermissionProfile = Field(
        default=PermissionProfile.ASK_APPROVAL,
        description="Permission level for workspace operations",
    )
    max_hops: int = Field(
        default=6,
        ge=1,
        le=50,
        description="Maximum conversation hops before requiring approval",
    )
    model: str = Field(default="gpt-4", description="Model identifier for the agent")
    temperature: float = Field(default=0.7, ge=0.0, le=2.0)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("id")
    @classmethod
    def validate_id(cls, v: str) -> str:
        """Validate agent ID format (lowercase alphanumeric, underscore, hyphen)."""
        import re

        if not re.match(r"^[a-z0-9_-]+$", v):
            raise ValueError(
                "Agent ID must contain only lowercase letters, numbers, underscore, and hyphen"
            )
        return v


class Message(BaseModel):
    """A message exchanged between agents or from user to agent."""

    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    task_id: str = Field(..., description="Task this message belongs to")
    sender: str = Field(..., description="Agent ID or 'user'")
    recipients: list[str] = Field(..., description="Target agent IDs or ['all']")
    content: str = Field(..., description="Message content")
    hop_count: int = Field(default=0, ge=0, description="Number of hops in this conversation")
    read_by: set[str] = Field(default_factory=set, description="Agent IDs that have read this")
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    metadata: dict[str, Any] = Field(default_factory=dict)

    def is_unread_by(self, agent_id: str) -> bool:
        """Check if message is unread by a specific agent."""
        return agent_id not in self.read_by and (
            agent_id in self.recipients or "all" in self.recipients
        )


class TaskCard(BaseModel):
    """Represents a task assigned to agents."""

    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    title: str = Field(..., description="Brief task title")
    description: str = Field(..., description="Detailed task description")
    status: Literal["active", "paused", "completed", "failed"] = Field(default="active")
    hop_count: int = Field(default=0, ge=0, description="Total hops in this task")
    max_hops: int = Field(default=6, ge=0, le=500, description="Max hops before approval (0 = unlimited)")
    paused_reason: str | None = Field(default=None, description="Reason if paused")
    assigned_agents: list[str] = Field(default_factory=list, description="Agent IDs assigned")
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    metadata: dict[str, Any] = Field(default_factory=dict)


class AgentEvent(BaseModel):
    """Event emitted by an agent during execution."""

    type: EventType
    agent_id: str
    task_id: str
    payload: dict[str, Any] = Field(default_factory=dict)
    timestamp: datetime = Field(default_factory=lambda: datetime.now(UTC))
    session_id: str | None = Field(default=None, description="Session identifier")


class ApprovalRequest(BaseModel):
    """Request for user approval on a guarded action."""

    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    task_id: str
    agent_id: str
    action: str = Field(..., description="Description of action requiring approval")
    details: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    resolved_at: datetime | None = None
    approved: bool | None = None
    resolved_by: str | None = None


class GuardrailResult(BaseModel):
    """Result of a guardrail check."""

    allowed: bool
    reason: str
    requires_user_decision: bool = False
    suggested_extra_hops: int = 0
    triggered_guardrails: list[str] = Field(default_factory=list)