from __future__ import annotations

import asyncio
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
    AgentEvent,
    AgentStatus,
    EventType,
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


@pytest.mark.asyncio
async def test_leading_mention_routing_only_wakes_first_agent(
    database: Database,
    tmp_path: Path,
) -> None:
    """Test that only leading @mentions are routed, not all @mentions in content."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.name", "Harness Test")
    _git(repo, "config", "user.email", "harness-test@example.invalid")
    (repo / "README.md").write_text("initial\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "Initial commit")

    orchestrator = Orchestrator(
        db=database,
        worktree_manager=WorktreeManager(repo, tmp_path / "worktrees"),
        guardrail_engine=GuardrailEngine(),
    )
    configs = [
        AgentConfig(
            id=agent_id,
            name=agent_id,
            role="reviewer",
            permission_profile=PermissionProfile.READ_ONLY,
        )
        for agent_id in ("antigravity", "opencode", "copilot")
    ]

    for config in configs:
        await orchestrator.register_agent(config, MockAdapter(config, response_delay=0, enable_file_ops=False))

    try:
        task = await orchestrator.create_task(
            title="Routing Test",
            description="Test leading mention routing",
            assigned_agents=["antigravity", "opencode", "copilot"],
            max_hops=6,
        )

        # Test 1: Message with leading @antigravity and later @opencode @copilot
        # Should only route to antigravity (leading mentions only)
        msg = await orchestrator.handle_user_message(
            task.id, "@antigravity review plan and give tasks to @opencode and @copilot"
        )
        assert msg.recipients == ["antigravity"], f"Expected ['antigravity'], got {msg.recipients}"

        # Test 2: Message without leading mentions should fall back to all mentions
        msg = await orchestrator.handle_user_message(
            task.id, "Please @opencode and @copilot review this"
        )
        assert set(msg.recipients) == {"opencode", "copilot"}, f"Expected opencode and copilot, got {msg.recipients}"

        # Test 3: Message with no mentions should use assigned_agents
        msg = await orchestrator.handle_user_message(
            task.id, "General message to all assigned"
        )
        assert set(msg.recipients) == {"antigravity", "opencode", "copilot"}, f"Expected all three, got {msg.recipients}"

        # Test 4: Multiple leading mentions
        msg = await orchestrator.handle_user_message(
            task.id, "@antigravity @opencode please work together"
        )
        assert msg.recipients == ["antigravity", "opencode"], f"Expected ['antigravity', 'opencode'], got {msg.recipients}"

        # Test 5: Leading mention followed by text then another mention
        msg = await orchestrator.handle_user_message(
            task.id, "@copilot do this and then @antigravity review"
        )
        assert msg.recipients == ["copilot"], f"Expected ['copilot'], got {msg.recipients}"

    finally:
        await orchestrator.shutdown()


@pytest.mark.asyncio
async def test_streamed_token_auto_handoff_respects_max_hops(
    database: Database,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test that auto-handoff from streamed tokens respects max_hops limit."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.name", "Harness Test")
    _git(repo, "config", "user.email", "harness-test@example.invalid")
    (repo / "README.md").write_text("initial\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "Initial commit")

    orchestrator = Orchestrator(
        db=database,
        worktree_manager=WorktreeManager(repo, tmp_path / "worktrees"),
        guardrail_engine=GuardrailEngine(),
    )
    configs = [
        AgentConfig(
            id=agent_id,
            name=agent_id,
            role="reviewer",
            permission_profile=PermissionProfile.READ_ONLY,
        )
        for agent_id in ("agent_a", "agent_b", "agent_c")
    ]

    for config in configs:
        await orchestrator.register_agent(
            config,
            MockAdapter(config, response_delay=0, enable_file_ops=False),
        )

    try:
        # Create task with max_hops=2 to limit handoffs
        task = await orchestrator.create_task(
            title="Handoff Test",
            description="Test auto-handoff respects max_hops",
            assigned_agents=["agent_a", "agent_b", "agent_c"],
            max_hops=2,
        )

        # First, let's test _extract_peer_mentions directly
        peers = orchestrator._extract_peer_mentions("Hello @agent_b and @agent_c, please help!", "agent_a")
        assert peers == ["agent_b", "agent_c"], f"Expected ['agent_b', 'agent_c'], got {peers}"

        # Test deduplication
        peers = orchestrator._extract_peer_mentions("@agent_b @agent_b @agent_c", "agent_a")
        assert peers == ["agent_b", "agent_c"], f"Expected ['agent_b', 'agent_c'], got {peers}"

        # Test self-exclusion
        peers = orchestrator._extract_peer_mentions("@agent_a @agent_b", "agent_a")
        assert peers == ["agent_b"], f"Expected ['agent_b'], got {peers}"

        # Test unknown agent exclusion
        peers = orchestrator._extract_peer_mentions("@unknown @agent_b", "agent_a")
        assert peers == ["agent_b"], f"Expected ['agent_b'], got {peers}"

        # Now test auto-handoff through the full flow
        # Set hop_count to 1 (one less than max_hops=2), so one handoff is allowed
        task.hop_count = 1
        await database.update_task(task)

        # Create a mock adapter for agent_a that streams tokens with @agent_b mention
        class HandoffMockAdapter(MockAdapter):
            async def send(self, prompt: str, session_id: str):
                # Stream tokens that include a mention of agent_b
                for token in ["I'll ask @agent_b for help", " done"]:
                    yield AgentEvent(
                        type=EventType.TOKEN,
                        agent_id=self.config.id,
                        task_id="",
                        payload={"token": token},
                    )
                # No explicit MESSAGE_POSTED - should trigger auto-handoff

        orchestrator._agents["agent_a"].adapter = HandoffMockAdapter(configs[0], response_delay=0, enable_file_ops=False)

        # Wake agent_a - should auto-handoff to agent_b since hop_count=1 < max_hops=2
        trigger_msg = Message(
            task_id=task.id,
            sender="user",
            recipients=["agent_a"],
            content="Start",
            hop_count=task.hop_count,
        )
        await orchestrator._wake_agent("agent_a", task, trigger_msg)

        # Check that agent_b was woken (auto-handoff occurred)
        refreshed_task = await database.get_task(task.id)
        assert refreshed_task is not None
        # hop_count should have incremented to 2
        assert refreshed_task.hop_count == 2, f"Expected hop_count=2, got {refreshed_task.hop_count}"

        # Now try another handoff - should NOT happen because hop_count == max_hops
        task.hop_count = 2
        await database.update_task(task)

        # Create a mock adapter for agent_b that mentions @agent_c
        class HandoffMockAdapterB(MockAdapter):
            async def send(self, prompt: str, session_id: str):
                for token in ["I'll ask @agent_c for help", " done"]:
                    yield AgentEvent(
                        type=EventType.TOKEN,
                        agent_id=self.config.id,
                        task_id="",
                        payload={"token": token},
                    )

        orchestrator._agents["agent_b"].adapter = HandoffMockAdapterB(configs[1], response_delay=0, enable_file_ops=False)

        trigger_msg2 = Message(
            task_id=task.id,
            sender="agent_a",
            recipients=["agent_b"],
            content="Handoff from a",
            hop_count=task.hop_count,
        )
        await orchestrator._wake_agent("agent_b", task, trigger_msg2)

        # hop_count should increment to 3 but NO auto-handoff to agent_c because max_hops=2
        refreshed_task2 = await database.get_task(task.id)
        assert refreshed_task2 is not None
        assert refreshed_task2.hop_count == 3, f"Expected hop_count=3, got {refreshed_task2.hop_count}"

        # Verify no message was created for agent_c (no handoff beyond max_hops)
        messages = await database.list_messages(task.id)
        # Check that there's no handoff message from agent_b to agent_c
        handoff_to_c = [m for m in messages if m.sender == "agent_b" and m.recipients == ["agent_c"]]
        assert len(handoff_to_c) == 0, "Should not auto-handoff beyond max_hops"

    finally:
        await orchestrator.shutdown()


@pytest.mark.asyncio
async def test_set_agent_permission_updates_profile_and_worktree(
    database: Database,
    tmp_path: Path,
) -> None:
    """Test set_agent_permission updates profile, manages worktree, and restarts adapter."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.name", "Harness Test")
    _git(repo, "config", "user.email", "harness-test@example.invalid")
    (repo / "README.md").write_text("initial\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "Initial commit")

    orchestrator = Orchestrator(
        db=database,
        worktree_manager=WorktreeManager(repo, tmp_path / "worktrees"),
        guardrail_engine=GuardrailEngine(),
    )
    config = AgentConfig(
        id="test_agent",
        name="Test Agent",
        role="reviewer",
        permission_profile=PermissionProfile.READ_ONLY,
    )
    await orchestrator.register_agent(config, MockAdapter(config, response_delay=0, enable_file_ops=False))

    try:
        reg = orchestrator.get_agent("test_agent")
        assert reg is not None
        assert reg.config.permission_profile == PermissionProfile.READ_ONLY
        assert reg.workdir is None  # READ_ONLY doesn't create worktree

        # Change to WRITE - should create worktree
        updated_reg = await orchestrator.set_agent_permission("test_agent", PermissionProfile.WORKTREE_WRITE)
        assert updated_reg.config.permission_profile == PermissionProfile.WORKTREE_WRITE
        assert updated_reg.workdir is not None
        assert "test_agent" in updated_reg.workdir
        workdir_path = updated_reg.workdir

        # Change to ASK_APPROVAL - should KEEP worktree (ASK_APPROVAL allows writing with approval)
        updated_reg = await orchestrator.set_agent_permission("test_agent", PermissionProfile.ASK_APPROVAL)
        assert updated_reg.config.permission_profile == PermissionProfile.ASK_APPROVAL
        assert updated_reg.workdir is not None  # Worktree retained for ASK_APPROVAL
        assert updated_reg.workdir == workdir_path

        # Change back to READ_ONLY - should clean up worktree
        updated_reg = await orchestrator.set_agent_permission("test_agent", PermissionProfile.READ_ONLY)
        assert updated_reg.config.permission_profile == PermissionProfile.READ_ONLY
        assert updated_reg.workdir is None  # Worktree cleaned up

        # Test error for non-existent agent
        with pytest.raises(ValueError, match="Agent nonexistent not found"):
            await orchestrator.set_agent_permission("nonexistent", PermissionProfile.READ_ONLY)

    finally:
        await orchestrator.shutdown()


@pytest.mark.asyncio
async def test_shutdown_during_inflight_agent_turn_does_not_raise(
    database: Database,
    tmp_path: Path,
) -> None:
    """Calling shutdown() while an agent turn is in-flight must not raise AttributeError on _db."""
    entered_send = asyncio.Event()
    release_send = asyncio.Event()

    class SlowAdapter(MockAdapter):
        async def send(
            self, prompt: str, session_id: str | None = None
        ) -> AsyncIterator[AgentEvent]:
            entered_send.set()
            await release_send.wait()
            yield AgentEvent(
                type=EventType.TOKEN,
                agent_id=self.config.id,
                task_id="",
                payload={"token": "late response @peer"},
            )

    orchestrator = Orchestrator(db=database, worktree_manager=None)
    cfg = AgentConfig(
        id="slow_agent",
        name="Slow Agent",
        role="coder",
        permission_profile=PermissionProfile.READ_ONLY,
    )
    await orchestrator.register_agent(cfg, SlowAdapter(cfg, response_delay=0, enable_file_ops=False))
    task = await orchestrator.create_task(
        title="Shutdown Race Test",
        description="Verify shutdown during in-flight turn",
        assigned_agents=["slow_agent"],
    )

    turn_task = asyncio.create_task(
        orchestrator.handle_user_message(task.id, "@slow_agent start work")
    )
    await asyncio.wait_for(entered_send.wait(), timeout=2.0)

    # Shutdown while adapter.send() is still awaiting
    await orchestrator.shutdown()
    release_send.set()

    # Must finish cleanly without AttributeError: 'NoneType' object has no attribute 'update_task'
    await asyncio.wait_for(turn_task, timeout=2.0)

    # pause_task and resume_task must also return None cleanly when _db is None
    assert await orchestrator.pause_task(task.id, "after shutdown") is None
    assert await orchestrator.resume_task(task.id, extra_hops=2) is None
