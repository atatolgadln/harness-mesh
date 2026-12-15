"""Tests for the auto-named, project-categorized chat sidebar.

Covers ``harness_mesh.core.session_index`` (title derivation and the
cross-project index) plus the related FastAPI endpoints (auto-naming,
rename/delete, grouped sessions).

Every test redirects the session index into ``tmp_path`` via
``HARNESS_SESSIONS_INDEX`` so the developer's real home directory is never
touched.
"""

from __future__ import annotations

import subprocess
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from harness_mesh.core.models import TaskCard
from harness_mesh.core.session_index import (
    DEFAULT_TITLE_PLACEHOLDERS,
    generate_auto_title,
    get_grouped_sessions,
    load_session_index,
    remove_task_from_index,
    sync_project_tasks,
)
from harness_mesh.server.api import create_app


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------
def _make_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@t.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=path, check=True)
    (path / "README.md").write_text("# Repo\n")
    subprocess.run(["git", "add", "README.md"], cwd=path, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=path, check=True)
    return path


@pytest.fixture
def index_env(monkeypatch, tmp_path):
    """Redirect the session index away from the user's home directory."""
    index_path = tmp_path / "idx.json"
    monkeypatch.setenv("HARNESS_SESSIONS_INDEX", str(index_path))
    return index_path


@pytest.fixture
def repos(tmp_path):
    """Two distinct git repositories for cross-project tests."""
    with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
        yield _make_repo(Path(a)), _make_repo(Path(b))


def _client(repo: Path) -> TestClient:
    return TestClient(create_app(repo_path=repo, demo=True))


# ---------------------------------------------------------------------------
# generate_auto_title
# ---------------------------------------------------------------------------
class TestGenerateAutoTitle:
    def test_strips_leading_mentions(self):
        assert generate_auto_title("@coder please fix the login bug") == "Please fix the login bug"

    def test_strips_command(self):
        assert generate_auto_title("/help how does auth work") == "How does auth work"

    def test_strips_file_tokens(self):
        assert generate_auto_title("@file:src/app.py implement retry logic") == "Implement retry logic"

    def test_strips_markdown(self):
        title = generate_auto_title("## Heading **bold** and `code`")
        assert "#" not in title and "*" not in title and "`" not in title
        assert title == "Heading bold and code"

    def test_uses_first_non_empty_line(self):
        assert generate_auto_title("\n\n   \nFix the parser\nsecond line") == "Fix the parser"

    def test_truncates_on_word_boundary(self):
        title = generate_auto_title("word " * 40, max_len=48)
        assert title.endswith("…")
        assert len(title) <= 49
        # No partial word before the ellipsis.
        assert "wor…" not in title
        assert title[:-1].endswith("word")

    def test_fallback_when_nothing_remains(self):
        assert generate_auto_title("") == "New Session"
        assert generate_auto_title("   \n\n") == "New Session"
        assert generate_auto_title("@coder") == "New Session"

    def test_capitalizes_first_letter(self):
        assert generate_auto_title("fix the parser")[0] == "F"

    def test_placeholders_constant(self):
        assert "Interactive Session" in DEFAULT_TITLE_PLACEHOLDERS
        assert "New Session" in DEFAULT_TITLE_PLACEHOLDERS
        assert "" in DEFAULT_TITLE_PLACEHOLDERS


# ---------------------------------------------------------------------------
# Auto-naming via POST /api/message
# ---------------------------------------------------------------------------
class TestAutoNaming:
    def test_first_message_renames_placeholder_title(self, repos, index_env):
        repo, _ = repos
        with _client(repo) as client:
            state = client.get("/api/state").json()
            assert state["active_task"]["title"] == "Interactive Session"

            resp = client.post("/api/message", json={"content": "Build the session sidebar"})
            assert resp.status_code == 200

            state = client.get("/api/state").json()
            assert state["active_task"]["title"] == "Build the session sidebar"

    def test_custom_title_not_overwritten(self, repos, index_env):
        repo, _ = repos
        with _client(repo) as client:
            created = client.post("/api/tasks", json={"title": "My Custom Chat"}).json()
            task_id = created["task"]["id"]

            resp = client.post("/api/message", json={"content": "This should not rename it"})
            assert resp.status_code == 200

            state = client.get("/api/state").json()
            assert state["active_task"]["id"] == task_id
            assert state["active_task"]["title"] == "My Custom Chat"
            assert task_id


# ---------------------------------------------------------------------------
# PATCH / DELETE /api/tasks/{id}
# ---------------------------------------------------------------------------
class TestTaskRename:
    def test_patch_renames_task(self, repos, index_env):
        repo, _ = repos
        with _client(repo) as client:
            task_id = client.get("/api/state").json()["active_task"]["id"]
            resp = client.patch(f"/api/tasks/{task_id}", json={"title": "Renamed Chat"})
            assert resp.status_code == 200
            assert resp.json()["task"]["title"] == "Renamed Chat"

            msgs = client.get(f"/api/tasks/{task_id}/messages").json()
            assert msgs["task"]["title"] == "Renamed Chat"

            index = load_session_index()
            entry = index["projects"][str(repo.resolve())]
            assert any(t["id"] == task_id and t["title"] == "Renamed Chat" for t in entry["tasks"])

    def test_patch_unknown_404(self, repos, index_env):
        repo, _ = repos
        with _client(repo) as client:
            resp = client.patch("/api/tasks/does-not-exist", json={"title": "X"})
            assert resp.status_code == 404

    def test_patch_validates_title_length(self, repos, index_env):
        repo, _ = repos
        with _client(repo) as client:
            task_id = client.get("/api/state").json()["active_task"]["id"]
            resp = client.patch(f"/api/tasks/{task_id}", json={"title": ""})
            assert resp.status_code == 422
            resp = client.patch(f"/api/tasks/{task_id}", json={"title": "x" * 200})
            assert resp.status_code == 422


class TestTaskDelete:
    def test_delete_deactivates_and_switches(self, repos, index_env):
        repo, _ = repos
        with _client(repo) as client:
            first_id = client.get("/api/state").json()["active_task"]["id"]
            # Give the first task a message so it has a real title.
            client.post("/api/message", json={"content": "First session work"})
            # Create a second task (now active).
            second = client.post("/api/tasks", json={"title": "Second"}).json()
            second_id = second["task"]["id"]
            assert client.get("/api/state").json()["active_task"]["id"] == second_id

            resp = client.delete(f"/api/tasks/{second_id}")
            assert resp.status_code == 200
            body = resp.json()
            assert body["status"] == "deleted"
            assert body["task_id"] == second_id
            # Switched to the newest remaining task.
            assert body["active_task_id"] == first_id
            assert client.get("/api/state").json()["active_task"]["id"] == first_id

            # Deleted task is gone from the DB.
            assert client.get(f"/api/tasks/{second_id}/messages").status_code == 404

            # And gone from the session index.
            index = load_session_index()
            entry = index.get("projects", {}).get(str(repo.resolve()), {})
            assert all(t["id"] != second_id for t in entry.get("tasks", []))

    def test_delete_last_task_creates_fresh_session(self, repos, index_env):
        repo, _ = repos
        with _client(repo) as client:
            task_id = client.get("/api/state").json()["active_task"]["id"]
            resp = client.delete(f"/api/tasks/{task_id}")
            assert resp.status_code == 200
            body = resp.json()
            assert body["active_task_id"] != task_id
            state = client.get("/api/state").json()
            assert state["active_task"]["id"] == body["active_task_id"]
            assert state["active_task"]["title"] == "Interactive Session"

    def test_delete_unknown_404(self, repos, index_env):
        repo, _ = repos
        with _client(repo) as client:
            resp = client.delete("/api/tasks/nope")
            assert resp.status_code == 404


# ---------------------------------------------------------------------------
# Cross-project index / GET /api/sessions/grouped
# ---------------------------------------------------------------------------
class TestSessionIndexModule:
    def test_sync_and_remove_round_trip(self, repos, index_env):
        repo_a, _ = repos
        task = TaskCard(title="Alpha chat", description="d")
        task.hop_count = 3
        sync_project_tasks(repo_a, [task])

        index = load_session_index()
        entry = index["projects"][str(repo_a.resolve())]
        assert entry["project_name"] == repo_a.resolve().name
        assert entry["tasks"][0]["id"] == task.id
        assert entry["tasks"][0]["hop_count"] == 3

        remove_task_from_index(repo_a, task.id)
        index = load_session_index()
        assert str(repo_a.resolve()) not in index["projects"]

    def test_creates_index_file_at_env_path(self, repos, index_env):
        repo_a, _ = repos
        sync_project_tasks(repo_a, [TaskCard(title="One", description="d")])
        assert index_env.exists()


class TestGroupedSessionsEndpoint:
    def test_groups_two_repos_with_active_first(self, repos, index_env):
        repo_a, repo_b = repos

        # Populate repo B's project entry through the index module.
        client_b = _client(repo_b)
        with client_b:
            client_b.get("/api/state")
            client_b.post("/api/message", json={"content": "Work in project B"})

        with _client(repo_a) as client_a:
            client_a.post("/api/message", json={"content": "Work in project A"})
            resp = client_a.get("/api/sessions/grouped")
            assert resp.status_code == 200
            data = resp.json()

        assert data["active_repo"] == str(repo_a.resolve())
        assert data["active_task_id"]
        projects = data["projects"]
        assert len(projects) >= 2

        active = projects[0]
        assert active["is_active"] is True
        assert active["repo_path"] == str(repo_a.resolve())
        assert active["project_name"] == repo_a.resolve().name
        assert all(isinstance(t["id"], str) for t in active["tasks"])

        paths = [p["repo_path"] for p in projects]
        assert str(repo_b.resolve()) in paths
        assert all(p["is_active"] is False for p in projects[1:])
        assert all(len(p["tasks"]) > 0 for p in projects)

    def test_get_grouped_sessions_function_orders_active_first(self, repos, index_env):
        repo_a, repo_b = repos
        # Seed repo B before A so A would otherwise be "older".
        sync_project_tasks(repo_b, [TaskCard(title="B chat", description="d")])
        active = TaskCard(title="A chat", description="d")

        result = get_grouped_sessions(repo_a, [active], active.id)
        assert result["active_task_id"] == active.id
        assert result["projects"][0]["repo_path"] == str(repo_a.resolve())
        assert result["projects"][0]["is_active"] is True
        assert [p["repo_path"] for p in result["projects"]].count(str(repo_a.resolve())) == 1

    def test_missing_project_directory_filtered(self, repos, index_env):
        repo_a, _ = repos
        ghost = repo_a.parent / "ghost-project"
        ghost.mkdir()
        sync_project_tasks(ghost, [TaskCard(title="Ghost", description="d")])
        ghost.rmdir()

        active = TaskCard(title="A chat", description="d")
        result = get_grouped_sessions(repo_a, [active], active.id)
        paths = {p["repo_path"] for p in result["projects"]}
        assert str(ghost.resolve()) not in paths
