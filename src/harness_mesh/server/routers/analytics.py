"""Task analytics and export router (GET /api/tasks/{task_id}/analytics, GET /api/tasks/{task_id}/export)."""

from __future__ import annotations

import re
from pathlib import Path
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field

from harness_mesh.core.models import TaskCard, Message
from harness_mesh.core.orchestrator import Orchestrator

router = APIRouter(prefix="/api", tags=["analytics"])


# --- Response models (matching existing schemas in api.py) ---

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


# --- Dependency helpers ---

async def get_orchestrator(request: Request) -> Orchestrator:
    """Get the orchestrator from app state."""
    orchestrator = getattr(request.app.state, "orchestrator", None)
    if not orchestrator:
        raise HTTPException(status_code=503, detail="Server not initialized")
    return orchestrator


async def get_repo_path(request: Request) -> Path:
    """Get the repository root from app state."""
    repo_path = getattr(request.app.state, "repo_path", None)
    if repo_path is None:
        raise HTTPException(status_code=503, detail="Server not initialized")
    return repo_path


# --- Endpoints ---

@router.get("/tasks/{task_id}/analytics", response_model=AnalyticsResponse)
async def get_task_analytics(request: Request, task_id: str) -> AnalyticsResponse:
    """Get handoff graph, token/cost analytics, and timeline for a task."""
    orchestrator = await get_orchestrator(request)

    if not orchestrator._db:
        raise HTTPException(status_code=503, detail="Server not initialized")

    task = await orchestrator._db.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found")

    messages = await orchestrator._db.list_messages(task_id, limit=500)

    # Compute handoffs (agent -> agent messages where sender != recipient)
    handoff_counts: dict[tuple[str, str], int] = {}
    timeline: list[TimelineEntry] = []

    for idx, msg in enumerate(messages):
        recipients = msg.recipients if msg.recipients != ["all"] else []
        # For analytics, consider each recipient as a potential handoff
        for recipient in recipients:
            if recipient != msg.sender and recipient != "all":
                key = (msg.sender, recipient)
                handoff_counts[key] = handoff_counts.get(key, 0) + 1

        # Timeline entry for each message with a specific recipient
        if recipients and recipients != ["all"]:
            for recipient in recipients:
                if recipient != msg.sender:
                    preview = (msg.content[:120] + "...") if len(msg.content) > 120 else msg.content
                    timeline.append(TimelineEntry(
                        index=idx,
                        sender=msg.sender,
                        recipient=recipient,
                        timestamp=msg.created_at.isoformat(),
                        preview=preview,
                    ))

    handoffs = [
        HandoffEntry(from_agent=src, to_agent=dst, count=cnt)
        for (src, dst), cnt in handoff_counts.items()
    ]

    # Compute agent stats from message metadata
    agent_stats: dict[str, AgentStats] = {}
    total_tokens = 0
    total_duration = 0.0

    for msg in messages:
        sender = msg.sender
        if sender not in agent_stats:
            agent_stats[sender] = AgentStats(
                messages=0,
                total_tokens=0,
                input_tokens=0,
                output_tokens=0,
                duration_s=0.0,
            )
        stats = agent_stats[sender]
        stats.messages += 1

        # Extract usage from metadata
        metadata = msg.metadata or {}
        if "usage" in metadata:
            usage = metadata["usage"]
            if isinstance(usage, dict):
                inp = usage.get("input_tokens", 0)
                out = usage.get("output_tokens", 0)
                tot = usage.get("total_tokens", inp + out)
                stats.input_tokens += inp
                stats.output_tokens += out
                stats.total_tokens += tot
                total_tokens += tot
        elif "tokens" in metadata:
            # Backward compat
            tokens = metadata.get("tokens", 0)
            stats.total_tokens += tokens
            total_tokens += tokens

        if "duration_s" in metadata:
            dur = metadata.get("duration_s", 0)
            stats.duration_s += dur
            total_duration += dur
        elif "elapsed_s" in metadata:
            dur = metadata.get("elapsed_s", 0)
            stats.duration_s += dur
            total_duration += dur

    totals = AnalyticsTotals(
        total_messages=len(messages),
        total_hops=task.hop_count,
        total_tokens=total_tokens,
        total_duration_s=round(total_duration, 2),
    )

    return AnalyticsResponse(
        handoffs=handoffs,
        timeline=timeline,
        agent_stats=agent_stats,
        totals=totals,
    )


@router.get("/tasks/{task_id}/export")
async def export_task_markdown(request: Request, task_id: str):
    """Export a task session as a Markdown document."""
    orchestrator = await get_orchestrator(request)
    repo_path = await get_repo_path(request)

    if not orchestrator._db:
        raise HTTPException(status_code=503, detail="Server not initialized")

    task = await orchestrator._db.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found")

    messages = await orchestrator._db.list_messages(task_id, limit=500)

    # Get analytics for summary table
    analytics_resp = await get_task_analytics(request, task_id)
    agent_stats = analytics_resp.agent_stats
    totals = analytics_resp.totals

    # Build markdown
    lines = []
    lines.append(f"# HarnessMesh Session Export")
    lines.append("")
    lines.append(f"**Task:** {task.title}")
    lines.append(f"**Status:** {task.status}")
    lines.append(f"**Created:** {task.created_at.isoformat()}")
    lines.append(f"**Updated:** {task.updated_at.isoformat()}")
    lines.append(f"**Workspace:** {repo_path}")
    lines.append(f"**Task ID:** {task.id}")
    lines.append("")

    # Scratchpad
    scratchpad = task.metadata.get("scratchpad", "").strip()
    if scratchpad:
        lines.append("## Shared Task Spec / Scratchpad")
        lines.append("")
        lines.append(scratchpad)
        lines.append("")

    # Analytics Summary
    lines.append("## Analytics Summary")
    lines.append("")
    lines.append("| Agent | Messages | Input Tokens | Output Tokens | Total Tokens | Duration (s) |")
    lines.append("|-------|----------|--------------|---------------|--------------|--------------|")
    for agent_id, stats in agent_stats.items():
        lines.append(f"| {agent_id} | {stats.messages} | {stats.input_tokens} | {stats.output_tokens} | {stats.total_tokens} | {stats.duration_s:.2f} |")
    lines.append(f"| **TOTAL** | **{totals.total_messages}** | **{sum(s.input_tokens for s in agent_stats.values())}** | **{sum(s.output_tokens for s in agent_stats.values())}** | **{totals.total_tokens}** | **{totals.total_duration_s:.2f}** |")
    lines.append("")

    # Handoff Graph Summary
    if analytics_resp.handoffs:
        lines.append("## Handoff Graph")
        lines.append("")
        lines.append("| From Agent | To Agent | Count |")
        lines.append("|------------|----------|-------|")
        for h in analytics_resp.handoffs:
            lines.append(f"| {h.from_agent} | {h.to_agent} | {h.count} |")
        lines.append("")

    # Full Message Transcript
    lines.append("## Message Transcript")
    lines.append("")
    for msg in messages:
        ts = msg.created_at.strftime("%Y-%m-%d %H:%M:%S")
        recipients_str = ", ".join(msg.recipients) if msg.recipients != ["all"] else "all"
        lines.append(f"### {ts} — {msg.sender} → {recipients_str} (hop {msg.hop_count})")
        lines.append("")
        lines.append(msg.content)
        lines.append("")

    markdown_content = "\n".join(lines)

    safe_task_id = re.sub(r"[^A-Za-z0-9_-]", "_", task_id)

    return PlainTextResponse(
        content=markdown_content,
        media_type="text/markdown; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="harness-session-{safe_task_id}.md"'
        },
    )