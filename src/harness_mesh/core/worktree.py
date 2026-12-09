"""Git worktree management for HarnessMesh.

Provides isolated workspace per agent using git worktrees,
with secure subprocess execution and path validation.
"""

from __future__ import annotations

import asyncio
import re
import shutil
from pathlib import Path
from typing import Any

from harness_mesh.core.models import PermissionProfile


class WorktreeError(Exception):
    """Base exception for worktree operations."""

    pass


class WorktreeValidationError(WorktreeError):
    """Raised when agent_id validation fails."""

    pass


class WorktreeManager:
    """Manages git worktrees for agent isolation."""

    AGENT_ID_PATTERN = re.compile(r"^[a-z0-9_-]+$")
    WORKTREE_BASE = ".harness/worktrees"
    BRANCH_PREFIX = "harness/"

    def __init__(self, repo_root: Path | str = ".", worktree_base: Path | str | None = None) -> None:
        self.repo_root = Path(repo_root).resolve()
        self.worktree_base = (
            Path(worktree_base).resolve()
            if worktree_base
            else (self.repo_root / self.WORKTREE_BASE).resolve()
        )
        self._ensure_git_repo()

    def _ensure_git_repo(self) -> None:
        """Verify we're in a git repository."""
        git_dir = self.repo_root / ".git"
        if not git_dir.exists():
            raise WorktreeError(f"Not a git repository: {self.repo_root}")

    def _validate_agent_id(self, agent_id: str) -> None:
        """Validate agent ID for security (prevent path traversal)."""
        if not self.AGENT_ID_PATTERN.match(agent_id):
            raise WorktreeValidationError(
                f"Invalid agent_id '{agent_id}'. "
                "Must contain only lowercase letters, numbers, underscore, and hyphen."
            )
        # Additional safety: prevent directory traversal attempts
        if ".." in agent_id or agent_id.startswith("."):
            raise WorktreeValidationError(f"Invalid agent_id '{agent_id}': path traversal attempt")

    def _get_worktree_path(self, agent_id: str) -> Path:
        """Get the filesystem path for an agent's worktree."""
        self._validate_agent_id(agent_id)
        return (self.worktree_base / agent_id).resolve()

    def _get_branch_name(self, agent_id: str) -> str:
        """Get the branch name for an agent."""
        self._validate_agent_id(agent_id)
        return f"{self.BRANCH_PREFIX}{agent_id}"

    async def _run_git(
        self, args: list[str], cwd: Path | None = None, check: bool = True
    ) -> tuple[int, str, str]:
        """Run a git command securely (no shell=True)."""
        cmd = ["git", *args]
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(cwd or self.repo_root),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await proc.communicate()
        stdout_str = stdout.decode("utf-8", errors="replace").strip()
        stderr_str = stderr.decode("utf-8", errors="replace").strip()

        if check and proc.returncode != 0:
            raise WorktreeError(f"Git command failed: {' '.join(cmd)}\n{stderr_str}")

        return proc.returncode, stdout_str, stderr_str

    async def ensure_worktree(self, agent_id: str, base_branch: str | None = None) -> Path:
        """Create or reuse a worktree for an agent."""
        self._validate_agent_id(agent_id)

        worktree_path = self._get_worktree_path(agent_id)
        branch_name = self._get_branch_name(agent_id)

        # Check if worktree already exists
        if worktree_path.exists():
            # Verify it's a valid worktree
            try:
                await self._run_git(["rev-parse", "--git-dir"], cwd=worktree_path, check=False)
                return worktree_path
            except WorktreeError:
                # Corrupted worktree, remove and recreate
                await self.remove_worktree(agent_id, force=True)

        # Determine base branch
        if base_branch is None:
            _, stdout, _ = await self._run_git(["rev-parse", "--abbrev-ref", "HEAD"])
            base_branch = stdout.strip()

        # Create branch if it doesn't exist
        _, branches_out, _ = await self._run_git(["branch", "--list", branch_name], check=False)
        if branch_name not in branches_out:
            await self._run_git(["branch", branch_name, base_branch])

        # Create worktree
        self.worktree_base.mkdir(parents=True, exist_ok=True)
        await self._run_git(["worktree", "add", str(worktree_path), branch_name])

        return worktree_path

    async def get_diff(self, agent_id: str, staged: bool = False) -> str:
        """Get diff for an agent's worktree."""
        self._validate_agent_id(agent_id)
        worktree_path = self._get_worktree_path(agent_id)

        if not worktree_path.exists():
            raise WorktreeError(f"Worktree not found for agent: {agent_id}")

        args = ["diff"]
        if staged:
            args.append("--staged")
        _, stdout, _ = await self._run_git(args, cwd=worktree_path)
        return stdout

    async def merge_worktree(
        self, agent_id: str, target_branch: str | None = None, no_ff: bool = True
    ) -> str:
        """Merge agent's worktree branch into target branch."""
        self._validate_agent_id(agent_id)
        branch_name = self._get_branch_name(agent_id)

        if target_branch is None:
            _, stdout, _ = await self._run_git(["rev-parse", "--abbrev-ref", "HEAD"])
            target_branch = stdout.strip()

        # Switch to target branch in main repo
        await self._run_git(["checkout", target_branch])

        # Merge
        args = ["merge"]
        if no_ff:
            args.append("--no-ff")
        args.extend(["-m", f"Merge {branch_name} into {target_branch}", branch_name])

        _, stdout, stderr = await self._run_git(args, check=False)

        if "CONFLICT" in stdout or "CONFLICT" in stderr:
            raise WorktreeError(f"Merge conflict detected:\n{stdout}\n{stderr}")

        return stdout

    async def remove_worktree(self, agent_id: str, force: bool = False) -> None:
        """Remove an agent's worktree and optionally its branch."""
        self._validate_agent_id(agent_id)
        worktree_path = self._get_worktree_path(agent_id)
        branch_name = self._get_branch_name(agent_id)

        if not worktree_path.exists():
            return

        # Remove worktree
        args = ["worktree", "remove"]
        if force:
            args.append("--force")
        args.append(str(worktree_path))

        await self._run_git(args, check=False)

        # Clean up branch if force
        if force:
            await self._run_git(["branch", "-D", branch_name], check=False)

    async def list_worktrees(self) -> list[dict[str, Any]]:
        """List all managed worktrees."""
        _, stdout, _ = await self._run_git(["worktree", "list", "--porcelain"])

        worktrees = []
        current: dict[str, str] = {}

        for line in stdout.splitlines():
            if not line:
                if current:
                    worktrees.append(current)
                    current = {}
                continue

            if line.startswith("worktree "):
                current["path"] = line[9:]
            elif line.startswith("HEAD "):
                current["head"] = line[5:]
            elif line.startswith("branch "):
                current["branch"] = line[7:]
            elif line == "detached":
                current["detached"] = "true"

        if current:
            worktrees.append(current)

        # Filter to our managed worktrees
        managed = []
        for wt in worktrees:
            path = Path(wt.get("path", "")).resolve()
            try:
                path.relative_to(self.worktree_base)
                managed.append(wt)
            except ValueError:
                pass

        return managed

    async def get_worktree_status(self, agent_id: str) -> dict[str, Any]:
        """Get detailed status of an agent's worktree."""
        self._validate_agent_id(agent_id)
        worktree_path = self._get_worktree_path(agent_id)

        if not worktree_path.exists():
            return {"exists": False, "agent_id": agent_id}

        _, branch_out, _ = await self._run_git(
            ["rev-parse", "--abbrev-ref", "HEAD"], cwd=worktree_path, check=False
        )
        _, status_out, _ = await self._run_git(["status", "--porcelain"], cwd=worktree_path)
        _, log_out, _ = await self._run_git(
            ["log", "--oneline", "-5"], cwd=worktree_path, check=False
        )

        return {
            "exists": True,
            "agent_id": agent_id,
            "path": str(worktree_path),
            "branch": branch_out.strip(),
            "has_changes": bool(status_out.strip()),
            "status_lines": status_out.strip().splitlines() if status_out.strip() else [],
            "recent_commits": log_out.strip().splitlines() if log_out.strip() else [],
        }

    def can_write(self, permission: PermissionProfile) -> bool:
        """Check if permission profile allows writing to worktree."""
        return permission in (
            PermissionProfile.WORKTREE_WRITE,
            PermissionProfile.ASK_APPROVAL,
            PermissionProfile.TURBO,
        )