"""Orchestrator for HarnessMesh.

Coordinates multiple agents, manages tasks, handles message routing,
enforces guardrails, and manages approval queues.
"""

from __future__ import annotations

import asyncio
import re
import time
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable

from harness_mesh.core.adapters.base import BaseAgentAdapter
from harness_mesh.core.adapters.mock import MockAdapter
from harness_mesh.core.db import Database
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
from harness_mesh.core.skills import load_skill_content
from harness_mesh.core.worktree import WorktreeError, WorktreeManager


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
        if worktree_manager is not None:
            self._worktree_manager: WorktreeManager | None = worktree_manager
        else:
            try:
                self._worktree_manager = WorktreeManager()
            except WorktreeError:
                self._worktree_manager = None
        self._guardrails = guardrail_engine or GuardrailEngine()
        self._mcp_config_path = mcp_config_path

        self._agents: dict[str, AgentRegistration] = {}
        self._event_listeners: list[Callable[[AgentEvent], Any]] = []
        self._approval_queue: dict[str, ApprovalRequest] = {}
        self._approval_events: dict[str, asyncio.Event] = {}
        self._pending_approval_context: dict[str, dict[str, Any]] = {}
        self._background_tasks: set[asyncio.Task[Any]] = set()
        self._running = db is not None
        self._kill_event = asyncio.Event()
        # Per-agent task tracking for stop/cancel
        self._agent_tasks: dict[str, set[asyncio.Task[Any]]] = defaultdict(set)
        # Per-agent lock to prevent concurrent wake-ups of the same agent
        self._agent_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

    async def initialize(self, db_path: str | None = None) -> None:
        """Initialize database and core services."""
        if self._db is None:
            self._db = Database(db_path or ".harness/harness.db")
            await self._db.init()
        self._running = True
        self._kill_event.clear()

    async def shutdown(self) -> None:
        """Shutdown all agents and close connections."""
        self._running = False
        self._kill_event.set()

        # Cancel background tasks
        for task in self._background_tasks:
            task.cancel()
        if self._background_tasks:
            await asyncio.gather(*self._background_tasks, return_exceptions=True)
        self._background_tasks.clear()
        self._pending_approval_context.clear()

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

        # Create worktree if agent has write permissions and git worktrees are available
        workdir = None
        if self._worktree_manager and self._worktree_manager.can_write(config.permission_profile):
            workdir = str(await self._worktree_manager.ensure_worktree(config.id))

        default_root = str(self._worktree_manager.repo_root) if self._worktree_manager else str(Path.cwd())
        # Start adapter
        await adapter.start(
            workdir or default_root,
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
        if not self._running or self._db is None or self._kill_event.is_set():
            return

        if agent_id not in self._agents:
            return

        reg = self._agents[agent_id]
        if reg.adapter.is_running:
            await reg.adapter.stop()

        # Clean up worktree if it was created
        if reg.workdir and self._worktree_manager:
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

    async def stop_agent(self, agent_id: str) -> bool:
        """Stop/cancel an agent's current turn and reset its adapter for a clean next turn.
        
        Returns True if agent was found and stopped, False if agent not found.
        """
        if agent_id not in self._agents:
            return False

        reg = self._agents[agent_id]

        # Cancel any running background tasks for this agent
        for task in self._agent_tasks.get(agent_id, set()):
            task.cancel()
        # Wait briefly for cancellation to propagate
        if self._agent_tasks.get(agent_id):
            await asyncio.gather(*self._agent_tasks[agent_id], return_exceptions=True)
        self._agent_tasks[agent_id].clear()

        # Stop and restart the adapter in its workdir for a clean state
        if reg.adapter.is_running:
            await reg.adapter.stop()
        default_root = str(self._worktree_manager.repo_root) if self._worktree_manager else str(Path.cwd())
        await reg.adapter.start(
            reg.workdir or default_root,
            mcp_config_path=self._mcp_config_path,
        )

        # Reset agent status
        reg.status = AgentStatus.IDLE
        reg.current_task_id = None
        await self._emit(AgentEvent(
            type=EventType.STATUS_CHANGED,
            agent_id=agent_id,
            task_id="",
            payload={"status": "idle", "reason": "cancelled_by_user"},
        ))

        return True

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
        if self._worktree_manager and self._worktree_manager.can_write(profile):
            # Ensure worktree exists
            if not reg.workdir:
                reg.workdir = str(await self._worktree_manager.ensure_worktree(agent_id))
        else:
            # Clean up worktree if it exists and new profile doesn't allow write
            if reg.workdir and self._worktree_manager:
                try:
                    await self._worktree_manager.remove_worktree(agent_id, force=True)
                except Exception:
                    pass
                reg.workdir = None

        # Restart adapter in updated workdir
        if reg.adapter.is_running:
            await reg.adapter.stop()
        default_root = str(self._worktree_manager.repo_root) if self._worktree_manager else str(Path.cwd())
        await reg.adapter.start(
            reg.workdir or default_root,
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
        if self._db is None:
            return None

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
        if self._db is None:
            return None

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

    def track_background_task(self, task: asyncio.Task[Any]) -> None:
        """Track a background task so kill_all() and shutdown() cancel it cleanly."""
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    async def kill_all(self) -> None:
        """Emergency stop: halt all agents, cancel in-flight tasks, and return agents to idle."""
        self._kill_event.set()

        current = asyncio.current_task()
        tasks_to_cancel: set[asyncio.Task[Any]] = set()
        for task in self._background_tasks:
            if task is not current and not task.done():
                tasks_to_cancel.add(task)
        for agent_task_set in self._agent_tasks.values():
            for task in agent_task_set:
                if task is not current and not task.done():
                    tasks_to_cancel.add(task)

        for task in tasks_to_cancel:
            task.cancel()
        if tasks_to_cancel:
            await asyncio.gather(*tasks_to_cancel, return_exceptions=True)

        self._background_tasks.clear()
        for agent_task_set in self._agent_tasks.values():
            agent_task_set.clear()
        self._pending_approval_context.clear()

        for agent_id, reg in self._agents.items():
            if reg.adapter.is_running:
                await reg.adapter.stop()
            reg.status = AgentStatus.IDLE
            reg.current_task_id = None
            await self._emit(AgentEvent(
                type=EventType.STATUS_CHANGED,
                agent_id=agent_id,
                task_id="",
                payload={"status": "idle", "reason": "kill_all"},
            ))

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

        if sender == "user":
            self._kill_event.clear()

        task = await self._db.get_task(task_id)
        if not task:
            raise ValueError(f"Task {task_id} not found")

        # Ignore markdown blockquote lines (> ...) when scanning for @mentions
        # so quoting another message containing @agent never accidentally wakes it.
        unquoted_content = "\n".join(
            line for line in content.splitlines() if not line.lstrip().startswith(">")
        ).strip()
        mention_source = unquoted_content or content

        # Parse leading @mentions (only at start of unquoted content)
        leading_match = self.LEADING_MENTIONS_PATTERN.match(mention_source)
        if leading_match:
            # Extract only the leading @mentions
            leading_mentions = self.MENTION_PATTERN.findall(leading_match.group(0))
            recipients = leading_mentions
        else:
            # Fall back to all @mentions in unquoted content, then task.assigned_agents
            mentions = self.MENTION_PATTERN.findall(mention_source)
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

        # FIX P0 #1: Wake up target agents IN PARALLEL (lock is acquired inside _process_agent_inbox)
        if valid_recipients and not self._kill_event.is_set():
            await self.dispatch_message(task_id, message)

        return message

    async def dispatch_message(self, task_id: str, message: Message) -> None:
        """Dispatch an existing persisted message to its target recipients in parallel."""
        if not self._running or self._db is None or self._kill_event.is_set():
            return

        task = await self._db.get_task(task_id)
        if not task or not message.recipients:
            return

        parallel_cohort = set(message.recipients) if len(message.recipients) > 1 else None
        await asyncio.gather(
            *(
                self._process_agent_inbox(
                    agent_id,
                    task,
                    message,
                    bypass_approval=False,
                    parallel_cohort=parallel_cohort,
                )
                for agent_id in message.recipients
            ),
            return_exceptions=True,
        )

    async def replay_user_message(
        self,
        task_id: str,
        message_id: str,
        new_content: str | None = None,
    ) -> tuple[Message, int]:
        """Edit (optionally) and prepare an existing user message for in-place retry.

        Deletes all messages created strictly after ``message_id``, updates the
        message content and recipients in-place if ``new_content`` is provided,
        and recalculates ``task.hop_count`` without inserting a duplicate row.
        """
        if not self._db:
            raise RuntimeError("Database not initialized")

        task = await self._db.get_task(task_id)
        if not task:
            raise ValueError(f"Task '{task_id}' not found")

        messages = await self._db.list_messages(task_id, limit=500)
        original_msg = next((m for m in messages if m.id == message_id), None)
        if not original_msg:
            raise ValueError(f"Message '{message_id}' not found in task '{task_id}'")

        content = new_content if new_content is not None else original_msg.content
        self._kill_event.clear()

        # Resolve target recipients using the exact same rules as handle_user_message
        unquoted_content = "\n".join(
            line for line in content.splitlines() if not line.lstrip().startswith(">")
        ).strip()
        mention_source = unquoted_content or content

        leading_match = self.LEADING_MENTIONS_PATTERN.match(mention_source)
        if leading_match:
            recipients = self.MENTION_PATTERN.findall(leading_match.group(0))
        else:
            mentions = self.MENTION_PATTERN.findall(mention_source)
            recipients = mentions if mentions else task.assigned_agents

        if not recipients:
            recipients = list(self._agents.keys())

        valid_recipients = [r for r in recipients if r in self._agents]
        if not valid_recipients:
            raise ValueError("No valid recipient agents found")

        if task.assigned_agents or task.metadata.get("strict_agents"):
            allowed = set(task.assigned_agents)
            valid_recipients = [r for r in valid_recipients if r in allowed]
            if not valid_recipients:
                raise ValueError(
                    "Target agent is not in this session. Add it from the sidebar (+ Add Agent) first."
                )

        # Remove any stale replies/messages after this turn
        deleted = await self._db.delete_messages_after(task_id, message_id)

        # Update the message in-place in DB
        updated_msg = await self._db.update_message(
            message_id,
            content,
            recipients=valid_recipients,
        )
        if not updated_msg:
            raise ValueError(f"Failed to update message '{message_id}'")

        # Recalculate hop_count from remaining agent messages
        remaining = await self._db.list_messages(task_id, limit=500)
        task.hop_count = max(0, sum(1 for m in remaining if m.sender != "user"))
        await self._db.update_task(task)

        return updated_msg, deleted

    async def _process_agent_inbox(
        self,
        agent_id: str,
        task: TaskCard,
        trigger_message: Message,
        *,
        bypass_approval: bool = False,
        parallel_cohort: set[str] | None = None,
    ) -> None:
        """Wake an agent to process its inbox.

        Args:
            agent_id: The agent to wake.
            task: The task card.
            trigger_message: The message that triggered this agent wake.
            bypass_approval: If True, skip ASK_APPROVAL guardrail for this turn (used after user approval).
            parallel_cohort: When this wake is part of a parallel fan-out for the same user
                message, the full set of cohort agent IDs (including this agent).
        """
        if not self._running or self._db is None or self._kill_event.is_set():
            return

        if agent_id not in self._agents:
            return

        # Normalize cohort: only peers other than self are relevant
        cohort_peers: set[str] = {
            p for p in (parallel_cohort or set()) if p != agent_id and p in self._agents
        }
        # A turn triggered by anyone other than the user is a handoff
        is_handoff = bool(trigger_message.sender) and trigger_message.sender != "user"

        peers_to_wake: list[str] = []
        trigger_msgs: list[Message] = []
        explicit_wake_queue: list[tuple[str, Message]] = []

        async with self._agent_locks[agent_id]:
            if not self._running or self._db is None or self._kill_event.is_set():
                return

            reg = self._agents[agent_id]
            if reg.status in (AgentStatus.ERROR, AgentStatus.PAUSED):
                return

            # Build filtered inbox prompt
            prompt = await self._build_inbox_prompt(
                reg.config,
                task,
                agent_id,
                parallel_cohort=parallel_cohort,
                is_handoff=is_handoff,
            )

            # Run guardrails
            unread = await self._db.get_unread_messages(agent_id, task.id)
            all_messages = await self._db.list_messages(task.id)

            # For ASK_APPROVAL agents, if bypass_approval is True, pass requires_write=False
            # so the permission check doesn't re-trigger approval. Other guardrails (hop_limit,
            # ping_pong, empty_message) still run normally.
            requires_write = False
            if not bypass_approval:
                requires_write = (
                    self._worktree_manager.can_write(reg.config.permission_profile)
                    if self._worktree_manager
                    else False
                )

            guardrail_result = self._guardrails.evaluate_all(
                task=task,
                agent_config=reg.config,
                messages=all_messages,
                new_message_content=prompt,
                action="process_inbox",
                requires_write=requires_write,
            )

            if not guardrail_result.allowed:
                # Handle guardrail trigger
                await self._handle_guardrail_trigger(
                    agent_id, task, trigger_message, guardrail_result
                )
                return

            # Progress Signature Guardrail (Phase D3) - non-blocking guidance
            # Check for actual progress: file changes, plan steps, novel content
            # We estimate file changes from recent tool calls in message metadata
            changed_files = 0
            plan_progress = 0
            if task.metadata:
                # Check for file changes from recent tool calls
                recent_tool_msgs = [m for m in all_messages[-5:] if m.metadata and m.metadata.get("tool") in ("write_file", "edit_file")]
                changed_files = len(recent_tool_msgs)
                # Check for plan step updates
                plan_steps = task.metadata.get("plan_steps", [])
                if plan_steps:
                    # Count steps marked as "done" or "in_progress" as progress
                    plan_progress = sum(1 for s in plan_steps if isinstance(s, dict) and s.get("status") in ("done", "in_progress"))
            
            progress_result = self._guardrails.check_progress(
                messages=all_messages,
                agent_id=agent_id,
                changed_files_count=changed_files,
                plan_progress_count=plan_progress,
            )
            
            # If guidance to consolidate, emit a non-blocking event for UI
            if progress_result.guidance == "consolidate":
                await self._emit(AgentEvent(
                    type=EventType.GUARDRAIL_TRIGGERED,
                    agent_id=agent_id,
                    task_id=task.id,
                    payload={
                        "guardrail": "progress_signature",
                        "reason": progress_result.reason,
                        "guidance": "consolidate",
                        "indicators": progress_result.progress_indicators,
                    },
                ))

            # FIX #1: Mark ALL unread messages as read (not just trigger message)
            # to prevent re-feeding on subsequent turns
            unread_ids = list({m.id for m in unread} | {trigger_message.id})
            await self._db.mark_read(unread_ids, agent_id)

            # Update status
            reg.status = AgentStatus.WORKING
            reg.current_task_id = task.id
            await self._emit(AgentEvent(
                type=EventType.STATUS_CHANGED,
                agent_id=agent_id,
                task_id=task.id,
                payload={"status": "working"},
            ))

            # Auto-checkpoint before write turn (if agent has write permissions)
            if reg.workdir and self._worktree_manager and self._worktree_manager.can_write(reg.config.permission_profile):
                try:
                    await self._worktree_manager.create_checkpoint(agent_id, label=f"before-hop-{task.hop_count}")
                except Exception:
                    # Never block a turn on checkpoint failure
                    pass

            # Track this agent task for stop/cancel
            current_task = asyncio.current_task()
            if current_task:
                self._agent_tasks[agent_id].add(current_task)
                current_task.add_done_callback(lambda t: self._agent_tasks[agent_id].discard(t))

            # Restart adapter cleanly if it was stopped (e.g. after kill_all)
            if not reg.adapter.is_running:
                default_root = (
                    str(self._worktree_manager.repo_root)
                    if self._worktree_manager
                    else str(Path.cwd())
                )
                await reg.adapter.start(
                    reg.workdir or default_root,
                    mcp_config_path=self._mcp_config_path,
                )

            # FIX #3: Track pre-turn message IDs to detect MCP messages written during this turn
            pre_turn_msg_ids = {m.id for m in await self._db.list_messages(task.id)}

            # Stream agent response - accumulate tokens, usage, duration, and explicit MESSAGE_POSTED
            accumulated_tokens: list[str] = []
            explicit_message_posted = False
            turn_start = time.monotonic()
            turn_usage: dict[str, int] = {}

            try:
                async for event in reg.adapter.send(prompt, reg.adapter.session_id):
                    if self._kill_event.is_set() or not self._running:
                        return
                    event.task_id = task.id
                    await self._emit(event)

                    # Capture usage metrics for Analytics & Context Meter
                    raw_usage = event.payload.get("usage")
                    if isinstance(raw_usage, dict):
                        inp = int(raw_usage.get("input_tokens") or 0)
                        out = int(raw_usage.get("output_tokens") or 0)
                        tot = int(raw_usage.get("total_tokens") or (inp + out))
                        if tot > 0 or inp > 0 or out > 0:
                            turn_usage = {
                                "input_tokens": inp,
                                "output_tokens": out,
                                "total_tokens": tot,
                            }

                    # Handle special events
                    if event.type == EventType.MESSAGE_POSTED:
                        explicit_message_posted = True
                        queued = await self._handle_agent_message(agent_id, task, event, defer_wake=True)
                        if queued:
                            explicit_wake_queue.append(queued)
                    elif event.type == EventType.TOOL_CALL:
                        await self._handle_tool_call(agent_id, task, event)
                    elif event.type == EventType.TOKEN:
                        token = str(event.payload.get("token", ""))
                        if token:
                            accumulated_tokens.append(token)
            finally:
                # Clean up task tracking
                if current_task:
                    self._agent_tasks[agent_id].discard(current_task)

            if not self._running or self._db is None or self._kill_event.is_set():
                return

            turn_duration_s = round(time.monotonic() - turn_start, 2)
            turn_metadata: dict[str, Any] = {"duration_s": turn_duration_s}
            if turn_usage:
                turn_metadata["usage"] = turn_usage

            # FIX #3: After adapter.send(), detect MCP messages written during this turn
            post_turn_messages = await self._db.list_messages(task.id)
            mcp_new_msgs = [
                m for m in post_turn_messages
                if m.id not in pre_turn_msg_ids and m.sender == agent_id
            ]

            # Emit MESSAGE_POSTED for MCP messages and collect recipients already notified
            mcp_notified_peers: list[str] = []
            allowed_peers = (
                set(task.assigned_agents)
                if (task.assigned_agents or task.metadata.get("strict_agents"))
                else None
            )
            for mcp_msg in mcp_new_msgs:
                await self._emit(AgentEvent(
                    type=EventType.MESSAGE_POSTED,
                    agent_id=agent_id,
                    task_id=task.id,
                    payload=mcp_msg.model_dump(),
                ))
                for recipient in mcp_msg.recipients:
                    if recipient != "all" and recipient != agent_id and recipient in self._agents:
                        if allowed_peers is not None and recipient not in allowed_peers:
                            continue
                        if recipient not in mcp_notified_peers:
                            mcp_notified_peers.append(recipient)

            # Update hop count (for non-explicit-handoff turns; explicit_wake_queue increments after unwinding)
            if not explicit_wake_queue:
                task.hop_count += 1
                task.updated_at = datetime.now(UTC)
                await self._db.update_task(task)

            # FIX #3: Auto-handoff / persistence logic
            response_text = "".join(accumulated_tokens).strip()

            # Extract @mentions from accumulated response text
            mentioned_peers = self._extract_peer_mentions(response_text, agent_id)
            if task.assigned_agents or task.metadata.get("strict_agents"):
                allowed = set(task.assigned_agents)
                mentioned_peers = [p for p in mentioned_peers if p in allowed]

            # Respect max_hops (0 = unlimited): do not hand off once hop_count >= max_hops
            hop_limit_reached = task.max_hops > 0 and task.hop_count >= task.max_hops
            handoff_peers = [] if hop_limit_reached else mentioned_peers

            # Parallel cohort: peers answering this SAME user message are already running, so
            # cross-@mentions between them must NOT trigger a redundant mutual re-wake loop.
            # (Explicit MCP send_message below still works; single-agent handoffs are unaffected.)
            if cohort_peers:
                handoff_peers = [p for p in handoff_peers if p not in cohort_peers]

            persisted_msg: Message | None = None
            # If agent didn't explicitly post a message via MESSAGE_POSTED event,
            # and didn't send via MCP, persist the response text as a message with usage metadata
            if not explicit_message_posted and not mcp_new_msgs and response_text:
                recipients = handoff_peers if handoff_peers else ["user"]
                persisted_msg = Message(
                    task_id=task.id,
                    sender=agent_id,
                    recipients=recipients,
                    content=response_text,
                    hop_count=task.hop_count,
                    metadata=turn_metadata,
                )
                await self._db.add_message(persisted_msg)
                if handoff_peers:
                    await self._emit(AgentEvent(
                        type=EventType.MESSAGE_POSTED,
                        agent_id=agent_id,
                        task_id=task.id,
                        payload=persisted_msg.model_dump(),
                    ))
                else:
                    await self._emit(AgentEvent(
                        type=EventType.MESSAGE_POSTED,
                        agent_id=agent_id,
                        task_id=task.id,
                        payload={**persisted_msg.model_dump(), "persisted_only": True},
                    ))

            # FIX #3 + P0 #1: Compute peers to wake (union of MCP recipients and @mentions, deduped)
            peers_to_wake = list(mcp_notified_peers)
            for peer in handoff_peers:
                if peer not in peers_to_wake:
                    peers_to_wake.append(peer)

            # Filter: only registered agents, not self, allowed by task assignment, and hop limit not exceeded (0 = unlimited)
            if task.max_hops > 0 and task.hop_count >= task.max_hops:
                peers_to_wake = []
            else:
                peers_to_wake = [
                    p for p in peers_to_wake
                    if p != agent_id
                    and p in self._agents
                    and (allowed_peers is None or p in allowed_peers)
                ]

            if peers_to_wake:
                if mcp_new_msgs:
                    trigger_msgs = [mcp_new_msgs[-1]] * len(peers_to_wake)
                elif persisted_msg is not None:
                    trigger_msgs = [persisted_msg] * len(peers_to_wake)
                else:
                    trigger_msgs = [trigger_message] * len(peers_to_wake)

            reg.status = AgentStatus.IDLE
            idle_payload: dict[str, Any] = {"status": "idle", "hop_count": task.hop_count}
            if turn_usage:
                idle_payload["usage"] = turn_usage
            await self._emit(AgentEvent(
                type=EventType.STATUS_CHANGED,
                agent_id=agent_id,
                task_id=task.id,
                payload=idle_payload,
            ))

        # Wake downstream peers AFTER releasing self._agent_locks[agent_id] to prevent re-entry deadlocks!
        if not self._kill_event.is_set() and self._running:
            wake_pairs: list[tuple[str, Message]] = []
            seen_peers: set[str] = set()
            for p_id, t_msg in explicit_wake_queue:
                if p_id != agent_id and p_id in self._agents and p_id not in seen_peers:
                    seen_peers.add(p_id)
                    wake_pairs.append((p_id, t_msg))
            for p_id, t_msg in zip(peers_to_wake, trigger_msgs):
                if p_id != agent_id and p_id in self._agents and p_id not in seen_peers:
                    seen_peers.add(p_id)
                    wake_pairs.append((p_id, t_msg))
            if wake_pairs:
                await asyncio.gather(
                    *(
                        self._process_agent_inbox(
                            peer_id,
                            task,
                            t_msg,
                            bypass_approval=False,
                            parallel_cohort=parallel_cohort,
                        )
                        for peer_id, t_msg in wake_pairs
                    ),
                    return_exceptions=True,
                )
            if explicit_wake_queue and self._db is not None and self._running:
                task.hop_count += 1
                task.updated_at = datetime.now(UTC)
                await self._db.update_task(task)

    async def _wake_agent(
        self,
        agent_id: str,
        task: TaskCard,
        trigger_message: Message,
    ) -> None:
        """Legacy wrapper for backward compatibility."""
        await self._process_agent_inbox(agent_id, task, trigger_message, bypass_approval=False)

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

    # Project memory files combined in priority order, capped at this many chars total.
    PROJECT_MEMORY_FILES: tuple[str, ...] = (
        "HARNESS.md",
        "AGENTS.md",
        "CLAUDE.md",
        ".github/copilot-instructions.md",
    )
    PROJECT_MEMORY_MAX_CHARS: int = 8000

    @classmethod
    def _load_project_memory(cls, repo_root: Path) -> tuple[str, str]:
        """Load and combine project memory from all supported ecosystem files.

        Checks (in priority order) ``HARNESS.md``, ``AGENTS.md``, ``CLAUDE.md``
        and ``.github/copilot-instructions.md``, combining present files into
        one blob capped at 8000 chars. Returns ``(filenames_label, content)``
        where ``filenames_label`` is a comma-separated list (``""`` if none).
        """
        sections: list[str] = []
        found: list[str] = []
        remaining = cls.PROJECT_MEMORY_MAX_CHARS

        resolved_root = repo_root.resolve()
        for filename in cls.PROJECT_MEMORY_FILES:
            if remaining <= 0:
                break
            path = repo_root / filename
            if path.is_symlink():
                continue
            try:
                resolved_path = path.resolve()
            except OSError:
                continue
            if not resolved_path.is_relative_to(resolved_root):
                continue
            if not path.is_file():
                continue
            try:
                content = path.read_text(encoding="utf-8")
            except Exception:
                continue
            content = content.strip()
            if not content:
                continue

            header = f"<!-- {filename} -->"
            budget = remaining - len(header) - 2  # newline separators
            if budget <= 0:
                break
            if len(content) > budget:
                content = content[: max(0, budget - 20)].rstrip() + "\n... [truncated]"

            sections.append(f"{header}\n{content}")
            found.append(filename)
            remaining -= len(sections[-1]) + 2

        if not sections:
            return "", ""
        return ", ".join(found), "\n\n".join(sections)

    # Token estimation constants (approx 4 chars = 1 token for English text)
    CHARS_PER_TOKEN = 4
    # Default token budget for context window (reserve space for system prompt, unread messages, etc.)
    DEFAULT_CONTEXT_TOKEN_BUDGET = 8000
    # Minimum tokens to reserve for unread messages and response
    MIN_RESERVED_TOKENS = 2000

    @staticmethod
    def _estimate_tokens(text: str) -> int:
        """Rough token estimation: ~4 chars per token."""
        return max(1, len(text) // Orchestrator.CHARS_PER_TOKEN)

    @staticmethod
    def _build_compact_summary(messages: list[Message], max_chars: int = 2000) -> str:
        """Build a concise summary of older messages for context compaction."""
        if not messages:
            return ""
        
        summary_parts = ["## Compacted History (older messages)"]
        summary_parts.append(f"**{len(messages)} messages summarized:**")
        
        # Group by sender
        by_sender: dict[str, list[Message]] = {}
        for msg in messages:
            by_sender.setdefault(msg.sender, []).append(msg)
        
        for sender, msgs in by_sender.items():
            if sender == "user":
                # For user: show key prompts
                prompts = [m.content[:150] for m in msgs[-3:]]
                summary_parts.append(f"\n**User ({len(msgs)} messages):**")
                for p in prompts:
                    summary_parts.append(f"  - {p}{'...' if len(p) >= 150 else ''}")
            else:
                # For agents: show last substantive message
                last_msg = msgs[-1]
                preview = last_msg.content[:200]
                summary_parts.append(f"\n**{sender} ({len(msgs)} messages):** Last: {preview}{'...' if len(last_msg.content) > 200 else ''}")
        
        summary = "\n".join(summary_parts)
        if len(summary) > max_chars:
            summary = summary[:max_chars] + "\n... [truncated]"
        return summary

    async def _build_inbox_prompt(
        self,
        config: AgentConfig,
        task: TaskCard,
        agent_id: str,
        parallel_cohort: set[str] | None = None,
        is_handoff: bool = False,
    ) -> str:
        """Build a filtered inbox prompt for an agent using token-aware sliding window.

        Args:
            config: The agent's configuration.
            task: The active task card.
            agent_id: The agent receiving this prompt.
            parallel_cohort: Set of agent IDs (including self) answering the same user
                message in parallel. Used to tell this agent its peers are already responding.
            is_handoff: True when another agent (not ``user``) triggered this turn.
        """
        if not self._db:
            raise RuntimeError("Database not initialized")

        unread = await self._db.get_unread_messages(agent_id, task.id)
        all_messages = await self._db.list_messages(task.id)
        unread_ids = {m.id for m in unread}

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
            f"# Hop: {task.hop_count}" if task.max_hops <= 0 else f"# Hop: {task.hop_count}/{task.max_hops}",
            f"# Available peers: {peer_list}",
            "",
        ]

        # Project Memory (HARNESS.md / AGENTS.md)
        if self._worktree_manager and self._worktree_manager.repo_root:
            filename, content = self._load_project_memory(self._worktree_manager.repo_root)
            if content:
                prompt_parts.append(f"## Project Rules ({filename})")
                prompt_parts.append(content.strip())
                prompt_parts.append("---")

        # Compacted Session Context (from previous compactions)
        compacted_summary = task.metadata.get("compacted_summary")
        if compacted_summary:
            prompt_parts.append("## Compacted Session Context")
            prompt_parts.append(compacted_summary.strip())
            prompt_parts.append("---")

        # Active Skills (Antigravity / Gemini & workspace SKILL.md)
        active_skills = task.metadata.get("active_skills")
        if isinstance(active_skills, list) and active_skills:
            repo_root = self._worktree_manager.repo_root if self._worktree_manager else None
            for skill_name in active_skills:
                if not isinstance(skill_name, str) or not skill_name.strip():
                    continue
                skill_body = load_skill_content(skill_name, repo_root=repo_root, max_chars=4000)
                if skill_body:
                    prompt_parts.append(f"## Active Skill: {skill_name}")
                    prompt_parts.append(skill_body.strip())
                    prompt_parts.append("---")

        # Prepend shared scratchpad/task spec if present
        scratchpad = task.metadata.get("scratchpad", "")
        if scratchpad and scratchpad.strip():
            prompt_parts.append("## Shared Task Spec / Scratchpad")
            prompt_parts.append(scratchpad.strip())
            prompt_parts.append("---")

        # Token-aware sliding window for conversation history
        prior_messages = [m for m in all_messages if m.id not in unread_ids]
        
        # Build fixed preamble to estimate its token cost
        preamble = "\n".join(prompt_parts)
        preamble_tokens = self._estimate_tokens(preamble)
        
        # Estimate unread messages token cost (always included)
        unread_text = ""
        if unread:
            for msg in unread:
                unread_text += f"\n**From {msg.sender}:**\n{msg.content}"
        else:
            unread_text = "(no unread messages)"
        unread_tokens = self._estimate_tokens(unread_text)
        
        # Calculate available budget for prior messages
        available_tokens = self.DEFAULT_CONTEXT_TOKEN_BUDGET - preamble_tokens - unread_tokens - self.MIN_RESERVED_TOKENS
        available_tokens = max(500, available_tokens)  # Minimum budget
        
        # Sliding window: include as many recent prior messages as fit in token budget
        included_prior: list[Message] = []
        compacted_prior: list[Message] = []
        used_tokens = 0
        
        # Process prior messages from newest to oldest
        for msg in reversed(prior_messages):
            recipients_str = ", ".join(msg.recipients) if msg.recipients else "none"
            msg_text = f"[{msg.sender} -> {recipients_str}]: {msg.content}"
            msg_tokens = self._estimate_tokens(msg_text)
            
            if used_tokens + msg_tokens <= available_tokens:
                included_prior.insert(0, msg)  # Prepend to maintain chronological order
                used_tokens += msg_tokens
            else:
                compacted_prior.insert(0, msg)
        
        # Add compacted summary of older messages if any
        if compacted_prior:
            compacted_summary_text = self._build_compact_summary(compacted_prior)
            if compacted_summary_text:
                prompt_parts.append(compacted_summary_text)
                prompt_parts.append("---")
        
        # Add included recent prior messages
        if included_prior:
            prompt_parts.append("## Recent Conversation Thread")
            for msg in included_prior:
                recipients_str = ", ".join(msg.recipients) if msg.recipients else "none"
                content = msg.content
                # Truncate very long messages
                if len(content) > 2000:
                    content = content[:2000] + "… [truncated]"
                prompt_parts.append(f"[{msg.sender} -> {recipients_str}]: {content}")
            prompt_parts.append("---")

        prompt_parts.append("## Unread Messages (Action Required):")

        if not unread:
            prompt_parts.append("(no unread messages)")
        else:
            for msg in unread:
                prompt_parts.append(f"\n**From {msg.sender}:**\n{msg.content}")

        prompt_parts.append(
            "\n---\n"
            "Please respond to the above messages. Use @<peer> to hand off to another agent.\n"
            "Respond once with substantive new information. "
            "Do NOT repeat a previous review or message already in the thread. "
            "Only @mention another agent if you explicitly need them to take the next action."
        )

        cohort_peers = (
            sorted(p for p in parallel_cohort if p != agent_id)
            if parallel_cohort
            else []
        )
        if cohort_peers:
            peer_names = ", ".join(f"@{p}" for p in cohort_peers)
            prompt_parts.append(
                f"NOTE: Peers ({peer_names}) are ALREADY answering this same user message in parallel. "
                "Provide ONLY your own independent perspective; do NOT @mention them just to ask for "
                "their opinion."
            )

        if is_handoff:
            prompt_parts.append(
                "NOTE: Do NOT repeat proposals or points already stated in the conversation thread above. "
                "Only add genuinely new critique, synthesis, or concrete actions."
            )

        return "\n".join(prompt_parts)

    async def _handle_agent_message(
        self,
        sender_id: str,
        task: TaskCard,
        event: AgentEvent,
        *,
        defer_wake: bool = False,
    ) -> tuple[str, Message] | None:
        """Handle a message posted by an agent."""
        payload = event.payload
        recipient = payload.get("recipient")
        content = payload.get("content", "")

        if not recipient or recipient not in self._agents or self._db is None:
            return None

        # Create message from agent to recipient
        message = Message(
            task_id=task.id,
            sender=sender_id,
            recipients=[recipient],
            content=content,
            hop_count=task.hop_count,
        )

        await self._db.add_message(message)

        if defer_wake:
            return (recipient, message)

        # Wake recipient
        await self._wake_agent(recipient, task, message)
        return (recipient, message)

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

        # Handle update_steps with structured steps for live plan checklist
        if isinstance(event.payload.get("steps"), list) and self._db:
            valid_statuses = {
                "pending",
                "in_progress",
                "done",
                "completed",
                "skipped",
                "failed",
            }
            steps = [
                {
                    **step,
                    "status": (
                        step.get("status")
                        if step.get("status") in valid_statuses
                        else "pending"
                    ),
                }
                for step in event.payload["steps"]
                if isinstance(step, dict)
            ]
            task.metadata["plan_steps"] = steps
            task.updated_at = datetime.now(UTC)
            await self._db.update_task(task)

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

            # Store context for resume after approval
            self._pending_approval_context[approval.id] = {
                "agent_id": agent_id,
                "task_id": task.id,
                "trigger_message": trigger_message,
                "triggered_guardrails": list(result.triggered_guardrails),
                "suggested_extra_hops": result.suggested_extra_hops,
            }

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

        # Emit single approval_resolved event for UI
        await self._emit(AgentEvent(
            type=EventType.APPROVAL_REQUIRED,
            agent_id=approval.agent_id,
            task_id=approval.task_id,
            payload={**approval.model_dump(), "resolved": True, "action_type": "approval_resolved"},
        ))

        # Pop and handle approval context
        ctx = self._pending_approval_context.pop(approval_id, None)
        if ctx is None:
            return True

        # Fetch fresh task and agent registration
        task = await self._db.get_task(ctx["task_id"]) if self._db else None
        reg = self._agents.get(ctx["agent_id"])

        if approved:
            if task:
                # If hop_limit was triggered, increase max_hops
                if "hop_limit" in ctx["triggered_guardrails"]:
                    task.max_hops += (ctx["suggested_extra_hops"] or 4)
                # If task was paused, reactivate it
                if task.status == "paused":
                    task.status = "active"
                    task.paused_reason = None
                task.updated_at = datetime.now(UTC)
                await self._db.update_task(task)

            if reg and task:
                reg.status = AgentStatus.IDLE
                # Schedule the approved turn to execute cleanly in background
                bg = asyncio.create_task(
                    self._process_agent_inbox(
                        ctx["agent_id"],
                        task,
                        ctx["trigger_message"],
                        bypass_approval=True,
                    )
                )
                self._background_tasks.add(bg)
                bg.add_done_callback(self._background_tasks.discard)
                # Yield once so POST /api/approvals/{id}/approve returns promptly
                await asyncio.sleep(0)

        else:  # Rejected
            # Mark trigger message as read so it's not reprocessed
            if self._db:
                await self._db.mark_read([ctx["trigger_message"].id], ctx["agent_id"])
            if reg:
                reg.status = AgentStatus.IDLE
                await self._emit(AgentEvent(
                    type=EventType.STATUS_CHANGED,
                    agent_id=reg.config.id,
                    task_id=task.id if task else "",
                    payload={"status": "idle", "reason": "approval_rejected"},
                ))
            if task and task.status == "paused":
                task.status = "active"
                task.paused_reason = None
                task.updated_at = datetime.now(UTC)
                await self._db.update_task(task)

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

    async def resolve_approval(self, request_id: str, approved: bool, resolved_by: str = "user") -> bool:
        """Resolve an approval request (alias for approve for clearer API)."""
        return await self.approve(request_id, approved, resolved_by)