"""YAML Workflow Templates for HarnessMesh.

Provides safe CRUD operations for workflow templates stored in .harness/workflows/
and an async runner supporting parallel step execution with retries.
"""

from __future__ import annotations

import asyncio
import os
import re
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from harness_mesh.core.models import PermissionProfile

# Try to import PyYAML
try:
    import yaml

    YAML_AVAILABLE = True
except ImportError:
    YAML_AVAILABLE = False


@dataclass
class WorkflowStep:
    """A single step in a workflow template."""

    id: str
    agent: str
    prompt: str
    parallel_group: str | None = None
    retries: int = 0
    depends_on: list[str] = field(default_factory=list)
    timeout: float = 120.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "agent": self.agent,
            "prompt": self.prompt,
            "parallel_group": self.parallel_group,
            "retries": self.retries,
            "depends_on": self.depends_on,
            "timeout": self.timeout,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> WorkflowStep:
        # Handle type conversion from YAML (strings to proper types)
        retries = data.get("retries", 0)
        if isinstance(retries, str):
            try:
                retries = int(retries)
            except ValueError:
                retries = 0

        depends_on = data.get("depends_on", [])
        if isinstance(depends_on, str):
            # Try to parse as list like "[step1, step2]"
            depends_on = depends_on.strip("[]").split(",")
            depends_on = [s.strip().strip('"\'') for s in depends_on if s.strip()]
        elif not isinstance(depends_on, list):
            depends_on = []

        timeout = data.get("timeout", 120.0)
        if isinstance(timeout, str):
            try:
                timeout = float(timeout)
            except ValueError:
                timeout = 120.0

        return cls(
            id=data["id"],
            agent=data["agent"],
            prompt=data["prompt"],
            parallel_group=data.get("parallel_group"),
            retries=retries,
            depends_on=depends_on,
            timeout=timeout,
        )


@dataclass
class WorkflowTemplate:
    """A workflow template with metadata and steps."""

    name: str
    description: str = ""
    version: str = "1.0"
    steps: list[WorkflowStep] = field(default_factory=list)
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    updated_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "version": self.version,
            "steps": [s.to_dict() for s in self.steps],
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "metadata": self.metadata,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> WorkflowTemplate:
        metadata = data.get("metadata")
        if not isinstance(metadata, dict):
            metadata = {}
        steps = data.get("steps")
        if not isinstance(steps, list):
            steps = []
        return cls(
            name=data["name"],
            description=data.get("description") or "",
            version=data.get("version") or "1.0",
            steps=[WorkflowStep.from_dict(s) for s in steps if isinstance(s, dict)],
            created_at=data.get("created_at") or datetime.now(UTC).isoformat(),
            updated_at=data.get("updated_at") or datetime.now(UTC).isoformat(),
            metadata=metadata,
        )


class WorkflowManager:
    """Manages workflow templates in .harness/workflows/ directory."""

    WORKFLOWS_DIR_NAME = "workflows"
    VALID_NAME_PATTERN = re.compile(r"^[a-zA-Z0-9_-]+$")

    def __init__(self, repo_path: Path) -> None:
        self._repo_path = repo_path.resolve()
        self._workflows_dir = self._repo_path / ".harness" / self.WORKFLOWS_DIR_NAME
        self._workflows_dir.mkdir(parents=True, exist_ok=True)

    @property
    def workflows_dir(self) -> Path:
        return self._workflows_dir

    def _validate_name(self, name: str) -> str:
        """Validate workflow name against path traversal and format."""
        # Reject path traversal attempts
        if ".." in name or name.startswith(".") or "/" in name or "\\" in name:
            raise ValueError("Invalid workflow name: path traversal not allowed")

        # Validate format (alphanumeric, underscore, hyphen only)
        if not self.VALID_NAME_PATTERN.match(name):
            raise ValueError(
                "Invalid workflow name: must contain only letters, numbers, underscore, and hyphen"
            )

        # Limit length
        if len(name) > 100:
            raise ValueError("Workflow name too long (max 100 characters)")

        return name

    def _get_workflow_path(self, name: str) -> Path:
        """Get the file path for a workflow."""
        safe_name = self._validate_name(name)
        return self._workflows_dir / f"{safe_name}.yaml"

    def _load_yaml(self, path: Path) -> dict[str, Any]:
        """Load YAML from file with safe loading."""
        if YAML_AVAILABLE:
            with open(path, "r", encoding="utf-8") as f:
                data = yaml.safe_load(f)
                return data if isinstance(data, dict) else {}
        else:
            # Built-in fallback: very basic YAML subset parser
            # Only supports simple key: value and list items
            return self._parse_simple_yaml(path)

    def _parse_simple_yaml(self, path: Path) -> dict[str, Any]:
        """Minimal YAML parser for basic workflow files (fallback when PyYAML not available)."""
        import re

        result: dict[str, Any] = {}
        # Stack of (indent, container, key_in_parent)
        # container is either a dict or list
        # Use -1 for root indent so that indent 0 doesn't pop it
        stack: list[tuple[int, Any, str | None]] = [(-1, result, None)]

        with open(path, "r", encoding="utf-8") as f:
            lines = f.readlines()

        i = 0
        while i < len(lines):
            line = lines[i].rstrip("\n")
            if not line or line.strip().startswith("#"):
                i += 1
                continue

            # Calculate indent
            indent = len(line) - len(line.lstrip())
            stripped = line.strip()

            # Pop stack to correct level (pop while top indent >= current indent)
            while stack and stack[-1][0] >= indent:
                stack.pop()

            if not stack:
                i += 1
                continue

            parent_indent, parent_container, parent_key = stack[-1]

            # Handle list items
            if stripped.startswith("- "):
                item_content = stripped[2:].strip()
                if isinstance(parent_container, list):
                    if item_content == "":
                        # Empty list item - will be populated by indented keys
                        parent_container.append({})
                        stack.append((indent, parent_container[-1], None))
                    elif ": " in item_content and not item_content.startswith(" "):
                        # Inline dict: - key: value
                        key, val = item_content.split(": ", 1)
                        new_dict = {key.strip(): val.strip()}
                        parent_container.append(new_dict)
                        # Push this dict to stack so subsequent indented keys go into it
                        stack.append((indent, new_dict, None))
                    else:
                        parent_container.append(item_content)
                i += 1
                continue

            # Handle key: value (with space after colon)
            # Also handle key: (no space, empty value indicating nested structure)
            if ": " in stripped or stripped.endswith(":"):
                if ": " in stripped:
                    key, val = stripped.split(": ", 1)
                    key = key.strip()
                    val = val.strip()
                else:
                    # key: (no space)
                    key = stripped[:-1].strip()
                    val = ""

                if isinstance(parent_container, dict):
                    if val == "":
                        # Could be a list or nested dict - peek ahead
                        next_indent = None
                        next_is_list = False
                        for j in range(i + 1, min(i + 5, len(lines))):
                            next_line = lines[j].rstrip("\n")
                            if next_line.strip() and not next_line.strip().startswith("#"):
                                next_indent = len(next_line) - len(next_line.lstrip())
                                next_is_list = next_line.strip().startswith("- ")
                                break

                        if next_indent is not None and next_indent > indent:
                            if next_is_list:
                                parent_container[key] = []
                                stack.append((indent, parent_container[key], key))
                            else:
                                parent_container[key] = {}
                                stack.append((indent, parent_container[key], key))
                        else:
                            parent_container[key] = ""
                    else:
                        parent_container[key] = val
                elif isinstance(parent_container, list) and parent_container and isinstance(parent_container[-1], dict):
                    # Adding key to last dict in list
                    if val == "":
                        parent_container[-1][key] = {}
                        stack.append((indent, parent_container[-1][key], key))
                    else:
                        parent_container[-1][key] = val

            i += 1

        return result

    def _dump_yaml(self, data: dict[str, Any]) -> str:
        """Dump dict to YAML string."""
        if YAML_AVAILABLE:
            return yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
        else:
            return self._serialize_simple_yaml(data)

    def _serialize_simple_yaml(self, data: dict[str, Any], indent: int = 0) -> str:
        """Minimal YAML serializer (fallback)."""
        lines: list[str] = []
        prefix = "  " * indent

        for key, value in data.items():
            if isinstance(value, dict):
                lines.append(f"{prefix}{key}:")
                lines.append(self._serialize_simple_yaml(value, indent + 1))
            elif isinstance(value, list):
                lines.append(f"{prefix}{key}:")
                for item in value:
                    if isinstance(item, dict):
                        # For dict items in list, write "- key: value" for first key,
                        # then remaining keys with proper indentation
                        item_lines = []
                        first = True
                        for k, v in item.items():
                            if first:
                                item_lines.append(f"{prefix}  - {k}: {v}")
                                first = False
                            else:
                                item_lines.append(f"{prefix}    {k}: {v}")
                        lines.extend(item_lines)
                    else:
                        lines.append(f"{prefix}  - {item}")
            else:
                lines.append(f"{prefix}{key}: {value}")

        return "\n".join(lines)

    # CRUD Operations

    async def list_templates(self) -> list[WorkflowTemplate]:
        """List all workflow templates."""
        templates = []
        for path in sorted(self._workflows_dir.glob("*.yaml")):
            try:
                data = self._load_yaml(path)
                if data and "name" in data:
                    templates.append(WorkflowTemplate.from_dict(data))
            except Exception:
                continue
        return templates

    async def get_template(self, name: str) -> WorkflowTemplate | None:
        """Get a workflow template by name."""
        path = self._get_workflow_path(name)
        if not path.exists():
            return None
        try:
            data = self._load_yaml(path)
            if data and "name" in data:
                return WorkflowTemplate.from_dict(data)
        except Exception:
            return None
        return None

    async def create_template(self, name: str, yaml_content: str) -> WorkflowTemplate:
        """Create a new workflow template from YAML content."""
        safe_name = self._validate_name(name)
        path = self._workflows_dir / f"{safe_name}.yaml"

        if path.exists():
            raise ValueError(f"Workflow '{safe_name}' already exists")

        # Parse and validate YAML
        data = self._parse_and_validate_yaml(safe_name, yaml_content)

        template = WorkflowTemplate.from_dict(data)
        template.updated_at = datetime.now(UTC).isoformat()

        # Write file
        yaml_output = self._dump_yaml(template.to_dict())
        with open(path, "w", encoding="utf-8") as f:
            f.write(yaml_output)

        return template

    def _parse_and_validate_yaml(self, safe_name: str, yaml_content: str) -> dict[str, Any]:
        """Parse YAML content and validate the template structure against ``safe_name``."""
        if YAML_AVAILABLE:
            try:
                data = yaml.safe_load(yaml_content)
            except yaml.YAMLError as e:
                raise ValueError(f"Invalid YAML: {e}") from e
        else:
            import tempfile

            with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False, encoding="utf-8") as f:
                f.write(yaml_content)
                temp_path = Path(f.name)
            try:
                data = self._parse_simple_yaml(temp_path)
            finally:
                temp_path.unlink(missing_ok=True)

        if not isinstance(data, dict):
            raise ValueError("Invalid YAML: root must be a mapping")

        if "name" not in data:
            data["name"] = safe_name
        elif data["name"] != safe_name:
            raise ValueError(f"Workflow name in YAML ('{data['name']}') must match filename ('{safe_name}')")

        if "steps" in data and data["steps"] is not None:
            if not isinstance(data["steps"], list):
                raise ValueError("Invalid YAML: 'steps' must be a list")
            for i, step in enumerate(data["steps"]):
                if not isinstance(step, dict):
                    raise ValueError(f"Step {i} must be a mapping")
                if "id" not in step:
                    step["id"] = f"step_{i}"
                if "agent" not in step:
                    raise ValueError(f"Step {step['id']} missing required 'agent' field")
                if "prompt" not in step:
                    raise ValueError(f"Step {step['id']} missing required 'prompt' field")

        return data

    async def update_template(self, name: str, new_name: str | None, yaml_content: str) -> WorkflowTemplate:
        """Update an existing workflow template with new YAML content.

        ``name`` identifies the existing template; ``new_name`` (optional) renames it.
        Raises ``FileNotFoundError`` when the template does not exist and
        ``ValueError`` for invalid YAML / names.
        """
        old_path = self._get_workflow_path(name)
        if not old_path.exists():
            raise FileNotFoundError(f"Workflow '{name}' not found")

        target_name = self._validate_name(new_name) if new_name else name
        target_path = self._workflows_dir / f"{target_name}.yaml"
        if target_name != name and target_path.exists():
            raise ValueError(f"Workflow '{target_name}' already exists")

        data = self._parse_and_validate_yaml(target_name, yaml_content)

        # Preserve creation timestamp if present in the existing template.
        try:
            existing_data = self._load_yaml(old_path)
            if isinstance(existing_data, dict) and existing_data.get("created_at"):
                data["created_at"] = existing_data["created_at"]
        except Exception:
            pass

        template = WorkflowTemplate.from_dict(data)
        template.updated_at = datetime.now(UTC).isoformat()

        yaml_output = self._dump_yaml(template.to_dict())
        with open(target_path, "w", encoding="utf-8") as f:
            f.write(yaml_output)

        if target_name != name:
            old_path.unlink(missing_ok=True)

        return template

    async def delete_template(self, name: str) -> bool:
        """Delete a workflow template."""
        path = self._get_workflow_path(name)
        if path.exists():
            path.unlink()
            return True
        return False

    # Workflow Execution

    @dataclass
    class StepResult:
        """Result of executing a workflow step."""

        step_id: str
        agent: str
        success: bool
        output: str = ""
        error: str | None = None
        retries_used: int = 0
        duration_s: float = 0.0

    async def run_workflow(
        self,
        template: WorkflowTemplate,
        orchestrator: Any,  # Orchestrator instance
        task_id: str,
        progress_callback: Any = None,  # Callable[[str, str], None] for step_id, status
        allow_unapproved: bool = False,
    ) -> list[StepResult]:
        """Run a workflow template with parallel execution and retries.

        Args:
            template: WorkflowTemplate to execute
            orchestrator: Orchestrator instance for agent communication
            task_id: Task ID to associate with the workflow run
            progress_callback: Optional callback(step_id, status) for progress updates
            allow_unapproved: If True, permit executing steps on ``ASK_APPROVAL`` agents

        Returns:
            List of StepResult for each step
        """
        results: dict[str, WorkflowManager.StepResult] = {}
        completed: set[str] = set()
        failed: set[str] = set()

        # Build dependency graph
        step_map = {step.id: step for step in template.steps}

        # Validate dependencies
        for step in template.steps:
            for dep in step.depends_on:
                if dep not in step_map:
                    raise ValueError(f"Step '{step.id}' depends on unknown step '{dep}'")

        async def run_step(step: WorkflowStep) -> WorkflowManager.StepResult:
            """Run a single step with retries."""
            start_time = asyncio.get_event_loop().time()
            last_error = None

            for attempt in range(step.retries + 1):
                if progress_callback:
                    await progress_callback(step.id, f"running (attempt {attempt + 1}/{step.retries + 1})")

                try:
                    # Get agent registration
                    reg = orchestrator.get_agent(step.agent)
                    if not reg:
                        raise RuntimeError(f"Agent '{step.agent}' not found")

                    cfg = getattr(reg, "config", None)
                    perm = getattr(cfg, "permission_profile", None)
                    if not isinstance(perm, PermissionProfile):
                        perm = getattr(cfg, "permission", None)

                    if perm == PermissionProfile.ASK_APPROVAL and not allow_unapproved:
                        raise PermissionError(
                            f"Step '{step.id}' requires explicit approval for agent '{step.agent}' "
                            "(permission_profile is ask_approval)"
                        )
                    if perm == PermissionProfile.READ_ONLY and (
                        getattr(step, "mutating", False) or getattr(step, "requires_write", False)
                    ):
                        raise PermissionError(
                            f"Step '{step.id}' cannot run mutating step on read-only agent '{step.agent}'"
                        )

                    adapter = reg.adapter

                    async def _execute_turn() -> str:
                        if not adapter.is_running:
                            workdir = reg.workdir or self._repo_path
                            await adapter.start(str(workdir))

                        # Send prompt and collect response
                        chunks: list[str] = []
                        event_iter = adapter.send(step.prompt)
                        while True:
                            try:
                                event = await asyncio.wait_for(event_iter.__anext__(), timeout=step.timeout)
                            except StopAsyncIteration:
                                break
                            except asyncio.TimeoutError:
                                raise RuntimeError(f"Step '{step.id}' timed out after {step.timeout}s")

                            event_type = getattr(event, "type", None)
                            payload = getattr(event, "payload", {}) or {}
                            if not isinstance(payload, dict):
                                continue
                            if event_type == "token":
                                token = payload.get("token")
                                if isinstance(token, str):
                                    chunks.append(token)
                        return "".join(chunks).strip()

                    locks = getattr(orchestrator, "_agent_locks", None)
                    lock = None
                    if isinstance(locks, dict):
                        lock = locks.get(step.agent)
                        if lock is None and hasattr(locks, "default_factory") and locks.default_factory is not None:
                            lock = locks[step.agent]

                    if lock is not None and hasattr(lock, "__aenter__") and hasattr(lock, "__aexit__"):
                        async with lock:
                            output = await _execute_turn()
                    else:
                        output = await _execute_turn()

                    duration = asyncio.get_event_loop().time() - start_time

                    result = WorkflowManager.StepResult(
                        step_id=step.id,
                        agent=step.agent,
                        success=True,
                        output=output,
                        retries_used=attempt,
                        duration_s=duration,
                    )

                    if progress_callback:
                        await progress_callback(step.id, "completed")

                    return result

                except asyncio.CancelledError:
                    raise
                except PermissionError as e:
                    last_error = str(e)
                    break
                except Exception as e:
                    last_error = str(e)
                    if attempt < step.retries:
                        await asyncio.sleep(1.0 * (attempt + 1))  # Exponential backoff
                        continue

            duration = asyncio.get_event_loop().time() - start_time
            result = WorkflowManager.StepResult(
                step_id=step.id,
                agent=step.agent,
                success=False,
                error=last_error or "Unknown error",
                retries_used=step.retries,
                duration_s=duration,
            )

            if progress_callback:
                await progress_callback(step.id, "failed")

            return result

        # Execute steps respecting dependencies and parallel groups
        while len(completed) + len(failed) < len(template.steps):
            # Find ready steps (all dependencies completed)
            ready_steps = []
            for step in template.steps:
                if step.id in completed or step.id in failed:
                    continue
                if all(dep in completed for dep in step.depends_on):
                    ready_steps.append(step)

            if not ready_steps:
                # Check for circular dependencies or stuck steps
                remaining = [s for s in template.steps if s.id not in completed and s.id not in failed]
                if remaining:
                    # No progress possible - fail remaining
                    for step in remaining:
                        failed.add(step.id)
                        results[step.id] = WorkflowManager.StepResult(
                            step_id=step.id,
                            agent=step.agent,
                            success=False,
                            error="Dependency cycle or stuck",
                            duration_s=0.0,
                        )
                break

            # Group by parallel_group
            groups: dict[str | None, list[WorkflowStep]] = {}
            for step in ready_steps:
                key = step.parallel_group
                if key not in groups:
                    groups[key] = []
                groups[key].append(step)

            # Execute each group
            for group_key, group_steps in groups.items():
                if group_key is None:
                    # Sequential execution for steps without parallel_group
                    for step in group_steps:
                        result = await run_step(step)
                        results[step.id] = result
                        if result.success:
                            completed.add(step.id)
                        else:
                            failed.add(step.id)
                            # Stop sequential chain on failure
                            break
                else:
                    # Parallel execution for same parallel_group
                    tasks = [run_step(step) for step in group_steps]
                    group_results = await asyncio.gather(*tasks, return_exceptions=True)

                    for step, result in zip(group_steps, group_results):
                        if isinstance(result, Exception):
                            result = WorkflowManager.StepResult(
                                step_id=step.id,
                                agent=step.agent,
                                success=False,
                                error=str(result),
                                duration_s=0.0,
                            )
                        results[step.id] = result
                        if result.success:
                            completed.add(step.id)
                        else:
                            failed.add(step.id)

        # Return results in original step order
        return [results[step.id] for step in template.steps]


async def create_workflow_manager(repo_path: Path) -> WorkflowManager:
    """Factory function to create a WorkflowManager."""
    return WorkflowManager(repo_path)