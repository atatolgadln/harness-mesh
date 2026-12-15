"""Regression tests for three user-reported bugs/features.

1. Interactive agent questions (``question`` / ``ask_question`` tool + MCP tool).
2. Create-custom-agent model dropdown + multiple parallel OpenCode agents.
3. Parallel fan-out must not trigger redundant mutual @mention re-wakes.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from harness_mesh.core.adapters.opencode import OpenCodeAdapter
from harness_mesh.core.db import Database, close_database
from harness_mesh.core.models import AgentConfig, AgentEvent, EventType, PermissionProfile, TaskCard
from harness_mesh.core.orchestrator import Orchestrator
from harness_mesh.server import api as api_module
from harness_mesh.server.api import create_app

# ==========================================
# Shared process doubles for adapter tests
# ==========================================


class _Stdout:
    def __init__(self, lines: list[bytes]) -> None:
        self._lines = lines

    def __aiter__(self) -> AsyncIterator[bytes]:
        async def iterate() -> AsyncIterator[bytes]:
            for line in self._lines:
                yield line

        return iterate()


class _Stderr:
    async def read(self) -> bytes:
        return b""


class _Process:
    def __init__(self, lines: list[bytes] | None = None, returncode: int = 0) -> None:
        self.stdout = _Stdout(lines or [])
        self.stderr = _Stderr()
        self._returncode = returncode

    async def wait(self) -> int:
        return self._returncode


def _opencode_config() -> AgentConfig:
    return AgentConfig(
        id="opencode",
        name="OpenCode",
        role="tester",
        permission_profile=PermissionProfile.READ_ONLY,
        model="nvidia-nim/nvidia/nemotron-3-ultra-550b-a55b",
    )


QUESTIONS = [
    {
        "question": "Which database should we use?",
        "header": "Persistence",
        "options": [
            {"label": "Postgres", "description": "Production ready"},
            {"label": "SQLite", "description": "Zero config"},
        ],
        "multiple": False,
    },
    {
        "question": "Which extras?",
        "header": "Extras",
        "options": [{"label": "Caching"}, {"label": "Telemetry"}],
        "multiple": True,
    },
]


# ==========================================
# Bug 1: Interactive questions
# ==========================================


class TestOpenCodeInteractiveQuestion:
    """OpenCode ``question`` tool must emit an interactive (non-error) question payload."""

    async def test_question_tool_emits_interactive_question(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        tool_event = {
            "type": "tool_use",
            "sessionID": "sess-q",
            "part": {
                "tool": "question",
                "callID": "call-q1",
                "state": {
                    "status": "error",
                    "input": {"questions": QUESTIONS},
                    "error": "This non-interactive run cannot ask the user questions, "
                    "so the question was cancelled.",
                },
            },
        }
        lines = [(json.dumps(tool_event) + "\n").encode("utf-8")]

        async def create_process(*_args: Any, **_kwargs: Any) -> _Process:
            return _Process(lines)

        monkeypatch.setattr(asyncio, "create_subprocess_exec", create_process)

        adapter = OpenCodeAdapter(_opencode_config())
        await adapter.start(str(tmp_path))
        events = [e async for e in adapter.send("ask me")]
        await adapter.stop()

        tool_calls = [e for e in events if e.type == EventType.TOOL_CALL]
        assert len(tool_calls) == 1
        payload = tool_calls[0].payload
        assert payload["interactive_question"] is True
        assert payload["questions"] == QUESTIONS
        # Must NOT render as a red failed tool card
        assert payload["is_error"] is False

    async def test_ask_question_alias_also_detected(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        tool_event = {
            "type": "tool",
            "part": {
                "tool": "ask_question",
                "state": {"status": "completed", "input": {"questions": QUESTIONS[:1]}},
            },
        }

        async def create_process(*_args: Any, **_kwargs: Any) -> _Process:
            return _Process([(json.dumps(tool_event) + "\n").encode("utf-8")])

        monkeypatch.setattr(asyncio, "create_subprocess_exec", create_process)

        adapter = OpenCodeAdapter(_opencode_config())
        await adapter.start(str(tmp_path))
        events = [e async for e in adapter.send("ask me")]
        await adapter.stop()

        tool_calls = [e for e in events if e.type == EventType.TOOL_CALL]
        assert tool_calls and tool_calls[0].payload["interactive_question"] is True
        assert tool_calls[0].payload["questions"] == QUESTIONS[:1]

    async def test_plain_tool_call_has_no_interactive_flag(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        tool_event = {
            "type": "tool_use",
            "part": {
                "tool": "bash",
                "state": {"status": "completed", "input": {"command": "ls"}},
            },
        }

        async def create_process(*_args: Any, **_kwargs: Any) -> _Process:
            return _Process([(json.dumps(tool_event) + "\n").encode("utf-8")])

        monkeypatch.setattr(asyncio, "create_subprocess_exec", create_process)

        adapter = OpenCodeAdapter(_opencode_config())
        await adapter.start(str(tmp_path))
        events = [e async for e in adapter.send("run")]
        await adapter.stop()

        tool_calls = [e for e in events if e.type == EventType.TOOL_CALL]
        assert tool_calls
        assert "interactive_question" not in tool_calls[0].payload
        assert tool_calls[0].payload["is_error"] is False


@pytest.fixture
async def question_db(tmp_path: Path):
    db_path = tmp_path / "q.db"
    db = Database(str(db_path))
    await db.init()
    yield db
    await db.close()


class TestMCPAskUserQuestion:
    """MCP ``ask_user_question`` persists structured question metadata."""

    async def test_ask_user_question_persists_metadata(self, question_db: Database) -> None:
        from harness_mesh.core.mcp_server import ask_user_question, close_db, init_db

        task = TaskCard(id="task-mcp-q", title="Q", description="Q")
        await question_db.create_task(task)

        await init_db(question_db.db_path)
        try:
            result = await ask_user_question(
                agent_id="opencode",
                task_id="task-mcp-q",
                question="Pick a framework",
                options=["FastAPI", "Flask"],
                multiple=False,
            )
        finally:
            await close_db()

        assert result["success"] is True
        assert result["message_id"]

        msgs = await question_db.list_messages("task-mcp-q")
        assert len(msgs) == 1
        msg = msgs[0]
        assert msg.sender == "opencode"
        assert msg.metadata["interactive_question"] is True
        questions = msg.metadata["questions"]
        assert questions == [
            {
                "question": "Pick a framework",
                "options": [{"label": "FastAPI"}, {"label": "Flask"}],
                "multiple": False,
            }
        ]

    async def test_ask_user_question_missing_task(self, question_db: Database) -> None:
        from harness_mesh.core.mcp_server import ask_user_question, close_db, init_db

        await init_db(question_db.db_path)
        try:
            result = await ask_user_question(
                agent_id="opencode", task_id="nope", question="hi"
            )
        finally:
            await close_db()

        assert result["success"] is False
        assert "not found" in result["error"]

    async def test_ask_user_question_no_options(self, question_db: Database) -> None:
        from harness_mesh.core.mcp_server import ask_user_question, close_db, init_db

        task = TaskCard(id="task-free", title="F", description="F")
        await question_db.create_task(task)

        await init_db(question_db.db_path)
        try:
            result = await ask_user_question(
                agent_id="antigravity", task_id="task-free", question="Free text?", multiple=True
            )
        finally:
            await close_db()

        assert result["success"] is True
        msgs = await question_db.list_messages("task-free")
        q = msgs[0].metadata["questions"][0]
        assert q["options"] == []
        assert q["multiple"] is True


# ==========================================
# Bug 2: Custom agent model dropdown + parallel OpenCode agents
# ==========================================


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "README.md").write_text("# Test Repo\n", encoding="utf-8")
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=repo, check=True)
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True)


@pytest.fixture
def api_client(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    app = create_app(repo_path=repo, demo=True)
    with TestClient(app) as client:
        yield client, repo


class TestCustomOpenCodeAgents:
    """Two custom OpenCode agents run independently in parallel with adapter="opencode"."""

    def test_create_two_opencode_agents(self, api_client) -> None:
        client, repo = api_client

        opencode_payload = {
            "id": "opencode",
            "name": "OpenCode",
            "adapter": "opencode",
            "model": "nvidia-nim/nvidia/nemotron-3-ultra-550b-a55b",
            "role": "Primary OpenCode agent",
            "permission": "read_only",
        }
        deepseek_payload = {
            "id": "deepseek",
            "name": "DeepSeek",
            "adapter": "opencode",
            "model": "amd-token-lab/DeepSeek-V4.1-Flash",
            "role": "Parallel OpenCode peer",
            "permission": "read_only",
        }

        r1 = client.post("/api/agents/custom", json=opencode_payload)
        r2 = client.post("/api/agents/custom", json=deepseek_payload)
        assert r1.status_code == 200, r1.text
        assert r2.status_code == 200, r2.text
        assert r1.json()["agent_id"] == "opencode"
        assert r2.json()["agent_id"] == "deepseek"

        state = client.get("/api/state").json()
        by_id = {a["id"]: a for a in state["agents"]}

        assert "opencode" in by_id
        assert "deepseek" in by_id
        assert by_id["opencode"]["adapter"] == "opencode"
        assert by_id["deepseek"]["adapter"] == "opencode"
        # Exact model IDs preserved
        assert by_id["opencode"]["model"] == "nvidia-nim/nvidia/nemotron-3-ultra-550b-a55b"
        assert by_id["deepseek"]["model"] == "amd-token-lab/DeepSeek-V4.1-Flash"

        # Both are registered as real, separate OpenCodeAdapter instances
        reg_oc = api_module._orchestrator.get_agent("opencode")
        reg_ds = api_module._orchestrator.get_agent("deepseek")
        assert isinstance(reg_oc.adapter, OpenCodeAdapter)
        assert isinstance(reg_ds.adapter, OpenCodeAdapter)
        assert reg_oc.adapter is not reg_ds.adapter
        assert reg_oc.config.model != reg_ds.config.model

        # Both are in the active session
        assigned = state["active_task"]["assigned_agents"]
        assert "opencode" in assigned
        assert "deepseek" in assigned

        # Persisted to .harness/agents.json
        agents_json = repo / ".harness" / "agents.json"
        assert agents_json.exists()
        persisted = {a["id"]: a for a in json.loads(agents_json.read_text(encoding="utf-8"))}
        assert persisted["opencode"]["model"] == opencode_payload["model"]
        assert persisted["deepseek"]["adapter"] == "opencode"
        assert persisted["deepseek"]["model"] == "amd-token-lab/DeepSeek-V4.1-Flash"

    def test_both_agents_addressable_independently(self, api_client) -> None:
        client, _repo = api_client
        for aid, model in (
            ("opencode", "nvidia-nim/nvidia/nemotron-3-ultra-550b-a55b"),
            ("deepseek", "amd-token-lab/DeepSeek-V4.1-Flash"),
        ):
            resp = client.post(
                "/api/agents/custom",
                json={
                    "id": aid,
                    "name": aid.title(),
                    "adapter": "opencode",
                    "model": model,
                    "role": "peer",
                    "permission": "read_only",
                },
            )
            assert resp.status_code == 200, resp.text

        # Addressing each agent independently must succeed (no ambiguity).
        for aid in ("opencode", "deepseek"):
            resp = client.post("/api/message", json={"content": f"@{aid} hello there"})
            assert resp.status_code == 200, resp.text

    def test_agent_info_exposes_adapter_field(self, api_client) -> None:
        client, _repo = api_client
        state = client.get("/api/state").json()
        # Demo agents are mock-backed
        for agent in state["agents"]:
            assert "adapter" in agent
            assert agent["adapter"] == "mock"


# ==========================================
# Bug 3: Parallel cohort dedup of mutual re-wakes
# ==========================================


async def _make_orchestrator(tmp_path: Path) -> Orchestrator:
    db = Database(str(tmp_path / "orch.db"))
    await db.init()
    orch = Orchestrator()
    orch._db = db
    orch._running = True
    return orch


async def _register_silent(
    orch: Orchestrator, aid: str, workdir: Path, run_counter: dict[str, int] | None = None
) -> None:
    from harness_mesh.core.adapters.mock import MockAdapter

    cfg = AgentConfig(
        id=aid,
        name=aid,
        role="peer",
        permission_profile=PermissionProfile.READ_ONLY,
    )
    adapter = MockAdapter(cfg, response_delay=0.0)
    agent_id = aid

    async def _empty_send(prompt: str, session_id: str | None = None) -> AsyncIterator[AgentEvent]:
        if run_counter is not None:
            run_counter[agent_id] = run_counter.get(agent_id, 0) + 1
        for _ in range(0):
            yield AgentEvent(type=EventType.TOKEN, agent_id=agent_id, task_id="", payload={})

    adapter.send = _empty_send  # type: ignore[assignment]
    await adapter.start(str(workdir))
    await orch.register_agent(cfg, adapter)


async def _register_mentioning(
    orch: Orchestrator, aid: str, text: str, run_counter: dict[str, int], workdir: Path
) -> None:
    from harness_mesh.core.adapters.mock import MockAdapter

    cfg = AgentConfig(
        id=aid,
        name=aid,
        role="peer",
        permission_profile=PermissionProfile.READ_ONLY,
    )
    adapter = MockAdapter(cfg, response_delay=0.0)

    async def _send(prompt: str, session_id: str | None = None) -> AsyncIterator[AgentEvent]:
        run_counter[aid] = run_counter.get(aid, 0) + 1
        yield AgentEvent(
            type=EventType.TOKEN,
            agent_id=aid,
            task_id="",
            payload={"token": text},
        )

    adapter.send = _send  # type: ignore[assignment]
    await adapter.start(str(workdir))
    await orch.register_agent(cfg, adapter)


class TestParallelCohortNoMutualReWake:
    async def test_parallel_fanout_each_agent_runs_once(self, tmp_path: Path) -> None:
        orch = await _make_orchestrator(tmp_path)
        run_counter: dict[str, int] = {}
        try:
            await _register_mentioning(
                orch, "agent-1", "My proposal A. @agent-2 what do you think?", run_counter, tmp_path
            )
            await _register_mentioning(
                orch, "agent-2", "My proposal B. @agent-1 your thoughts?", run_counter, tmp_path
            )

            task = await orch.create_task(
                title="Opinions",
                description="Ask both",
                assigned_agents=["agent-1", "agent-2"],
                max_hops=10,
            )

            await orch.handle_user_message(task.id, "@agent-1 @agent-2 give me your opinions")

            # Each agent must answer EXACTLY once — no redundant mutual re-wake loop
            assert run_counter.get("agent-1") == 1, run_counter
            assert run_counter.get("agent-2") == 1, run_counter
        finally:
            await orch.shutdown()
            await close_database()

    async def test_single_agent_handoff_still_wakes_peer(self, tmp_path: Path) -> None:
        orch = await _make_orchestrator(tmp_path)
        run_counter: dict[str, int] = {}
        try:
            await _register_mentioning(
                orch, "agent-1", "Here is my work. @agent-2 please implement.", run_counter, tmp_path
            )
            await _register_silent(orch, "agent-2", tmp_path, run_counter)

            task = await orch.create_task(
                title="Handoff",
                description="Single agent handoff",
                assigned_agents=["agent-1", "agent-2"],
                max_hops=10,
            )

            await orch.handle_user_message(task.id, "@agent-1 do the analysis")

            # Single-agent @mention handoff must still wake agent-2
            assert run_counter.get("agent-1") == 1
            assert run_counter.get("agent-2") == 1, run_counter
        finally:
            await orch.shutdown()
            await close_database()

    async def test_build_inbox_prompt_parallel_note(self, tmp_path: Path) -> None:
        orch = await _make_orchestrator(tmp_path)
        try:
            await _register_silent(orch, "agent-1", tmp_path)
            await _register_silent(orch, "agent-2", tmp_path)
            task = await orch.create_task(
                title="T", description="D", assigned_agents=["agent-1", "agent-2"]
            )
            cfg = orch.get_agent("agent-1").config  # type: ignore[union-attr]

            prompt = await orch._build_inbox_prompt(
                cfg, task, "agent-1", parallel_cohort={"agent-1", "agent-2"}
            )
            assert "ALREADY answering this same user message in parallel" in prompt
            assert "@agent-2" in prompt
            # Self must not be listed as a peer in the note
            note_line = next(
                ln for ln in prompt.splitlines() if "ALREADY answering" in ln
            )
            assert "@agent-1" not in note_line
        finally:
            await orch.shutdown()
            await close_database()

    async def test_build_inbox_prompt_handoff_note(self, tmp_path: Path) -> None:
        orch = await _make_orchestrator(tmp_path)
        try:
            await _register_silent(orch, "agent-1", tmp_path)
            task = await orch.create_task(title="T", description="D", assigned_agents=["agent-1"])
            cfg = orch.get_agent("agent-1").config  # type: ignore[union-attr]

            prompt = await orch._build_inbox_prompt(cfg, task, "agent-1", is_handoff=True)
            assert "Do NOT repeat proposals or points already stated" in prompt
            assert "genuinely new critique, synthesis, or concrete actions" in prompt

            # No handoff note for a plain user turn
            plain = await orch._build_inbox_prompt(cfg, task, "agent-1")
            assert "Do NOT repeat proposals or points already stated" not in plain
            assert "ALREADY answering" not in plain
        finally:
            await orch.shutdown()
            await close_database()


# ==========================================
# 4. Static verification of the renderer
# ==========================================


class TestRendererAssets:
    def test_app_js_syntax_is_valid(self) -> None:
        root = Path(__file__).resolve().parent.parent
        result = subprocess.run(
            ["node", "--check", "desktop/renderer/app.js"],
            cwd=root,
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stderr

    def test_question_card_id_present(self) -> None:
        root = Path(__file__).resolve().parent.parent
        app_js = (root / "desktop" / "renderer" / "app.js").read_text(encoding="utf-8")
        styles = (root / "desktop" / "renderer" / "styles.css").read_text(encoding="utf-8")
        html = (root / "desktop" / "renderer" / "index.html").read_text(encoding="utf-8")
        assert "question-card" in app_js
        assert ".question-card" in styles
        assert 'id="customAgentModelSelect"' in html
        assert "customAgentModel" in html


# ==========================================
# Bug 4: Retry & In-Place Message Edit (no duplicate user messages)
# ==========================================


class TestRetryAndInPlaceEdit:
    """Verify retry & edit update the existing message in-place and prune trailing replies."""

    async def test_replay_user_message_updates_in_place_and_prunes_after(
        self, tmp_path: Path
    ) -> None:
        from harness_mesh.core.models import Message

        orch = await _make_orchestrator(tmp_path)
        try:
            await _register_silent(orch, "alpha", tmp_path)
            task = await orch.create_task("Edit test", "desc", assigned_agents=["alpha"])
            assert orch._db is not None

            m1 = Message(
                task_id=task.id,
                sender="user",
                recipients=["alpha"],
                content="@alpha original prompt",
            )
            m2 = Message(
                task_id=task.id,
                sender="alpha",
                recipients=["user"],
                content="stale reply",
            )
            await orch._db.add_message(m1)
            await orch._db.add_message(m2)

            # Edit in-place
            updated, deleted = await orch.replay_user_message(
                task.id, m1.id, new_content="@alpha edited prompt"
            )
            assert updated.id == m1.id
            assert updated.content == "@alpha edited prompt"
            assert deleted == 1

            remaining = await orch._db.list_messages(task.id, limit=50)
            assert len(remaining) == 1
            assert remaining[0].id == m1.id
            assert remaining[0].content == "@alpha edited prompt"
        finally:
            if orch._db:
                await orch._db.close()

    def test_retry_endpoint_edits_in_place_without_duplicate(self, api_client) -> None:
        client, _repo = api_client
        # Send initial user message
        post_resp = client.post("/api/message", json={"content": "hello first"})
        assert post_resp.status_code == 200, post_resp.text

        # Find the created user message ID via task select
        state = client.get("/api/state").json()
        task_id = state["active_task"]["id"]
        sel = client.post(f"/api/tasks/{task_id}/select").json()
        user_msgs = [m for m in sel["messages"] if m["sender"] == "user"]
        assert len(user_msgs) >= 1
        target_id = user_msgs[0]["id"]

        # Retry with edited content
        retry_resp = client.post(
            f"/api/message/{target_id}/retry",
            json={"content": "hello edited"},
        )
        assert retry_resp.status_code == 200, retry_resp.text
        body = retry_resp.json()
        assert body["status"] == "retried"
        assert body["message_id"] == target_id
        user_after = [m for m in body["messages"] if m["sender"] == "user"]
        assert len(user_after) == 1
        assert user_after[0]["id"] == target_id
        assert user_after[0]["content"] == "hello edited"

    async def test_blockquote_mentions_do_not_wake_quoted_agent(self, tmp_path: Path) -> None:
        orch = await _make_orchestrator(tmp_path)
        try:
            runs: dict[str, int] = {}
            await _register_silent(orch, "alpha", tmp_path, run_counter=runs)
            await _register_silent(orch, "beta", tmp_path, run_counter=runs)
            task = await orch.create_task("Quote test", "desc", assigned_agents=["alpha", "beta"])

            # User quotes a message from alpha that mentions @alpha, but replies only to @beta
            quoted_msg = (
                "> **alpha:**\n"
                "> @alpha wrote this earlier\n\n"
                "@beta please review this snippet"
            )
            msg = await orch.handle_user_message(task.id, quoted_msg)
            assert msg.recipients == ["beta"]
            assert runs.get("beta", 0) == 1
            assert runs.get("alpha", 0) == 0
        finally:
            if orch._db:
                await orch._db.close()
