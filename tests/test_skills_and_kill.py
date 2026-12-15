"""Tests for kill_all zombie-turn prevention and Antigravity/workspace skills discovery & injection."""

from __future__ import annotations

import asyncio
import subprocess
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient

from harness_mesh.core.adapters.mock import MockAdapter
from harness_mesh.core.db import Database
from harness_mesh.core.models import (
    AgentConfig,
    AgentEvent,
    AgentStatus,
    EventType,
    PermissionProfile,
)
from harness_mesh.core.orchestrator import Orchestrator
from harness_mesh.core.skills import discover_skills, load_skill_content
from harness_mesh.core.worktree import WorktreeManager
from harness_mesh.server.api import create_app


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "README.md").write_text("# Test Repo\n", encoding="utf-8")
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)


@pytest_asyncio.fixture
async def database(tmp_path: Path) -> AsyncIterator[Database]:
    db = Database(tmp_path / "harness.db")
    await db.init()
    try:
        yield db
    finally:
        await db.close()


class TestKillAllPrevention:
    """Verify kill_all cancels tracked background tasks and blocks zombie responses/handoffs."""

    @pytest.mark.asyncio
    async def test_kill_all_cancels_tracked_tasks_and_blocks_handoff(
        self, database: Database
    ) -> None:
        entered = asyncio.Event()
        release = asyncio.Event()
        peer_invoked = False

        class SlowSenderAdapter(MockAdapter):
            async def send(
                self, prompt: str, session_id: str | None = None
            ) -> AsyncIterator[AgentEvent]:
                entered.set()
                await release.wait()
                yield AgentEvent(
                    type=EventType.TOKEN,
                    agent_id=self.config.id,
                    task_id="",
                    payload={"token": "Finished! @peer please review."},
                )

        class PeerAdapter(MockAdapter):
            async def send(
                self, prompt: str, session_id: str | None = None
            ) -> AsyncIterator[AgentEvent]:
                nonlocal peer_invoked
                peer_invoked = True
                yield AgentEvent(
                    type=EventType.TOKEN,
                    agent_id=self.config.id,
                    task_id="",
                    payload={"token": "Peer reviewed."},
                )

        orchestrator = Orchestrator(db=database, worktree_manager=None)
        await orchestrator.initialize()
        try:
            coder_cfg = AgentConfig(
                id="coder",
                name="Coder",
                role="coder",
                permission_profile=PermissionProfile.READ_ONLY,
            )
            peer_cfg = AgentConfig(
                id="peer",
                name="Peer",
                role="reviewer",
                permission_profile=PermissionProfile.READ_ONLY,
            )
            await orchestrator.register_agent(
                coder_cfg, SlowSenderAdapter(coder_cfg, response_delay=0, enable_file_ops=False)
            )
            await orchestrator.register_agent(
                peer_cfg, PeerAdapter(peer_cfg, response_delay=0, enable_file_ops=False)
            )
            task = await orchestrator.create_task(
                title="Kill Test",
                description="Verify kill_all",
                assigned_agents=["coder", "peer"],
            )

            emitted_tokens: list[str] = []

            def on_event(ev: AgentEvent) -> None:
                if ev.type == EventType.TOKEN:
                    emitted_tokens.append(str(ev.payload.get("token", "")))

            orchestrator.subscribe(on_event)

            bg = asyncio.create_task(orchestrator.handle_user_message(task.id, "@coder start"))
            orchestrator.track_background_task(bg)
            await asyncio.wait_for(entered.wait(), timeout=2.0)

            await orchestrator.kill_all()
            release.set()
            await asyncio.sleep(0.05)

            assert bg.cancelled() or bg.done()
            assert len(orchestrator._background_tasks) == 0
            assert peer_invoked is False
            assert emitted_tokens == []
            assert orchestrator.get_agent("coder").status == AgentStatus.IDLE  # type: ignore[union-attr]
            assert orchestrator.get_agent("peer").status == AgentStatus.IDLE  # type: ignore[union-attr]

            # Fresh user message should clear _kill_event and restart stopped adapter cleanly
            await orchestrator.handle_user_message(task.id, "@peer fresh turn")
            assert peer_invoked is True
        finally:
            await orchestrator.shutdown()


class TestSkillsDiscoveryAndInjection:
    """Verify SKILL.md discovery, priority deduplication, prompt injection, and API endpoints."""

    def test_discover_skills_priority_and_deduplication(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        home = tmp_path / "home"

        # Workspace .harness/skills (highest priority)
        s1 = repo / ".harness" / "skills" / "vibesec"
        s1.mkdir(parents=True)
        (s1 / "SKILL.md").write_text(
            "---\nname: vibesec\ndescription: Workspace override security skill\n---\n# Workspace VibeSec\nRule 1.\n",
            encoding="utf-8",
        )

        # Workspace .agents/skills (second priority)
        s2 = repo / ".agents" / "skills" / "local-lint"
        s2.mkdir(parents=True)
        (s2 / "SKILL.md").write_text(
            "---\nname: local-lint\ndescription: Run ruff checks\n---\nAlways run ruff.\n",
            encoding="utf-8",
        )

        # Antigravity ~/.gemini/config/skills (third priority, duplicate vibesec + unique caveman)
        g1 = home / ".gemini" / "config" / "skills" / "vibesec"
        g1.mkdir(parents=True)
        (g1 / "SKILL.md").write_text(
            "---\nname: vibesec\ndescription: Global vibesec\n---\nGlobal body.\n",
            encoding="utf-8",
        )
        g2 = home / ".gemini" / "config" / "skills" / "caveman"
        g2.mkdir(parents=True)
        (g2 / "SKILL.md").write_text(
            "---\nname: caveman\ndescription: Ultra-compact mode\n---\nBe brief.\n",
            encoding="utf-8",
        )

        skills = discover_skills(repo_root=repo, home_dir=home)
        by_name = {s["name"]: s for s in skills}
        assert list(by_name.keys()) == ["vibesec", "local-lint", "caveman"]
        assert by_name["vibesec"]["source"] == "workspace"
        assert by_name["vibesec"]["description"] == "Workspace override security skill"
        assert by_name["caveman"]["source"] == "antigravity"

        body = load_skill_content("vibesec", repo_root=repo, home_dir=home)
        assert body is not None
        assert "Workspace VibeSec" in body
        assert "Global body" not in body

    @pytest.mark.asyncio
    async def test_prompt_injects_active_skills(
        self, database: Database, tmp_path: Path
    ) -> None:
        repo = tmp_path / "repo"
        _init_git_repo(repo)
        skill_dir = repo / ".harness" / "skills" / "custom-qa"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text(
            "---\nname: custom-qa\ndescription: QA checklist\n---\nAlways verify edge cases before merge.\n",
            encoding="utf-8",
        )

        captured_prompts: list[str] = []

        class CaptureAdapter(MockAdapter):
            async def send(
                self, prompt: str, session_id: str | None = None
            ) -> AsyncIterator[AgentEvent]:
                captured_prompts.append(prompt)
                yield AgentEvent(
                    type=EventType.TOKEN,
                    agent_id=self.config.id,
                    task_id="",
                    payload={"token": "ok"},
                )

        orchestrator = Orchestrator(
            db=database,
            worktree_manager=WorktreeManager(repo, tmp_path / "worktrees"),
        )
        await orchestrator.initialize()
        try:
            cfg = AgentConfig(
                id="coder",
                name="Coder",
                role="coder",
                permission_profile=PermissionProfile.READ_ONLY,
            )
            await orchestrator.register_agent(cfg, CaptureAdapter(cfg, response_delay=0, enable_file_ops=False))
            task = await orchestrator.create_task(
                title="Skill Prompt Test",
                description="Test skill injection",
                assigned_agents=["coder"],
            )
            task.metadata["active_skills"] = ["custom-qa"]
            await database.update_task(task)

            await orchestrator.handle_user_message(task.id, "@coder check this")
            assert len(captured_prompts) == 1
            assert "## Active Skill: custom-qa" in captured_prompts[0]
            assert "Always verify edge cases before merge." in captured_prompts[0]
        finally:
            await orchestrator.shutdown()

    def test_api_skills_endpoints_and_commands(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        _init_git_repo(repo)
        skill_dir = repo / ".harness" / "skills" / "demo-skill"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text(
            "---\nname: demo-skill\ndescription: Demo workspace skill\n---\nFollow demo guidelines.\n",
            encoding="utf-8",
        )

        app = create_app(repo_path=repo, demo=True)
        with TestClient(app) as client:
            resp = client.get("/api/skills")
            assert resp.status_code == 200
            data = resp.json()
            names = [s["name"] for s in data["skills"]]
            assert "demo-skill" in names
            assert data["active_skills"] == []

            # Toggle ON
            t1 = client.post("/api/skills/toggle", json={"name": "demo-skill", "enabled": True})
            assert t1.status_code == 200
            assert t1.json()["active_skills"] == ["demo-skill"]

            # Confirm persisted in GET /api/skills
            resp2 = client.get("/api/skills")
            assert resp2.json()["active_skills"] == ["demo-skill"]

            # Toggle OFF (implicit toggle)
            t2 = client.post("/api/skills/toggle", json={"name": "demo-skill"})
            assert t2.status_code == 200
            assert t2.json()["active_skills"] == []

            # Commands endpoint includes /skill:demo-skill
            cmd_resp = client.get("/api/commands")
            assert cmd_resp.status_code == 200
            cmds = {c["name"]: c for c in cmd_resp.json()["commands"]}
            assert "/skill:demo-skill" in cmds
            assert cmds["/skill:demo-skill"]["source"] == "skill"
            assert cmds["/skill:demo-skill"]["description"] == "Demo workspace skill"
