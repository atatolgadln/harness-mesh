"""Comprehensive end-to-end tests for the 4-tier Permission System.

Tests READ_ONLY, WORKTREE_WRITE, ASK_APPROVAL, and TURBO profiles
across orchestrator, adapters, and FastAPI endpoints.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient

from harness_mesh.core.adapters.antigravity import AntigravityAdapter
from harness_mesh.core.adapters.claude_code import ClaudeCodeAdapter
from harness_mesh.core.adapters.copilot import CopilotAdapter
from harness_mesh.core.adapters.mock import MockAdapter
from harness_mesh.core.adapters.opencode import OpenCodeAdapter
from harness_mesh.core.db import Database
from harness_mesh.core.guardrails import GuardrailEngine
from harness_mesh.core.models import (
    AgentConfig,
    AgentEvent,
    AgentStatus,
    EventType,
    Message,
    PermissionProfile,
    TaskCard,
)
from harness_mesh.core.orchestrator import Orchestrator
from harness_mesh.core.worktree import WorktreeError, WorktreeManager
from harness_mesh.server.api import create_app


# ============================================================
# Helpers & Fixtures
# ============================================================

def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


@pytest_asyncio.fixture
async def temp_repo():
    """Create a temporary git repository for testing."""
    with tempfile.TemporaryDirectory() as tmpdir:
        repo_path = Path(tmpdir)
        _git(repo_path, "init")
        _git(repo_path, "config", "user.email", "test@test.com")
        _git(repo_path, "config", "user.name", "Test User")
        (repo_path / "README.md").write_text("# Test Repo\n")
        _git(repo_path, "add", "README.md")
        _git(repo_path, "commit", "-m", "Initial commit")
        yield repo_path


@pytest_asyncio.fixture
async def database(temp_repo: Path):
    db = Database(temp_repo / ".harness" / "harness.db")
    await db.init()
    try:
        yield db
    finally:
        await db.close()


@pytest_asyncio.fixture
async def worktree_manager(temp_repo: Path, tmp_path: Path):
    try:
        wm = WorktreeManager(temp_repo, tmp_path / "worktrees")
        yield wm
    except WorktreeError:
        pytest.skip("Worktree not supported")


@pytest.fixture
def client(temp_repo: Path):
    """Create a TestClient with demo mode enabled (mock agents for reliable testing)."""
    app = create_app(repo_path=temp_repo, demo=True)
    with TestClient(app) as client:
        yield client


@pytest.fixture
def client_live(temp_repo: Path):
    """Create a TestClient with demo mode disabled (live adapters)."""
    app = create_app(repo_path=temp_repo, demo=False)
    with TestClient(app) as client:
        yield client


def _config(
    agent_id: str = "agent_test",
    permission: PermissionProfile = PermissionProfile.READ_ONLY,
    model: str = "test-model",
    max_hops: int = 6,
) -> AgentConfig:
    return AgentConfig(
        id=agent_id,
        name="Test Agent",
        role="test",
        permission_profile=permission,
        model=model,
        max_hops=max_hops,
    )


# ============================================================
# Guardrail Permission Tests
# ============================================================

class TestGuardrailPermissions:
    """Test GuardrailEngine.check_permissions for all 4 profiles."""

    def test_read_only_blocks_write(self):
        engine = GuardrailEngine()
        agent = _config(permission=PermissionProfile.READ_ONLY)
        result = engine.check_permissions(agent, "edit_file", requires_write=True)
        assert not result.allowed
        assert result.requires_user_decision
        assert "permission_denied" in result.triggered_guardrails

    def test_read_only_allows_read(self):
        engine = GuardrailEngine()
        agent = _config(permission=PermissionProfile.READ_ONLY)
        result = engine.check_permissions(agent, "view_file", requires_write=False)
        assert result.allowed

    def test_worktree_write_allows_write(self):
        engine = GuardrailEngine()
        agent = _config(permission=PermissionProfile.WORKTREE_WRITE)
        result = engine.check_permissions(agent, "edit_file", requires_write=True)
        assert result.allowed

    def test_ask_approval_blocks_write(self):
        engine = GuardrailEngine()
        agent = _config(permission=PermissionProfile.ASK_APPROVAL)
        result = engine.check_permissions(agent, "edit_file", requires_write=True)
        assert not result.allowed
        assert result.requires_user_decision
        assert "approval_required" in result.triggered_guardrails

    def test_turbo_allows_write(self):
        engine = GuardrailEngine()
        agent = _config(permission=PermissionProfile.TURBO)
        result = engine.check_permissions(agent, "edit_file", requires_write=True)
        assert result.allowed


# ============================================================
# Adapter CLI Flag Tests (build_command)
# ============================================================

class TestOpenCodeAdapterBuildCommand:
    """Test OpenCodeAdapter.build_command emits correct flags for all profiles."""

    @pytest.mark.parametrize("profile,expected_flags", [
        (PermissionProfile.READ_ONLY, ["--agent", "plan"]),
        (PermissionProfile.WORKTREE_WRITE, ["--agent", "build", "--auto"]),
        (PermissionProfile.ASK_APPROVAL, ["--agent", "build", "--auto"]),
        (PermissionProfile.TURBO, ["--agent", "build", "--auto"]),
    ])
    def test_build_command_flags(self, profile, expected_flags):
        adapter = OpenCodeAdapter(_config(permission=profile))
        adapter._workdir = Path("/tmp/test")
        adapter._running = True
        cmd = adapter.build_command("test prompt")
        for flag in expected_flags:
            assert flag in cmd, f"Missing {flag} in {cmd} for {profile}"
        assert "-m" in cmd
        assert "test-model" in cmd
        assert "test prompt" in cmd


class TestAntigravityAdapterBuildCommand:
    """Test AntigravityAdapter.build_command emits correct flags for all profiles."""

    @pytest.mark.parametrize("profile,expected_flags", [
        (PermissionProfile.READ_ONLY, ["--mode=plan"]),
        (PermissionProfile.WORKTREE_WRITE, ["--mode=accept-edits"]),
        (PermissionProfile.ASK_APPROVAL, ["--mode=accept-edits"]),
        (PermissionProfile.TURBO, ["--mode=auto", "--dangerously-skip-permissions"]),
    ])
    def test_build_command_flags(self, profile, expected_flags):
        adapter = AntigravityAdapter(_config(permission=profile))
        adapter._workdir = Path("/tmp/test")
        adapter._running = True
        adapter._agy_binary = "agy"
        cmd = adapter.build_command("test prompt")
        for flag in expected_flags:
            assert flag in cmd, f"Missing {flag} in {cmd} for {profile}"
        assert "-p" in cmd
        assert "test prompt" in cmd
        assert "--output-format" in cmd
        assert "stream-json" in cmd


class TestCopilotAdapterBuildCommand:
    """Test CopilotAdapter.build_command emits correct flags for all profiles."""

    @pytest.mark.parametrize("profile,expected_flags", [
        (PermissionProfile.READ_ONLY, ["--allow-tool=harness-mesh"]),
        (PermissionProfile.WORKTREE_WRITE, ["--allow-tool=write", "--add-dir", "--allow-tool=harness-mesh"]),
        (PermissionProfile.ASK_APPROVAL, ["--assisted-approval"]),
        (PermissionProfile.TURBO, ["--allow-all", "--add-dir"]),
    ])
    def test_build_command_flags(self, profile, expected_flags):
        adapter = CopilotAdapter(_config(permission=profile))
        adapter._workdir = Path("/tmp/test")
        adapter._running = True
        adapter._mcp_config_path = None
        cmd = adapter.build_command("test prompt")
        for flag in expected_flags:
            assert flag in cmd, f"Missing {flag} in {cmd} for {profile}"
        assert "-p" in cmd
        assert "test prompt" in cmd
        assert "-s" in cmd


class TestClaudeCodeAdapterBuildCommand:
    """Test ClaudeCodeAdapter.build_command emits correct flags for all profiles."""

    @pytest.mark.parametrize("profile,expected_flags", [
        (PermissionProfile.READ_ONLY, ["--permission-mode", "plan"]),
        (PermissionProfile.WORKTREE_WRITE, ["--permission-mode", "acceptEdits"]),
        (PermissionProfile.ASK_APPROVAL, ["--permission-mode", "acceptEdits"]),
        (PermissionProfile.TURBO, ["--dangerously-skip-permissions"]),
    ])
    def test_build_command_flags(self, profile, expected_flags):
        adapter = ClaudeCodeAdapter(_config(permission=profile))
        adapter._workdir = Path("/tmp/test")
        adapter._running = True
        adapter._mcp_config_path = None
        cmd = adapter.build_command("test prompt")
        for flag in expected_flags:
            assert flag in cmd, f"Missing {flag} in {cmd} for {profile}"
        assert "-p" in cmd
        assert "test prompt" in cmd
        assert "--output-format" in cmd
        assert "stream-json" in cmd


# ============================================================
# Orchestrator READ_ONLY Tests
# ============================================================

class TestReadOnlyProfile:
    """Test READ_ONLY profile behavior in Orchestrator."""

    @pytest.mark.asyncio
    async def test_read_only_no_worktree_created(self, database, worktree_manager):
        orchestrator = Orchestrator(db=database, worktree_manager=worktree_manager, guardrail_engine=GuardrailEngine())
        await orchestrator.initialize()
        try:
            config = _config("readonly_agent", PermissionProfile.READ_ONLY)
            await orchestrator.register_agent(config, MockAdapter(config, response_delay=0, enable_file_ops=False))
            reg = orchestrator.get_agent("readonly_agent")
            assert reg is not None
            assert reg.workdir is None, "READ_ONLY agent should not have a worktree"
            assert reg.config.permission_profile == PermissionProfile.READ_ONLY
        finally:
            await orchestrator.shutdown()

    @pytest.mark.asyncio
    async def test_read_only_can_receive_and_reply(self, database, worktree_manager):
        """READ_ONLY agents can still receive and reply to chat messages."""
        orchestrator = Orchestrator(db=database, worktree_manager=worktree_manager, guardrail_engine=GuardrailEngine())
        await orchestrator.initialize()
        try:
            config = _config("readonly_agent", PermissionProfile.READ_ONLY)
            await orchestrator.register_agent(config, MockAdapter(config, response_delay=0, enable_file_ops=False))
            task = await orchestrator.create_task("Test", "Desc", assigned_agents=["readonly_agent"])
            # Send message to agent - should not be blocked
            msg = await orchestrator.handle_user_message(task.id, "@readonly_agent Hello")
            assert msg is not None
            assert msg.recipients == ["readonly_agent"]
        finally:
            await orchestrator.shutdown()


# ============================================================
# Orchestrator WORKTREE_WRITE Tests
# ============================================================

class TestWorktreeWriteProfile:
    """Test WORKTREE_WRITE profile behavior in Orchestrator."""

    @pytest.mark.asyncio
    async def test_worktree_write_creates_isolated_worktree(self, database, worktree_manager):
        orchestrator = Orchestrator(db=database, worktree_manager=worktree_manager, guardrail_engine=GuardrailEngine())
        await orchestrator.initialize()
        try:
            config = _config("write_agent", PermissionProfile.WORKTREE_WRITE)
            await orchestrator.register_agent(config, MockAdapter(config, response_delay=0, enable_file_ops=True))
            reg = orchestrator.get_agent("write_agent")
            assert reg is not None
            assert reg.workdir is not None, "WORKTREE_WRITE agent should have a worktree"
            assert "write_agent" in reg.workdir
            assert reg.config.permission_profile == PermissionProfile.WORKTREE_WRITE
        finally:
            await orchestrator.shutdown()

    @pytest.mark.asyncio
    async def test_worktree_write_executes_without_approval(self, database, worktree_manager):
        """WORKTREE_WRITE agents execute immediately without pausing for approval."""
        orchestrator = Orchestrator(db=database, worktree_manager=worktree_manager, guardrail_engine=GuardrailEngine())
        await orchestrator.initialize()
        try:
            config = _config("write_agent", PermissionProfile.WORKTREE_WRITE)
            mock = MockAdapter(config, response_delay=0, enable_file_ops=True)
            await orchestrator.register_agent(config, mock)
            task = await orchestrator.create_task("Test", "Desc", assigned_agents=["write_agent"])
            # Send message - should execute without creating approval
            msg = await orchestrator.handle_user_message(task.id, "@write_agent Write code")
            assert msg is not None
            # No pending approvals should exist
            pending = orchestrator.get_pending_approvals()
            assert len(pending) == 0, "WORKTREE_WRITE should not create approval requests"
        finally:
            await orchestrator.shutdown()


# ============================================================
# Orchestrator ASK_APPROVAL Tests (Approve Flow)
# ============================================================

class TestAskApprovalProfileApprove:
    """Test ASK_APPROVAL profile - approve flow end-to-end."""

    @pytest.mark.asyncio
    async def test_ask_approval_creates_pending_approval(self, database, worktree_manager):
        """ASK_APPROVAL agent pauses task, creates pending approval, does NOT invoke adapter.send()."""
        orchestrator = Orchestrator(db=database, worktree_manager=worktree_manager, guardrail_engine=GuardrailEngine())
        await orchestrator.initialize()
        try:
            config = _config("approval_agent", PermissionProfile.ASK_APPROVAL)
            mock = MockAdapter(config, response_delay=0, enable_file_ops=True)
            await orchestrator.register_agent(config, mock)
            task = await orchestrator.create_task("Test", "Desc", assigned_agents=["approval_agent"])
            
            # Send message that requires write
            msg = await orchestrator.handle_user_message(task.id, "@approval_agent Edit a file")
            assert msg is not None
            
            # Task should be paused
            paused_task = await orchestrator.get_task(task.id)
            assert paused_task is not None
            assert paused_task.status == "paused"
            
            # Agent should be WAITING_APPROVAL
            reg = orchestrator.get_agent("approval_agent")
            assert reg is not None
            assert reg.status == AgentStatus.WAITING_APPROVAL
            
            # Pending approval should exist
            pending = orchestrator.get_pending_approvals()
            assert len(pending) == 1
            approval = pending[0]
            assert approval.agent_id == "approval_agent"
            assert approval.task_id == task.id
            assert approval.approved is None
            
            # Adapter should NOT have been called yet (mock tracks message_count)
            assert mock._message_count == 0, "Adapter should not be invoked before approval"
        finally:
            await orchestrator.shutdown()

    @pytest.mark.asyncio
    async def test_approve_resumes_task_and_invokes_adapter(self, database, worktree_manager):
        """POST /api/approvals/{id}/approve resumes task, invokes adapter.send(), returns agent to IDLE."""
        orchestrator = Orchestrator(db=database, worktree_manager=worktree_manager, guardrail_engine=GuardrailEngine())
        await orchestrator.initialize()
        try:
            config = _config("approval_agent", PermissionProfile.ASK_APPROVAL)
            mock = MockAdapter(config, response_delay=0, enable_file_ops=True)
            await orchestrator.register_agent(config, mock)
            task = await orchestrator.create_task("Test", "Desc", assigned_agents=["approval_agent"])
            
            # Trigger approval
            await orchestrator.handle_user_message(task.id, "@approval_agent Edit a file")
            pending = orchestrator.get_pending_approvals()
            assert len(pending) == 1
            approval_id = pending[0].id
            
            # Approve via orchestrator (simulates API call)
            result = await orchestrator.approve(approval_id, approved=True)
            assert result is True
            
            # Give background task time to complete
            await asyncio.sleep(0.2)
            
            # Task should be active again
            resumed_task = await orchestrator.get_task(task.id)
            assert resumed_task is not None
            assert resumed_task.status == "active"
            
            # Agent should be IDLE
            reg = orchestrator.get_agent("approval_agent")
            assert reg is not None
            assert reg.status == AgentStatus.IDLE
            
            # Adapter should have been invoked
            assert mock._message_count == 1, "Adapter should be invoked after approval"
            
            # Approval should be removed from pending
            pending_after = orchestrator.get_pending_approvals()
            assert len(pending_after) == 0
        finally:
            await orchestrator.shutdown()

    @pytest.mark.asyncio
    async def test_approve_via_api_endpoint(self, client):
        """Full API test: POST /api/approvals/{id}/approve resumes and invokes adapter."""
        # In demo mode, agents are coder and reviewer (both READ_ONLY by default)
        # Change coder to ASK_APPROVAL
        resp = client.post("/api/agents/coder/permission", json={"profile": "ask_approval"})
        assert resp.status_code == 200
        
        # Send message that triggers approval (requires write)
        resp = client.post("/api/message", json={"content": "@coder Edit a file"})
        assert resp.status_code == 200
        
        # Wait for background task to process and create approval
        import time
        time.sleep(0.5)
        
        # Check pending approvals
        resp = client.get("/api/approvals")
        assert resp.status_code == 200
        approvals = resp.json()["approvals"]
        assert len(approvals) == 1
        approval_id = approvals[0]["id"]
        
        # Approve via API
        resp = client.post(f"/api/approvals/{approval_id}/approve")
        assert resp.status_code == 200
        assert resp.json()["status"] == "approved"
        
        # Wait for background processing
        time.sleep(0.5)
        
        # Check approval is resolved
        resp = client.get("/api/approvals")
        assert resp.status_code == 200
        approvals = resp.json()["approvals"]
        assert len(approvals) == 0


# ============================================================
# Orchestrator ASK_APPROVAL Tests (Reject Flow)
# ============================================================

class TestAskApprovalProfileReject:
    """Test ASK_APPROVAL profile - reject flow end-to-end."""

    @pytest.mark.asyncio
    async def test_reject_clears_pending_approval(self, database, worktree_manager):
        """POST /api/approvals/{id}/reject clears pending approval, resets agent to IDLE."""
        orchestrator = Orchestrator(db=database, worktree_manager=worktree_manager, guardrail_engine=GuardrailEngine())
        await orchestrator.initialize()
        try:
            config = _config("approval_agent", PermissionProfile.ASK_APPROVAL)
            mock = MockAdapter(config, response_delay=0, enable_file_ops=True)
            await orchestrator.register_agent(config, mock)
            task = await orchestrator.create_task("Test", "Desc", assigned_agents=["approval_agent"])
            
            # Trigger approval
            await orchestrator.handle_user_message(task.id, "@approval_agent Edit a file")
            pending = orchestrator.get_pending_approvals()
            assert len(pending) == 1
            approval_id = pending[0].id
            
            # Reject via orchestrator
            result = await orchestrator.approve(approval_id, approved=False)
            assert result is True
            
            # Agent should be IDLE
            reg = orchestrator.get_agent("approval_agent")
            assert reg is not None
            assert reg.status == AgentStatus.IDLE
            
            # Adapter should NOT have been invoked
            assert mock._message_count == 0, "Adapter should not be invoked after rejection"
            
            # Approval should be removed from pending
            pending_after = orchestrator.get_pending_approvals()
            assert len(pending_after) == 0
            
            # Task should be active again (not paused)
            resumed_task = await orchestrator.get_task(task.id)
            assert resumed_task is not None
            assert resumed_task.status == "active"
        finally:
            await orchestrator.shutdown()

    @pytest.mark.asyncio
    async def test_reject_via_api_endpoint(self, client):
        """Full API test: POST /api/approvals/{id}/reject clears approval."""
        # In demo mode, agents are coder and reviewer (both READ_ONLY by default)
        # Change coder to ASK_APPROVAL
        resp = client.post("/api/agents/coder/permission", json={"profile": "ask_approval"})
        assert resp.status_code == 200
        
        # Send message that triggers approval (requires write)
        resp = client.post("/api/message", json={"content": "@coder Edit a file"})
        assert resp.status_code == 200
        
        # Wait for background task to process and create approval
        import time
        time.sleep(0.5)
        
        # Check pending approvals
        resp = client.get("/api/approvals")
        assert resp.status_code == 200
        approvals = resp.json()["approvals"]
        assert len(approvals) == 1
        approval_id = approvals[0]["id"]
        
        # Reject via API
        resp = client.post(f"/api/approvals/{approval_id}/reject")
        assert resp.status_code == 200
        assert resp.json()["status"] == "rejected"
        
        # Check approval is removed
        resp = client.get("/api/approvals")
        assert resp.status_code == 200
        approvals = resp.json()["approvals"]
        assert len(approvals) == 0


# ============================================================
# Orchestrator TURBO Tests
# ============================================================

class TestTurboProfile:
    """Test TURBO profile behavior in Orchestrator."""

    @pytest.mark.asyncio
    async def test_turbo_creates_isolated_worktree(self, database, worktree_manager):
        orchestrator = Orchestrator(db=database, worktree_manager=worktree_manager, guardrail_engine=GuardrailEngine())
        await orchestrator.initialize()
        try:
            config = _config("turbo_agent", PermissionProfile.TURBO)
            await orchestrator.register_agent(config, MockAdapter(config, response_delay=0, enable_file_ops=True))
            reg = orchestrator.get_agent("turbo_agent")
            assert reg is not None
            assert reg.workdir is not None, "TURBO agent should have a worktree"
            assert "turbo_agent" in reg.workdir
            assert reg.config.permission_profile == PermissionProfile.TURBO
        finally:
            await orchestrator.shutdown()

    @pytest.mark.asyncio
    async def test_turbo_executes_without_approval(self, database, worktree_manager):
        """TURBO agents execute immediately without approval pause."""
        orchestrator = Orchestrator(db=database, worktree_manager=worktree_manager, guardrail_engine=GuardrailEngine())
        await orchestrator.initialize()
        try:
            config = _config("turbo_agent", PermissionProfile.TURBO)
            mock = MockAdapter(config, response_delay=0, enable_file_ops=True)
            await orchestrator.register_agent(config, mock)
            task = await orchestrator.create_task("Test", "Desc", assigned_agents=["turbo_agent"])
            
            # Send message - should execute without creating approval
            msg = await orchestrator.handle_user_message(task.id, "@turbo_agent Do anything")
            assert msg is not None
            
            # No pending approvals
            pending = orchestrator.get_pending_approvals()
            assert len(pending) == 0, "TURBO should not create approval requests"
        finally:
            await orchestrator.shutdown()


# ============================================================
# Hop-Limit Approval Resume Flow
# ============================================================

class TestHopLimitApprovalResume:
    """Test hop-limit approval resume flow."""

    @pytest.mark.asyncio
    async def test_hop_limit_approval_increases_max_hops_and_resumes(self, database, worktree_manager):
        """When task hits max_hops, approval approve increases max_hops and resumes."""
        orchestrator = Orchestrator(
            db=database,
            worktree_manager=worktree_manager,
            guardrail_engine=GuardrailEngine(default_max_hops=2)
        )
        await orchestrator.initialize()
        try:
            config = _config("hop_agent", PermissionProfile.READ_ONLY, max_hops=2)
            mock = MockAdapter(config, response_delay=0, enable_file_ops=False)
            await orchestrator.register_agent(config, mock)
            task = await orchestrator.create_task("Test", "Desc", assigned_agents=["hop_agent"], max_hops=2)
            
            # First message - hop 0 -> 1
            await orchestrator.handle_user_message(task.id, "@hop_agent First message")
            await asyncio.sleep(0.1)
            
            # Second message - hop 1 -> 2
            await orchestrator.handle_user_message(task.id, "@hop_agent Second message")
            await asyncio.sleep(0.1)
            
            # Third message - hop 2 -> 3 (hits limit, max_hops=2)
            await orchestrator.handle_user_message(task.id, "@hop_agent Third message")
            await asyncio.sleep(0.1)
            
            # Check hop limit approval was created
            pending = orchestrator.get_pending_approvals()
            hop_approval = next((a for a in pending if "hop_limit" in a.details.get("triggered_guardrails", [])), None)
            assert hop_approval is not None, "Hop limit approval should be created"
            
            # Task should be paused
            paused_task = await orchestrator.get_task(task.id)
            assert paused_task is not None
            assert paused_task.status == "paused"
            assert paused_task.max_hops == 2
            
            # Approve the hop limit
            result = await orchestrator.approve(hop_approval.id, approved=True)
            assert result is True
            
            # Give background task time to complete
            await asyncio.sleep(0.2)
            
            # Task should be active with increased max_hops
            resumed_task = await orchestrator.get_task(task.id)
            assert resumed_task is not None
            assert resumed_task.status == "active"
            assert resumed_task.max_hops == 6  # 2 + 4 (suggested_extra_hops)
            
            # Agent should be IDLE
            reg = orchestrator.get_agent("hop_agent")
            assert reg is not None
            assert reg.status == AgentStatus.IDLE
        finally:
            await orchestrator.shutdown()


# ============================================================
# Live Permission Switching Tests
# ============================================================

class TestLivePermissionSwitching:
    """Test set_agent_permission switches profiles correctly with worktree management."""

    @pytest.mark.asyncio
    async def test_switch_read_only_to_worktree_write(self, database, worktree_manager):
        orchestrator = Orchestrator(db=database, worktree_manager=worktree_manager, guardrail_engine=GuardrailEngine())
        await orchestrator.initialize()
        try:
            config = _config("switch_agent", PermissionProfile.READ_ONLY)
            await orchestrator.register_agent(config, MockAdapter(config, response_delay=0, enable_file_ops=False))
            reg = orchestrator.get_agent("switch_agent")
            assert reg.workdir is None
            
            # Switch to WORKTREE_WRITE
            updated = await orchestrator.set_agent_permission("switch_agent", PermissionProfile.WORKTREE_WRITE)
            assert updated.config.permission_profile == PermissionProfile.WORKTREE_WRITE
            assert updated.workdir is not None
            assert "switch_agent" in updated.workdir
            workdir = updated.workdir
        finally:
            await orchestrator.shutdown()

    @pytest.mark.asyncio
    async def test_switch_worktree_write_to_ask_approval_keeps_worktree(self, database, worktree_manager):
        orchestrator = Orchestrator(db=database, worktree_manager=worktree_manager, guardrail_engine=GuardrailEngine())
        await orchestrator.initialize()
        try:
            config = _config("switch_agent", PermissionProfile.WORKTREE_WRITE)
            await orchestrator.register_agent(config, MockAdapter(config, response_delay=0, enable_file_ops=True))
            reg = orchestrator.get_agent("switch_agent")
            assert reg.workdir is not None
            workdir = reg.workdir
            
            # Switch to ASK_APPROVAL - should KEEP worktree
            updated = await orchestrator.set_agent_permission("switch_agent", PermissionProfile.ASK_APPROVAL)
            assert updated.config.permission_profile == PermissionProfile.ASK_APPROVAL
            assert updated.workdir is not None
            assert updated.workdir == workdir, "ASK_APPROVAL should retain worktree"
        finally:
            await orchestrator.shutdown()

    @pytest.mark.asyncio
    async def test_switch_ask_approval_to_turbo_keeps_worktree(self, database, worktree_manager):
        orchestrator = Orchestrator(db=database, worktree_manager=worktree_manager, guardrail_engine=GuardrailEngine())
        await orchestrator.initialize()
        try:
            config = _config("switch_agent", PermissionProfile.ASK_APPROVAL)
            await orchestrator.register_agent(config, MockAdapter(config, response_delay=0, enable_file_ops=True))
            reg = orchestrator.get_agent("switch_agent")
            assert reg.workdir is not None
            workdir = reg.workdir
            
            # Switch to TURBO - should KEEP worktree
            updated = await orchestrator.set_agent_permission("switch_agent", PermissionProfile.TURBO)
            assert updated.config.permission_profile == PermissionProfile.TURBO
            assert updated.workdir is not None
            assert updated.workdir == workdir, "TURBO should retain worktree"
        finally:
            await orchestrator.shutdown()

    @pytest.mark.asyncio
    async def test_switch_turbo_to_read_only_cleans_worktree(self, database, worktree_manager):
        orchestrator = Orchestrator(db=database, worktree_manager=worktree_manager, guardrail_engine=GuardrailEngine())
        await orchestrator.initialize()
        try:
            config = _config("switch_agent", PermissionProfile.TURBO)
            await orchestrator.register_agent(config, MockAdapter(config, response_delay=0, enable_file_ops=True))
            reg = orchestrator.get_agent("switch_agent")
            assert reg.workdir is not None
            
            # Switch to READ_ONLY - should CLEAN UP worktree
            updated = await orchestrator.set_agent_permission("switch_agent", PermissionProfile.READ_ONLY)
            assert updated.config.permission_profile == PermissionProfile.READ_ONLY
            assert updated.workdir is None, "READ_ONLY should clean up worktree"
        finally:
            await orchestrator.shutdown()

    @pytest.mark.asyncio
    async def test_full_cycle_read_write_ask_turbo_read(self, database, worktree_manager):
        """Full cycle: READ_ONLY -> WORKTREE_WRITE -> ASK_APPROVAL -> TURBO -> READ_ONLY."""
        orchestrator = Orchestrator(db=database, worktree_manager=worktree_manager, guardrail_engine=GuardrailEngine())
        await orchestrator.initialize()
        try:
            config = _config("cycle_agent", PermissionProfile.READ_ONLY)
            await orchestrator.register_agent(config, MockAdapter(config, response_delay=0, enable_file_ops=False))
            reg = orchestrator.get_agent("cycle_agent")
            assert reg.workdir is None
            
            # READ_ONLY -> WORKTREE_WRITE
            reg = await orchestrator.set_agent_permission("cycle_agent", PermissionProfile.WORKTREE_WRITE)
            assert reg.config.permission_profile == PermissionProfile.WORKTREE_WRITE
            assert reg.workdir is not None
            wd1 = reg.workdir
            
            # WORKTREE_WRITE -> ASK_APPROVAL
            reg = await orchestrator.set_agent_permission("cycle_agent", PermissionProfile.ASK_APPROVAL)
            assert reg.config.permission_profile == PermissionProfile.ASK_APPROVAL
            assert reg.workdir == wd1
            
            # ASK_APPROVAL -> TURBO
            reg = await orchestrator.set_agent_permission("cycle_agent", PermissionProfile.TURBO)
            assert reg.config.permission_profile == PermissionProfile.TURBO
            assert reg.workdir == wd1
            
            # TURBO -> READ_ONLY
            reg = await orchestrator.set_agent_permission("cycle_agent", PermissionProfile.READ_ONLY)
            assert reg.config.permission_profile == PermissionProfile.READ_ONLY
            assert reg.workdir is None
        finally:
            await orchestrator.shutdown()


# ============================================================
# Shutdown/Kill Cleanup Tests
# ============================================================

class TestShutdownKillCleanup:
    """Test shutdown and kill_all clean up background tasks and approval context."""

    @pytest.mark.asyncio
    async def test_shutdown_cancels_background_tasks(self, database, worktree_manager):
        orchestrator = Orchestrator(db=database, worktree_manager=worktree_manager, guardrail_engine=GuardrailEngine())
        await orchestrator.initialize()
        try:
            config = _config("shutdown_agent", PermissionProfile.ASK_APPROVAL)
            mock = MockAdapter(config, response_delay=0.5, enable_file_ops=True)  # Slow mock
            await orchestrator.register_agent(config, mock)
            task = await orchestrator.create_task("Test", "Desc", assigned_agents=["shutdown_agent"])
            
            # Trigger approval
            await orchestrator.handle_user_message(task.id, "@shutdown_agent Edit")
            pending = orchestrator.get_pending_approvals()
            assert len(pending) == 1
            approval_id = pending[0].id
            
            # Approve - this creates a background task
            await orchestrator.approve(approval_id, approved=True)
            assert len(orchestrator._background_tasks) == 1
            
            # Shutdown should cancel background task
            await orchestrator.shutdown()
            assert len(orchestrator._background_tasks) == 0
            assert len(orchestrator._pending_approval_context) == 0
        finally:
            # Already shutdown
            pass

    @pytest.mark.asyncio
    async def test_kill_all_cancels_background_tasks(self, database, worktree_manager):
        orchestrator = Orchestrator(db=database, worktree_manager=worktree_manager, guardrail_engine=GuardrailEngine())
        await orchestrator.initialize()
        try:
            config = _config("kill_agent", PermissionProfile.ASK_APPROVAL)
            mock = MockAdapter(config, response_delay=0.5, enable_file_ops=True)
            await orchestrator.register_agent(config, mock)
            task = await orchestrator.create_task("Test", "Desc", assigned_agents=["kill_agent"])
            
            # Trigger approval
            await orchestrator.handle_user_message(task.id, "@kill_agent Edit")
            pending = orchestrator.get_pending_approvals()
            assert len(pending) == 1
            approval_id = pending[0].id
            
            # Approve - creates background task
            await orchestrator.approve(approval_id, approved=True)
            assert len(orchestrator._background_tasks) == 1
            
            # Kill all should cancel background task
            await orchestrator.kill_all()
            assert len(orchestrator._background_tasks) == 0
            assert len(orchestrator._pending_approval_context) == 0
        finally:
            pass


# ============================================================
# FastAPI Integration Tests
# ============================================================

class TestPermissionEndpoints:
    """Test FastAPI permission-related endpoints."""

    def test_set_agent_permission_endpoint(self, temp_repo: Path):
        app = create_app(repo_path=temp_repo, demo=False)
        with TestClient(app) as client:
            # Test all 4 profiles
            for profile in ["read_only", "worktree_write", "ask_approval", "turbo"]:
                resp = client.post("/api/agents/antigravity/permission", json={"profile": profile})
                assert resp.status_code == 200, f"Failed for {profile}: {resp.text}"
                data = resp.json()
                assert data["status"] == "updated"
                assert data["profile"] == profile

    def test_global_permission_all_endpoint(self, temp_repo: Path):
        app = create_app(repo_path=temp_repo, demo=False)
        with TestClient(app) as client:
            resp = client.post("/api/agents/permission-all", json={"profile": "worktree_write"})
            assert resp.status_code == 200
            data = resp.json()
            assert data["status"] == "updated"
            assert data["profile"] == "worktree_write"
            assert len(data["agents"]) >= 1

    def test_approval_list_endpoint(self, temp_repo: Path):
        app = create_app(repo_path=temp_repo, demo=False)
        with TestClient(app) as client:
            resp = client.get("/api/approvals")
            assert resp.status_code == 200
            data = resp.json()
            assert "approvals" in data
            assert isinstance(data["approvals"], list)

    def test_approval_approve_nonexistent_404(self, temp_repo: Path):
        app = create_app(repo_path=temp_repo, demo=False)
        with TestClient(app) as client:
            resp = client.post("/api/approvals/nonexistent/approve")
            assert resp.status_code == 404

    def test_approval_reject_nonexistent_404(self, temp_repo: Path):
        app = create_app(repo_path=temp_repo, demo=False)
        with TestClient(app) as client:
            resp = client.post("/api/approvals/nonexistent/reject")
            assert resp.status_code == 404


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
