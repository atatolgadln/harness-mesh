"""HarnessMesh Textual TUI application.

Provides a styled terminal workspace subscribing cleanly to the decoupled
Orchestrator event stream, supporting both zero-token ``--demo`` mode and live
mode with Antigravity, GitHub Copilot, OpenCode, and Claude Code adapters.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path
from typing import Any

from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.widgets import Button, Footer, Header, Input, RichLog, Static

from harness_mesh.core.adapters import (
    AntigravityAdapter,
    ClaudeCodeAdapter,
    CopilotAdapter,
    OpenCodeAdapter,
)
from harness_mesh.core.adapters.mock import MockAdapter
from harness_mesh.core.models import (
    AgentConfig,
    AgentEvent,
    AgentStatus,
    EventType,
    PermissionProfile,
    TaskCard,
)
from harness_mesh.core.mcp_server import write_mcp_config
from harness_mesh.core.orchestrator import Orchestrator
from harness_mesh.core.worktree import WorktreeManager

STATUS_ICONS: dict[str, str] = {
    AgentStatus.IDLE.value: "[green]●[/green]",
    AgentStatus.WORKING.value: "[yellow]◉[/yellow]",
    AgentStatus.WAITING_APPROVAL.value: "[magenta]▲[/magenta]",
    AgentStatus.PAUSED.value: "[orange1]⏸[/orange1]",
    AgentStatus.ERROR.value: "[red]✖[/red]",
}

PERMISSION_BADGES: dict[PermissionProfile, str] = {
    PermissionProfile.READ_ONLY: "[cyan]RO[/cyan]",
    PermissionProfile.WORKTREE_WRITE: "[green]WT[/green]",
    PermissionProfile.ASK_APPROVAL: "[yellow]ASK[/yellow]",
}


class HarnessMeshApp(App[None]):
    """Interactive terminal dashboard for multi-agent coding orchestration."""

    TITLE = "HarnessMesh"
    SUB_TITLE = "Multi-Agent Coding Harness"

    CSS = """
    Screen {
        background: #0f111a;
        color: #e2e8f0;
    }

    #workspace {
        height: 1fr;
    }

    #sidebar {
        width: 30;
        background: #141824;
        border-right: tall #252b3d;
        padding: 1;
    }

    #sidebar-title {
        text-style: bold;
        color: #7dd3fc;
        margin-bottom: 1;
    }

    #mode-badge {
        background: #1e293b;
        color: #a5f3fc;
        padding: 0 1;
        margin-bottom: 1;
    }

    #hop-counter {
        background: #1e293b;
        color: #fde68a;
        padding: 0 1;
        margin-bottom: 1;
    }

    #agent-list {
        height: 1fr;
        color: #cbd5e1;
    }

    #main-pane {
        width: 1fr;
        padding: 0 1;
    }

    #guardrail-banner {
        display: none;
        height: auto;
        background: #451a03;
        border: tall #f59e0b;
        padding: 0 1;
        margin: 1 0 0 0;
    }

    #guardrail-banner.visible {
        display: block;
    }

    #guardrail-text {
        color: #fef3c7;
        margin-bottom: 1;
    }

    #guardrail-actions {
        height: auto;
    }

    #guardrail-actions Button {
        margin-right: 1;
    }

    #chat-feed {
        height: 1fr;
        background: #0b0d14;
        border: round #252b3d;
        padding: 0 1;
        margin: 1 0;
    }

    #diff-panel {
        display: none;
        width: 48;
        background: #111520;
        border-left: tall #252b3d;
        padding: 1;
    }

    #diff-panel.visible {
        display: block;
    }

    #diff-title {
        text-style: bold;
        color: #86efac;
        margin-bottom: 1;
    }

    #diff-view {
        height: 1fr;
        background: #090b10;
        border: round #252b3d;
    }

    #prompt-input {
        dock: bottom;
        margin: 0 1 1 1;
        border: tall #38bdf8;
        background: #141824;
    }
    """

    BINDINGS = [
        Binding("f2", "resume_task", "Resume (+4 Hops)"),
        Binding("f3", "kill_all", "Kill All"),
        Binding("f4", "toggle_diff", "Toggle Diff"),
        Binding("ctrl+q", "quit", "Quit"),
    ]

    def __init__(
        self,
        repo_path: Path | None = None,
        demo: bool = False,
        db_path: Path | None = None,
    ) -> None:
        super().__init__()
        self.repo_path = (repo_path or Path.cwd()).resolve()
        self.demo = demo
        self.db_path = db_path or (self.repo_path / ".harness" / "harness.db")
        self.worktree_manager = WorktreeManager(self.repo_path)
        self.orchestrator = Orchestrator(worktree_manager=self.worktree_manager)
        self.active_task: TaskCard | None = None
        self._token_buffers: dict[str, list[str]] = {}
        self._event_queue: asyncio.Queue[AgentEvent] = asyncio.Queue()

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        with Horizontal(id="workspace"):
            with Vertical(id="sidebar"):
                yield Static("HarnessMesh", id="sidebar-title")
                mode_label = "MODE: DEMO (Mock)" if self.demo else "MODE: LIVE"
                yield Static(mode_label, id="mode-badge")
                yield Static("Hops: 0 / 6", id="hop-counter")
                yield Static("Initializing agents...", id="agent-list")
            with Vertical(id="main-pane"):
                with Vertical(id="guardrail-banner"):
                    yield Static("Guardrail triggered", id="guardrail-text")
                    with Horizontal(id="guardrail-actions"):
                        yield Button("Resume (+4 Hops)", id="btn-resume", variant="success")
                        yield Button("Kill All", id="btn-kill", variant="error")
                yield RichLog(id="chat-feed", highlight=True, markup=True, wrap=True)
            with Vertical(id="diff-panel"):
                yield Static("Worktree Diff", id="diff-title")
                yield RichLog(id="diff-view", highlight=False, markup=True, wrap=False)
        yield Input(
            placeholder="Message @agent or run /help, /agents, /diff <agent>, /merge <agent>, /resume, /kill",
            id="prompt-input",
        )
        yield Footer()

    async def on_mount(self) -> None:
        """Initialize database, register agents, and subscribe to orchestrator events."""
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        mcp_config_path = self.db_path.parent / "mcp_config.json"
        write_mcp_config(self.db_path, mcp_config_path)
        self.orchestrator._mcp_config_path = str(mcp_config_path)
        await self.orchestrator.initialize(str(self.db_path))
        self.orchestrator.subscribe(self._enqueue_event)

        if self.demo:
            await self._register_demo_agents()
        else:
            await self._register_live_agents()

        agent_ids = [reg.config.id for reg in self.orchestrator.list_agents()]
        self.active_task = await self.orchestrator.create_task(
            title="Interactive Session",
            description=f"Workspace: {self.repo_path}",
            assigned_agents=agent_ids,
            max_hops=6,
        )

        self._refresh_sidebar()
        self.run_worker(self._consume_events(), exclusive=False)

        feed = self.query_one("#chat-feed", RichLog)
        mode_desc = "DEMO (zero-token MockAgents)" if self.demo else "LIVE (official local CLIs/SDKs)"
        feed.write(f"[bold cyan]HarnessMesh ready[/bold cyan] — {mode_desc}")
        feed.write(f"[dim]Workspace: {self.repo_path}[/dim]")
        feed.write("[dim]Type @<agent> <message> or /help for commands.[/dim]\n")
        self.query_one("#prompt-input", Input).focus()

    async def on_unmount(self) -> None:
        """Cleanly shut down agents and SQLite connections on exit."""
        self.orchestrator.unsubscribe(self._enqueue_event)
        await self.orchestrator.shutdown()

    def _enqueue_event(self, event: AgentEvent) -> None:
        """Thread/task-safe callback registered on Orchestrator."""
        self._event_queue.put_nowait(event)

    async def _register_demo_agents(self) -> None:
        """Register two MockAdapter agents for zero-token demos."""
        coder_cfg = AgentConfig(
            id="coder",
            name="Coder (Mock)",
            role="Implement features cleanly and ask @reviewer for review.",
            permission_profile=PermissionProfile.READ_ONLY,
            model="mock-coder",
        )
        reviewer_cfg = AgentConfig(
            id="reviewer",
            name="Reviewer (Mock)",
            role="Review code changes and reply to @coder with feedback.",
            permission_profile=PermissionProfile.READ_ONLY,
            model="mock-reviewer",
        )
        await self.orchestrator.register_agent(
            coder_cfg,
            MockAdapter(coder_cfg, response_delay=0.01, enable_file_ops=False),
        )
        await self.orchestrator.register_agent(
            reviewer_cfg,
            MockAdapter(reviewer_cfg, response_delay=0.01, enable_file_ops=False),
        )

    async def _register_live_agents(self) -> None:
        """Register official adapters (Antigravity, Copilot, OpenCode, Claude Code)."""
        live_specs: list[tuple[AgentConfig, Any]] = [
            (
                AgentConfig(
                    id="antigravity",
                    name="Antigravity",
                    role="Primary architect and implementation agent.",
                    permission_profile=PermissionProfile.READ_ONLY,
                    model="antigravity",
                ),
                AntigravityAdapter,
            ),
            (
                AgentConfig(
                    id="copilot",
                    name="GitHub Copilot",
                    role="Code reviewer, test writer, and implementation assistant.",
                    permission_profile=PermissionProfile.READ_ONLY,
                    model="copilot",
                ),
                CopilotAdapter,
            ),
            (
                AgentConfig(
                    id="opencode",
                    name="OpenCode",
                    role="Multi-model assistant via OpenCode CLI (Nemotron/Qwen/Ollama).",
                    permission_profile=PermissionProfile.READ_ONLY,
                    model="nvidia-nim/nvidia/nemotron-3-ultra-550b-a55b",
                ),
                OpenCodeAdapter,
            ),
            (
                AgentConfig(
                    id="claude",
                    name="Claude Code",
                    role="Plugin-ready Claude Code agent.",
                    permission_profile=PermissionProfile.READ_ONLY,
                    model="claude-code",
                ),
                ClaudeCodeAdapter,
            ),
        ]
        for cfg, adapter_cls in live_specs:
            await self.orchestrator.register_agent(cfg, adapter_cls(cfg))

    def _refresh_sidebar(self) -> None:
        """Update agent roster and hop counter in the left sidebar."""
        lines: list[str] = []
        for reg in self.orchestrator.list_agents():
            icon = STATUS_ICONS.get(reg.status.value, "●")
            perm = PERMISSION_BADGES.get(reg.config.permission_profile, "?")
            lines.append(f"{icon} [bold]@{reg.config.id}[/bold] ({perm})")
            lines.append(f"   [dim]{reg.status.value}[/dim]")
        self.query_one("#agent-list", Static).update("\n".join(lines) or "[dim]No agents[/dim]")

        if self.active_task:
            hop_text = f"Hops: {self.active_task.hop_count} / {self.active_task.max_hops}"
            if self.active_task.status == "paused":
                hop_text += " [bold red](PAUSED)[/bold red]"
            self.query_one("#hop-counter", Static).update(hop_text)

    async def _consume_events(self) -> None:
        """Render Orchestrator events live into the TUI."""
        feed = self.query_one("#chat-feed", RichLog)
        while True:
            event = await self._event_queue.get()
            if event.type == EventType.MESSAGE_POSTED:
                sender = event.payload.get("sender", event.agent_id)
                content = event.payload.get("content", "")
                color = "bright_cyan" if sender == "user" else "bright_green"
                feed.write(f"[bold {color}]{sender}[/bold {color}]: {content}")
            elif event.type == EventType.TOKEN:
                token = str(event.payload.get("token", ""))
                self._token_buffers.setdefault(event.agent_id, []).append(token)
            elif event.type == EventType.THOUGHT:
                thought = event.payload.get("thought", "")
                if thought:
                    feed.write(f"[dim italic][{event.agent_id} thought] {thought}[/dim italic]")
            elif event.type == EventType.TOOL_CALL:
                tool = event.payload.get("tool", "tool")
                feed.write(f"[yellow][{event.agent_id} tool][/yellow] {tool}")
            elif event.type == EventType.STATUS_CHANGED:
                if event.payload.get("status") == "idle" and event.agent_id in self._token_buffers:
                    full_text = "".join(self._token_buffers.pop(event.agent_id)).strip()
                    if full_text:
                        feed.write(f"[bold green]@{event.agent_id}[/bold green]: {full_text}")
                if self.active_task and "hop_count" in event.payload:
                    self.active_task.hop_count = int(event.payload["hop_count"])
                self._refresh_sidebar()
            elif event.type in (EventType.APPROVAL_REQUIRED, EventType.GUARDRAIL_TRIGGERED):
                reason = event.payload.get("details", {}).get("reason") or event.payload.get(
                    "reason", "Guardrail triggered"
                )
                if not event.payload.get("resolved"):
                    feed.write(f"[bold orange1][GUARDRAIL][/bold orange1] {reason}")
                    self._show_guardrail_banner(reason)
                self._refresh_sidebar()
            elif event.type == EventType.ERROR:
                err = event.payload.get("error", "Unknown error")
                feed.write(f"[bold red][ERROR {event.agent_id}][/bold red] {err}")
                self._refresh_sidebar()

    def _show_guardrail_banner(self, reason: str) -> None:
        banner = self.query_one("#guardrail-banner", Vertical)
        self.query_one("#guardrail-text", Static).update(f"Paused: {reason}")
        banner.add_class("visible")

    def _hide_guardrail_banner(self) -> None:
        self.query_one("#guardrail-banner", Vertical).remove_class("visible")

    async def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "btn-resume":
            await self.action_resume_task()
        elif event.button.id == "btn-kill":
            await self.action_kill_all()

    async def on_input_submitted(self, event: Input.Submitted) -> None:
        text = event.value.strip()
        event.input.value = ""
        if not text:
            return
        if text.startswith("/"):
            await self._handle_slash_command(text)
            return

        if not self.active_task:
            return

        # Run message dispatch in a worker so the UI stays responsive
        self.run_worker(self._dispatch_user_message(text), exclusive=False)

    async def _dispatch_user_message(self, text: str) -> None:
        feed = self.query_one("#chat-feed", RichLog)
        if not self.active_task:
            return
        try:
            await self.orchestrator.handle_user_message(self.active_task.id, text)
            refreshed = await self.orchestrator.get_task(self.active_task.id)
            if refreshed:
                self.active_task = refreshed
            self._refresh_sidebar()
        except Exception as exc:
            feed.write(f"[bold red]Dispatch error:[/bold red] {exc}")

    async def _handle_slash_command(self, raw: str) -> None:
        feed = self.query_one("#chat-feed", RichLog)
        parts = raw.split()
        cmd = parts[0].lower()
        arg = parts[1] if len(parts) > 1 else ""
        arg2 = parts[2] if len(parts) > 2 else ""

        if cmd == "/help":
            feed.write(
                "[bold cyan]Commands:[/bold cyan]\n"
                "  @<agent> <msg>  Route message to agent\n"
                "  /agents         List agents & permission profiles\n"
                "  /perm <agent> <read|write|ask>  Set agent permission profile\n"
                "  /diff <agent>   Show isolated worktree git diff\n"
                "  /merge <agent>  Merge agent worktree branch\n"
                "  /resume         Resume paused task (+4 hops) [F2]\n"
                "  /kill           Emergency stop all agents [F3]\n"
                "  /clear          Clear chat feed"
            )
        elif cmd == "/agents":
            for reg in self.orchestrator.list_agents():
                feed.write(
                    f"  @{reg.config.id} ({reg.config.name}) — "
                    f"status={reg.status.value}, perm={reg.config.permission_profile.value}"
                )
        elif cmd == "/perm":
            if not arg or arg2 not in ("read", "write", "ask"):
                feed.write("[yellow]Usage: /perm <agent> <read|write|ask>[/yellow]")
                return
            profile_map = {
                "read": PermissionProfile.READ_ONLY,
                "write": PermissionProfile.WORKTREE_WRITE,
                "ask": PermissionProfile.ASK_APPROVAL,
            }
            try:
                await self.orchestrator.set_agent_permission(arg, profile_map[arg2])
                feed.write(f"[green]Set @{arg} permission to {arg2.upper()}[/green]")
                self._refresh_sidebar()
            except Exception as exc:
                feed.write(f"[red]Permission error: {exc}[/red]")
        elif cmd == "/diff":
            if not arg:
                feed.write("[yellow]Usage: /diff <agent_id>[/yellow]")
                return
            await self._show_agent_diff(arg)
        elif cmd == "/merge":
            if not arg:
                feed.write("[yellow]Usage: /merge <agent_id>[/yellow]")
                return
            try:
                ok = await self.worktree_manager.merge_worktree(arg)
                msg = f"Merged @{arg} worktree." if ok else f"Could not merge @{arg}."
                feed.write(f"[green]{msg}[/green]" if ok else f"[red]{msg}[/red]")
            except Exception as exc:
                feed.write(f"[red]Merge error: {exc}[/red]")
        elif cmd == "/resume":
            await self.action_resume_task()
        elif cmd == "/kill":
            await self.action_kill_all()
        elif cmd == "/clear":
            feed.clear()
        else:
            feed.write(f"[yellow]Unknown command: {cmd}. Type /help.[/yellow]")

    async def _show_agent_diff(self, agent_id: str) -> None:
        diff_panel = self.query_one("#diff-panel", Vertical)
        diff_view = self.query_one("#diff-view", RichLog)
        diff_panel.add_class("visible")
        diff_view.clear()
        self.query_one("#diff-title", Static).update(f"Worktree Diff: @{agent_id}")
        try:
            diff_text = await self.worktree_manager.get_diff(agent_id)
            diff_view.write(diff_text or "[dim](no changes in worktree)[/dim]")
        except Exception as exc:
            diff_view.write(f"[red]Diff unavailable: {exc}[/red]")

    async def action_resume_task(self) -> None:
        feed = self.query_one("#chat-feed", RichLog)
        if not self.active_task:
            return
        resumed = await self.orchestrator.resume_task(self.active_task.id, extra_hops=4)
        if resumed:
            self.active_task = resumed
            self._hide_guardrail_banner()
            self._refresh_sidebar()
            feed.write(
                f"[green]Task resumed (+4 hops, max={resumed.max_hops}).[/green]"
            )
        else:
            feed.write("[dim]Task is not currently paused.[/dim]")

    async def action_kill_all(self) -> None:
        await self.orchestrator.kill_all()
        self._hide_guardrail_banner()
        self._refresh_sidebar()

    def action_toggle_diff(self) -> None:
        self.query_one("#diff-panel", Vertical).toggle_class("visible")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments for the ``harness-mesh`` command."""
    parser = argparse.ArgumentParser(
        prog="harness-mesh",
        description="HarnessMesh — Multi-Agent Coding Harness & Orchestrator TUI",
    )
    parser.add_argument(
        "--demo",
        action="store_true",
        help="Start in zero-token demo mode with 2 MockAdapter agents (coder & reviewer).",
    )
    parser.add_argument(
        "--repo",
        type=Path,
        default=Path.cwd(),
        help="Path to the target Git repository (defaults to current directory).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    """Entry point for the ``harness-mesh`` CLI."""
    args = parse_args(argv)
    app = HarnessMeshApp(repo_path=args.repo, demo=args.demo)
    app.run()


if __name__ == "__main__":
    main(sys.argv[1:])
