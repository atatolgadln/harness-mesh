"""Worktree file/hunk operations router (merge-files, revert-files, apply-hunk)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from harness_mesh.core.hooks import run_lifecycle_hooks
from harness_mesh.core.worktree import WorktreeError, WorktreeValidationError

router = APIRouter(prefix="/api", tags=["worktree-ops"])


class MergeFilesRequest(BaseModel):
    """Request for POST /api/worktree/{agent_id}/merge-files."""
    files: list[str] = Field(..., min_length=1, description="Relative file paths to merge from agent's branch")


class MergeFilesResponse(BaseModel):
    """Response for POST /api/worktree/{agent_id}/merge-files."""
    status: str
    agent_id: str
    merged_files: list[str]
    errors: list[str]


class RevertFilesRequest(BaseModel):
    """Request for POST /api/worktree/{agent_id}/revert-files."""
    files: list[str] = Field(..., min_length=1, description="Relative file paths to revert in agent's worktree")


class RevertFilesResponse(BaseModel):
    """Response for POST /api/worktree/{agent_id}/revert-files."""
    status: str
    agent_id: str
    reverted_files: list[str]
    errors: list[str]


class ApplyHunkRequest(BaseModel):
    """Request for POST /api/worktree/{agent_id}/apply-hunk."""
    patch: str = Field(..., min_length=1, description="Unified diff patch to apply or revert")
    action: str = Field(..., pattern="^(merge|revert)$", description="'merge' to apply, 'revert' to reverse-apply")


class ApplyHunkResponse(BaseModel):
    """Response for POST /api/worktree/{agent_id}/apply-hunk."""
    status: str
    agent_id: str
    action: str
    applied: bool
    error: str | None = None
    message: str | None = None


class HunkContextRequest(BaseModel):
    """Request for POST /api/worktree/{agent_id}/hunk-context."""
    file: str = Field(..., min_length=1, description="File path the hunk belongs to")
    hunk_header: str = Field(default="", description="Hunk header line (e.g., @@ -10,5 +10,7 @@)")
    hunk_text: str = Field(default="", description="Full hunk text including context lines")
    task_id: str | None = Field(default=None, description="Optional task ID to search messages in")


class HunkContextResponse(BaseModel):
    """Response for POST /api/worktree/{agent_id}/hunk-context."""
    found: bool
    message_id: str | None = None
    sender: str | None = None
    summary: str
    score: float
    timestamp: str | None = None


async def get_orchestrator(request: Request):
    """Get the orchestrator from app state."""
    orchestrator = getattr(request.app.state, "orchestrator", None)
    if not orchestrator:
        raise HTTPException(status_code=503, detail="Server not initialized")
    return orchestrator


async def get_agent_worktree_manager(request: Request, agent_id: str):
    """Get agent registration and worktree manager, validating agent exists and has worktree."""
    orchestrator = await get_orchestrator(request)
    
    reg = orchestrator.get_agent(agent_id)
    if not reg:
        raise HTTPException(status_code=404, detail=f"Agent {agent_id} not found")
    
    if not reg.workdir:
        raise HTTPException(status_code=400, detail=f"Agent {agent_id} has no worktree")
    
    if not orchestrator._worktree_manager:
        raise HTTPException(status_code=500, detail="Worktree manager not available")
    
    return reg, orchestrator._worktree_manager


@router.post("/worktree/{agent_id}/merge-files", response_model=MergeFilesResponse)
async def merge_files(agent_id: str, request: Request, body: MergeFilesRequest) -> MergeFilesResponse:
    """Merge specific files from agent's worktree branch into the main branch.
    
    Uses git checkout <branch> -- <files> to selectively merge files without
    merging the entire branch.
    """
    try:
        _, wt_manager = await get_agent_worktree_manager(request, agent_id)
        repo_root = (
            getattr(wt_manager, "repo_root", None)
            or getattr(wt_manager, "repo_path", None)
            or Path.cwd()
        )
        hook_res = await run_lifecycle_hooks(
            "PreMerge",
            repo_root,
            cwd=repo_root,
            context={"agent_id": agent_id, "files": body.files},
        )
        if not hook_res.get("passed", True):
            failed = [r for r in hook_res.get("results", []) if r.get("exit_code") != 0]
            summary = "; ".join(
                f"{r.get('command', '?')} (exit {r.get('exit_code', '?')})"
                for r in failed[:5]
            )
            raise HTTPException(
                status_code=400,
                detail=f"PreMerge hook blocked merge: {summary}" if summary else "PreMerge hook blocked merge",
            )
        result = await wt_manager.merge_files(agent_id, body.files)
        return MergeFilesResponse(**result)
    except HTTPException:
        raise
    except WorktreeValidationError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except WorktreeError as e:
        raise HTTPException(status_code=500, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to merge files: {str(e)}")


@router.post("/worktree/{agent_id}/revert-files", response_model=RevertFilesResponse)
async def revert_files(agent_id: str, request: Request, body: RevertFilesRequest) -> RevertFilesResponse:
    """Revert specific files in agent's worktree to base branch state (discard uncommitted changes).
    
    Uses git checkout HEAD -- <files> to discard changes to specific files.
    """
    try:
        _, wt_manager = await get_agent_worktree_manager(request, agent_id)
        result = await wt_manager.revert_files(agent_id, body.files)
        return RevertFilesResponse(**result)
    except HTTPException:
        raise
    except WorktreeValidationError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except WorktreeError as e:
        raise HTTPException(status_code=500, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to revert files: {str(e)}")


@router.post("/worktree/{agent_id}/apply-hunk", response_model=ApplyHunkResponse)
async def apply_hunk(agent_id: str, request: Request, body: ApplyHunkRequest) -> ApplyHunkResponse:
    """Apply or revert a unified diff hunk patch to/from agent's worktree.
    
    Uses git apply / git apply -R with --check for safe validation before applying.
    """
    try:
        _, wt_manager = await get_agent_worktree_manager(request, agent_id)
        result = await wt_manager.apply_hunk_patch(agent_id, body.patch, body.action)
        return ApplyHunkResponse(**result)
    except HTTPException:
        raise
    except WorktreeValidationError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except WorktreeError as e:
        raise HTTPException(status_code=500, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to apply hunk patch: {str(e)}")


@router.post("/worktree/{agent_id}/hunk-context", response_model=HunkContextResponse)
async def get_hunk_context(
    agent_id: str, 
    request: Request, 
    body: HunkContextRequest
) -> HunkContextResponse:
    """Find the message/reasoning context for a given diff hunk.
    
    Scores task messages against the file path and identifiers in the hunk
    to find the most relevant message that explains the change.
    
    Returns the best matching message with a similarity score.
    """
    orchestrator = await get_orchestrator(request)
    
    # Validate agent exists (but don't require worktree for context lookup)
    reg = orchestrator.get_agent(agent_id)
    if not reg:
        raise HTTPException(status_code=404, detail=f"Agent {agent_id} not found")
    
    if not orchestrator._db:
        raise HTTPException(status_code=503, detail="Server not initialized")
    
    # Determine which task to search
    target_task_id = body.task_id
    if not target_task_id:
        # Use agent's current task or active task
        target_task_id = reg.current_task_id
    if not target_task_id and orchestrator._active_task:
        target_task_id = orchestrator._active_task.id
    
    if not target_task_id:
        return HunkContextResponse(
            found=False,
            summary="No active task found to search for context",
            score=0.0,
        )
    
    # Get all messages for the task
    messages = await orchestrator._db.list_messages(target_task_id, limit=500)
    
    if not messages:
        return HunkContextResponse(
            found=False,
            summary="No messages in task",
            score=0.0,
        )
    
    # Extract search terms from hunk
    search_terms = set()
    file_path = body.file.lower()
    search_terms.add(file_path)
    
    # Extract function/class names from hunk header and text
    import re
    # Look for function/class definitions in hunk
    for pattern in [r"def\s+(\w+)", r"class\s+(\w+)", r"function\s+(\w+)", r"const\s+(\w+)", r"let\s+(\w+)"]:
        matches = re.findall(pattern, body.hunk_text)
        search_terms.update(m.lower() for m in matches)
    
    # Also extract from hunk header (e.g., @@ -10,5 +10,7 @@ def my_function)
    header_matches = re.findall(r"@@.*@@\s*(.*)", body.hunk_header)
    for hm in header_matches:
        # Extract identifiers from header context
        ident_matches = re.findall(r"\b([a-zA-Z_][a-zA-Z0-9_]*)\b", hm)
        search_terms.update(m.lower() for m in ident_matches)
    
    # Score messages against search terms
    best_match: dict[str, Any] = {
        "score": 0.0,
        "message": None,
    }
    
    for msg in messages:
        content_lower = msg.content.lower()
        score = 0
        matches = 0
        
        for term in search_terms:
            if term in content_lower:
                matches += 1
                # Weight: file path matches more, function names more
                if term == file_path:
                    score += 3
                elif len(term) > 3:  # Likely a function/class name
                    score += 2
                else:
                    score += 1
        
        # Also check metadata for file references
        if msg.metadata:
            if msg.metadata.get("file", "").lower() == file_path:
                score += 5
            if msg.metadata.get("path", "").lower() == file_path:
                score += 5
            if "files" in msg.metadata and isinstance(msg.metadata["files"], list):
                for f in msg.metadata["files"]:
                    if f.lower() == file_path:
                        score += 5
        
        if score > best_match["score"]:
            best_match = {
                "score": score,
                "message": msg,
                "matches": matches,
            }
    
    if best_match["message"] is None or best_match["score"] < 2:
        return HunkContextResponse(
            found=False,
            summary=f"No relevant context found for {body.file} (searched {len(search_terms)} terms)",
            score=0.0,
        )
    
    msg = best_match["message"]
    # Generate a summary of the matched message
    content_preview = msg.content[:500] + ("..." if len(msg.content) > 500 else "")
    summary = f"Found in message from {msg.sender}: {content_preview}"
    
    return HunkContextResponse(
        found=True,
        message_id=msg.id,
        sender=msg.sender,
        summary=summary,
        score=round(best_match["score"], 1),
        timestamp=msg.created_at.isoformat() if msg.created_at else None,
    )
