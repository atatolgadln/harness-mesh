"""Budget recommendations router (GET /api/budget/recommendations)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from harness_mesh.core.budget import (
    compute_task_budget_status,
    suggest_model_route,
    estimate_cost_usd,
    MODEL_PRICING_PER_1M,
)
from harness_mesh.core.orchestrator import Orchestrator
from harness_mesh.core.models import TaskCard

router = APIRouter(prefix="/api", tags=["budget"])


class BudgetRecommendationsResponse(BaseModel):
    """Response for GET /api/budget/recommendations."""
    task_id: str
    budget_status: dict[str, Any]
    model_routing: dict[str, Any]
    tooltip: str


class RouterRecommendationDetail(BaseModel):
    """Detailed recommendation with human-readable tooltip rationale."""
    recommended_agent: str
    recommended_model: str
    tier: str
    reason: str
    estimated_cost_per_1k_tokens: float
    budget_pressure: bool
    complexity_classification: str


# --- Context Fidelity Meter Models ---

class AgentContextInfo(BaseModel):
    """Per-agent context usage information."""
    used_tokens: int
    limit_tokens: int
    pct: float
    level: str  # "ok" | "warn" | "danger"


class ContextFidelityResponse(BaseModel):
    """Response for GET /api/tasks/{task_id}/context."""
    task_id: str
    overall_pct: float
    agents: dict[str, AgentContextInfo]


async def get_orchestrator(request: Request) -> Orchestrator:
    """Get the orchestrator from app state."""
    orchestrator = getattr(request.app.state, "orchestrator", None)
    if not orchestrator:
        raise HTTPException(status_code=503, detail="Server not initialized")
    return orchestrator


async def get_active_task(request: Request) -> TaskCard:
    """Get the active task from app state."""
    active_task = getattr(request.app.state, "active_task", None)
    if not active_task:
        raise HTTPException(status_code=503, detail="Server not initialized")
    return active_task


async def get_repo_path(request: Request) -> Path:
    """Get the repository root from app state."""
    repo_path = getattr(request.app.state, "repo_path", None)
    if repo_path is None:
        raise HTTPException(status_code=503, detail="Server not initialized")
    return repo_path


@router.get("/budget/recommendations", response_model=BudgetRecommendationsResponse)
async def get_budget_recommendations(request: Request) -> BudgetRecommendationsResponse:
    """Return per-agent/task cost summary and model routing recommendations
    with human-readable tooltip rationale from budget.py.
    """
    orchestrator = await get_orchestrator(request)
    active_task = await get_active_task(request)
    repo_path = await get_repo_path(request)

    if not orchestrator._db:
        raise HTTPException(status_code=503, detail="Server not initialized")

    task = await orchestrator._db.get_task(active_task.id)
    if not task:
        raise HTTPException(status_code=404, detail=f"Task '{active_task.id}' not found")

    messages = await orchestrator._db.list_messages(task.id, limit=500)
    agent_models = {reg.config.id: reg.config.model for reg in orchestrator.list_agents()}

    # Compute budget status
    budget_status = compute_task_budget_status(task, messages, agent_models)

    # Get agents for router suggestion
    agents = [
        {
            "id": reg.config.id,
            "name": reg.config.name,
            "model": reg.config.model,
            "permission_profile": reg.config.permission_profile.value,
        }
        for reg in orchestrator.list_agents()
    ]

    # Get router suggestion
    # Use the latest user message as the prompt for classification, or the task title
    latest_user_prompt = ""
    for msg in reversed(messages):
        if msg.sender == "user":
            latest_user_prompt = msg.content
            break
    if not latest_user_prompt:
        latest_user_prompt = task.title

    router_suggestion = suggest_model_route(latest_user_prompt, agents, budget_status)

    # Build detailed tooltip
    complexity = _classify_task_complexity(latest_user_prompt)
    budget_pressure = False
    max_budget = budget_status.get("max_budget_usd")
    current_cost = budget_status.get("estimated_cost_usd", 0)
    if max_budget and max_budget > 0:
        pct = current_cost / max_budget
        budget_pressure = pct >= 0.8

    # Estimate cost per 1K tokens for recommended model
    recommended_model = router_suggestion.get("recommended_model", "")
    input_cost_per_1m, output_cost_per_1m = _match_model_pricing(recommended_model)
    estimated_cost_per_1k = round((input_cost_per_1m + output_cost_per_1m) / 1000, 6)

    tooltip = _build_tooltip(
        complexity=complexity,
        budget_pressure=budget_pressure,
        budget_pct=(current_cost / max_budget * 100) if max_budget and max_budget > 0 else None,
        recommended_model=recommended_model,
        estimated_cost_per_1k=estimated_cost_per_1k,
        reason=router_suggestion.get("reason", ""),
    )

    model_routing = RouterRecommendationDetail(
        recommended_agent=router_suggestion.get("recommended_agent", ""),
        recommended_model=recommended_model,
        tier=router_suggestion.get("tier", "balanced"),
        reason=router_suggestion.get("reason", ""),
        estimated_cost_per_1k_tokens=estimated_cost_per_1k,
        budget_pressure=budget_pressure,
        complexity_classification=complexity,
    )

    return BudgetRecommendationsResponse(
        task_id=task.id,
        budget_status=budget_status,
        model_routing=model_routing.model_dump(),
        tooltip=tooltip,
    )


@router.get("/tasks/{task_id}/context", response_model=ContextFidelityResponse)
async def get_task_context_fidelity(task_id: str, request: Request) -> ContextFidelityResponse:
    """Get context fidelity meter for a task showing per-agent token usage vs limits.
    
    Returns overall percentage and per-agent breakdown with levels:
    - ok: < 75%
    - warn: >= 75% and < 90%
    - danger: >= 90%
    """
    orchestrator = await get_orchestrator(request)
    
    if not orchestrator._db:
        raise HTTPException(status_code=503, detail="Server not initialized")

    task = await orchestrator._db.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found")

    messages = await orchestrator._db.list_messages(task_id, limit=500)
    agent_models = {reg.config.id: reg.config.model for reg in orchestrator.list_agents()}

    # Compute budget status to get per-agent token usage
    budget_status = compute_task_budget_status(task, messages, agent_models)
    
    # Get max_tokens from task metadata budget config
    budget_config = task.metadata.get("budget", {}) if task.metadata else {}
    max_tokens = budget_config.get("max_tokens")
    
    # If no explicit max_tokens, estimate from context window (e.g., 128k for modern models)
    # Use a reasonable default per-agent limit
    DEFAULT_CONTEXT_LIMIT = 100000  # ~100k tokens per agent as rough context window
    
    agents_info: dict[str, AgentContextInfo] = {}
    total_used = 0
    total_limit = 0
    
    per_agent = budget_status.get("per_agent", {})
    for reg in orchestrator.list_agents():
        agent_id = reg.config.id
        agent_data = per_agent.get(agent_id, {})
        used = agent_data.get("total_tokens", 0)
        
        # Use task-level max_tokens if set, otherwise default
        limit = max_tokens if max_tokens else DEFAULT_CONTEXT_LIMIT
        
        pct = (used / limit * 100) if limit > 0 else 0.0
        if pct >= 90:
            level = "danger"
        elif pct >= 75:
            level = "warn"
        else:
            level = "ok"
            
        agents_info[agent_id] = AgentContextInfo(
            used_tokens=used,
            limit_tokens=limit,
            pct=round(pct, 1),
            level=level
        )
        total_used += used
        total_limit += limit
    
    overall_pct = (total_used / total_limit * 100) if total_limit > 0 else 0.0
    
    return ContextFidelityResponse(
        task_id=task_id,
        overall_pct=round(overall_pct, 1),
        agents=agents_info,
    )


# --- Helper functions (copied/adapted from budget.py) ---

def _match_model_pricing(model: str) -> tuple[float, float]:
    """Find pricing for a model, using glob-style matching."""
    if not model:
        return 0.50, 1.50  # Default fallback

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
    return 0.50, 1.50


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


def _build_tooltip(
    complexity: str,
    budget_pressure: bool,
    budget_pct: float | None,
    recommended_model: str,
    estimated_cost_per_1k: float,
    reason: str,
) -> str:
    """Build a human-readable tooltip rationale for the model recommendation."""
    complexity_labels = {
        "trivial": "trivial task (typo/format/rename)",
        "quick": "quick question or summary",
        "review": "code review or bug finding",
        "security": "security audit or vulnerability scan",
        "architecture": "architecture design or multi-file refactor",
        "complex": "complex implementation task",
    }

    lines = [
        f"Task classified as: **{complexity_labels.get(complexity, complexity)}**",
        f"Recommended model: **{recommended_model}**",
        f"Estimated cost: **${estimated_cost_per_1k:.6f} per 1K tokens** (input + output)",
        f"Routing rationale: {reason}",
    ]

    if budget_pct is not None:
        lines.append(f"Budget usage: **{budget_pct:.1f}%** of limit")
        if budget_pressure:
            lines.append("⚠️ **Budget pressure detected** (>80% used) — downshifted to free/local models")

    return "\n".join(lines)