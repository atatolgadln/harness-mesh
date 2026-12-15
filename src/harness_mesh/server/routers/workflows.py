"""Workflow Templates Router for HarnessMesh.

Exposes REST endpoints for managing and running YAML workflow templates.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from harness_mesh.core.workflows import WorkflowManager, WorkflowTemplate, WorkflowStep

router = APIRouter(prefix="/api", tags=["workflows"])


class WorkflowStepModel(BaseModel):
    """Workflow step model for API."""

    id: str
    agent: str
    prompt: str
    parallel_group: str | None = None
    retries: int = Field(default=0, ge=0, le=10)
    depends_on: list[str] = Field(default_factory=list)
    timeout: float = Field(default=120.0, ge=1.0, le=3600.0)


class WorkflowTemplateModel(BaseModel):
    """Workflow template model for API."""

    name: str
    description: str = ""
    version: str = "1.0"
    steps: list[WorkflowStepModel] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)
    yaml_content: str = ""


class UpdateTemplateRequest(BaseModel):
    """Request for PUT /api/workflow-templates/{name}."""

    name: str | None = Field(default=None, max_length=100)
    yaml_content: str = Field(..., min_length=1, max_length=50000)


class CreateTemplateRequest(BaseModel):
    """Request for POST /api/workflow-templates."""

    name: str = Field(..., min_length=1, max_length=100, pattern="^[a-zA-Z0-9_-]+$")
    yaml_content: str = Field(..., min_length=1, max_length=50000)


class CreateTemplateResponse(BaseModel):
    """Response for POST /api/workflow-templates."""

    template: WorkflowTemplateModel


class ListTemplatesResponse(BaseModel):
    """Response for GET /api/workflow-templates."""

    templates: list[WorkflowTemplateModel]


class RunTemplateRequest(BaseModel):
    """Request for POST /api/workflow-templates/{name}/run."""

    task_id: str | None = Field(default=None, description="Task ID to run workflow in (uses active task if not specified)")


class StepResultModel(BaseModel):
    """Step execution result."""

    step_id: str
    agent: str
    success: bool
    output: str = ""
    error: str | None = None
    retries_used: int = 0
    duration_s: float = 0.0


class RunTemplateResponse(BaseModel):
    """Response for POST /api/workflow-templates/{name}/run."""

    workflow_id: str
    status: str  # completed, failed, partial
    results: list[StepResultModel]


# Global workflow manager
_workflow_manager: WorkflowManager | None = None


def get_workflow_manager(request: Request) -> WorkflowManager:
    """Get the workflow manager from app state."""
    global _workflow_manager
    if _workflow_manager is None:
        repo_path = getattr(request.app.state, "repo_path", None)
        if repo_path is None:
            raise HTTPException(status_code=503, detail="Server not initialized")
        _workflow_manager = WorkflowManager(repo_path)
    return _workflow_manager


def set_workflow_manager(manager: WorkflowManager) -> None:
    """Set the global workflow manager (called during app initialization)."""
    global _workflow_manager
    _workflow_manager = manager


def _read_template_yaml(manager: WorkflowManager, name: str) -> str:
    """Read raw YAML file content for a template (best-effort)."""
    try:
        path = manager._get_workflow_path(name)
        if path.exists():
            return path.read_text(encoding="utf-8")
    except (OSError, ValueError):
        pass
    return ""


def _template_to_model(template: WorkflowTemplate, yaml_content: str = "") -> WorkflowTemplateModel:
    """Convert WorkflowTemplate to API model."""
    return WorkflowTemplateModel(
        yaml_content=yaml_content,
        name=template.name,
        description=template.description,
        version=template.version,
        steps=[
            WorkflowStepModel(
                id=s.id,
                agent=s.agent,
                prompt=s.prompt,
                parallel_group=s.parallel_group,
                retries=s.retries,
                depends_on=s.depends_on,
                timeout=s.timeout,
            )
            for s in template.steps
        ],
        metadata=template.metadata,
    )


def _step_result_to_model(result: WorkflowManager.StepResult) -> StepResultModel:
    """Convert StepResult to API model."""
    return StepResultModel(
        step_id=result.step_id,
        agent=result.agent,
        success=result.success,
        output=result.output,
        error=result.error,
        retries_used=result.retries_used,
        duration_s=result.duration_s,
    )


@router.get("/workflow-templates", response_model=ListTemplatesResponse)
async def list_templates(request: Request) -> ListTemplatesResponse:
    """List all workflow templates."""
    manager = get_workflow_manager(request)
    templates = await manager.list_templates()
    return ListTemplatesResponse(
        templates=[_template_to_model(t, _read_template_yaml(manager, t.name)) for t in templates]
    )


@router.get("/workflow-templates/{name}", response_model=CreateTemplateResponse)
async def get_template(request: Request, name: str) -> CreateTemplateResponse:
    """Get a single workflow template including its YAML content."""
    manager = get_workflow_manager(request)
    try:
        template = await manager.get_template(name)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if not template:
        raise HTTPException(status_code=404, detail="Template not found")
    return CreateTemplateResponse(
        template=_template_to_model(template, _read_template_yaml(manager, template.name))
    )


@router.put("/workflow-templates/{name}", response_model=CreateTemplateResponse)
async def update_template(request: Request, name: str, body: UpdateTemplateRequest) -> CreateTemplateResponse:
    """Update an existing workflow template from YAML content."""
    manager = get_workflow_manager(request)
    try:
        existing = await manager.get_template(name)
        if not existing:
            raise HTTPException(status_code=404, detail="Template not found")
        target_name = body.name or name
        template = await manager.update_template(name, target_name, body.yaml_content)
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to update template: {str(e)}")
    return CreateTemplateResponse(
        template=_template_to_model(template, _read_template_yaml(manager, template.name))
    )


@router.post("/workflow-templates", response_model=CreateTemplateResponse)
async def create_template(request: Request, body: CreateTemplateRequest) -> CreateTemplateResponse:
    """Create a new workflow template from YAML content."""
    manager = get_workflow_manager(request)
    try:
        template = await manager.create_template(body.name, body.yaml_content)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to create template: {str(e)}")
    return CreateTemplateResponse(
        template=_template_to_model(template, _read_template_yaml(manager, template.name))
    )


@router.delete("/workflow-templates/{name}")
async def delete_template(request: Request, name: str) -> dict[str, str]:
    """Delete a workflow template."""
    manager = get_workflow_manager(request)
    try:
        success = await manager.delete_template(name)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if not success:
        raise HTTPException(status_code=404, detail="Template not found")
    return {"status": "deleted", "name": name}


@router.post("/workflow-templates/{name}/run", response_model=RunTemplateResponse)
async def run_template(request: Request, name: str, body: RunTemplateRequest) -> RunTemplateResponse:
    """Run a workflow template."""
    manager = get_workflow_manager(request)

    # Get template
    template = await manager.get_template(name)
    if not template:
        raise HTTPException(status_code=404, detail="Template not found")

    # Get orchestrator
    orchestrator = getattr(request.app.state, "orchestrator", None)
    if not orchestrator:
        raise HTTPException(status_code=503, detail="Server not initialized")

    # Determine task_id
    task_id = body.task_id
    if not task_id:
        active_task = getattr(request.app.state, "active_task", None)
        if not active_task:
            raise HTTPException(status_code=400, detail="No active task and no task_id provided")
        task_id = active_task.id

    # Generate workflow run ID
    workflow_id = f"wf_{name}_{__import__('uuid').uuid4().hex[:8]}"

    # Progress tracking
    progress_updates: dict[str, str] = {}

    async def progress_callback(step_id: str, status: str) -> None:
        progress_updates[step_id] = status

    # Run workflow
    try:
        results = await manager.run_workflow(template, orchestrator, task_id, progress_callback)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Workflow execution failed: {str(e)}")

    # Determine overall status
    all_success = all(r.success for r in results)
    any_success = any(r.success for r in results)
    status = "completed" if all_success else ("partial" if any_success else "failed")

    return RunTemplateResponse(
        workflow_id=workflow_id,
        status=status,
        results=[_step_result_to_model(r) for r in results],
    )