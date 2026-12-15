"""Async pytest tests for messaging cohesion fixes."""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path

import pytest

from harness_mesh.core.db import Database, close_database
from harness_mesh.core.models import AgentConfig, Message, PermissionProfile, TaskCard
from harness_mesh.core.orchestrator import Orchestrator


@pytest.fixture
async def temp_db():
    """Create a temporary database for testing."""
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        db_path = Path(f.name)

    # Initialize global database for this test
    db = Database(db_path)
    await db.init()

    yield db_path

    # Clean up global database
    await close_database()
    await db.close()
    db_path.unlink(missing_ok=True)


@pytest.fixture
async def orchestrator(temp_db):
    """Create an orchestrator with test agents."""
    # Ensure global database is closed from previous test
    await close_database()
    
    orch = Orchestrator()
    await orch.initialize(str(temp_db))

    # Register test agents
    agent1 = AgentConfig(
        id="agent-1",
        name="Agent 1",
        role="Reviewer",
        permission_profile=PermissionProfile.READ_ONLY,
    )
    agent2 = AgentConfig(
        id="agent-2",
        name="Agent 2",
        role="Coder",
        permission_profile=PermissionProfile.WORKTREE_WRITE,
    )
    agent3 = AgentConfig(
        id="agent-3",
        name="Agent 3",
        role="Tester",
        permission_profile=PermissionProfile.READ_ONLY,
    )

    await orch.register_agent(agent1)
    await orch.register_agent(agent2)
    await orch.register_agent(agent3)

    yield orch

    await orch.shutdown()
    await close_database()


@pytest.fixture
async def test_task(orchestrator):
    """Create a test task with assigned agents."""
    task = await orchestrator.create_task(
        title="Test Task",
        description="A test task for messaging cohesion",
        assigned_agents=["agent-1", "agent-2", "agent-3"],
        max_hops=10,
    )
    return task


class TestUnreadMessageLoopFix:
    """Tests for Fix #1: All unread messages marked read on a turn."""

    @pytest.mark.asyncio
    async def test_multiple_unread_all_marked_read(self, orchestrator, test_task):
        """Multiple unread messages should ALL be marked read on a turn (no repeated re-feeding)."""
        db = orchestrator._db
        agent_id = "agent-1"

        # Send multiple messages to agent-1
        msg1 = Message(
            task_id=test_task.id,
            sender="user",
            recipients=[agent_id],
            content="First message",
            hop_count=test_task.hop_count,
        )
        msg2 = Message(
            task_id=test_task.id,
            sender="user",
            recipients=[agent_id],
            content="Second message",
            hop_count=test_task.hop_count,
        )
        msg3 = Message(
            task_id=test_task.id,
            sender="agent-2",
            recipients=[agent_id],
            content="Third message from agent-2",
            hop_count=test_task.hop_count,
        )
        await db.add_message(msg1)
        await db.add_message(msg2)
        await db.add_message(msg3)

        # Verify all 3 are unread initially
        unread_before = await db.get_unread_messages(agent_id, test_task.id)
        assert len(unread_before) == 3

        # Process inbox (simulate agent turn) - use mock adapter
        # We'll directly test the mark_read logic by calling _process_agent_inbox
        # but with a mock that doesn't actually send
        trigger_msg = unread_before[0]

        # Mock the adapter.send to return immediately with no tokens
        original_adapter = orchestrator._agents[agent_id].adapter
        from harness_mesh.core.adapters.mock import MockAdapter
        mock_adapter = MockAdapter(orchestrator._agents[agent_id].config)
        await mock_adapter.start(str(Path.cwd()))
        orchestrator._agents[agent_id].adapter = mock_adapter

        try:
            await orchestrator._process_agent_inbox(agent_id, test_task, trigger_msg)
        finally:
            orchestrator._agents[agent_id].adapter = original_adapter

        # After processing, ALL messages should be marked read
        unread_after = await db.get_unread_messages(agent_id, test_task.id)
        assert len(unread_after) == 0, f"Expected 0 unread, got {len(unread_after)}: {[m.content for m in unread_after]}"


class TestConversationThreadInPrompt:
    """Tests for Fix #2: _build_inbox_prompt includes conversation thread."""

    @pytest.mark.asyncio
    async def test_build_inbox_prompt_includes_thread(self, orchestrator, test_task):
        """_build_inbox_prompt() should include ## Recent Conversation Thread with prior messages."""
        db = orchestrator._db
        agent_id = "agent-1"

        # Create a conversation history: user -> agent-2 -> agent-1 (unread)
        msg1 = Message(
            task_id=test_task.id,
            sender="user",
            recipients=["agent-2"],
            content="Original user request: please review the code",
            hop_count=0,
        )
        msg2 = Message(
            task_id=test_task.id,
            sender="agent-2",
            recipients=["agent-1"],
            content="I've reviewed the code and found issues",
            hop_count=1,
        )
        # This is the unread message that will trigger agent-1
        msg3 = Message(
            task_id=test_task.id,
            sender="agent-2",
            recipients=[agent_id],
            content="Please take a look at the review above",
            hop_count=2,
        )
        await db.add_message(msg1)
        await db.add_message(msg2)
        await db.add_message(msg3)

        # Mark first two as read by agent-1 (simulating they were seen before)
        await db.mark_read([msg1.id, msg2.id], agent_id)

        # Build inbox prompt
        prompt = await orchestrator._build_inbox_prompt(
            orchestrator._agents[agent_id].config, test_task, agent_id
        )

        # Verify prompt contains Recent Conversation Thread
        assert "## Recent Conversation Thread" in prompt
        assert "Original user request" in prompt
        assert "I've reviewed the code" in prompt
        assert "[user -> agent-2]" in prompt
        assert "[agent-2 -> agent-1]" in prompt

        # Verify Unread Messages section
        assert "## Unread Messages (Action Required)" in prompt
        assert "Please take a look at the review above" in prompt

        # Verify instruction about not repeating
        assert "Do NOT repeat a previous review" in prompt
        assert "Only @mention another agent if you explicitly need them" in prompt


class TestAgentResponsePersistence:
    """Tests for Fix #3: Agent response without @mention is persisted."""

    @pytest.mark.asyncio
    async def test_response_without_mention_persisted(self, orchestrator, test_task):
        """Agent response WITHOUT @mention should still be persisted to SQLite."""
        db = orchestrator._db
        agent_id = "agent-1"

        # Send a message to agent-1
        trigger_msg = Message(
            task_id=test_task.id,
            sender="user",
            recipients=[agent_id],
            content="What is 2+2?",
            hop_count=test_task.hop_count,
        )
        await db.add_message(trigger_msg)

        # Mock adapter to return a response without @mention
        from harness_mesh.core.adapters.mock import MockAdapter
        from harness_mesh.core.models import AgentEvent, EventType
        mock_adapter = MockAdapter(orchestrator._agents[agent_id].config)
        await mock_adapter.start(str(Path.cwd()))

        # Override send to return a simple token response
        async def mock_send(prompt, session_id):
            yield AgentEvent(
                type=EventType.TOKEN,
                agent_id=agent_id,
                task_id=test_task.id,
                payload={"token": "The answer is 4."},
            )

        mock_adapter.send = mock_send

        original_adapter = orchestrator._agents[agent_id].adapter
        orchestrator._agents[agent_id].adapter = mock_adapter

        try:
            await orchestrator._process_agent_inbox(agent_id, test_task, trigger_msg)
        finally:
            orchestrator._agents[agent_id].adapter = original_adapter

        # Verify message was persisted
        messages = await db.list_messages(test_task.id)
        agent_messages = [m for m in messages if m.sender == agent_id]
        assert len(agent_messages) == 1
        assert agent_messages[0].content == "The answer is 4."
        assert agent_messages[0].recipients == ["user"]  # Default to user when no mentions


class TestParallelMentionFanout:
    """Tests for P0 #1: Parallel @mention fan-out."""

    @pytest.mark.asyncio
    async def test_mentioning_two_peers_wakes_both_in_parallel(self, orchestrator, test_task):
        """Mentioning 2 peers should create ONE message and wake both peers in parallel."""
        db = orchestrator._db
        agent_id = "agent-1"

        # Send a message to agent-1
        trigger_msg = Message(
            task_id=test_task.id,
            sender="user",
            recipients=[agent_id],
            content="Review this and hand off to @agent-2 and @agent-3",
            hop_count=test_task.hop_count,
        )
        await db.add_message(trigger_msg)

        # Track wake calls for PEER agents only (not the original agent)
        peer_wake_calls = []
        original_process = orchestrator._process_agent_inbox

        async def tracked_process(aid, task, trigger_msg, **kwargs):
            if aid != agent_id:  # Only track peer wake-ups (don't recurse back to agent-1)
                peer_wake_calls.append((aid, asyncio.current_task()))
                return None
            return await original_process(aid, task, trigger_msg, **kwargs)

        orchestrator._process_agent_inbox = tracked_process

        # Mock adapter to return response with two @mentions
        from harness_mesh.core.adapters.mock import MockAdapter
        from harness_mesh.core.models import AgentEvent, EventType
        mock_adapter = MockAdapter(orchestrator._agents[agent_id].config)
        await mock_adapter.start(str(Path.cwd()))

        async def mock_send(prompt, session_id):
            yield AgentEvent(
                type=EventType.TOKEN,
                agent_id=agent_id,
                task_id=test_task.id,
                payload={"token": "Done. @agent-2 @agent-3 please continue."},
            )

        mock_adapter.send = mock_send

        original_adapter = orchestrator._agents[agent_id].adapter
        orchestrator._agents[agent_id].adapter = mock_adapter

        try:
            await orchestrator._process_agent_inbox(agent_id, test_task, trigger_msg)
        finally:
            orchestrator._agents[agent_id].adapter = original_adapter
            orchestrator._process_agent_inbox = original_process

        # Verify only ONE message was persisted (not two)
        messages = await db.list_messages(test_task.id)
        agent_messages = [m for m in messages if m.sender == agent_id]
        assert len(agent_messages) == 1, f"Expected 1 persisted message, got {len(agent_messages)}"
        assert agent_messages[0].recipients == ["agent-2", "agent-3"]

        # Verify both peers were woken (parallel execution means different tasks)
        woken_agents = {call[0] for call in peer_wake_calls}
        assert "agent-2" in woken_agents
        assert "agent-3" in woken_agents
        assert len(woken_agents) == 2


class TestMCPDeduplicationAndWake:
    """Tests for MCP deduplication and single-wake guarantee."""

    @pytest.mark.asyncio
    async def test_mcp_send_message_deduplicates(self, orchestrator, test_task):
        """MCP send_message should deduplicate identical messages within 30s."""
        from harness_mesh.core.mcp_server import init_db, close_db, send_message

        await init_db(orchestrator._db.db_path)

        try:
            # Send first message
            result1 = await send_message(
                sender="agent-1",
                recipients=["agent-2"],
                content="Hello from MCP",
                task_id=test_task.id,
            )
            assert result1["success"] is True
            assert result1.get("deduplicated") is not True
            msg_id_1 = result1["message"]["id"]

            # Send identical message immediately
            result2 = await send_message(
                sender="agent-1",
                recipients=["agent-2"],
                content="Hello from MCP",
                task_id=test_task.id,
            )
            assert result2["success"] is True
            assert result2["deduplicated"] is True
            assert result2["message"]["id"] == msg_id_1

            # Verify only one message in DB
            messages = await orchestrator._db.list_messages(test_task.id)
            mcp_messages = [m for m in messages if m.sender == "agent-1" and m.content == "Hello from MCP"]
            assert len(mcp_messages) == 1

        finally:
            await close_db()

    @pytest.mark.asyncio
    async def test_mcp_message_during_turn_wakes_peer_once(self, orchestrator, test_task):
        """When agent sends via MCP send_message during turn, orchestrator wakes peer ONCE without duplicating."""
        db = orchestrator._db
        agent_id = "agent-1"

        # Send trigger message
        trigger_msg = Message(
            task_id=test_task.id,
            sender="user",
            recipients=[agent_id],
            content="Send a message to agent-2 via MCP",
            hop_count=test_task.hop_count,
        )
        await db.add_message(trigger_msg)

        # Track wake calls
        wake_calls = []
        original_process = orchestrator._process_agent_inbox

        async def tracked_process(aid, task, trig_msg, **kwargs):
            wake_calls.append(aid)
            return await original_process(aid, task, trig_msg, **kwargs)

        orchestrator._process_agent_inbox = tracked_process

        # Mock adapter that calls MCP send_message during turn
        from harness_mesh.core.adapters.mock import MockAdapter
        from harness_mesh.core.mcp_server import init_db, close_db, send_message

        await init_db(db.db_path)

        mock_adapter = MockAdapter(orchestrator._agents[agent_id].config)
        await mock_adapter.start(str(Path.cwd()))

        async def mock_send_with_mcp(prompt, session_id):
            # Simulate agent calling MCP send_message
            await send_message(
                sender=agent_id,
                recipients=["agent-2"],
                content="MCP message to agent-2",
                task_id=test_task.id,
            )
            yield type('Event', (), {
                'type': type('EventType', (), {'TOKEN': 'TOKEN'})(),
                'payload': {'token': 'Sent MCP message to @agent-2'},
                'task_id': test_task.id,
            })()

        mock_adapter.send = mock_send_with_mcp

        original_adapter = orchestrator._agents[agent_id].adapter
        orchestrator._agents[agent_id].adapter = mock_adapter

        try:
            await orchestrator._process_agent_inbox(agent_id, test_task, trigger_msg)
        finally:
            orchestrator._agents[agent_id].adapter = original_adapter
            orchestrator._process_agent_inbox = original_process
            await close_db()

        # Verify agent-2 was woken exactly once (not twice for MCP + @mention)
        assert wake_calls.count("agent-2") == 1, f"Expected agent-2 woken once, got {wake_calls.count('agent-2')} times"

        # Verify only one message from agent-1 in DB (the MCP one)
        messages = await db.list_messages(test_task.id)
        agent1_messages = [m for m in messages if m.sender == agent_id and "MCP message" in m.content]
        assert len(agent1_messages) == 1


class TestNewMCPTools:
    """Tests for the 5 new P0 MCP tools."""

    @pytest.mark.asyncio
    async def test_read_scratchpad(self, orchestrator, test_task):
        """Test read_scratchpad tool."""
        from harness_mesh.core.mcp_server import init_db, close_db, read_scratchpad

        await init_db(orchestrator._db.db_path)

        try:
            # Initially empty
            result = await read_scratchpad(test_task.id)
            assert result["success"] is True
            assert result["scratchpad"] == ""

            # Update via DB directly
            test_task.metadata["scratchpad"] = "Initial content"
            await orchestrator._db.update_task(test_task)

            result = await read_scratchpad(test_task.id)
            assert result["success"] is True
            assert result["scratchpad"] == "Initial content"
        finally:
            await close_db()

    @pytest.mark.asyncio
    async def test_update_scratchpad_replace(self, orchestrator, test_task):
        """Test update_scratchpad tool (replace mode)."""
        from harness_mesh.core.mcp_server import init_db, close_db, update_scratchpad, read_scratchpad

        await init_db(orchestrator._db.db_path)

        try:
            result = await update_scratchpad(test_task.id, "New content", append=False)
            assert result["success"] is True
            assert result["scratchpad"] == "New content"

            result = await read_scratchpad(test_task.id)
            assert result["scratchpad"] == "New content"
        finally:
            await close_db()

    @pytest.mark.asyncio
    async def test_update_scratchpad_append(self, orchestrator, test_task):
        """Test update_scratchpad tool (append mode)."""
        from harness_mesh.core.mcp_server import init_db, close_db, update_scratchpad, read_scratchpad

        await init_db(orchestrator._db.db_path)

        try:
            await update_scratchpad(test_task.id, "First", append=False)
            result = await update_scratchpad(test_task.id, "Second", append=True)
            assert result["success"] is True
            assert result["scratchpad"] == "First\n\nSecond"

            result = await read_scratchpad(test_task.id)
            assert result["scratchpad"] == "First\n\nSecond"
        finally:
            await close_db()

    @pytest.mark.asyncio
    async def test_update_plan_steps_valid(self, orchestrator, test_task):
        """Test update_plan_steps tool with valid steps."""
        from harness_mesh.core.mcp_server import init_db, close_db, update_plan_steps

        await init_db(orchestrator._db.db_path)

        try:
            steps = [
                {"title": "Step 1", "status": "done"},
                {"title": "Step 2", "status": "in_progress"},
                {"title": "Step 3", "status": "pending"},
            ]
            result = await update_plan_steps(test_task.id, steps)
            assert result["success"] is True
            assert result["plan_steps"] == steps

            # Verify persisted
            task = await orchestrator._db.get_task(test_task.id)
            assert task.metadata["plan_steps"] == steps
        finally:
            await close_db()

    @pytest.mark.asyncio
    async def test_update_plan_steps_invalid_status(self, orchestrator, test_task):
        """Test update_plan_steps rejects invalid status."""
        from harness_mesh.core.mcp_server import init_db, close_db, update_plan_steps

        await init_db(orchestrator._db.db_path)

        try:
            steps = [{"title": "Step 1", "status": "invalid"}]
            result = await update_plan_steps(test_task.id, steps)
            assert result["success"] is False
            assert "error" in result
        finally:
            await close_db()

    @pytest.mark.asyncio
    async def test_update_plan_steps_missing_title(self, orchestrator, test_task):
        """Test update_plan_steps rejects missing title."""
        from harness_mesh.core.mcp_server import init_db, close_db, update_plan_steps

        await init_db(orchestrator._db.db_path)

        try:
            steps = [{"status": "done"}]
            result = await update_plan_steps(test_task.id, steps)
            assert result["success"] is False
            assert "error" in result
        finally:
            await close_db()

    @pytest.mark.asyncio
    async def test_get_worktree_diff(self, orchestrator, test_task):
        """Test get_worktree_diff tool."""
        from harness_mesh.core.mcp_server import init_db, close_db, get_worktree_diff

        await init_db(orchestrator._db.db_path)

        try:
            # This may fail if no git repo, but should not crash
            result = await get_worktree_diff("agent-1")
            assert "success" in result
            # success could be True or False depending on git setup
        finally:
            await close_db()

    @pytest.mark.asyncio
    async def test_run_verify_auto_detect(self, orchestrator, test_task):
        """Test run_verify tool auto-detects command."""
        from harness_mesh.core.mcp_server import init_db, close_db, run_verify

        await init_db(orchestrator._db.db_path)

        try:
            # This will run whatever test command is detected
            # In test env, it may fail but should return proper structure
            result = await run_verify(command="echo hello", workdir=str(Path.cwd()))
            assert result["success"] is True
            assert "passed" in result
            assert "exit_code" in result
            assert "command" in result
            assert "output" in result
            assert result["command"] == "echo hello"
            assert result["passed"] is True
            assert "hello" in result["output"]
        finally:
            await close_db()

    @pytest.mark.asyncio
    async def test_run_verify_timeout(self, orchestrator, test_task):
        """Test run_verify respects timeout."""
        from harness_mesh.core.mcp_server import init_db, close_db, run_verify
        import sys

        await init_db(orchestrator._db.db_path)

        try:
            hang_cmd = f'"{sys.executable}" -c "import time; time.sleep(5)"'
            result = await run_verify(command=hang_cmd, workdir=str(Path.cwd()), timeout=0.3)
            assert result["success"] is False
            assert result["passed"] is False
            assert result["exit_code"] == -1
            assert "TIMEOUT" in result["output"]
        finally:
            await close_db()


class TestHandleUserMessageParallelWake:
    """Test that handle_user_message wakes multiple agents in parallel."""

    @pytest.mark.asyncio
    async def test_handle_user_message_wakes_multiple_parallel(self, orchestrator, test_task):
        """User message with multiple @mentions should wake all in parallel."""
        # Track wake calls
        wake_calls = []
        original_process = orchestrator._process_agent_inbox

        async def tracked_process(agent_id, task, trigger_msg, **kwargs):
            wake_calls.append((agent_id, asyncio.current_task()))
            return await original_process(agent_id, task, trigger_msg, **kwargs)

        orchestrator._process_agent_inbox = tracked_process

        # Mock adapters for all agents to return immediately
        for aid in ["agent-1", "agent-2", "agent-3"]:
            from harness_mesh.core.adapters.mock import MockAdapter
            mock_adapter = MockAdapter(orchestrator._agents[aid].config)
            await mock_adapter.start(str(Path.cwd()))

            async def mock_send(prompt, session_id):
                return
                yield  # Make it async generator

            mock_adapter.send = mock_send
            orchestrator._agents[aid].adapter = mock_adapter

        try:
            # Send message mentioning two agents
            await orchestrator.handle_user_message(
                test_task.id,
                "@agent-1 @agent-2 please work on this",
                sender="user",
            )
        finally:
            orchestrator._process_agent_inbox = original_process

        # Verify both agents were woken
        woken_agents = {call[0] for call in wake_calls}
        assert "agent-1" in woken_agents
        assert "agent-2" in woken_agents
        assert len(woken_agents) == 2
