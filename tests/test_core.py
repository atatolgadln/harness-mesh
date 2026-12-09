from __future__ import annotations

import subprocess
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio

from harness_mesh.core.adapters.mock import MockAdapter
from harness_mesh.core.db import Database
from harness_mesh.core.guardrails import GuardrailEngine
from harness_mesh.core.models import (
    AgentConfig,
    AgentStatus,
    Message,
    PermissionProfile,
    TaskCard,
)
from harness_mesh.core.orchestrator import Orchestrator
from harness_mesh.core.worktree import WorktreeError, WorktreeManager


@pytest_asyncio.fixture
async def database(tmp_path: Path) -> AsyncIterator[Database]:
    db = Database(tmp_path / "harness.db")
    await db.init()
    try:
        yield db
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_unread_inbox_filters_recipients_senders_and_read_messages(
    database: Database,
) -> None:
    task = await database.create_task(
        TaskCard(title="Inbox", description="Check message filtering")
    )
    other_task = await database.create_task(
        TaskCard(title="Other", description="Do not include these messages")
    )
    direct = Message(
        task_id=task.id,
        sender="agent_b",
        recipients=["agent_a"],
        content="Direct message",
    )
    broadcast = Message(
        task_id=task.id,
        sender="agent_b",
        recipients=["all"],
        content="Broadcast",
    )
    already_read = Message(
        task_id=task.id,
        sender="agent_b",
        recipients=["agent_a"],
        content="Already read",
        read_by={"agent_a"},
    )
    self_message = Message(
        task_id=task.id,
        sender="agent_a",
        recipients=["agent_a"],
        content="Do not return the caller's own message",
    )
    unrelated = Message(
        task_id=task.id,
        sender="agent_b",
        recipients=["agent_c"],
        content="For another agent",
    )
    wrong_task = Message(
        task_id=other_task.id,
        sender="agent_b",
        recipients=["agent_a"],
        content="For another task",
    )
    for message in (direct, broadcast, already_read, self_message, unrelated, wrong_task):
        await database.add_message(message)

    inbox = await database.get_unread_messages("agent_a", task.id)

    assert {message.id for message in inbox} == {direct.id, broadcast.id}
    assert await database.mark_read([direct.id, broadcast.id], "agent_a") == 2
    assert await database.get_unread_messages("agent_a", task.id) == []
    assert await database.mark_read([direct.id, broadcast.id], "agent_a") == 0


@pytest.mark.asyncio
async def test_guardrail_engine_enforces_hop_limit() -> None:
    engine = GuardrailEngine()
    agent = AgentConfig(id="agent_a", name="A", role="reviewer", max_hops=3)

    allowed = engine.check_hop_limit(
        TaskCard(title="Task", description="Details", hop_count=2), agent
    )
    blocked = engine.check_hop_limit(
        TaskCard(title="Task", description="Details", hop_count=3), agent
    )

    assert allowed.allowed
    assert not blocked.allowed
    assert blocked.requires_user_decision
    assert blocked.suggested_extra_hops == 4
    assert blocked.triggered_guardrails == ["hop_limit"]


@pytest.mark.asyncio
async def test_guardrail_engine_detects_alternating_ping_pong() -> None:
    engine = GuardrailEngine(ping_pong_threshold=2)
    messages = [
        Message(task_id="task", sender=sender, recipients=[recipient], content="Update")
        for sender, recipient in (
            ("agent_a", "agent_b"),
            ("agent_b", "agent_a"),
            ("agent_a", "agent_b"),
            ("agent_b", "agent_a"),
        )
    ]

    result = engine.check_ping_pong(messages, "agent_a")

    assert not result.allowed
    assert result.requires_user_decision
    assert result.triggered_guardrails == ["ping_pong"]
    assert "agent_a and agent_b" in result.reason


@pytest.mark.asyncio
async def test_guardrail_engine_filters_pleasantries_but_accepts_substantive_content() -> None:
    engine = GuardrailEngine()

    filtered = engine.check_empty_or_pleasantry("  Thanks.  ")
    substantive = engine.check_empty_or_pleasantry("Thanks, I will update the tests.")

    assert not filtered.allowed
    assert filtered.triggered_guardrails == ["pleasantry_filter"]
    assert substantive.allowed


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


@pytest.mark.asyncio
async def test_worktree_lifecycle_with_edit_diff_merge_and_remove(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.name", "Harness Test")
    _git(repo, "config", "user.email", "harness-test@example.invalid")
    (repo / "README.md").write_text("initial\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "Initial commit")

    manager = WorktreeManager(repo, tmp_path / "worktrees")
    worktree = await manager.ensure_worktree("agent_a")

    assert worktree.exists()
    assert await manager.ensure_worktree("agent_a") == worktree
    (worktree / "README.md").write_text("updated by agent\n", encoding="utf-8")

    diff = await manager.get_diff("agent_a")

    assert "-initial" in diff
    assert "+updated by agent" in diff
    _git(worktree, "add", "README.md")
    _git(worktree, "commit", "-m", "Update README")
    await manager.merge_worktree("agent_a")
    assert (repo / "README.md").read_text(encoding="utf-8") == "updated by agent\n"

    await manager.remove_worktree("agent_a")

    assert not worktree.exists()
    with pytest.raises(WorktreeError, match="Worktree not found"):
        await manager.get_diff("agent_a")


@pytest.mark.asyncio
async def test_orchestrator_pauses_at_max_hops_and_resumes_after_mock_ping_pong(
    database: Database,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.name", "Harness Test")
    _git(repo, "config", "user.email", "harness-test@example.invalid")
    (repo / "README.md").write_text("initial\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "Initial commit")

    def alternate_mentions(adapter: MockAdapter, _prompt: str) -> list[str]:
        return ["agent_b" if adapter.config.id == "agent_a" else "agent_a"]

    monkeypatch.setattr(MockAdapter, "_parse_mentions", alternate_mentions)
    orchestrator = Orchestrator(
        db=database,
        worktree_manager=WorktreeManager(repo, tmp_path / "worktrees"),
        guardrail_engine=GuardrailEngine(ping_pong_threshold=2),
    )
    configs = [
        AgentConfig(
            id=agent_id,
            name=agent_id,
            role="reviewer",
            permission_profile=PermissionProfile.READ_ONLY,
            max_hops=4,
        )
        for agent_id in ("agent_a", "agent_b")
    ]

    for config in configs:
        await orchestrator.register_agent(
            config,
            MockAdapter(
                config,
                response_delay=0,
                token_chunk_size=100,
                enable_file_ops=False,
                mention_probability=1,
            ),
        )

    try:
        task = await orchestrator.create_task(
            title="Review",
            description="Pass the review between two agents",
            assigned_agents=["agent_a", "agent_b"],
            max_hops=4,
        )
        await orchestrator.handle_user_message(task.id, "@agent_a Begin the review.")

        assert any(
            approval.details["triggered_guardrails"] == ["ping_pong"]
            for approval in orchestrator.get_pending_approvals()
        )
        after_ping_pong = await orchestrator.get_task(task.id)
        assert after_ping_pong is not None
        assert after_ping_pong.hop_count == 4
        assert after_ping_pong.status == "paused"
        assert after_ping_pong.paused_reason is not None
        assert "Ping-pong detected" in after_ping_pong.paused_reason

        resumed_from_ping_pong = await orchestrator.resume_task(task.id, extra_hops=0)
        assert resumed_from_ping_pong is not None
        assert resumed_from_ping_pong.status == "active"

        await orchestrator.handle_user_message(task.id, "@agent_a Continue the review.")
        hop_approval = next(
            approval
            for approval in orchestrator.get_pending_approvals()
            if approval.details["triggered_guardrails"] == ["hop_limit"]
        )
        paused = await orchestrator.get_task(task.id)

        assert paused is not None
        assert paused.status == "paused"
        assert paused.paused_reason == hop_approval.details["reason"]
        agent_a = orchestrator.get_agent("agent_a")
        assert agent_a is not None
        assert agent_a.status == AgentStatus.WAITING_APPROVAL

        resumed = await orchestrator.resume_task(task.id, extra_hops=2)

        assert resumed is not None
        assert resumed.status == "active"
        assert resumed.paused_reason is None
        assert resumed.max_hops == 6
        assert all(
            registration is not None
            and registration.status == AgentStatus.WORKING
            for agent_id in ("agent_a", "agent_b")
            for registration in (orchestrator.get_agent(agent_id),)
        )
    finally:
        await orchestrator.shutdown()
