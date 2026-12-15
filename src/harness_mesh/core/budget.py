"""Cost & Budget Guardrail + Smart Model Router for HarnessMesh.

Pure Python stdlib implementation with no external dependencies.
"""

from __future__ import annotations

import uuid
from typing import Any


# Pricing table: USD per 1M tokens (input, output)
# Known models with explicit pricing; unknown cloud models fall back to defaults.
MODEL_PRICING_PER_1M: dict[str, tuple[float, float]] = {
    # Google Gemini
    "gemini-4-neon-low": (0.075, 0.30),
    "gemini-4-neon-medium": (0.15, 0.60),
    "gemini-4-neon-high": (0.35, 1.40),
    "gemini-4-neon-xhigh": (0.70, 2.80),
    "gemini-4-carbon-low": (0.10, 0.40),
    "gemini-4-carbon-medium": (0.20, 0.80),
    "gemini-4-carbon-high": (0.50, 2.00),
    "gemini-4-hydrogen-low": (0.05, 0.20),
    "gemini-4-hydrogen-medium": (0.10, 0.40),
    "gemini-4-hydrogen-high": (0.25, 1.00),
    "gemini-4-neon-*": (0.15, 0.60),
    "gemini-4-carbon-*": (0.20, 0.80),
    "gemini-4-hydrogen-*": (0.10, 0.40),
    "gemini-2.5-flash": (0.075, 0.30),
    "gemini-2.5-pro": (1.25, 5.00),
    "gemini-1.5-flash": (0.075, 0.30),
    "gemini-1.5-pro": (1.25, 5.00),
    # Anthropic Claude
    "claude-sonnet-4.5": (3.00, 15.00),
    "claude-sonnet-4": (3.00, 15.00),
    "claude-sonnet-3.7": (3.00, 15.00),
    "claude-sonnet-3.5": (3.00, 15.00),
    "claude-opus-4": (15.00, 75.00),
    "claude-opus-4.1": (15.00, 75.00),
    "claude-opus-3": (15.00, 75.00),
    "claude-3-haiku": (0.25, 1.25),
    "claude-3-opus": (15.00, 75.00),
    "claude-sonnet-*": (3.00, 15.00),
    "claude-opus-*": (15.00, 75.00),
    # OpenAI
    "gpt-5": (5.00, 15.00),
    "gpt-5-mini": (0.50, 2.00),
    "gpt-5-nano": (0.05, 0.20),
    "gpt-5.6-sol": (5.00, 15.00),
    "gpt-4.5": (5.00, 15.00),
    "gpt-4o": (2.50, 10.00),
    "gpt-4o-mini": (0.15, 0.60),
    "gpt-4-turbo": (10.00, 30.00),
    "gpt-4": (30.00, 60.00),
    "gpt-3.5-turbo": (0.50, 1.50),
    "o1-preview": (15.00, 60.00),
    "o1-mini": (3.00, 12.00),
    "gpt-*": (2.50, 10.00),
    # NVIDIA NIM (free tier)
    "nvidia-nim/*": (0.00, 0.00),
    "nvidia-nim/nvidia/nemotron-3-ultra-550b-a55b": (0.00, 0.00),
    "nvidia-nemotron-3-ultra": (0.00, 0.00),
    # AMD Token Lab (free tier)
    "amd-token-lab/*": (0.00, 0.00),
    "amd-token-lab/Qwen3.8-27B": (0.00, 0.00),
    "amd-token-lab/DeepSeek-V4-Flash": (0.00, 0.00),
    "amd-token-lab/DeepSeek-V4.1-Flash": (0.00, 0.00),
    "amd-token-lab/Gemma-4-31B-IT": (0.00, 0.00),
    # Ollama (local, free)
    "ollama/*": (0.00, 0.00),
    # Mock (demo, free)
    "mock-*": (0.00, 0.00),
    "mock-coder": (0.00, 0.00),
    "mock-reviewer": (0.00, 0.00),
}

# Default fallback for unknown cloud models
DEFAULT_INPUT_COST_PER_1M = 0.50
DEFAULT_OUTPUT_COST_PER_1M = 1.50


def _match_model_pricing(model: str) -> tuple[float, float]:
    """Find pricing for a model, using glob-style matching."""
    if not model:
        return DEFAULT_INPUT_COST_PER_1M, DEFAULT_OUTPUT_COST_PER_1M

    model_lower = model.lower()

    # Exact match first
    if model_lower in MODEL_PRICING_PER_1M:
        return MODEL_PRICING_PER_1M[model_lower]

    # Prefix/glob match (e.g., "gemini-4-neon-*")
    for pattern, pricing in MODEL_PRICING_PER_1M.items():
        if pattern.endswith("*"):
            prefix = pattern[:-1]
            if model_lower.startswith(prefix):
                return pricing

    # Provider-based fallbacks
    if model_lower.startswith("gemini-") or model_lower.startswith("google/"):
        return 0.15, 0.60
    if model_lower.startswith("claude-") or model_lower.startswith("anthropic/"):
        return 3.00, 15.00
    if model_lower.startswith("gpt-") or model_lower.startswith("openai/") or model_lower.startswith("o1-"):
        return 2.50, 10.00
    if model_lower.startswith("nvidia-nim/") or model_lower.startswith("nvidia/"):
        return 0.00, 0.00
    if model_lower.startswith("amd-token-lab/"):
        return 0.00, 0.00
    if model_lower.startswith("ollama/"):
        return 0.00, 0.00
    if model_lower.startswith("mock-"):
        return 0.00, 0.00

    # Unknown cloud model
    return DEFAULT_INPUT_COST_PER_1M, DEFAULT_OUTPUT_COST_PER_1M


def estimate_cost_usd(model: str, input_tokens: int, output_tokens: int) -> float:
    """Estimate cost in USD for a model call.

    Args:
        model: Model identifier (e.g., "gemini-4-neon-medium")
        input_tokens: Number of input tokens
        output_tokens: Number of output tokens

    Returns:
        Estimated cost in USD, rounded to 6 decimal places.
    """
    input_cost_per_1m, output_cost_per_1m = _match_model_pricing(model)
    cost = (input_tokens / 1_000_000) * input_cost_per_1m + (output_tokens / 1_000_000) * output_cost_per_1m
    return round(cost, 6)


def compute_task_budget_status(
    task: Any,  # TaskCard - using Any to avoid circular import
    messages: list[Any],  # list[Message]
    agent_models: dict[str, str],
) -> dict[str, Any]:
    """Compute budget status for a task from message history.

    Args:
        task: TaskCard with metadata containing optional budget limits
        messages: All messages in the task
        agent_models: Mapping of agent_id -> model_id

    Returns:
        Dict with total usage, costs, limits, and per-agent breakdown.
    """
    budget_config = task.metadata.get("budget", {}) if task.metadata else {}
    max_budget_usd = budget_config.get("max_budget_usd")
    max_tokens = budget_config.get("max_tokens")

    total_input = 0
    total_output = 0
    total_tokens = 0
    total_cost = 0.0
    total_duration = 0.0
    per_agent: dict[str, dict[str, Any]] = {}

    for msg in messages:
        usage = msg.metadata.get("usage") if msg.metadata else None
        if not usage:
            continue

        sender = msg.sender
        model = agent_models.get(sender, "unknown")
        input_t = int(usage.get("input_tokens", 0) or 0)
        output_t = int(usage.get("output_tokens", 0) or 0)
        total_t = int(usage.get("total_tokens", input_t + output_t) or (input_t + output_t))
        duration = float(usage.get("duration_s", msg.metadata.get("duration_s", 0) or 0) or 0)
        cost = estimate_cost_usd(model, input_t, output_t)

        if sender not in per_agent:
            per_agent[sender] = {
                "model": model,
                "input_tokens": 0,
                "output_tokens": 0,
                "total_tokens": 0,
                "duration_s": 0.0,
                "estimated_cost_usd": 0.0,
            }

        per_agent[sender]["input_tokens"] += input_t
        per_agent[sender]["output_tokens"] += output_t
        per_agent[sender]["total_tokens"] += total_t
        per_agent[sender]["duration_s"] += duration
        per_agent[sender]["estimated_cost_usd"] = round(
            per_agent[sender]["estimated_cost_usd"] + cost, 6
        )

        total_input += input_t
        total_output += output_t
        total_tokens += total_t
        total_cost += cost
        total_duration += duration

    # Round totals
    total_cost = round(total_cost, 6)
    total_duration = round(total_duration, 2)

    exceeded = False
    if max_budget_usd is not None and total_cost >= float(max_budget_usd):
        exceeded = True
    if max_tokens is not None and total_tokens >= int(max_tokens):
        exceeded = True

    remaining_usd = None
    if max_budget_usd is not None:
        remaining_usd = round(float(max_budget_usd) - total_cost, 6)

    remaining_tokens = None
    if max_tokens is not None:
        remaining_tokens = int(max_tokens) - total_tokens

    return {
        "task_id": task.id,
        "input_tokens": total_input,
        "output_tokens": total_output,
        "total_tokens": total_tokens,
        "total_duration_s": total_duration,
        "estimated_cost_usd": total_cost,
        "max_budget_usd": max_budget_usd,
        "max_tokens": max_tokens,
        "exceeded": exceeded,
        "remaining_usd": remaining_usd,
        "remaining_tokens": remaining_tokens,
        "per_agent": per_agent,
    }


def _classify_task_complexity(prompt: str) -> str:
    """Classify task complexity from prompt length and keywords.

    Returns one of: "trivial", "quick", "review", "security", "architecture", "complex"
    """
    if not prompt:
        return "trivial"

    p = prompt.lower()
    length = len(prompt)

    # Trivial: very short, simple requests
    trivial_keywords = ["typo", "format", "rename", "fix typo", "quick fix", "lint", "prettier"]
    if length < 80 and any(k in p for k in trivial_keywords):
        return "trivial"

    # Architecture: design, refactor, multi-file, migrate, system design (check before security)
    arch_keywords = ["architect", "refactor", "design", "migrate", "multi-file", "system", "scalable", "module", "package"]
    if any(k in p for k in arch_keywords):
        return "architecture"

    # Complex: long prompts or explicit complexity markers (check before security/review)
    complex_keywords = ["implement", "build", "create", "develop", "feature", "end-to-end", "full stack"]
    if length > 500 or any(k in p for k in complex_keywords):
        return "complex"

    # Security: explicit security focus (but not when architecture/complex already matched)
    security_keywords = ["security", "vulnerability", "exploit", "injection", "auth", "crypto", "secret", "pii"]
    if any(k in p for k in security_keywords):
        return "security"

    # Quick: short questions, summarize, explain (check before review to avoid "test" matching)
    quick_keywords = ["summarize", "explain", "what is", "how to", "how do i", "question", "help me understand"]
    if length < 200 and any(k in p for k in quick_keywords):
        return "quick"

    # Review: code review, audit, bug finding, test
    review_keywords = ["review", "audit", "bug", "test", "check", "validate", "verify", "lint", "security scan"]
    if any(k in p for k in review_keywords):
        return "review"

    return "quick"


def _select_model_for_tier(tier: str, agents: list[dict[str, Any]], budget_status: dict[str, Any] | None) -> tuple[str, str]:
    """Select best agent and model for a given tier.

    Tiers: "local_fast", "balanced", "frontier"
    Returns (agent_id, model_id)
    """
    if not agents:
        return "opencode", "nvidia-nim/nvidia/nemotron-3-ultra-550b-a55b"

    # Filter agents with worktree write capability if needed
    write_agents = [a for a in agents if a.get("permission_profile") in ("worktree_write", "turbo")]
    read_agents = [a for a in agents if a.get("permission_profile") == "read_only"]
    all_agents = write_agents or read_agents or agents

    if tier == "local_fast":
        # Prefer: opencode (Nemotron/Qwen/Ollama), ollama, flash/low models
        for a in all_agents:
            aid = a["id"]
            if aid in ("opencode", "ollama"):
                model = a.get("model", "")
                if "nemotron" in model.lower() or "qwen" in model.lower() or "flash" in model.lower() or "ollama" in model.lower():
                    return aid, model
                return aid, a.get("model", "nvidia-nim/nvidia/nemotron-3-ultra-550b-a55b")
        # Fallback to first agent with a fast model
        for a in all_agents:
            model = a.get("model", "").lower()
            if any(m in model for m in ["flash", "low", "mini", "nemotron", "qwen", "ollama"]):
                return a["id"], a.get("model", "")
        return all_agents[0]["id"], all_agents[0].get("model", "nvidia-nim/nvidia/nemotron-3-ultra-550b-a55b")

    elif tier == "balanced":
        # Prefer: copilot, antigravity (mid-tier), claude sonnet
        for a in all_agents:
            aid = a["id"]
            if aid in ("copilot", "antigravity", "claude"):
                return aid, a.get("model", "")
        return all_agents[0]["id"], all_agents[0].get("model", "gemini-4-neon-medium")

    elif tier == "frontier":
        # Prefer: antigravity (xhigh), claude opus, nemotron ultra
        for a in all_agents:
            aid = a["id"]
            if aid in ("antigravity", "claude"):
                model = a.get("model", "")
                if any(m in model.lower() for m in ["xhigh", "opus", "ultra", "high"]):
                    return aid, model
                return aid, a.get("model", "")
        return all_agents[0]["id"], all_agents[0].get("model", "gemini-4-neon-xhigh")

    return all_agents[0]["id"], all_agents[0].get("model", "gemini-4-neon-medium")


def suggest_model_route(
    prompt: str,
    agents: list[dict[str, Any]],
    budget_status: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Suggest the best agent/model for a given prompt.

    Args:
        prompt: User prompt/task description
        agents: List of available agents with id, name, model, permission_profile
        budget_status: Optional current budget status to check for constraints

    Returns:
        Dict with recommended_agent, recommended_model, tier, and reason.
    """
    complexity = _classify_task_complexity(prompt)

    # Check budget pressure
    budget_pressure = False
    if budget_status:
        max_budget = budget_status.get("max_budget_usd")
        current_cost = budget_status.get("estimated_cost_usd", 0)
        if max_budget and max_budget > 0:
            pct = current_cost / max_budget
            if pct >= 0.8:
                budget_pressure = True

    # Determine tier based on complexity and budget
    if complexity in ("trivial", "quick"):
        tier = "local_fast"
    elif complexity in ("review", "security"):
        tier = "balanced"
    elif complexity in ("architecture", "complex"):
        tier = "frontier"
        if budget_pressure:
            tier = "local_fast"  # Downshift when budget is tight
    else:
        tier = "balanced"

    agent_id, model_id = _select_model_for_tier(tier, agents, budget_status)

    # Build reason string
    reasons = {
        "trivial": "trivial task (typo/format/rename)",
        "quick": "quick question or summary",
        "review": "code review or bug finding",
        "security": "security audit or vulnerability scan",
        "architecture": "architecture design or multi-file refactor",
        "complex": "complex implementation task",
    }
    reason = reasons.get(complexity, "general task")
    if budget_pressure:
        reason += "; budget >80% used — downshifted to free/local models"

    return {
        "recommended_agent": agent_id,
        "recommended_model": model_id,
        "tier": tier,
        "reason": reason,
    }