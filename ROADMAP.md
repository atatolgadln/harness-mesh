# HarnessMesh — Phase Plan & Roadmap

## Completed Phases

### Phase 1 — Core Engine & Guardrails ✅
- Async SQLite message & task store with per-agent filtered inbox (`src/harness_mesh/core/db.py`, `models.py`)
- Guardrail engine: `max_hops`, ping-pong loop detection, pleasantry filter, 3-tier + Turbo permissions (`guardrails.py`)
- Isolated Git worktree manager: create, diff, merge, remove (`worktree.py`)
- Event-driven `Orchestrator` with leading `@mention` routing, auto-handoff from streamed output, and live permission switching (`orchestrator.py`)

### Phase 2 — Local MCP Server & Real Adapters ✅
- Local MCP server exposing `send_message`, `read_inbox`, `list_agents`, `update_task_status` (`mcp_server.py`)
- Official CLI/SDK adapters: `AntigravityAdapter` (`agy.exe` stream-json + SDK fallback), `CopilotAdapter`, `OpenCodeAdapter` (native `opencode.exe` JSON + thinking), `ClaudeCodeAdapter` (plugin-ready)
- Live MCP config generation (`.harness/mcp_config.json`) wired into both Desktop and TUI

### Phase 3 — Textual TUI (`harness-mesh`) ✅
- Styled dark terminal UI with `--demo` and live modes, `/perm`, `/diff`, `/merge`, `/resume`, `/kill` (`src/harness_mesh/tui/app.py`)

### Phase 4 — Electron Desktop App ✅
- Local-only FastAPI + WebSocket bridge (`127.0.0.1`) (`src/harness_mesh/server/api.py`)
- Electron 3-pane desktop app (`desktop/`): auto-spawns Python server, per-agent & global permissions (`Read Only`, `Worktree Write`, `Ask Approval`, `⚡ Turbo`), per-agent model selector, live streamed responses, collapsible Thinking box, live tool-call status pills, and auto-refreshing Worktree Diff & Merge panel.

---

## Upcoming Phases

### Phase 5 — Daily Usability & UX Polish (Current Focus)
1. **Open Repo / Workspace Picker (`desktop/` + `server/api.py`):**
   - Add an "Open Repo" button in the sidebar/header using Electron's native folder picker (`dialog.showOpenDialog`) and a `POST /api/workspace` endpoint to switch the active Git repository cleanly without restarting the app.
2. **Markdown Rendering & Code Copy Buttons (`desktop/renderer/`):**
   - Render headings, bold/italic, bullet lists, tables, and fenced code blocks cleanly in chat messages with one-click "Copy" buttons on code blocks.
3. **Session History & Task Switcher (`server/api.py` + `desktop/renderer/`):**
   - Expose `GET /api/tasks` and `GET /api/tasks/{task_id}/messages` from SQLite so users can view past sessions, switch tasks, or start a "New Session" from the sidebar.
4. **Live Thinking & Usage Bar (`antigravity.py`, `opencode.py`, `desktop/renderer/`):**
   - Surface token usage / elapsed duration badges on completed agent cards and allow toggling auto-diff refresh.
5. **Cleanup Python 3.13 Deprecation Warnings (`models.py`, `db.py`, `orchestrator.py`):**
   - Replace `datetime.utcnow()` with timezone-aware `datetime.now(UTC)` so `pytest` runs with zero warnings.

### Phase 6 — Packaging & Portfolio Release
1. **Windows Installer Packaging:** Configure `electron-builder` in `desktop/package.json` to produce a standalone Windows installer / portable `.exe`.
2. **Portfolio Showcase:** Capture Desktop App screenshots & short demo GIF, update `README.md`, and tag `v0.2.0` on GitHub.
