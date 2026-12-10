"""Orchestrator for HarnessMesh.

Coordinates multiple agents, manages tasks, handles message routing,
enforces guardrails, and manages approval queues.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Callable

from harness_mesh.core.adapters.base import BaseAgentAdapter
from harness_mesh.core.adapters.mock import MockAdapter
from harness_mesh.core.db import Database, get_database
from harness_mesh.core.guardrails import GuardrailEngine
from harness_mesh.core.models import (
    AgentConfig,
    AgentEvent,
    AgentStatus,
    ApprovalRequest,
    EventType,
    Message,
    PermissionProfile,
    TaskCard,
)
from harness_mesh.core.worktree import WorktreeManager


@dataclass
class AgentRegistration:
    """Tracks a registered agent and its state."""

    adapter: BaseAgentAdapter
    config: AgentConfig
    status: AgentStatus = AgentStatus.IDLE
    current_task_id: str | None = None
    workdir: str | None = None


class Orchestrator:
    """Main orchestration engine for multi-agent coordination."""

    MENTION_PATTERN = re.compile(r"@([a-z0-9_-]+)")
    LEADING_MENTIONS_PATTERN = re.compile(r"^(@([a-z0-9_-]+)\s*)+")

    def __init__(
        self,
        db: Database | None = None,
        worktree_manager: WorktreeManager | None = None,
        guardrail_engine: GuardrailEngine | None = None,
        mcp_config_path: str | None = None,
    ) -> None:
        self._db = db
        self._worktree_manager = worktree_manager or WorktreeManager()
        self._guardrails = guardrail_engine or GuardrailEngine()
        self._mcp_config_path = mcp_config_path

        self._agents: dict[str, AgentRegistration] = {}
        self._event_listeners: list[Callable[[AgentEvent], Any]] = []
        self._approval_queue: dict[str, ApprovalRequest] = {}
        self._approval_events: dict[str, asyncio.Event] = {}
        self._running = False
        self._kill_event = asyncio.Event()

    async def initialize(self, db_path: str | None = None) -> None:
        """Initialize database and core services."""
        if self._db is None:
            self._db = await get_database(db_path or ".harness/harness.db")
        self._running = True
        self._kill_event.clear()

    async def shutdown(self) -> None:
        """Shutdown all agents and close connections."""
        self._running = False
        self._kill_event.set()

        # Stop all agents
        for reg in self._agents.values():
            if reg.adapter.is_running:
                await reg.adapter.stop()

        # Close database
        if self._db:
            await self._db.close()
            self._db = None

    # Event system
    def subscribe(self, callback: Callable[[AgentEvent], Any]) -> None:
        """Register an event listener (UI callback)."""
        self._event_listeners.append(callback)

    def unsubscribe(self, callback: Callable[[AgentEvent], Any]) -> None:
        """Unregister an event listener."""
        if callback in self._event_listeners:
            self._event_listeners.remove(callback)

    async def _emit(self, event: AgentEvent) -> None:
        """Emit event to all listeners."""
        for listener in self._event_listeners:
            try:
                if asyncio.iscoroutinefunction(listener):
                    await listener(event)
                else:
                    listener(event)
            except Exception:
                # Log but don't break other listeners
                pass

    # Agent management
    async def register_agent(
        self,
        config: AgentConfig,
        adapter: BaseAgentAdapter | None = None,
    ) -> BaseAgentAdapter:
        """Register an agent with the orchestrator."""
        if config.id in self._agents:
            raise ValueError(f"Agent {config.id} already registered")

        if adapter is None:
            adapter = MockAdapter(config)

        # Create worktree if agent has write permissions
        workdir = None
        if self._worktree_manager.can_write(config.permission_profile):
            workdir = str(await self._worktree_manager.ensure_worktree(config.id))

        # Start adapter
        await adapter.start(
            workdir or str(self._worktree_manager.repo_root),
            mcp_config_path=self._mcp_config_path,
        )

        reg = AgentRegistration(
            adapter=adapter,
            config=config,
            status=AgentStatus.IDLE,
            workdir=workdir,
        )
        self._agents[config.id] = reg

        await self._emit(AgentEvent(
            type=EventType.STATUS_CHANGED,
            agent_id=config.id,
            task_id="",
            payload={"status": "idle", "config": config.model_dump()},
        ))

        return adapter

    async def unregister_agent(self, agent_id: str) -> None:
        """Unregister and stop an agent."""
        if agent_id not in self._agents:
            return

        reg = self._agents[agent_id]
        if reg.adapter.is_running:
            await reg.adapter.stop()

        # Clean up worktree if it was created
        if reg.workdir:
            try:
                await self._worktree_manager.remove_worktree(agent_id, force=True)
            except Exception:
                pass

        del self._agents[agent_id]

        await self._emit(AgentEvent(
            type=EventType.STATUS_CHANGED,
            agent_id=agent_id,
            task_id="",
            payload={"status": "unregistered"},
        ))

    async def set_agent_permission(
        self,
        agent_id: str,
        profile: PermissionProfile,
    ) -> AgentRegistration:
        """Update an agent's permission profile, manage worktree, and restart adapter."""
        if agent_id not in self._agents:
            raise ValueError(f"Agent {agent_id} not found")

        reg = self._agents[agent_id]
        old_profile = reg.config.permission_profile

        # Update config
        reg.config.permission_profile = profile

        # Manage worktree based on new profile
        if self._worktree_manager.can_write(profile):
            # Ensure worktree exists
            if not reg.workdir:
                reg.workdir = str(await self._worktree_manager.ensure_worktree(agent_id))
        else:
            # Clean up worktree if it exists and new profile doesn't allow write
            if reg.workdir:
                try:
                    await self._worktree_manager.remove_worktree(agent_id, force=True)
                except Exception:
                    pass
                reg.workdir = None

        # Restart adapter in updated workdir
        if reg.adapter.is_running:
            await reg.adapter.stop()
        await reg.adapter.start(
            reg.workdir or str(self._worktree_manager.repo_root),
            mcp_config_path=self._mcp_config_path,
        )

        # Emit status changed event
        await self._emit(AgentEvent(
            type=EventType.STATUS_CHANGED,
            agent_id=agent_id,
            task_id=reg.current_task_id or "",
            payload={
                "status": reg.status.value,
                "permission_profile": profile.value,
                "previous_profile": old_profile.value,
            },
        ))

        return reg

    def get_agent(self, agent_id: str) -> AgentRegistration | None:
        """Get agent registration by ID."""
        return self._agents.get(agent_id)

    def list_agents(self) -> list[AgentRegistration]:
        """List all registered agents."""
        return list(self._agents.values())

    # Task management
    async def create_task(
        self,
        title: str,
        description: str,
        assigned_agents: list[str] | None = None,
        max_hops: int = 6,
    ) -> TaskCard:
        """Create a new task and assign agents."""
        if not self._db:
            raise RuntimeError("Database not initialized. Call initialize() first.")

        task = TaskCard(
            title=title,
            description=description,
            max_hops=max_hops,
            assigned_agents=assigned_agents or [],
        )

        await self._db.create_task(task)

        # Notify assigned agents
        for agent_id in task.assigned_agents:
            if agent_id in self._agents:
                reg = self._agents[agent_id]
                reg.current_task_id = task.id
                reg.status = AgentStatus.WORKING

                await self._emit(AgentEvent(
                    type=EventType.STATUS_CHANGED,
                    agent_id=agent_id,
                    task_id=task.id,
                    payload={"status": "working", "task": task.model_dump()},
                ))

        return task

    async def get_task(self, task_id: str) -> TaskCard | None:
        """Retrieve a task by ID."""
        if not self._db:
            raise RuntimeError("Database not initialized")
        return await self._db.get_task(task_id)

    async def pause_task(self, task_id: str, reason: str) -> TaskCard | None:
        """Pause a task with a reason."""
        if not self._db:
            raise RuntimeError("Database not initialized")

        task = await self._db.get_task(task_id)
        if not task:
            return None

        task.status = "paused"
        task.paused_reason = reason
        task.updated_at = datetime.now(UTC)

        await self._db.update_task(task)

        # Update agent statuses
        for agent_id in task.assigned_agents:
            if agent_id in self._agents:
                self._agents[agent_id].status = AgentStatus.PAUSED
                await self._emit(AgentEvent(
                    type=EventType.STATUS_CHANGED,
                    agent_id=agent_id,
                    task_id=task_id,
                    payload={"status": "paused", "reason": reason},
                ))

        return task

    async def resume_task(self, task_id: str, extra_hops: int = 4) -> TaskCard | None:
        """Resume a paused task with additional hop allowance."""
        if not self._db:
            raise RuntimeError("Database not initialized")

        task = await self._db.get_task(task_id)
        if not task or task.status != "paused":
            return None

        task.status = "active"
        task.paused_reason = None
        task.max_hops += extra_hops
        task.updated_at = datetime.now(UTC)

        await self._db.update_task(task)

        for agent_id in task.assigned_agents:
            if agent_id in self._agents:
                self._agents[agent_id].status = AgentStatus.WORKING
                await self._emit(AgentEvent(
                    type=EventType.STATUS_CHANGED,
                    agent_id=agent_id,
                    task_id=task_id,
                    payload={"status": "working", "extra_hops": extra_hops},
                ))

        return task

    async def kill_all(self) -> None:
        """Emergency stop: halt all agents and clear tasks."""
        self._kill_event.set()

        for reg in self._agents.values():
            reg.status = AgentStatus.ERROR
            if reg.adapter.is_running:
                await reg.adapter.stop()

        await self._emit(AgentEvent(
            type=EventType.ERROR,
            agent_id="orchestrator",
            task_id="",
            payload={"error": "Emergency stop triggered", "action": "kill_all"},
        ))

    # Message handling
    async def handle_user_message(
        self,
        task_id: str,
        content: str,
        sender: str = "user",
    ) -> Message | None:
        """Process a user message, parse @mentions, and route to agents."""
        if not self._db:
            raise RuntimeError("Database not initialized")

        task = await self._db.get_task(task_id)
        if not task:
            raise ValueError(f"Task {task_id} not found")

        # Parse leading @mentions (only at start of content)
        leading_match = self.LEADING_MENTIONS_PATTERN.match(content)
        if leading_match:
            # Extract only the leading @mentions
            leading_mentions = self.MENTION_PATTERN.findall(leading_match.group(0))
            recipients = leading_mentions
        else:
            # Fall back to all @mentions in content, then task.assigned_agents
            mentions = self.MENTION_PATTERN.findall(content)
            recipients = mentions if mentions else task.assigned_agents

        if not recipients:
            raise ValueError("No recipients found (no @mentions and no assigned agents)")

        # Validate recipients exist
        valid_recipients = [r for r in recipients if r in self._agents]
        if not valid_recipients:
            raise ValueError("No valid recipient agents found")

        # Restrict to agents added to this session/task
        if task.assigned_agents or task.metadata.get("strict_agents"):
            allowed = set(task.assigned_agents)
            valid_recipients = [r for r in valid_recipients if r in allowed]
            if not valid_recipients:
                raise ValueError(
                    "Target agent is not in this session. Add it from the sidebar (+ Add Agent) first."
                )

        # Create message
        message = Message(
            task_id=task_id,
            sender=sender,
            recipients=valid_recipients,
            content=content,
            hop_count=task.hop_count,
        )

        await self._db.add_message(message)
        await self._emit(AgentEvent(
            type=EventType.MESSAGE_POSTED,
            agent_id=sender,
            task_id=task_id,
            payload=message.model_dump(),
        ))

        # Wake up target agents
        for agent_id in valid_recipients:
            await self._wake_agent(agent_id, task, message)

        return message

    async def _wake_agent(
        self,
        agent_id: str,
        task: TaskCard,
        trigger_message: Message,
    ) -> None:
        """Wake an agent to process its inbox."""
        if agent_id not in self._agents:
            return

        reg = self._agents[agent_id]
        if reg.status in (AgentStatus.ERROR, AgentStatus.PAUSED):
            return

        # Build filtered inbox prompt
        prompt = await self._build_inbox_prompt(reg.config, task, agent_id)

        # Run guardrails
        unread = await self._db.get_unread_messages(agent_id, task.id)
        all_messages = await self._db.list_messages(task.id)

        guardrail_result = self._guardrails.evaluate_all(
            task=task,
            agent_config=reg.config,
            messages=all_messages,
            new_message_content=prompt,
            action="process_inbox",
            requires_write=self._worktree_manager.can_write(reg.config.permission_profile),
        )

        if not guardrail_result.allowed:
            # Handle guardrail trigger
            await self._handle_guardrail_trigger(
                agent_id, task, trigger_message, guardrail_result
            )
            return

        # Mark trigger message as read
        await self._db.mark_read([trigger_message.id], agent_id)

        # Update status
        reg.status = AgentStatus.WORKING
        reg.current_task_id = task.id
        await self._emit(AgentEvent(
            type=EventType.STATUS_CHANGED,
            agent_id=agent_id,
            task_id=task.id,
            payload={"status": "working"},
        ))

        # Stream agent response - accumulate tokens and track explicit MESSAGE_POSTED
        accumulated_tokens: list[str] = []
        explicit_message_posted = False

        async for event in reg.adapter.send(prompt, reg.adapter.session_id):
            event.task_id = task.id
            await self._emit(event)

            # Handle special events
            if event.type == EventType.MESSAGE_POSTED:
                explicit_message_posted = True
                await self._handle_agent_message(agent_id, task, event)
            elif event.type == EventType.TOOL_CALL:
                await self._handle_tool_call(agent_id, task, event)
            elif event.type == EventType.TOKEN:
                token = str(event.payload.get("token", ""))
                if token:
                    accumulated_tokens.append(token)

        # Update hop count
        task.hop_count += 1
        task.updated_at = datetime.now(UTC)
        await self._db.update_task(task)

        # Auto-handoff: if no explicit MESSAGE_POSTED was emitted, scan accumulated text for peer mentions
        if not explicit_message_posted and accumulated_tokens:
            response_text = "".join(accumulated_tokens)
            # Find @mentions of OTHER registered agents (excluding self, deduplicated, preserving order)
            mentioned_peers = self._extract_peer_mentions(response_text, agent_id)
            if task.assigned_agents or task.metadata.get("strict_agents"):
                allowed = set(task.assigned_agents)
                mentioned_peers = [p for p in mentioned_peers if p in allowed]
            for peer_id in mentioned_peers:
                if peer_id in self._agents and task.hop_count < task.max_hops:
                    # Create handoff message from current agent to peer
                    handoff_msg = Message(
                        task_id=task.id,
                        sender=agent_id,
                        recipients=[peer_id],
                        content=response_text,
                        hop_count=task.hop_count,
                    )
                    await self._db.add_message(handoff_msg)
                    await self._emit(AgentEvent(
                        type=EventType.MESSAGE_POSTED,
                        agent_id=agent_id,
                        task_id=task.id,
                        payload=handoff_msg.model_dump(),
                    ))
                    # Wake the peer agent
                    await self._wake_agent(peer_id, task, handoff_msg)

        reg.status = AgentStatus.IDLE
        await self._emit(AgentEvent(
            type=EventType.STATUS_CHANGED,
            agent_id=agent_id,
            task_id=task.id,
            payload={"status": "idle", "hop_count": task.hop_count},
        ))

    def _extract_peer_mentions(self, text: str, exclude_agent_id: str) -> list[str]:
        """Extract @mentions of other registered agents, deduplicated, preserving order."""
        mentions = self.MENTION_PATTERN.findall(text)
        seen = set()
        peers = []
        for mention in mentions:
            if mention != exclude_agent_id and mention in self._agents and mention not in seen:
                seen.add(mention)
                peers.append(mention)
        return peers

    async def _build_inbox_prompt(
        self,
        config: AgentConfig,
        task: TaskCard,
        agent_id: str,
    ) -> str:
        """Build a filtered inbox prompt for an agent."""
        if not self._db:
            raise RuntimeError("Database not initialized")

        unread = await self._db.get_unread_messages(agent_id, task.id)

        # List available peer agent IDs in this session (excluding self)
        allowed_ids = (
            set(task.assigned_agents)
            if (task.assigned_agents or task.metadata.get("strict_agents"))
            else set(self._agents.keys())
        )
        peer_agents = [aid for aid in self._agents.keys() if aid != agent_id and aid in allowed_ids]
        peer_list = ", ".join(f"@{aid}" for aid in peer_agents) if peer_agents else "(none)"

        prompt_parts = [
            f"# Role: {config.role}",
            f"# Active Task: {task.title}",
            f"# Description: {task.description}",
            f"# Hop: {task.hop_count}/{task.max_hops}",
            f"# Available peers: {peer_list}",
            "",
            "## Unread Messages:",
        ]

        if not unread:
            prompt_parts.append("(no unread messages)")
        else:
            for msg in unread:
                prompt_parts.append(f"\n**From {msg.sender}:**\n{msg.content}")

        prompt_parts.append("\n---\nPlease respond to the above messages. Use @<peer> to hand off to another agent.")
        return "\n".join(prompt_parts)

    async def _handle_agent_message(
        self,
        sender_id: str,
        task: TaskCard,
        event: AgentEvent,
    ) -> None:
        """Handle a message posted by an agent."""
        payload = event.payload
        recipient = payload.get("recipient")
        content = payload.get("content", "")

        if not recipient or recipient not in self._agents:
            return

        # Create message from agent to recipient
        message = Message(
            task_id=task.id,
            sender=sender_id,
            recipients=[recipient],
            content=content,
            hop_count=task.hop_count,
        )

        await self._db.add_message(message)

        # Wake recipient
        await self._wake_agent(recipient, task, message)

    async def _handle_tool_call(
        self,
        agent_id: str,
        task: TaskCard,
        event: AgentEvent,
    ) -> None:
        """Handle a tool call event from an agent."""
        # Tool calls are logged but not auto-executed in this version
        # Could be extended for actual tool execution
        await self._emit(AgentEvent(
            type=EventType.TOOL_CALL,
            agent_id=agent_id,
            task_id=task.id,
            payload={**event.payload, "logged": True},
        ))

    async def _handle_guardrail_trigger(
        self,
        agent_id: str,
        task: TaskCard,
        trigger_message: Message,
        result: "GuardrailResult",
    ) -> None:
        """Handle a guardrail violation."""
        reg = self._agents[agent_id]

        # Create approval request if user decision required
        if result.requires_user_decision:
            paused_task = await self.pause_task(task.id, result.reason)
            if paused_task:
                task.status = paused_task.status
                task.paused_reason = paused_task.paused_reason
                task.updated_at = paused_task.updated_at
            reg.status = AgentStatus.WAITING_APPROVAL

            approval = ApprovalRequest(
                task_id=task.id,
                agent_id=agent_id,
                action=f"Continue after guardrail: {', '.join(result.triggered_guardrails)}",
                details={
                    "reason": result.reason,
                    "triggered_guardrails": result.triggered_guardrails,
                    "suggested_extra_hops": result.suggested_extra_hops,
                },
            )
            self._approval_queue[approval.id] = approval
            self._approval_events[approval.id] = asyncio.Event()

            await self._emit(AgentEvent(
                type=EventType.APPROVAL_REQUIRED,
                agent_id=agent_id,
                task_id=task.id,
                payload=approval.model_dump(),
            ))
        else:
            reg.status = AgentStatus.WAITING_APPROVAL
            await self._emit(AgentEvent(
                type=EventType.GUARDRAIL_TRIGGERED,
                agent_id=agent_id,
                task_id=task.id,
                payload={
                    "reason": result.reason,
                    "triggered_guardrails": result.triggered_guardrails,
                },
            ))

    # Approval queue
    def get_pending_approvals(self) -> list[ApprovalRequest]:
        """Get all pending approval requests."""
        return [
            a for a in self._approval_queue.values()
            if a.approved is None
        ]

    async def approve(self, approval_id: str, approved: bool, resolved_by: str = "user") -> bool:
        """Resolve an approval request."""
        if approval_id not in self._approval_queue:
            return False

        approval = self._approval_queue[approval_id]
        approval.approved = approved
        approval.resolved_at = datetime.now(UTC)
        approval.resolved_by = resolved_by

        event = self._approval_events.get(approval_id)
        if event:
            event.set()

        # If approved, resume task with extra hops
        if approved and approval.details.get("suggested_extra_hops"):
            await self.resume_task(approval.task_id, approval.details["suggested_extra_hops"])

        await self._emit(AgentEvent(
            type=EventType.APPROVAL_REQUIRED,
            agent_id=approval.agent_id,
            task_id=approval.task_id,
            payload={**approval.model_dump(), "resolved": True},
        ))

        return True

    async def wait_for_approval(self, approval_id: str, timeout: float | None = None) -> bool:
        """Wait for an approval decision."""
        event = self._approval_events.get(approval_id)
        if not event:
            return False

        try:
            await asyncio.wait_for(event.wait(), timeout=timeout)
            approval = self._approval_queue.get(approval_id)
            return approval.approved if approval else False
        except TimeoutError:
            return False