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
        self, args: list[str], cwd: Path | None = None, check: bool = True, stdin_data: bytes | None = None
    ) -> tuple[int, str, str]:
        """Run a git command securely (no shell=True)."""
        cmd = ["git", *args]
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(cwd or self.repo_root),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            stdin=asyncio.subprocess.PIPE if stdin_data is not None else None,
        )
        stdout, stderr = await proc.communicate(stdin_data)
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

    async def discard_worktree(self, agent_id: str) -> str:
        """Reset/discard uncommitted and committed changes on the agent's worktree branch back to the base branch HEAD (clean reset)."""
        self._validate_agent_id(agent_id)
        worktree_path = self._get_worktree_path(agent_id)
        branch_name = self._get_branch_name(agent_id)

        if not worktree_path.exists():
            raise WorktreeError(f"Worktree not found for agent: {agent_id}")

        # Get the base branch (main/master) from the main repo
        _, base_branch_out, _ = await self._run_git(["rev-parse", "--abbrev-ref", "HEAD"], check=False)
        base_branch = base_branch_out.strip() or "main"

        # Discard uncommitted changes in worktree
        await self._run_git(["reset", "--hard", "HEAD"], cwd=worktree_path)

        # Reset branch to base branch HEAD (discard committed changes on the branch)
        await self._run_git(["reset", "--hard", base_branch], cwd=worktree_path)

        # Clean untracked files
        await self._run_git(["clean", "-fd"], cwd=worktree_path)

        return f"Worktree for {agent_id} reset to {base_branch}"

    async def check_merge_conflicts(self, agent_id: str) -> dict[str, Any]:
        """Perform a safe non-destructive merge conflict check using git merge-tree --write-tree.
        
        Returns:
            dict with keys: has_conflicts (bool), conflicting_files (list[str]), summary (str)
        """
        self._validate_agent_id(agent_id)
        branch_name = self._get_branch_name(agent_id)

        # Get the base branch
        _, base_branch_out, _ = await self._run_git(["rev-parse", "--abbrev-ref", "HEAD"], check=False)
        base_branch = base_branch_out.strip() or "main"

        # Use git merge-tree --write-tree for a non-destructive merge check
        # This simulates a merge and reports conflicts without actually merging
        returncode, stdout, stderr = await self._run_git(
            ["merge-tree", "--write-tree", base_branch, branch_name],
            check=False
        )

        if returncode == 0:
            # No conflicts - merge would succeed cleanly
            return {
                "has_conflicts": False,
                "conflicting_files": [],
                "summary": f"No conflicts: {branch_name} can be merged cleanly into {base_branch}"
            }

        # Check if the failure is due to conflicts
        if "CONFLICT" in stdout or "CONFLICT" in stderr:
            # Extract conflicting files from merge-tree output
            conflicting_files = []
            for line in stdout.splitlines():
                if "CONFLICT" in line:
                    # Parse conflict lines to extract filenames
                    # Format typically: "CONFLICT (content): Merge conflict in <file>"
                    parts = line.split("in ")
                    if len(parts) > 1:
                        filename = parts[1].strip()
                        if filename and filename not in conflicting_files:
                            conflicting_files.append(filename)
            
            # Also check stderr
            for line in stderr.splitlines():
                if "CONFLICT" in line:
                    parts = line.split("in ")
                    if len(parts) > 1:
                        filename = parts[1].strip()
                        if filename and filename not in conflicting_files:
                            conflicting_files.append(filename)

            summary = f"Merge conflicts detected between {branch_name} and {base_branch}"
            if conflicting_files:
                summary += f" in {len(conflicting_files)} file(s)"

            return {
                "has_conflicts": True,
                "conflicting_files": conflicting_files,
                "summary": summary
            }

        # Other error
        return {
            "has_conflicts": False,
            "conflicting_files": [],
            "summary": f"Unable to determine merge status: {stderr or stdout}"
        }

    async def create_checkpoint(self, agent_id: str, label: str = "auto") -> dict[str, Any]:
        """Create a lightweight checkpoint commit and git tag for the agent's worktree.
        
        Creates a commit even if there are no changes (using --allow-empty).
        Creates a tag at refs/harness-checkpoints/<agent_id>/<ts>-<shortsha>.
        
        Returns:
            dict with keys: id, agent_id, sha, label, created_at
        """
        self._validate_agent_id(agent_id)
        worktree_path = self._get_worktree_path(agent_id)

        if not worktree_path.exists():
            raise WorktreeError(f"Worktree not found for agent: {agent_id}")

        # Stage all changes and commit (allow empty commits for checkpoint consistency)
        await self._run_git(["add", "-A"], cwd=worktree_path)
        commit_msg = f"[harness-checkpoint] {label}"
        await self._run_git(["commit", "-m", commit_msg, "--no-verify", "--allow-empty"], cwd=worktree_path, check=False)

        # Get the commit SHA
        _, sha_out, _ = await self._run_git(["rev-parse", "HEAD"], cwd=worktree_path)
        sha = sha_out.strip()
        short_sha = sha[:8]

        # Create timestamp for tag
        from datetime import UTC, datetime
        ts = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
        tag_name = f"harness-checkpoints/{agent_id}/{ts}-{short_sha}"

        # Create lightweight tag
        await self._run_git(["tag", tag_name, sha], cwd=worktree_path, check=False)

        return {
            "id": f"{ts}-{short_sha}",
            "agent_id": agent_id,
            "sha": sha,
            "label": label,
            "created_at": datetime.now(UTC).isoformat(),
        }

    async def list_checkpoints(self, agent_id: str) -> list[dict[str, Any]]:
        """List all checkpoints for an agent, newest first."""
        self._validate_agent_id(agent_id)

        # List tags matching our pattern - sort by name (which includes timestamp) for reliability
        _, tags_out, _ = await self._run_git(
            ["tag", "--list", f"harness-checkpoints/{agent_id}/*"],
            check=False
        )

        checkpoints = []
        for tag_line in tags_out.strip().splitlines():
            tag = tag_line.strip()
            if not tag:
                continue
            # Parse tag: harness-checkpoints/<agent_id>/<ts>-<shortsha>
            parts = tag.split("/")
            if len(parts) != 3:
                continue
            checkpoint_id = parts[2]  # <ts>-<shortsha>
            short_sha = checkpoint_id.split("-")[-1] if "-" in checkpoint_id else ""

            # Get commit info for this tag
            _, sha_out, _ = await self._run_git(["rev-parse", tag], check=False)
            sha = sha_out.strip()

            _, date_out, _ = await self._run_git(
                ["log", "-1", "--format=%cI", tag], check=False
            )
            created_at = date_out.strip() if date_out.strip() else ""

            _, msg_out, _ = await self._run_git(
                ["log", "-1", "--format=%s", tag], check=False
            )
            label = msg_out.strip().replace("[harness-checkpoint] ", "") if msg_out.strip() else "auto"

            checkpoints.append({
                "id": checkpoint_id,
                "agent_id": agent_id,
                "sha": sha,
                "label": label,
                "created_at": created_at,
            })

        # Sort by checkpoint_id (which includes timestamp) descending for newest first
        checkpoints.sort(key=lambda cp: cp["id"], reverse=True)
        return checkpoints

    async def rewind_checkpoint(self, agent_id: str, checkpoint_id: str) -> dict[str, Any]:
        """Rewind the agent's worktree to a specific checkpoint.
        
        Runs git reset --hard <sha> + git clean -fd inside the agent's worktree.
        
        Returns:
            dict with keys: status, agent_id, checkpoint_id, sha
        """
        self._validate_agent_id(agent_id)
        worktree_path = self._get_worktree_path(agent_id)

        if not worktree_path.exists():
            raise WorktreeError(f"Worktree not found for agent: {agent_id}")

        # Find the tag for this checkpoint
        tag_name = f"harness-checkpoints/{agent_id}/{checkpoint_id}"
        _, tag_exists, _ = await self._run_git(["rev-parse", "--verify", tag_name], check=False)
        if not tag_exists.strip():
            raise WorktreeError(f"Checkpoint {checkpoint_id} not found for agent {agent_id}")

        # Get the SHA for this tag
        _, sha_out, _ = await self._run_git(["rev-parse", tag_name], check=False)
        sha = sha_out.strip()

        # Hard reset to the checkpoint
        await self._run_git(["reset", "--hard", sha], cwd=worktree_path)

        # Clean untracked files
        await self._run_git(["clean", "-fd"], cwd=worktree_path)

        return {
            "status": "rewound",
            "agent_id": agent_id,
            "checkpoint_id": checkpoint_id,
            "sha": sha,
        }

    def _validate_file_path(self, agent_id: str, file_path: str) -> Path:
        """Validate a relative file path against path traversal and return absolute path within worktree."""
        self._validate_agent_id(agent_id)
        
        # Reject path traversal attempts
        if ".." in file_path or file_path.startswith("/") or file_path.startswith("\\"):
            raise WorktreeValidationError(f"Invalid file path '{file_path}': path traversal attempt")
        
        # Normalize path
        file_path = file_path.replace("\\", "/")
        
        worktree_path = self._get_worktree_path(agent_id)
        if not worktree_path.exists():
            raise WorktreeError(f"Worktree not found for agent: {agent_id}")
        
        # Resolve the full path and ensure it's within the worktree
        full_path = (worktree_path / file_path).resolve()
        try:
            full_path.relative_to(worktree_path.resolve())
        except ValueError:
            raise WorktreeValidationError(f"Invalid file path '{file_path}': escapes worktree")
        
        return full_path

    async def merge_files(self, agent_id: str, files: list[str]) -> dict[str, Any]:
        """Merge specific files from agent's worktree branch into the base branch.
        
        Uses git checkout <branch> -- <files> to selectively merge files.
        
        Args:
            agent_id: The agent ID whose worktree to merge from.
            files: List of relative file paths to merge.
            
        Returns:
            Dict with status, merged_files, and any errors.
        """
        self._validate_agent_id(agent_id)
        branch_name = self._get_branch_name(agent_id)
        
        # Get the base branch
        _, base_branch_out, _ = await self._run_git(["rev-parse", "--abbrev-ref", "HEAD"], check=False)
        base_branch = base_branch_out.strip() or "main"
        
        # Switch to target branch in main repo
        await self._run_git(["checkout", base_branch])
        
        merged_files = []
        errors = []
        
        for file_path in files:
            try:
                # Validate file path
                self._validate_file_path(agent_id, file_path)
                
                # Use git checkout to merge specific file from agent's branch
                _, stdout, stderr = await self._run_git(
                    ["checkout", branch_name, "--", file_path],
                    check=False
                )
                
                if "error" in stderr.lower() or "did not match" in stderr.lower():
                    errors.append(f"{file_path}: {stderr.strip()}")
                else:
                    merged_files.append(file_path)
                    
            except WorktreeValidationError as e:
                errors.append(f"{file_path}: {str(e)}")
            except WorktreeError as e:
                errors.append(f"{file_path}: {str(e)}")
        
        return {
            "status": "completed" if not errors else "partial",
            "agent_id": agent_id,
            "merged_files": merged_files,
            "errors": errors,
        }

    async def revert_files(self, agent_id: str, files: list[str]) -> dict[str, Any]:
        """Revert specific files in agent's worktree to base branch state (discard changes).
        
        Uses git checkout HEAD -- <files> to discard uncommitted changes.
        
        Args:
            agent_id: The agent ID whose worktree to revert in.
            files: List of relative file paths to revert.
            
        Returns:
            Dict with status, reverted_files, and any errors.
        """
        self._validate_agent_id(agent_id)
        worktree_path = self._get_worktree_path(agent_id)
        
        if not worktree_path.exists():
            raise WorktreeError(f"Worktree not found for agent: {agent_id}")
        
        reverted_files = []
        errors = []
        
        for file_path in files:
            try:
                # Validate file path
                self._validate_file_path(agent_id, file_path)
                
                # Use git checkout HEAD to discard changes to specific file
                _, stdout, stderr = await self._run_git(
                    ["checkout", "HEAD", "--", file_path],
                    cwd=worktree_path,
                    check=False
                )
                
                if "error" in stderr.lower() or "did not match" in stderr.lower():
                    errors.append(f"{file_path}: {stderr.strip()}")
                else:
                    reverted_files.append(file_path)
                    
            except WorktreeValidationError as e:
                errors.append(f"{file_path}: {str(e)}")
            except WorktreeError as e:
                errors.append(f"{file_path}: {str(e)}")
        
        return {
            "status": "completed" if not errors else "partial",
            "agent_id": agent_id,
            "reverted_files": reverted_files,
            "errors": errors,
        }

    async def apply_hunk_patch(self, agent_id: str, patch: str, action: str) -> dict[str, Any]:
        """Apply or revert a unified diff hunk patch to/from agent's worktree.
        
        Uses git apply / git apply -R with --check for safe validation.
        
        Args:
            agent_id: The agent ID whose worktree to apply patch to.
            patch: Unified diff format patch string.
            action: Either 'merge' (apply) or 'revert' (reverse apply).
            
        Returns:
            Dict with status, applied (bool), and any error message.
        """
        if action not in ("merge", "revert"):
            raise WorktreeValidationError(f"Invalid action '{action}': must be 'merge' or 'revert'")
        
        self._validate_agent_id(agent_id)
        worktree_path = self._get_worktree_path(agent_id)
        
        if not worktree_path.exists():
            raise WorktreeError(f"Worktree not found for agent: {agent_id}")
        
        # Validate patch format - must be a valid unified diff
        if not patch.strip():
            raise WorktreeValidationError("Empty patch provided")
        
        if not patch.startswith("--- ") and not patch.startswith("+++ "):
            # Check for diff header
            lines = patch.splitlines()
            has_diff_header = any(line.startswith("diff --git") for line in lines)
            if not has_diff_header:
                raise WorktreeValidationError("Invalid patch format: missing diff header")
        
        # Build git apply command
        apply_args = ["apply"]
        if action == "revert":
            apply_args.append("-R")  # Reverse apply
        apply_args.extend(["--check", "-"])  # --check validates without applying, - reads from stdin
        
        # First, validate the patch with --check
        returncode, stdout, stderr = await self._run_git(
            apply_args,
            cwd=worktree_path,
            check=False,
            stdin_data=patch.encode("utf-8")
        )
        
        if returncode != 0:
            return {
                "status": "error",
                "agent_id": agent_id,
                "action": action,
                "applied": False,
                "error": f"Patch validation failed: {stderr.strip()}",
            }
        
        # Patch is valid, now apply it for real
        apply_args_real = ["apply"]
        if action == "revert":
            apply_args_real.append("-R")
        apply_args_real.append("-")  # Read from stdin
        
        returncode, stdout, stderr = await self._run_git(
            apply_args_real,
            cwd=worktree_path,
            check=False,
            stdin_data=patch.encode("utf-8")
        )
        
        if returncode != 0:
            return {
                "status": "error",
                "agent_id": agent_id,
                "action": action,
                "applied": False,
                "error": f"Patch apply failed: {stderr.strip()}",
            }
        
        return {
            "status": "success",
            "agent_id": agent_id,
            "action": action,
            "applied": True,
            "message": f"Patch {action}ed successfully",
        }