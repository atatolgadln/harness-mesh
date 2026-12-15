# HarnessMesh

> **Multi-Agent Coding Harness & Orchestrator** — Run **Antigravity**, **GitHub Copilot**, **OpenCode (Nemotron / Qwen / Ollama)**, and **Claude Code** together inside one controlled workspace, with `@mention` messaging, isolated Git worktrees, MCP coordination, and built-in anti-loop guardrails.

![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)
![License: MIT](https://img.shields.io/badge/license-MIT-green)
![UI: Textual TUI & Electron Desktop](https://img.shields.io/badge/UI-Textual%20TUI%20%26%20Electron-purple)

---

## Why HarnessMesh?

Running multiple AI coding agents on the same repository usually breaks down in four predictable ways. **HarnessMesh** solves all four at the architecture level:

| Problem | HarnessMesh Solution |
| :--- | :--- |
| **1. File Edit Collisions** | **Git Worktree Isolation** — Every write-enabled agent operates on its own branch (`harness/<agent>`) inside `.harness/worktrees/<agent>/`. Review diffs and merge cleanly when ready. |
| **2. Infinite Loops & Credit Burn** | **Router Guardrails** — All inter-agent messages pass through the Orchestrator with a configurable `max_hops` limit (default `6`), ping-pong detection (`>3` alternating turns), pleasantry-only loop filtering, and a one-key Kill Switch (`F3`). |
| **3. Unsafe Tool Execution** | **3-Tier Permission Profiles** — `READ_ONLY` (default), `WORKTREE_WRITE` (scoped to the agent's isolated worktree), and `ASK_APPROVAL` (human-in-the-loop confirmation). |
| **4. Context Pollution** | **Filtered Inbox + Task Cards** — Agents only wake when `@mention`ed and receive their role, active task summary, and unread inbox messages rather than the entire chat history. |

---

## Architecture

The core orchestration engine (`harness_mesh.core`) is completely decoupled from the presentation layer (`harness_mesh.tui`), so a future Desktop App can subscribe to the exact same async `AgentEvent` stream.

```mermaid
flowchart TD
    UI["Textual TUI (harness-mesh)<br/>(Desktop App Ready)"] <-->|Async Event Stream| ORCH["Orchestrator & Event Router"]
    ORCH <--> DB[("SQLite<br/>Messages, Tasks, Sessions")]
    ORCH <--> MCP["Local MCP Server<br/>send_message / read_inbox / list_agents / update_task_status"]
    ORCH --> GUARD["Guardrail Engine<br/>max_hops, Ping-Pong, Permissions"]
    ORCH --> WT["Git Worktree Manager<br/>Isolated Branches, Diff & Merge"]

    ORCH --> AGY["AntigravityAdapter<br/>(Official SDK / agy CLI)"]
    ORCH --> COP["CopilotAdapter<br/>(Official GitHub Copilot CLI)"]
    ORCH --> OC["OpenCodeAdapter<br/>(Nemotron / Qwen / Ollama)"]
    ORCH --> CLD["ClaudeCodeAdapter<br/>(Plugin-Ready Claude CLI)"]
```

---

## Quickstart

### 1. Install
```bash
git clone https://github.com/atatolgadln/harness-mesh.git
cd harness-mesh
python -m venv .venv
# Windows:
.venv\Scripts\activate
# macOS / Linux:
# source .venv/bin/activate

pip install -e ".[dev]"
```

### 2. Try Zero-Token Demo Mode (2 Mock Agents)
Test `@mention` handoffs, live streaming, hop-limit pausing, and resume controls without spending any AI credits:
```bash
harness-mesh --demo
```
Try typing in the prompt bar:
```text
@coder implement a clean hello function and ask @reviewer to check it
```

### 3. Run in Live Mode (Your Own Accounts)
HarnessMesh uses your existing local authenticated CLIs/SDKs (no extra API proxy, no OAuth token scraping):
```bash
harness-mesh --repo /path/to/your/git-repo
```

### 4. Run the Desktop App (Electron + FastAPI)
Launch the dark Fluent-styled Electron desktop UI with live token streaming, XSS-safe Markdown rendering, usage/duration badges, and a worktree Diff/Merge drawer:
```bash
cd desktop
npm install
npm start            # Live mode
# or:
npm run start:demo   # Zero-token demo mode
```

---

## TUI Commands & Keybindings

| Command / Key | Action |
| :--- | :--- |
| `@<agent> <message>` | Route a message to a specific agent (e.g., `@antigravity`, `@copilot`, `@opencode`, `@claude`) |
| `/agents` | List registered agents, statuses, and permission profiles |
| `/diff <agent>` | Inspect the isolated git worktree diff for an agent |
| `/merge <agent>` | Merge an agent's worktree branch into the current branch |
| `/resume` or `F2` | Resume a guardrail-paused task (`+4` extra hops) |
| `/kill` or `F3` | Immediately stop all active agents |
| `F4` | Toggle the Worktree Diff side panel |
| `Ctrl+Q` | Quit HarnessMesh |

---

## Running Tests
```bash
pytest -v
```

---

## Roadmap
- [x] **Phase 1:** Decoupled core engine (`SQLite`, `Orchestrator`, `GuardrailEngine`, `WorktreeManager`, `MockAdapter`)
- [x] **Phase 2:** Local MCP server (`mcp_server.py`) & real adapters (`Antigravity`, `Copilot`, `OpenCode`, `Claude Code`)
- [x] **Phase 3:** Styled Textual TUI (`harness-mesh`) with `--demo` and live modes
- [x] **Phase 4:** Desktop App UI (Electron + FastAPI/WebSocket server) with live streaming, diff drawer, and worktree merge
- [x] **Phase 5:** XSS-safe Markdown renderer, OpenCode usage & duration metrics, and Python 3.13 deprecation cleanup
- [x] **Phase 6:** Desktop installer packaging (`electron-builder`) and end-to-end UX polish
- [x] **Phase B (Tier 1 — Quick Wins):** Live Approval Flow (`Ask Approval` UI), Worktree Management (Discard/Reset, Pre-Merge Conflict Check + Auto-Resolve), Dynamic Model Discovery + Manual Custom Model ID, Recent Workspaces sidebar

---

## Disclaimer
**HarnessMesh** is an independent, open-source orchestration project and is **not** affiliated with, endorsed by, or sponsored by Google, GitHub/Microsoft, or Anthropic. It interacts strictly with official, unmodified user-installed CLIs and SDKs using each tool's documented interfaces and never extracts or proxies OAuth tokens.
