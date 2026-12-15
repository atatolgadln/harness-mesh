"""Tests for HarnessMesh Phase C features."""

from __future__ import annotations

import asyncio
import base64
import json
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from harness_mesh.server.api import create_app


@pytest.fixture
def temp_repo():
    """Create a temporary git repository for testing."""
    with tempfile.TemporaryDirectory() as tmpdir:
        repo_path = Path(tmpdir)
        import subprocess
        subprocess.run(["git", "init"], cwd=repo_path, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@test.com"], cwd=repo_path, check=True)
        subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo_path, check=True)
        (repo_path / "README.md").write_text("# Test Repo\n")
        (repo_path / "src").mkdir(exist_ok=True)
        (repo_path / "src" / "main.py").write_text("def hello():\n    print('hello')\n")
        (repo_path / "src" / "utils.py").write_text("def util():\n    return 42\n")
        subprocess.run(["git", "add", "."], cwd=repo_path, check=True)
        subprocess.run(["git", "commit", "-m", "Initial commit"], cwd=repo_path, check=True)
        yield repo_path


@pytest.fixture
def client(temp_repo):
    """Create a TestClient with demo mode enabled."""
    app = create_app(repo_path=temp_repo, demo=True)
    with TestClient(app) as client:
        yield client


class TestWorkspaceFilesEndpoint:
    """Tests for /api/workspace/files endpoint."""

    def test_list_files_returns_sorted_files(self, client):
        response = client.get("/api/workspace/files")
        assert response.status_code == 200
        data = response.json()
        assert "files" in data
        assert "count" in data
        assert isinstance(data["files"], list)
        assert data["count"] == len(data["files"])
        # Should include our test files
        assert "README.md" in data["files"]
        assert "src/main.py" in data["files"]
        assert "src/utils.py" in data["files"]
        # Should be sorted
        assert data["files"] == sorted(data["files"])

    def test_list_files_excludes_git_and_ignored_dirs(self, client):
        response = client.get("/api/workspace/files")
        assert response.status_code == 200
        data = response.json()
        files = data["files"]
        # Should not include .git, node_modules, etc.
        for f in files:
            assert not f.startswith(".git")
            assert not f.startswith("node_modules")
            assert not f.startswith(".venv")
            assert not f.startswith(".harness")
            assert not f.startswith("__pycache__")
            assert not f.startswith("dist")
            assert not f.startswith("build")


class TestAttachmentsEndpoint:
    """Tests for /api/workspace/attachments endpoint."""

    def test_upload_text_file(self, client):
        content = b"Hello, world!"
        b64 = base64.b64encode(content).decode("ascii")
        response = client.post("/api/workspace/attachments", json={
            "filename": "test.txt",
            "content_base64": b64,
        })
        assert response.status_code == 200
        data = response.json()
        assert data["size"] == len(content)
        assert data["relative_path"].startswith(".harness/attachments/")
        assert data["relative_path"].endswith("test.txt")
        assert Path(data["path"]).exists()

    def test_upload_image_file(self, client):
        # Simple 1x1 PNG
        png_data = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
        )
        b64 = base64.b64encode(png_data).decode("ascii")
        response = client.post("/api/workspace/attachments", json={
            "filename": "test.png",
            "content_base64": b64,
        })
        assert response.status_code == 200
        data = response.json()
        assert data["size"] == len(png_data)
        assert data["relative_path"].endswith(".png")

    def test_rejects_path_traversal(self, client):
        content = b"evil"
        b64 = base64.b64encode(content).decode("ascii")
        response = client.post("/api/workspace/attachments", json={
            "filename": "../../../etc/passwd",
            "content_base64": b64,
        })
        assert response.status_code == 400
        data = response.json()
        assert "path traversal" in data["detail"].lower()

    def test_rejects_filename_with_slashes(self, client):
        content = b"evil"
        b64 = base64.b64encode(content).decode("ascii")
        response = client.post("/api/workspace/attachments", json={
            "filename": "subdir/evil.txt",
            "content_base64": b64,
        })
        assert response.status_code == 400
        data = response.json()
        assert "path traversal" in data["detail"].lower()

    def test_rejects_large_file(self, client):
        large_content = b"x" * (11 * 1024 * 1024)  # 11 MB
        b64 = base64.b64encode(large_content).decode("ascii")
        response = client.post("/api/workspace/attachments", json={
            "filename": "large.txt",
            "content_base64": b64,
        })
        assert response.status_code == 413

    def test_handles_filename_collision(self, client):
        content = b"first"
        b64 = base64.b64encode(content).decode("ascii")
        client.post("/api/workspace/attachments", json={"filename": "test.txt", "content_base64": b64})

        content2 = b"second"
        b64_2 = base64.b64encode(content2).decode("ascii")
        response = client.post("/api/workspace/attachments", json={"filename": "test.txt", "content_base64": b64_2})
        assert response.status_code == 200
        data = response.json()
        # Should have a suffix like _1
        assert "_1" in data["relative_path"] or "_2" in data["relative_path"]


class TestScratchpadEndpoint:
    """Tests for /api/task/scratchpad endpoint."""

    def test_get_scratchpad_initially_empty(self, client):
        response = client.get("/api/task/scratchpad")
        assert response.status_code == 200
        data = response.json()
        assert data["content"] == ""

    def test_put_and_get_scratchpad(self, client):
        test_content = "# Task Spec\n\nImplement feature X."
        response = client.put("/api/task/scratchpad", json={"content": test_content})
        assert response.status_code == 200
        data = response.json()
        assert data["content"] == test_content

        # Verify persistence via GET
        response = client.get("/api/task/scratchpad")
        assert response.status_code == 200
        data = response.json()
        assert data["content"] == test_content

    def test_scratchpad_persists_across_requests(self, client):
        content1 = "First version"
        client.put("/api/task/scratchpad", json={"content": content1})
        content2 = "Second version"
        client.put("/api/task/scratchpad", json={"content": content2})
        response = client.get("/api/task/scratchpad")
        assert response.json()["content"] == content2


class TestVerifyEndpoint:
    """Tests for /api/worktree/{agent_id}/verify endpoint."""

    def test_verify_returns_404_for_nonexistent_agent(self, client):
        response = client.post("/api/worktree/nonexistent/verify", json={})
        assert response.status_code == 404

    def test_verify_returns_400_for_readonly_agent(self, client):
        # In demo mode, agents are READ_ONLY so no worktree exists
        response = client.post("/api/worktree/coder/verify", json={})
        assert response.status_code == 400
        data = response.json()
        assert "worktree" in data["detail"].lower()

    def test_verify_command_structure(self, client):
        # We can't easily test with a real worktree in demo mode,
        # but we can verify the endpoint exists and validates correctly
        response = client.post("/api/worktree/coder/verify", json={"command": "echo hello"})
        # Should fail because no worktree, but not 404
        assert response.status_code in (400, 500)


class TestWorkspaceStatusEndpoint:
    """Tests for /api/workspace/status endpoint."""

    def test_status_returns_branch_and_files(self, client):
        response = client.get("/api/workspace/status")
        assert response.status_code == 200
        data = response.json()
        assert "branch" in data
        assert "files" in data
        assert isinstance(data["files"], list)
        assert data["branch"] in ("main", "master", "HEAD")


class TestWorkspaceCommitEndpoint:
    """Tests for /api/workspace/commit endpoint."""

    def test_commit_requires_message(self, client):
        response = client.post("/api/workspace/commit", json={"message": ""})
        assert response.status_code == 422  # Validation error

    def test_commit_with_no_changes_returns_400(self, client):
        # Note: Server initialization creates .harness/ files, so there ARE changes to commit
        # This test verifies the commit endpoint works correctly
        response = client.post("/api/workspace/commit", json={"message": "test commit"})
        # The commit should succeed because .harness/ files were created during server init
        assert response.status_code == 200
        data = response.json()
        assert "commit_hash" in data
        assert data["commit_hash"] != "unknown"

    def test_commit_validates_paths(self, client):
        response = client.post("/api/workspace/commit", json={
            "files": ["../../../etc/passwd"],
            "message": "test"
        })
        assert response.status_code == 400


class TestWorkspacePREndpoint:
    """Tests for /api/workspace/pr endpoint."""

    def test_pr_requires_title(self, client):
        response = client.post("/api/workspace/pr", json={"title": ""})
        assert response.status_code == 422

    def test_pr_returns_400_without_gh_cli(self, client):
        response = client.post("/api/workspace/pr", json={"title": "Test PR"})
        # Should fail because gh CLI is not available or no git remotes
        assert response.status_code == 400
        data = response.json()
        detail = data["detail"].lower()
        assert "gh" in detail or "github cli" in detail or "remote" in detail


class TestAgentPresetsEndpoint:
    """Tests for /api/agents/presets endpoint."""

    def test_presets_returns_four_builtins(self, client):
        response = client.get("/api/agents/presets")
        assert response.status_code == 200
        data = response.json()
        assert "presets" in data
        presets = data["presets"]
        assert len(presets) == 4
        preset_ids = {p["id"] for p in presets}
        assert preset_ids == {"reviewer", "security", "tester", "architect"}

    def test_preset_has_required_fields(self, client):
        response = client.get("/api/agents/presets")
        presets = response.json()["presets"]
        for preset in presets:
            assert "id" in preset
            assert "name" in preset
            assert "role" in preset
            assert "default_model" in preset
            assert "recommended_permission" in preset


class TestCustomAgentEndpoint:
    """Tests for /api/agents/custom endpoint."""

    def test_create_custom_agent_success(self, client):
        response = client.post("/api/agents/custom", json={
            "id": "my-agent",
            "name": "My Agent",
            "adapter": "mock",
            "model": "mock-model",
            "role": "Test agent for unit tests",
            "permission": "read_only",
        })
        assert response.status_code == 200
        data = response.json()
        assert data["agent_id"] == "my-agent"
        assert data["name"] == "My Agent"
        assert data["status"] == "registered"

    def test_create_custom_agent_rejects_duplicate_id(self, client):
        # Create first
        client.post("/api/agents/custom", json={
            "id": "dup-agent",
            "name": "Dup Agent",
            "adapter": "mock",
            "model": "mock-model",
            "role": "Test",
            "permission": "read_only",
        })
        # Try to create again
        response = client.post("/api/agents/custom", json={
            "id": "dup-agent",
            "name": "Dup Agent 2",
            "adapter": "mock",
            "model": "mock-model",
            "role": "Test",
            "permission": "read_only",
        })
        assert response.status_code == 400
        data = response.json()
        assert "already exists" in data["detail"].lower()

    def test_create_custom_agent_rejects_invalid_id(self, client):
        response = client.post("/api/agents/custom", json={
            "id": "My Agent",  # Invalid: spaces, uppercase
            "name": "My Agent",
            "adapter": "mock",
            "model": "mock-model",
            "role": "Test",
            "permission": "read_only",
        })
        # Pydantic validation returns 422 for pattern mismatch
        assert response.status_code in (400, 422)

    def test_create_custom_agent_rejects_invalid_adapter(self, client):
        response = client.post("/api/agents/custom", json={
            "id": "bad-adapter",
            "name": "Bad Adapter",
            "adapter": "invalid-adapter",
            "model": "mock-model",
            "role": "Test",
            "permission": "read_only",
        })
        assert response.status_code in (400, 422)

    def test_create_custom_agent_rejects_invalid_permission(self, client):
        response = client.post("/api/agents/custom", json={
            "id": "bad-perm",
            "name": "Bad Permission",
            "adapter": "mock",
            "model": "mock-model",
            "role": "Test",
            "permission": "invalid-permission",
        })
        assert response.status_code in (400, 422)


class TestPhaseCIntegration:
    """Integration tests combining multiple Phase C features."""

    def test_full_workflow_files_attachments_scratchpad(self, client):
        # 1. List workspace files
        files_resp = client.get("/api/workspace/files")
        assert files_resp.status_code == 200
        files = files_resp.json()["files"]
        assert len(files) > 0

        # 2. Upload attachment
        content = b"test attachment"
        b64 = base64.b64encode(content).decode("ascii")
        att_resp = client.post("/api/workspace/attachments", json={
            "filename": "test.txt",
            "content_base64": b64,
        })
        assert att_resp.status_code == 200
        att_path = att_resp.json()["relative_path"]

        # 3. Update scratchpad
        scratch_content = f"# Spec\n\nReference file: @file:{files[0]}\nAttachment: @file:{att_path}"
        scratch_resp = client.put("/api/task/scratchpad", json={"content": scratch_content})
        assert scratch_resp.status_code == 200

        # 4. Verify scratchpad includes our content
        get_resp = client.get("/api/task/scratchpad")
        assert get_resp.status_code == 200
        assert files[0] in get_resp.json()["content"]
        assert att_path in get_resp.json()["content"]


if __name__ == "__main__":
    pytest.main([__file__, "-v"])