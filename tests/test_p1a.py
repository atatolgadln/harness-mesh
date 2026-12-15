"""Tests for P1A: lifecycle hooks + granular permissions, shadow review & council mode."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from harness_mesh.core.adapters.mock import MockAdapter
from harness_mesh.core.hooks import (
    evaluate_tool_permission,
    load_hooks_config,
    run_lifecycle_hooks,
    save_hooks_config,
)
from harness_mesh.core.models import AgentConfig, AgentEvent, EventType, PermissionProfile
from harness_mesh.server import api as api_module
from harness_mesh.server.api import create_app

FAKE_GHP = "ghp_" + "TestOnlyFakeToken0123456789abcdefghij"  # noqa: S105


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "README.md").write_text("# Test Repo\n", encoding="utf-8")
    _git(repo, "init")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "init")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    _init_git_repo(path)
    return path


def _py_exit(code: int) -> str:
    """Portable hook command that exits with ``code`` (works on Windows too)."""
    return f'"{sys.executable}" -c "import sys; sys.exit({code})"'


# ---------------------------------------------------------------------------
# 1. Granular tool permissions
# ---------------------------------------------------------------------------

class TestEvaluateToolPermission:
    CONFIG = {
        "hooks": {},
        "permissions": {
            "allow": ["Bash(pytest:*)", "Read(*)", "Write(src/*)"],
            "ask": ["Bash(git push:*)"],
            "deny": ["Write(.env*)", "Write(*.pem)", "Bash(rm:*)"],
        },
    }

    def test_allow_matches_colon_glob(self) -> None:
        res = evaluate_tool_permission("Bash", "pytest -q", config=self.CONFIG)
        assert res["decision"] == "allow"
        assert res["matched_rule"] == "Bash(pytest:*)"
        assert res["descriptor"] == "Bash(pytest -q)"

    def test_allow_matches_wildcard_read(self) -> None:
        assert evaluate_tool_permission("Read", "/etc/hosts", config=self.CONFIG)["decision"] == "allow"

    def test_ask_matches_git_push(self) -> None:
        res = evaluate_tool_permission("Bash", "git push origin main", config=self.CONFIG)
        assert res["decision"] == "ask"
        assert res["matched_rule"] == "Bash(git push:*)"

    def test_deny_matches_env_glob(self) -> None:
        res = evaluate_tool_permission("Write", ".env.local", config=self.CONFIG)
        assert res["decision"] == "deny"
        assert res["matched_rule"] == "Write(.env*)"
        assert res["descriptor"] == "Write(.env.local)"

    def test_deny_matches_pem_glob(self) -> None:
        assert evaluate_tool_permission("Write", "server.pem", config=self.CONFIG)["decision"] == "deny"

    def test_default_when_nothing_matches(self) -> None:
        res = evaluate_tool_permission("Write", "docs/notes.txt", config=self.CONFIG)
        assert res["decision"] == "default"
        assert res["matched_rule"] is None

    def test_deny_beats_ask_beats_allow(self) -> None:
        split = {
            "permissions": {
                "deny": ["Bash(deploy:*)"],
                "ask": ["Bash(deploy:*)", "Bash(release:*)"],
                "allow": ["Bash(deploy:*)", "Bash(release:*)", "Bash(build:*)"],
            }
        }
        assert evaluate_tool_permission("Bash", "deploy prod", config=split)["decision"] == "deny"
        assert evaluate_tool_permission("Bash", "release v1", config=split)["decision"] == "ask"
        assert evaluate_tool_permission("Bash", "build all", config=split)["decision"] == "allow"

    def test_bare_tool_name_and_star_rule(self) -> None:
        cfg = {"permissions": {"allow": ["Grep", "Bash(*)"]}}
        assert evaluate_tool_permission("Grep", "anything", config=cfg)["decision"] == "allow"
        assert evaluate_tool_permission("Bash", "ls -la", config=cfg)["decision"] == "allow"

    def test_load_save_roundtrip(self, repo: Path) -> None:
        missing = load_hooks_config(repo)
        assert missing["hooks"] == {"PreToolUse": [], "PostEdit": [], "PreMerge": []}
        assert missing["permissions"] == {"allow": [], "ask": [], "deny": []}

        path = save_hooks_config(repo, self.CONFIG)
        assert path == repo / ".harness" / "hooks.json"
        on_disk = json.loads(path.read_text(encoding="utf-8"))
        assert on_disk["permissions"]["deny"] == ["Write(.env*)", "Write(*.pem)", "Bash(rm:*)"]

        loaded = load_hooks_config(repo)
        assert loaded["permissions"]["allow"] == ["Bash(pytest:*)", "Read(*)", "Write(src/*)"]

    def test_invalid_config_returns_normalized_default(self, repo: Path) -> None:
        hooks_dir = repo / ".harness"
        hooks_dir.mkdir(parents=True, exist_ok=True)
        (hooks_dir / "hooks.json").write_text("{not json", encoding="utf-8")
        assert load_hooks_config(repo)["permissions"]["deny"] == []

    def test_load_without_repo_root(self) -> None:
        cfg = load_hooks_config(None)
        assert cfg == {
            "hooks": {"PreToolUse": [], "PostEdit": [], "PreMerge": []},
            "permissions": {"allow": [], "ask": [], "deny": []},
        }


# ---------------------------------------------------------------------------
# 2. run_lifecycle_hooks
# ---------------------------------------------------------------------------

class TestRunLifecycleHooks:
    def test_passing_premerge_hook(self, repo: Path) -> None:
        save_hooks_config(repo, {"hooks": {"PreMerge": [{"command": _py_exit(0), "matcher": "*"}]}})
        res = __import__("asyncio").run(run_lifecycle_hooks("PreMerge", repo, context={"agent_id": "a"}))
        assert res["event"] == "PreMerge"
        assert res["passed"] is True
        assert len(res["results"]) == 1
        assert res["results"][0]["exit_code"] == 0

    def test_failing_premerge_hook_stops(self, repo: Path) -> None:
        save_hooks_config(
            repo,
            {
                "hooks": {
                    "PreMerge": [
                        {"command": _py_exit(3), "matcher": "*"},
                        {"command": _py_exit(0), "matcher": "*"},
                    ]
                }
            },
        )
        res = __import__("asyncio").run(run_lifecycle_hooks("PreMerge", repo))
        assert res["passed"] is False
        assert len(res["results"]) == 1
        assert res["results"][0]["exit_code"] == 3

    def test_context_env_vars_are_exposed(self, repo: Path, tmp_path: Path) -> None:
        marker = tmp_path / "ctx.txt"
        code = (
            "import os,pathlib; "
            f"pathlib.Path(r'{marker}').write_text(os.environ.get('HARNESS_HOOK_EVENT','') + '|' + "
            "os.environ.get('HARNESS_HOOK_CONTEXT',''))"
        )
        command = f'"{sys.executable}" -c "{code}"'
        save_hooks_config(repo, {"hooks": {"PostEdit": [{"command": command, "matcher": "*"}]}})
        res = __import__("asyncio").run(
            run_lifecycle_hooks("PostEdit", repo, context={"agent_id": "coder"})
        )
        assert res["passed"] is True
        event_name, ctx_json = marker.read_text(encoding="utf-8").split("|", 1)
        assert event_name == "PostEdit"
        assert json.loads(ctx_json)["agent_id"] == "coder"


# ---------------------------------------------------------------------------
# 3. Hooks API endpoints
# ---------------------------------------------------------------------------

class TestHooksEndpoints:
    def test_get_put_and_evaluate(self, repo: Path) -> None:
        app = create_app(repo_path=repo, demo=True)
        with TestClient(app) as client:
            resp = client.get("/api/workspace/hooks")
            assert resp.status_code == 200
            assert resp.json()["permissions"] == {"allow": [], "ask": [], "deny": []}

            put = client.put(
                "/api/workspace/hooks",
                json={
                    "permissions": {
                        "allow": ["Bash(pytest:*)"],
                        "deny": ["Write(.env*)"],
                    },
                    "hooks": {"PreMerge": [{"command": _py_exit(0), "matcher": "*"}]},
                },
            )
            assert put.status_code == 200, put.text
            body = put.json()
            assert body["permissions"]["allow"] == ["Bash(pytest:*)"]
            assert body["permissions"]["deny"] == ["Write(.env*)"]
            assert body["hooks"]["PreMerge"] == [{"command": _py_exit(0), "matcher": "*"}]
            assert (repo / ".harness" / "hooks.json").is_file()

            ev = client.post(
                "/api/workspace/hooks/evaluate",
                json={"tool": "Write", "target": ".env.production"},
            )
            assert ev.status_code == 200
            assert ev.json() == {
                "decision": "deny",
                "matched_rule": "Write(.env*)",
                "descriptor": "Write(.env.production)",
            }

            ev2 = client.post(
                "/api/workspace/hooks/evaluate",
                json={"tool": "Bash", "target": "pytest -q"},
            )
            assert ev2.json()["decision"] == "allow"


class TestPreMergeHookGate:
    def _register_writer(self, client: TestClient, repo: Path) -> None:
        """Register a WORKTREE_WRITE agent so it gets a git worktree."""
        orchestrator = api_module._orchestrator
        assert orchestrator is not None
        cfg = AgentConfig(
            id="writer",
            name="Writer",
            role="writer",
            permission_profile=PermissionProfile.WORKTREE_WRITE,
        )

        async def register() -> None:
            await orchestrator.register_agent(cfg, MockAdapter(cfg, response_delay=0, enable_file_ops=False))

        client.portal.call(register)  # type: ignore[attr-defined]
        reg = orchestrator.get_agent("writer")
        assert reg is not None and reg.workdir, "writer should have a worktree"
        worktree = Path(reg.workdir)
        (worktree / "feature.txt").write_text("feature\n", encoding="utf-8")
        _git(worktree, "add", "feature.txt")
        _git(worktree, "commit", "-m", "add feature")

    def test_failing_premerge_hook_blocks_merge(self, repo: Path) -> None:
        app = create_app(repo_path=repo, demo=True)
        with TestClient(app) as client:
            self._register_writer(client, repo)
            save_hooks_config(
                repo,
                {"hooks": {"PreMerge": [{"command": _py_exit(5), "matcher": "*"}]}},
            )

            resp = client.post("/api/agents/writer/merge")
            assert resp.status_code == 400, resp.text
            detail = resp.json()["detail"]
            assert "PreMerge" in detail
            assert "exit 5" in detail or "(exit 5)" in detail

            # Merge must not have happened in the main repo.
            assert not (repo / "feature.txt").exists()

    def test_passing_premerge_hook_allows_merge(self, repo: Path) -> None:
        app = create_app(repo_path=repo, demo=True)
        with TestClient(app) as client:
            self._register_writer(client, repo)
            marker = repo / ".harness" / "premerge-ran.txt"
            code = f"import pathlib; pathlib.Path(r'{marker}').write_text('ran')"
            save_hooks_config(
                repo,
                {"hooks": {"PreMerge": [{"command": f'"{sys.executable}" -c "{code}"', "matcher": "*"}]}},
            )

            resp = client.post("/api/agents/writer/merge")
            assert resp.status_code == 200, resp.text
            assert resp.json()["status"] == "merged"
            assert (repo / "feature.txt").exists()
            assert marker.read_text(encoding="utf-8") == "ran"

    def test_no_hooks_configured_allows_merge(self, repo: Path) -> None:
        app = create_app(repo_path=repo, demo=True)
        with TestClient(app) as client:
            self._register_writer(client, repo)
            resp = client.post("/api/agents/writer/merge")
            assert resp.status_code == 200, resp.text


# ---------------------------------------------------------------------------
# 4. Shadow review
# ---------------------------------------------------------------------------

class TestShadowReview:
    def test_unknown_agent_404(self, repo: Path) -> None:
        app = create_app(repo_path=repo, demo=True)
        with TestClient(app) as client:
            resp = client.post("/api/workflows/shadow-review", json={"agent_id": "ghost"})
            assert resp.status_code == 404

    def test_reviews_repo_diff_and_reports_secrets(self, repo: Path) -> None:
        app = create_app(repo_path=repo, demo=True)
        with TestClient(app) as client:
            # READ_ONLY demo agents have no worktree, so the repo git diff is reviewed.
            # Commit a file then modify it so `git diff` shows added lines.
            (repo / "config.py").write_text("value = 1\n", encoding="utf-8")
            _git(repo, "add", "config.py")
            _git(repo, "commit", "-m", "add config")
            (repo / "config.py").write_text(
                f"value = 1\nTOKEN = '{FAKE_GHP}'\n", encoding="utf-8"
            )

            resp = client.post("/api/workflows/shadow-review", json={"agent_id": "coder"})
            assert resp.status_code == 200, resp.text
            data = resp.json()
            assert data["agent_id"] == "coder"
            assert data["reviewer_agent"] == "reviewer"
            assert data["diff_lines"] > 0
            types = {f["type"] for f in data["secret_findings"]}
            assert "GitHub token" in types
            # Raw secret must never be echoed back.
            assert all(FAKE_GHP not in f["snippet"] for f in data["secret_findings"])
            assert isinstance(data["review"], str) and data["review"]
            assert data["has_issues"] is True

    def test_explicit_reviewer_is_honoured(self, repo: Path) -> None:
        app = create_app(repo_path=repo, demo=True)
        with TestClient(app) as client:
            resp = client.post(
                "/api/workflows/shadow-review",
                json={"agent_id": "coder", "reviewer_agent": "coder"},
            )
            assert resp.status_code == 200, resp.text
            assert resp.json()["reviewer_agent"] == "coder"

            bad = client.post(
                "/api/workflows/shadow-review",
                json={"agent_id": "coder", "reviewer_agent": "ghost"},
            )
            assert bad.status_code == 404


# ---------------------------------------------------------------------------
# 5. Council mode
# ---------------------------------------------------------------------------

class _DelayedOpinionAdapter(MockAdapter):
    """Mock agent that echoes a stable opinion and tracks concurrency."""

    def __init__(self, config: AgentConfig, opinion: str, delay: float = 0.2) -> None:
        super().__init__(config, response_delay=0, enable_file_ops=False)
        self._opinion = opinion
        self._delay = delay

    async def send(self, prompt: str, session_id: str | None = None) -> AsyncIterator[AgentEvent]:
        await __import__("asyncio").sleep(self._delay)
        for chunk in self._opinion.split():
            yield AgentEvent(
                type=EventType.TOKEN,
                agent_id=self.config.id,
                task_id="",
                payload={"token": chunk + " "},
            )


class TestCouncil:
    def test_parallel_opinions_and_synthesis(self, repo: Path) -> None:
        app = create_app(repo_path=repo, demo=True)
        with TestClient(app) as client:
            orchestrator = api_module._orchestrator
            assert orchestrator is not None

            specs = [("alpha", "Ship a modular monolith."), ("beta", "Prefer small services.")]

            async def register() -> None:
                for aid, opinion in specs:
                    cfg = AgentConfig(
                        id=aid,
                        name=aid.title(),
                        role="architect",
                        permission_profile=PermissionProfile.READ_ONLY,
                    )
                    await orchestrator.register_agent(cfg, _DelayedOpinionAdapter(cfg, opinion))

            client.portal.call(register)  # type: ignore[attr-defined]

            start = time.time()
            resp = client.post(
                "/api/workflows/council",
                json={"prompt": "Monolith or microservices?", "agents": ["alpha", "beta"]},
            )
            elapsed = time.time() - start
            assert resp.status_code == 200, resp.text
            data = resp.json()

            assert data["status"] == "completed"
            assert data["prompt"] == "Monolith or microservices?"
            opinions = data["opinions"]
            assert len(opinions) == 2
            by_id = {op["agent_id"]: op for op in opinions}
            assert "modular monolith" in by_id["alpha"]["opinion"]
            assert "small services" in by_id["beta"]["opinion"]
            assert all(op["agent_name"] and op["duration_s"] >= 0 for op in opinions)
            # Both 0.2s agents should finish in roughly one round trip when parallel.
            assert elapsed < 1.5
            assert data["synthesis"]

            council_id = data["council_id"]
            fetched = client.get(f"/api/workflows/council/{council_id}")
            assert fetched.status_code == 200
            assert fetched.json()["council_id"] == council_id
            assert len(fetched.json()["opinions"]) == 2

    def test_defaults_to_registered_agents(self, repo: Path) -> None:
        app = create_app(repo_path=repo, demo=True)
        with TestClient(app) as client:
            resp = client.post("/api/workflows/council", json={"prompt": "Tabs or spaces?"})
            assert resp.status_code == 200, resp.text
            ids = {op["agent_id"] for op in resp.json()["opinions"]}
            assert {"coder", "reviewer"} <= ids
            assert resp.json()["synthesis"]

    def test_rejects_unknown_agent_and_unknown_council(self, repo: Path) -> None:
        app = create_app(repo_path=repo, demo=True)
        with TestClient(app) as client:
            bad = client.post(
                "/api/workflows/council",
                json={"prompt": "Q", "agents": ["coder", "ghost"]},
            )
            assert bad.status_code == 404
            missing = client.get("/api/workflows/council/does-not-exist")
            assert missing.status_code == 404


# ---------------------------------------------------------------------------
# 6. Slash commands exposure
# ---------------------------------------------------------------------------

def test_slash_commands_include_council_and_shadow_review(repo: Path) -> None:
    app = create_app(repo_path=repo, demo=True)
    with TestClient(app) as client:
        cmds = {c["name"]: c for c in client.get("/api/commands").json()["commands"]}
        assert cmds["/council"]["description"] == (
            "Ask multiple agents in parallel and synthesize a unified architectural decision"
        )
        assert cmds["/shadow-review"]["description"] == (
            "Run silent bug & security scan on current worktree diff"
        )
