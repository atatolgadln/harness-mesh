"""Guardrail engine for HarnessMesh.

Implements safety checks including hop limits, ping-pong detection,
empty message filtering, and permission validation.
"""

from __future__ import annotations

import re
from collections import Counter
from typing import Any

from harness_mesh.core.models import (
    AgentConfig,
    GuardrailResult,
    Message,
    PermissionProfile,
    TaskCard,
)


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
    ) -> None:
        self.default_max_hops = default_max_hops
        self.ping_pong_threshold = ping_pong_threshold
        self._pleasantry_regex = re.compile(
            "|".join(self.PLEASANTRY_PATTERNS), re.IGNORECASE
        )

    def check_hop_limit(self, task: TaskCard, agent_config: AgentConfig) -> GuardrailResult:
        """Check if task has exceeded maximum hops."""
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