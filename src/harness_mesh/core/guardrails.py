"""Guardrail engine for HarnessMesh.

Implements safety checks including hop limits, ping-pong detection,
empty message filtering, permission validation, and progress signature.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from typing import Any

from harness_mesh.core.models import (
    AgentConfig,
    GuardrailResult,
    Message,
    PermissionProfile,
    TaskCard,
)


@dataclass
class ProgressCheckResult:
    """Result of a progress signature check."""
    has_progress: bool
    reason: str
    guidance: str | None = None  # "consolidate" | None
    progress_indicators: dict[str, Any] | None = None


class GuardrailEngine:
    """Engine for evaluating guardrails on agent actions."""

    # Patterns for detecting pleasantry-only messages
    PLEASANTRY_PATTERNS = [
        r"^(hi|hello|hey|thanks|thank you|ok|okay|sure|yes|no|great|good)\.?$",
        r"^(sounds good|looks good|understood|got it|will do)\.?$",
        r"^(ack|acknowledged|roger|copy)\.?$",
    ]

    def __init__(
        self,
        default_max_hops: int = 6,
        ping_pong_threshold: int = 3,
        progress_window: int = 3,  # Number of consecutive turns without progress before guidance
    ) -> None:
        self.default_max_hops = default_max_hops
        self.ping_pong_threshold = ping_pong_threshold
        self.progress_window = progress_window
        self._pleasantry_regex = re.compile(
            "|".join(self.PLEASANTRY_PATTERNS), re.IGNORECASE
        )
        # Track consecutive turns without progress per agent
        self._no_progress_count: dict[str, int] = {}

    def check_hop_limit(self, task: TaskCard, agent_config: AgentConfig) -> GuardrailResult:
        """Check if task has exceeded maximum hops (0 = unlimited)."""
        if task.max_hops <= 0:
            return GuardrailResult(allowed=True, reason="Unlimited hops")
        max_hops = (
            task.max_hops
            if task.max_hops > self.default_max_hops
            else (agent_config.max_hops or self.default_max_hops)
        )
        if task.hop_count >= max_hops:
            return GuardrailResult(
                allowed=False,
                reason=f"Task hop limit reached ({task.hop_count}/{max_hops}). "
                "Requires user approval to continue.",
                requires_user_decision=True,
                suggested_extra_hops=4,
                triggered_guardrails=["hop_limit"],
            )
        return GuardrailResult(allowed=True, reason="Within hop limit")

    def check_ping_pong(self, messages: list[Message], agent_id: str) -> GuardrailResult:
        """Detect ping-pong pattern between two agents."""
        if len(messages) < self.ping_pong_threshold * 2:
            return GuardrailResult(allowed=True, reason="Insufficient messages for ping-pong detection")

        # Get recent messages involving this agent
        recent = [
            m for m in messages[-(self.ping_pong_threshold * 2) :]
            if m.sender == agent_id or agent_id in m.recipients
        ]

        if len(recent) < self.ping_pong_threshold * 2:
            return GuardrailResult(allowed=True, reason="Insufficient relevant messages")

        # Check for alternating pattern between two agents
        senders = [m.sender for m in recent]
        unique_senders = set(senders)

        if len(unique_senders) == 2:
            # Check if strictly alternating
            is_alternating = all(
                senders[i] != senders[i + 1] for i in range(len(senders) - 1)
            )
            if is_alternating:
                other_agent = (unique_senders - {agent_id}).pop()
                return GuardrailResult(
                    allowed=False,
                    reason=f"Ping-pong detected between {agent_id} and {other_agent} "
                    f"({self.ping_pong_threshold}+ alternating messages). "
                    "Consider consolidating communication.",
                    requires_user_decision=True,
                    triggered_guardrails=["ping_pong"],
                )

        return GuardrailResult(allowed=True, reason="No ping-pong pattern detected")

    def check_empty_or_pleasantry(self, content: str) -> GuardrailResult:
        """Filter out empty or pleasantry-only messages."""
        stripped = content.strip()

        if not stripped:
            return GuardrailResult(
                allowed=False,
                reason="Empty message not allowed",
                triggered_guardrails=["empty_message"],
            )

        if self._pleasantry_regex.match(stripped):
            return GuardrailResult(
                allowed=False,
                reason="Pleasantry-only message filtered. Please provide substantive content.",
                triggered_guardrails=["pleasantry_filter"],
            )

        return GuardrailResult(allowed=True, reason="Message content valid")

    def check_permissions(
        self,
        agent_config: AgentConfig,
        action: str,
        requires_write: bool = False,
    ) -> GuardrailResult:
        """Validate agent permissions for an action."""
        profile = agent_config.permission_profile

        if profile == PermissionProfile.READ_ONLY and requires_write:
            return GuardrailResult(
                allowed=False,
                reason=f"Agent {agent_config.id} has READ_ONLY permission; "
                f"write action '{action}' requires approval",
                requires_user_decision=True,
                triggered_guardrails=["permission_denied"],
            )

        if profile == PermissionProfile.ASK_APPROVAL and requires_write:
            return GuardrailResult(
                allowed=False,
                reason=f"Agent {agent_config.id} requires approval for write action: {action}",
                requires_user_decision=True,
                triggered_guardrails=["approval_required"],
            )

        return GuardrailResult(allowed=True, reason="Permission granted")

    def check_progress(
        self,
        messages: list[Message],
        agent_id: str,
        changed_files_count: int = 0,
        plan_progress_count: int = 0,
    ) -> ProgressCheckResult:
        """Check for actual progress in the conversation instead of just sender alternation.
        
        Inspects:
        - File changes (from tool calls in metadata)
        - Plan step changes (from task metadata)
        - Novel token ratio (new content vs repetition)
        
        If real progress exists, allow continuation.
        If N consecutive turns lack progress, return a non-blocking 'consolidate' guidance signal.
        
        Args:
            messages: All messages in the task
            agent_id: The agent being checked
            changed_files_count: Number of files changed in this turn (from tool calls)
            plan_progress_count: Number of plan steps advanced in this turn
            
        Returns:
            ProgressCheckResult with has_progress, reason, and optional guidance
        """
        progress_indicators = {
            "file_changes": changed_files_count,
            "plan_steps_advanced": plan_progress_count,
            "novel_token_ratio": 0.0,
        }
        
        # Check for explicit progress indicators first (file changes, plan steps)
        # These are strong signals of progress regardless of message history
        if changed_files_count > 0 or plan_progress_count > 0:
            self._no_progress_count[agent_id] = 0
            return ProgressCheckResult(
                has_progress=True,
                reason=f"Progress detected: {changed_files_count} file changes, {plan_progress_count} plan steps advanced",
                progress_indicators=progress_indicators,
            )
        
        # Get recent messages from this agent
        agent_messages = [m for m in messages if m.sender == agent_id]
        
        if not agent_messages:
            # No prior messages from this agent, can't assess progress yet
            self._no_progress_count[agent_id] = 0
            return ProgressCheckResult(
                has_progress=True,  # Allow first message
                reason="First message from agent, no prior baseline",
                progress_indicators=progress_indicators,
            )
        
        # First message from this agent - treat as progress (no baseline to compare)
        if len(agent_messages) == 1:
            self._no_progress_count[agent_id] = 0
            return ProgressCheckResult(
                has_progress=True,
                reason="First message from agent in conversation",
                progress_indicators=progress_indicators,
            )
        
        # Calculate novel token ratio: compare last message to previous ones
        last_msg = agent_messages[-1]
        last_content = last_msg.content.strip()
        
        if len(agent_messages) >= 2:
            prev_content = agent_messages[-2].content.strip()
            if last_content and prev_content:
                # Only compute novelty for substantial messages (>10 words)
                last_words = last_content.lower().split()
                prev_words = set(prev_content.lower().split())
                if len(last_words) >= 10:
                    last_word_set = set(last_words)
                    novel_words = last_word_set - prev_words
                    progress_indicators["novel_token_ratio"] = len(novel_words) / len(last_word_set)
                else:
                    progress_indicators["novel_token_ratio"] = 0.0
        
        # Determine if there's real progress
        # Novel token ratio only counts if message is substantial and >50% novel
        novel_ratio = progress_indicators["novel_token_ratio"]
        has_real_progress = (
            novel_ratio > 0.5  # At least 50% novel content for substantial messages
        )
        
        if has_real_progress:
            self._no_progress_count[agent_id] = 0
            return ProgressCheckResult(
                has_progress=True,
                reason=f"Progress detected: {changed_files_count} file changes, {plan_progress_count} plan steps, {progress_indicators['novel_token_ratio']:.1%} novel content",
                progress_indicators=progress_indicators,
            )
        
        # No real progress detected
        self._no_progress_count[agent_id] = self._no_progress_count.get(agent_id, 0) + 1
        no_progress_turns = self._no_progress_count[agent_id]
        
        if no_progress_turns >= self.progress_window:
            return ProgressCheckResult(
                has_progress=False,
                reason=f"No substantive progress in {no_progress_turns} consecutive turns (file_changes={changed_files_count}, plan_steps={plan_progress_count}, novel_ratio={progress_indicators['novel_token_ratio']:.1%})",
                guidance="consolidate",
                progress_indicators=progress_indicators,
            )
        
        return ProgressCheckResult(
            has_progress=False,
            reason=f"Turn {no_progress_turns}/{self.progress_window} without clear progress",
            progress_indicators=progress_indicators,
        )

    def evaluate_all(
        self,
        task: TaskCard,
        agent_config: AgentConfig,
        messages: list[Message],
        new_message_content: str,
        action: str = "send_message",
        requires_write: bool = False,
    ) -> GuardrailResult:
        """Run all guardrail checks and aggregate results."""
        results: list[GuardrailResult] = []

        # Hop limit check
        results.append(self.check_hop_limit(task, agent_config))

        # Ping-pong check (only if hop limit not exceeded)
        if results[-1].allowed:
            results.append(self.check_ping_pong(messages, agent_config.id))

        # Content check
        results.append(self.check_empty_or_pleasantry(new_message_content))

        # Permission check
        results.append(self.check_permissions(agent_config, action, requires_write))

        # Aggregate: any failure blocks, collect all triggered guardrails
        blocked = [r for r in results if not r.allowed]
        if blocked:
            all_reasons = "; ".join(r.reason for r in blocked)
            all_triggered = []
            for r in blocked:
                all_triggered.extend(r.triggered_guardrails)
            requires_decision = any(r.requires_user_decision for r in blocked)
            max_extra_hops = max((r.suggested_extra_hops for r in blocked), default=0)

            return GuardrailResult(
                allowed=False,
                reason=all_reasons,
                requires_user_decision=requires_decision,
                suggested_extra_hops=max_extra_hops,
                triggered_guardrails=all_triggered,
            )

        return GuardrailResult(allowed=True, reason="All guardrails passed")