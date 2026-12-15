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

### Phase 5 — Daily Usability & UX Polish ✅
1. **Open Repo / Workspace Picker (`desktop/` + `server/api.py`):** ✅
   - Added an "Open Repo" button in the sidebar using Electron's native folder picker (`dialog.showOpenDialog`) and a `POST /api/workspace` endpoint to switch the active Git repository cleanly without restarting the app.
2. **Markdown Rendering & Code Copy Buttons (`desktop/renderer/`):** ✅
   - Added zero-dependency XSS-safe `markdown.js` + `markdown.css` rendering headings, bold/italic, bullet/ordered lists, GFM tables, safe links, and fenced code blocks with one-click "Copy" buttons.
3. **Session History & Task Switcher (`server/api.py` + `desktop/renderer/`):** ✅
   - Exposed `GET /api/tasks`, `POST /api/tasks`, `GET /api/tasks/{task_id}/messages`, and `POST /api/tasks/{task_id}/select` from SQLite with a sidebar session switcher and "+ New" button.
4. **Live Thinking & Usage Bar (`antigravity.py`, `opencode.py`, `desktop/renderer/`):** ✅
   - Surfaced token usage / elapsed duration badges on completed agent cards and added an Auto-refresh toggle to the Diff drawer.
5. **Cleanup Python 3.13 Deprecation Warnings (`models.py`, `db.py`, `orchestrator.py`):** ✅
   - Replaced `datetime.utcnow()` with timezone-aware `datetime.now(UTC)` and configured `asyncio_default_fixture_loop_scope = "function"` so `pytest` runs with zero warnings.

### Phase 6 — Packaging & Portfolio Release
1. **Windows Installer Packaging:** ✅ Configured PyInstaller (`harness-mesh-server.spec`) + `electron-builder` (`desktop/package.json`) + `scripts/build_windows.ps1` to produce standalone NSIS Installer (`HarnessMesh Setup 0.2.0.exe`) and Portable (`HarnessMesh-0.2.0-Portable.exe`) with bundled backend & MCP binary.
2. **Portfolio Showcase:** Capture Desktop App screenshots & short demo GIF, update `README.md`, and tag `v0.2.0` on GitHub.


---

## Long-Term Roadmap (v0.3.0+ — Antigravity & Claude Code Grade Polish)

### Kullanıcı İstekleri (Core UX)
- ✅ **Mesaj Alıntılama (`Quote Ctrl+L`):** Herhangi bir ajan veya kullanıcı mesajında metin seçince Antigravity tarzı yüzen `Quote Ctrl+L | Copy` barı + mesaj kartlarında `❝` butonu + composer üstü alıntı önizleme barı + blockquote içi `@mention` izolasyonu.
- **Antigravity / Claude Code Tarzı UI/UX İyileştirmeleri:** Temiz görsel hiyerarşi, akıcı klavye akışı, düşük bilişsel yük.

### QA Audit & Stabilizasyon Backlog (`harness-ctl` + CDP Taraması) ✅
- ✅ **P0 — `GET /api/tasks/{id}/analytics` 404 Düzeltmesi:** Yeni oluşturulan task'larda analytics endpoint'inin 404 dönmesi doğrulandı ve unit test eklendi.
- ✅ **P0 — `GET /api/tasks/{id}/export` 404 Düzeltmesi:** Yeni oluşturulan task'larda Markdown export endpoint'inin 404 dönmesi doğrulandı ve unit test eklendi.
- ✅ **P0 — Kırık Frontend Route (`/api/worktree/{agentId}/checkpoint`):** `desktop/renderer/app.js` içindeki çağrı `POST /api/worktree/{agent_id}/checkpoints` (`{ label }`) ile hizalandı.
- ✅ **P1 — `app.js` Duplicate Fonksiyon Temizliği:** `handleSendMessage`, `handleRefreshDiff`, `renderDiff`, `loadWorkspaceFiles` ölü kopyaları kaldırıldı.
- ✅ **P1 — Eski DB Oturumlarında Hop Limiti Senkronizasyonu:** `POST /api/tasks/{task_id}/max-hops` + `db.update_task_max_hops` ve UI'da tek tık `∞` limit kaldırma eklendi.
- ✅ **P2 — Uzun Mesaj Kartlarında Aksiyon Barı Erişilebilirliği:** `.message-actions` `position: sticky` alt çubuğuna taşındı.

### Faz A — UI/UX Sadeleştirme, Backend→UI & Modülerleştirme ✅
1. **UI/UX Sadeleştirme & Micro-UX:** ✅
   - Sol Sidebar → `44px` Activity Bar (`Chats / Agents / Files / Workflows / Analytics`)
   - Canlı Alt Status Bar (maliyet `$`, hop eşik rengi, WS durumu, aktif ajan)
   - Ajan kartlarında renkli durum rozeti + tek satır aktif iş özeti + ajan bazlı maliyet barı
   - Katlanabilir Tool / Thinking Accordion kartlarında dosya yoluna tıklayınca Diff'e odaklanma
   - Tema (`Dark / Light / System`) + Yoğunluk (`Compact / Comfortable`) + Kısayol rehberi (`?`)
2. **Mevcut Backend'i UI'a Taşıma:** ✅
   - `.harness/hooks.json` (`allow / ask / deny` + lifecycle hooks) için UI ayar ekranı (`GET/PUT /api/hooks`, `modules/hooksModal.js`)
   - Onay kartında tek tık `"Always Allow (tool + path)"` butonu (`POST /api/hooks/always-allow`)
   - `budget.py` model routing önerisi tooltip'i (`GET /api/budget/recommendations`)
3. **Kademeli Modülerleştirme:** ✅
   - `desktop/renderer/app.js` → native ES Modules (`desktop/renderer/modules/*.js`, 9 modül)
   - `desktop/renderer/styles.css` → parçalı CSS modülleri (`desktop/renderer/styles/*.css`, 8 modül)
   - `src/harness_mesh/server/api.py` → FastAPI `APIRouter` modülleri (`src/harness_mesh/server/routers/{hooks,budget,analytics,worktree_ops,pty,workflows}.py`)

### Faz B — Derin Geliştirici Akışı ✅
- ✅ **Dosya / Hunk Bazlı Diff Merge & Revert:** `worktree.py` (`merge_files`, `revert_files`, `apply_hunk_patch`), `routers/worktree_ops.py` ve Diff panelinde dosya/hunk bazlı Merge & Revert butonları.
- ✅ **MCP Tool Genişletme:** `merge_worktree` eklendi (`src/harness_mesh/core/mcp_server.py`).
- ✅ **Verify-Until-Pass (`/goal`) UI İlerleme Kartı:** `GET /api/workflows/goals`, `POST /api/workflows/goal/{id}/stop` ve canlı `modules/goalCard.js` ilerleme kartı.

### Faz C — İleri Yetenekler ✅
- ✅ **Gerçek İnteraktif PTY Terminal:** `pty_manager.py` (`pywinpty` + async subprocess fallback, non-blocking graceful shutdown), `routers/pty.py` (`/api/pty/sessions`, `WS /api/pty/ws/{id}`) ve `modules/ptyTerminal.js` (`xterm.js` + ANSI-safe fallback).
- ✅ **Kaydedilebilir YAML Workflow Şablonları:** `.harness/workflows/*.yaml` CRUD (`GET/POST/PUT/DELETE/run`), paralel grup (`asyncio.gather`) + retry (`workflows.py`, `routers/workflows.py`, `modules/workflowTemplates.js`).
- ✅ **Windows Toast Bildirimleri & Tray Badge:** `desktop/main.js` + `preload.js` (`Tray`, taskbar badge, `notify-desktop`) + `modules/desktopNotifications.js`.

### Faz D — Akıllı Bağlam, Sınırsız Akış & Guardrail Evrimi ✅
1. ✅ **Varsayılan Hop Limitini Kaldırma (Unlimited Hops):**
   - Yeni Desktop oturumları `max_hops = 0` (sınırsız) açılır, UI'da `Hops: N` gösterilir; olası döngülerde kullanıcı `Kill All` / tek ajan `Stop` ile müdahale eder.
2. ✅ **Context Fidelity Meter & Kayan Pencere + Otomatik Sıkıştırma:**
   - `_build_inbox_prompt` token-duyarlı kayan pencere + otomatik özet; `GET /api/tasks/{id}/context`; `POST /api/tasks/{id}/compact` (`save_to_memory: true`); ajan kartları altında canlı `Bağlam: %X` çubuğu (`modules/contextMeter.js`).
3. ✅ **İlerleme İmzası (`Progress Signature`) Guardrail'i:**
   - `guardrails.py` `check_progress` (dosya/plan değişimi + novel token oranı) + `orchestrator.py` non-blocking `consolidate` yönlendirmesi.
4. ✅ **Diff ↔ Neden Halkası (`ⓘ` Hunk Context Badge):**
   - `POST /api/worktree/{agent_id}/hunk-context` + unified & split Diff hunk başlıklarında `ⓘ` rozeti ve mesaja atlama.
