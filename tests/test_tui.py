"""Async Pilot smoke tests for the HarnessMesh Textual TUI."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from textual.widgets import Input, Static

from harness_mesh.tui.app import HarnessMeshApp, parse_args


def test_parse_args_defaults() -> None:
    args = parse_args([])
    assert args.demo is False
    assert isinstance(args.repo, Path)


def test_parse_args_demo_and_repo(tmp_path: Path) -> None:
    args = parse_args(["--demo", "--repo", str(tmp_path)])
    assert args.demo is True
    assert args.repo == tmp_path


@pytest.mark.asyncio
async def test_tui_demo_mount_and_commands(tmp_path: Path) -> None:
    """Mount HarnessMeshApp in --demo mode and test /help, /agents, and F4 toggle."""
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    app = HarnessMeshApp(
        repo_path=tmp_path,
        demo=True,
        db_path=tmp_path / "test_tui.db",
    )

    async with app.run_test() as pilot:
        await pilot.pause()

        # Demo mode should register 'coder' and 'reviewer'
        agent_ids = {reg.config.id for reg in app.orchestrator.list_agents()}
        assert agent_ids == {"coder", "reviewer"}
        assert app.active_task is not None

        # Mode badge should indicate DEMO
        mode_badge = app.query_one("#mode-badge", Static)
        assert "DEMO" in str(mode_badge.render())

        # Run /help and /agents via Input widget
        prompt = app.query_one("#prompt-input", Input)
        prompt.value = "/help"
        await pilot.press("enter")
        await pilot.pause()

        prompt.value = "/agents"
        await pilot.press("enter")
        await pilot.pause()

        # Toggle diff panel with F4
        diff_panel = app.query_one("#diff-panel")
        assert not diff_panel.has_class("visible")
        await pilot.press("f4")
        await pilot.pause()
        assert diff_panel.has_class("visible")
