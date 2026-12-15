"""Modular API Routers for HarnessMesh.

This package exposes individual FastAPI APIRouter instances for each
functional domain, allowing clean composition in the main application.
"""

from harness_mesh.server.routers.hooks import router as hooks_router
from harness_mesh.server.routers.budget import router as budget_router
from harness_mesh.server.routers.analytics import router as analytics_router
from harness_mesh.server.routers.worktree_ops import router as worktree_ops_router
from harness_mesh.server.routers.pty import router as pty_router
from harness_mesh.server.routers.workflows import router as workflows_router

__all__ = [
    "hooks_router",
    "budget_router",
    "analytics_router",
    "worktree_ops_router",
    "pty_router",
    "workflows_router",
]