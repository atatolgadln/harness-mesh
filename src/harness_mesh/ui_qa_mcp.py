"""Dedicated UI QA MCP Server for HarnessMesh.

Spawns the Electron desktop app with an isolated ``--user-data-dir`` and a
remote debugging port, then drives it over the Chrome DevTools Protocol (CDP)
to audit layout overlaps, clipping, state anomalies, console errors, and
failed network requests.

Exposes an MCP server (``harness-mesh-ui-qa``) with tools:
    launch_app, close_app, audit_layout, click_and_audit, capture_screenshot,
    full_ui_sweep

CLI usage::

    python -m harness_mesh.ui_qa_mcp                       # run stdio MCP server
    python -m harness_mesh.ui_qa_mcp --sweep --out <dir>   # full UI sweep
    python -m harness_mesh.ui_qa_mcp --print-config        # MCP config snippet
"""

from __future__ import annotations

import argparse
import asyncio
import atexit
import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from mcp.server import MCPServer

# Create the MCP server instance
mcp = MCPServer("harness-mesh-ui-qa")

# ---------------------------------------------------------------------------
# Global state for the managed Electron process
# ---------------------------------------------------------------------------

_app_proc: subprocess.Popen[bytes] | None = None
_app_user_data_dir: str | None = None
_app_cdp_port: int | None = None
_app_demo: bool = True


def _repo_root() -> Path:
    """Locate the repository root (contains the ``desktop/`` and ``src/`` dirs)."""
    candidates = [Path.cwd().resolve()]
    here = Path(__file__).resolve()
    candidates.extend(here.parents)
    for candidate in candidates:
        if (candidate / "desktop" / "package.json").exists():
            return candidate
    # Fallback: src/harness_mesh/ui_qa_mcp.py -> up 3 levels
    return here.parents[3] if len(here.parents) > 3 else Path.cwd().resolve()


def _desktop_dir() -> Path:
    return _repo_root() / "desktop"


def _electron_executable() -> Path:
    """Resolve the local Electron binary (electron.exe preferred on Windows)."""
    desktop = _desktop_dir()
    candidates = [
        desktop / "node_modules" / "electron" / "dist" / "electron.exe",
        desktop / "node_modules" / ".bin" / "electron.exe",
        desktop / "node_modules" / ".bin" / "electron.cmd",
        desktop / "node_modules" / ".bin" / "electron",
    ]
    for cand in candidates:
        if cand.exists():
            return cand
    raise FileNotFoundError(
        f"Electron executable not found under {desktop / 'node_modules'}. "
        "Run `npm install` in desktop/ first."
    )


def _build_opener(url: str) -> urllib.request.OpenerDirector:
    """Build a urllib opener that bypasses environment proxies for loopback hosts."""
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    if host in {"127.0.0.1", "localhost", "::1"}:
        return urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener()


def _resolve_safe_output_path(raw_path: str, base_dir: Path | None = None) -> Path:
    """Resolve an output path confined to ``.harness/ui_qa/`` or temp ``harness-mesh-ui-qa/``.

    Rejects empty paths, symlinks (on the target or intermediate components
    within the allowed root), and paths outside the two permitted roots.
    """
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise ValueError("Output path must be a non-empty string.")

    repo_root_qa = (_repo_root() / ".harness" / "ui_qa").resolve()
    temp_root_qa = (Path(tempfile.gettempdir()) / "harness-mesh-ui-qa").resolve()
    allowed_roots = (repo_root_qa, temp_root_qa)

    raw = Path(raw_path).expanduser()
    if raw.is_absolute():
        candidate = raw
    else:
        anchor = base_dir.expanduser().resolve() if base_dir is not None else repo_root_qa
        candidate = anchor / raw

    resolved = candidate.resolve()
    matched_root: Path | None = None
    for root in allowed_roots:
        if resolved == root or resolved.is_relative_to(root):
            matched_root = root
            break

    if matched_root is None:
        raise ValueError(
            f"Output path '{raw_path}' must reside inside '{repo_root_qa}' or '{temp_root_qa}'."
        )

    if matched_root.is_symlink():
        raise ValueError(f"Output root '{matched_root}' must not be a symlink.")

    check_p = candidate
    while True:
        if check_p.is_symlink():
            raise ValueError(f"Output path '{raw_path}' must not contain symlinks ('{check_p}').")
        if check_p == matched_root or check_p.parent == check_p:
            break
        try:
            if check_p.resolve() == matched_root:
                break
        except OSError:
            pass
        check_p = check_p.parent

    return resolved


def _discover_cdp_target_sync(cdp_port: int, timeout: float = 5.0) -> dict[str, Any] | None:
    """Synchronously query ``/json`` and return the first page target, or None."""
    if not (1 <= cdp_port <= 65535):
        raise ValueError(f"Invalid cdp_port: {cdp_port}")
    if _app_proc is not None and _app_proc.poll() is None and _app_cdp_port is not None:
        if cdp_port != _app_cdp_port:
            raise ValueError(
                f"Refusing to connect to CDP port {cdp_port}; managed app is running on port {_app_cdp_port}"
            )
    url = f"http://127.0.0.1:{cdp_port}/json"
    opener = _build_opener(url)
    try:
        with opener.open(url, timeout=timeout) as resp:
            targets = json.loads(resp.read().decode("utf-8", errors="replace"))
    except Exception:
        return None
    if not isinstance(targets, list):
        return None
    for target in targets:
        if (
            isinstance(target, dict)
            and target.get("type") == "page"
            and target.get("webSocketDebuggerUrl")
            and not str(target.get("url", "")).startswith("devtools://")
        ):
            return target
    for target in targets:
        if isinstance(target, dict) and target.get("webSocketDebuggerUrl"):
            return target
    return None


async def _discover_cdp_target(cdp_port: int, timeout: float = 5.0) -> dict[str, Any]:
    """Async wrapper around CDP target discovery (runs blocking HTTP in a thread)."""
    target = await asyncio.to_thread(_discover_cdp_target_sync, cdp_port, timeout)
    if target is None:
        raise RuntimeError(
            f"No CDP page target found at http://127.0.0.1:{cdp_port}/json"
        )
    return target


def _kill_process_tree(proc: subprocess.Popen[bytes]) -> None:
    """Kill a process tree (blocking helper, invoked via asyncio.to_thread)."""
    pid = proc.pid
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                capture_output=True,
                timeout=10,
                check=False,
            )
        except Exception:
            pass
    else:
        try:
            import signal

            os.killpg(os.getpgid(pid), signal.SIGTERM)
            time.sleep(0.5)
            os.killpg(os.getpgid(pid), signal.SIGKILL)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
    try:
        proc.wait(timeout=5)
    except Exception:
        pass


@atexit.register
def _atexit_cleanup() -> None:
    """Best-effort synchronous cleanup of the spawned Electron process at exit."""
    global _app_proc, _app_user_data_dir
    proc = _app_proc
    if proc is not None and proc.poll() is None:
        try:
            _kill_process_tree(proc)
        except Exception:
            pass
    _app_proc = None
    if _app_user_data_dir:
        shutil.rmtree(_app_user_data_dir, ignore_errors=True)
        _app_user_data_dir = None


# ---------------------------------------------------------------------------
# CDP session helper
# ---------------------------------------------------------------------------

class _CdpSession:
    """Thin CDP client over websockets with event capture (console/network)."""

    def __init__(self, ws_url: str) -> None:
        self.ws_url = ws_url
        self._ws: Any = None
        self._msg_id = 0
        self.console_errors: list[str] = []
        self.failed_requests: list[dict[str, Any]] = []
        self._reading = False

    async def __aenter__(self) -> "_CdpSession":
        import websockets

        self._ws = await websockets.connect(self.ws_url, max_size=50 * 1024 * 1024)
        await self.call("Runtime.enable")
        await self.call("Console.enable")
        await self.call("Network.enable")
        await self.call("Page.enable")
        return self

    async def __aexit__(self, *exc: Any) -> None:
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:
                pass
            self._ws = None

    def _handle_event(self, msg: dict[str, Any]) -> None:
        method = msg.get("method")
        params = msg.get("params") or {}
        if method == "Runtime.exceptionThrown":
            details = params.get("exceptionDetails") or {}
            exc = details.get("exception") or {}
            text = exc.get("description") or details.get("text") or "Uncaught exception"
            self.console_errors.append(str(text))
        elif method == "Runtime.consoleAPICalled":
            if params.get("type") == "error":
                args = params.get("args") or []
                text = " ".join(
                    str(a.get("value", a.get("description", ""))) for a in args if isinstance(a, dict)
                ).strip()
                self.console_errors.append(text or "console.error")
        elif method == "Console.messageAdded":
            entry = params.get("message") or {}
            if entry.get("level") == "error":
                self.console_errors.append(str(entry.get("text", "console error")))
        elif method == "Network.responseReceived":
            resp = params.get("response") or {}
            status = resp.get("status")
            if isinstance(status, int) and status >= 400:
                self.failed_requests.append(
                    {"url": resp.get("url", ""), "status": status, "method": resp.get("method")}
                )
        elif method == "Network.loadingFailed":
            # Ignore aborted navigations/WS closes that are not HTTP failures.
            if params.get("type") in {"XHR", "Fetch", "Document", "Script", "Stylesheet", "Image"}:
                self.failed_requests.append(
                    {
                        "url": params.get("requestId", ""),
                        "status": 0,
                        "error": params.get("errorText", "loadingFailed"),
                    }
                )

    async def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """Send a CDP command and drain events until its response arrives."""
        self._msg_id += 1
        req_id = self._msg_id
        await self._ws.send(json.dumps({"id": req_id, "method": method, "params": params or {}}))
        while True:
            raw = await asyncio.wait_for(self._ws.recv(), timeout=30.0)
            msg = json.loads(raw)
            if msg.get("id") == req_id:
                if "error" in msg:
                    raise RuntimeError(f"CDP {method} error: {msg['error']}")
                result = msg.get("result", {})
                return result if isinstance(result, dict) else {}
            self._handle_event(msg)

    async def drain_events(self, timeout: float = 0.3) -> None:
        """Collect any pending CDP events (console/network) that arrived since last call."""
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                raw = await asyncio.wait_for(self._ws.recv(), timeout=remaining)
            except asyncio.TimeoutError:
                break
            except Exception:
                break
            try:
                msg = json.loads(raw)
            except Exception:
                continue
            if msg.get("id") is None:
                self._handle_event(msg)

    async def eval_js(self, expression: str) -> Any:
        res = await self.call(
            "Runtime.evaluate",
            {
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": True,
            },
        )
        if "exceptionDetails" in res:
            raise RuntimeError(f"JS exception: {res['exceptionDetails']}")
        return res.get("result", {}).get("value")


# ---------------------------------------------------------------------------
# Layout / state audit JS
# ---------------------------------------------------------------------------

_AUDIT_JS = r"""
(() => {
    const vw = window.innerWidth;
    const vh = window.innerHeight;
    const CHROME_SEL = '.status-bar, .titlebar, .activity-bar';
    const CONTENT_SEL = '.composer, .composer-footer, .composer-actions, button, input, .sidebar-footer, .diff-toolbar, .event-card';

    function rectOf(el) {
        const r = el.getBoundingClientRect();
        return { left: r.left, top: r.top, right: r.right, bottom: r.bottom, width: r.width, height: r.height };
    }
    function isVisible(el) {
        if (!el || !el.isConnected) return false;
        if (el.hidden) return false;
        const style = window.getComputedStyle(el);
        if (!style) return false;
        if (style.display === 'none' || style.visibility === 'hidden' || parseFloat(style.opacity || '1') === 0) return false;
        const r = el.getBoundingClientRect();
        if (r.width <= 0 || r.height <= 0) return false;
        return true;
    }
    function isVisibleDeep(el) {
        // Visible AND at least partially inside viewport AND not under a closed/hidden ancestor
        if (!isVisible(el)) return false;
        let p = el.parentElement;
        while (p && p !== document.documentElement) {
            if (p.hidden) return false;
            const ps = window.getComputedStyle(p);
            if (ps && (ps.display === 'none' || ps.visibility === 'hidden')) return false;
            // Off-canvas panels (e.g. a closed drawer translated fully outside the
            // viewport) are considered hidden, not clipped content.
            if (ps && ps.transform && ps.transform !== 'none') {
                const pr = p.getBoundingClientRect();
                if (pr.right <= 1 || pr.left >= vw - 1 || pr.bottom <= 1 || pr.top >= vh - 1) {
                    return false;
                }
            }
            p = p.parentElement;
        }
        const r = el.getBoundingClientRect();
        // Element itself fully outside the visible viewport is off-canvas (closed), not clipped.
        if (r.right <= 1 || r.left >= vw - 1 || r.bottom <= 1 || r.top >= vh - 1) return false;
        return true;
    }
    function label(el) {
        const id = el.id ? ('#' + el.id) : '';
        const cls = (typeof el.className === 'string' && el.className.trim())
            ? ('.' + el.className.trim().split(/\s+/).slice(0, 3).join('.')) : '';
        const tag = (el.tagName || '').toLowerCase();
        return tag + id + cls;
    }
    function interArea(a, b) {
        const x = Math.max(0, Math.min(a.right, b.right) - Math.max(a.left, b.left));
        const y = Math.max(0, Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top));
        return x * y;
    }
    function isAncestor(anc, el) {
        return anc !== el && (anc.contains(el) || el.contains(anc));
    }

    // ---- (a) Overlaps: fixed/sticky chrome vs visible interactive/content ----
    const overlaps = [];
    const chromeEls = Array.from(document.querySelectorAll(CHROME_SEL)).filter(isVisible);
    const contentEls = Array.from(document.querySelectorAll(CONTENT_SEL)).filter(isVisible);

    // A full-screen modal overlay covering the viewport is intentional and
    // excludes the underlying chrome/content from overlap findings.
    const openModalOverlays = Array.from(document.querySelectorAll('.modal-overlay.visible')).filter(isVisible);
    function underOpenModal(el) {
        return openModalOverlays.some(m => m === el || m.contains(el));
    }

    for (const chrome of chromeEls) {
        const cr = rectOf(chrome);
        for (const el of contentEls) {
            if (isAncestor(chrome, el)) continue;
            if (chrome.contains(el) || el.contains(chrome)) continue;
            if (underOpenModal(el) && !openModalOverlays.some(m => m === chrome || m.contains(chrome))) continue;
            // Ignore elements inside a parent that is itself inside the chrome
            if (el.closest && el.closest(CHROME_SEL) && el.closest(CHROME_SEL) !== chrome) continue;
            const er = rectOf(el);
            const area = interArea(cr, er);
            if (area > 4) {
                overlaps.push({
                    chrome: label(chrome),
                    target: label(el),
                    area: Math.round(area * 100) / 100,
                    chromeRect: cr,
                    targetRect: er,
                });
            }
        }
    }

    // ---- (b) Offscreen / clipped controls ----
    const offscreen = [];
    const INTERACTIVE_SEL = 'button, input, select, textarea, a[href], [role="button"], [role="tab"], [tabindex]';
    const controls = Array.from(document.querySelectorAll(INTERACTIVE_SEL)).filter(isVisibleDeep);
    for (const el of controls) {
        if (underOpenModal(el)) continue;
        const r = rectOf(el);
        const clippedPastViewport =
            (r.bottom > vh + 1) || (r.right > vw + 1) || (r.left < -1) || (r.top < -1);
        // Check ancestor overflow containers. Scrollable ancestors (auto/scroll)
        // make overflow intentional scrolling; hidden/clip ancestors mean true clipping.
        let clippedByParent = false;
        let parentInfo = null;
        let scrollableAncestorX = false;
        let scrollableAncestorY = false;
        let p = el.parentElement;
        while (p && p !== document.documentElement && p !== document.body) {
            const ps = window.getComputedStyle(p);
            const ox = ps.overflowX, oy = ps.overflowY;
            const innerScrollX = scrollableAncestorX;
            const innerScrollY = scrollableAncestorY;
            const hidesX = ox === 'hidden' || ox === 'clip';
            const hidesY = oy === 'hidden' || oy === 'clip';
            const scrollsX = ox === 'auto' || ox === 'scroll';
            const scrollsY = oy === 'auto' || oy === 'scroll';
            if (scrollsX) scrollableAncestorX = true;
            if (scrollsY) scrollableAncestorY = true;
            if (hidesX || hidesY || scrollsX || scrollsY) {
                const pr = p.getBoundingClientRect();
                const outX = r.right > pr.right + 1 || r.left < pr.left - 1;
                const outY = r.bottom > pr.bottom + 1 || r.top < pr.top - 1;
                const cutX = outX && !scrollsX && !innerScrollX;
                const cutY = outY && !scrollsY && !innerScrollY;
                if (cutX || cutY) {
                    // If the clipped axis is scrollable somewhere below (we already
                    // walked from the element upward), it is scrolling not clipping.
                    const anyVisibleX = r.right > pr.left + 1 && r.left < pr.right - 1;
                    const anyVisibleY = r.bottom > pr.top + 1 && r.top < pr.bottom - 1;
                    // Only report elements partially visible inside the clipping container.
                    const visibleX = scrollsX ? true : anyVisibleX;
                    const visibleY = scrollsY ? true : anyVisibleY;
                    if (visibleX && visibleY && (cutX || cutY)) {
                        clippedByParent = true;
                        parentInfo = { parent: label(p), parentRect: rectOf(p), overflowX: ox, overflowY: oy };
                        break;
                    }
                    // Entirely outside a non-scrollable clipping container: scrolled/hidden.
                    if (!scrollsX && !scrollsY && !anyVisibleX && !anyVisibleY) {
                        break;
                    }
                }
            }
            p = p.parentElement;
        }
        if (clippedPastViewport || clippedByParent) {
            // Content inside a scrollable ancestor (overflow auto/scroll on the clipped
            // axis) is intentionally scrollable, not "clipped". Only report elements
            // cut off by non-scrollable overflow (hidden/clip) or outside the viewport.
            if (clippedByParent && parentInfo && !clippedPastViewport) {
                const scrollsX = parentInfo.overflowX === 'auto' || parentInfo.overflowX === 'scroll';
                const scrollsY = parentInfo.overflowY === 'auto' || parentInfo.overflowY === 'scroll';
                const clippedX = r.right > parentInfo.parentRect.right + 1 || r.left < parentInfo.parentRect.left - 1;
                const clippedY = r.bottom > parentInfo.parentRect.bottom + 1 || r.top < parentInfo.parentRect.top - 1;
                const onlyByScrollable = (!clippedX || scrollsX) && (!clippedY || scrollsY);
                if (onlyByScrollable) {
                    continue;
                }
            }
            // Elements inside open modals are audited in their own context; skip here.
            if (underOpenModal(el)) continue;
            offscreen.push({
                selector: label(el),
                rect: r,
                viewport: { width: vw, height: vh },
                clippedPastViewport,
                clippedByParent,
                parentInfo,
            });
        }
    }

    // ---- (c) State anomalies ----
    const stateAnomalies = [];

    // 1) Status bar "N working" while agent cards/roster show idle
    try {
        const sbAgents = document.getElementById('sbAgents');
        const statusText = sbAgents ? (sbAgents.textContent || '') : '';
        const workingMatch = statusText.match(/(\d+)\s+working/i);
        if (workingMatch && parseInt(workingMatch[1], 10) > 0) {
            const workingCards = document.querySelectorAll(
                '.event-card [data-status="working"], .event-card.working, [data-status="working"], .agent-status-badge[data-status="working"]'
            ).length;
            const allCards = document.querySelectorAll('.event-card, .agent-item').length;
            const idleCards = document.querySelectorAll(
                '[data-status="idle"], .agent-status-badge[data-status="idle"]'
            ).length;
            if (workingCards === 0 && idleCards > 0) {
                stateAnomalies.push({
                    type: 'status_bar_working_but_idle',
                    detail: `Status bar says "${statusText.trim()}" but no agent cards/roster show working state`,
                    statusText: statusText.trim(),
                    workingCards,
                    idleCards,
                    allCards,
                });
            }
        }
    } catch (e) {}

    // 2) Active toggle button (.active) whose target drawer/panel is hidden or collapsed
    try {
        const TOGGLE_TARGETS = {
            toggleDiffBtn: ['#diffDrawer', 'diffDrawer'],
            toggleSidebarBtn: ['#sidebar', 'sidebar'],
            scratchpadToggleBtn: ['#scratchpadPanel', 'scratchpadPanel'],
            terminalToggleBtn: ['#terminalDrawer', 'terminalDrawer'],
            prefsBtn: ['#uiPrefsPopover', 'uiPrefsPopover'],
        };
        for (const [btnId, [sel, id]] of Object.entries(TOGGLE_TARGETS)) {
            const btn = document.getElementById(btnId);
            if (!btn || !btn.classList.contains('active')) continue;
            const target = document.querySelector(sel) || document.getElementById(id);
            if (!target) continue;
            const r = target.getBoundingClientRect();
            const style = window.getComputedStyle(target);
            const collapsed = target.classList.contains('collapsed');
            const hidden = target.hidden || style.display === 'none' || style.visibility === 'hidden';
            const zeroSize = r.width <= 2 || r.height <= 2;
            if (hidden || collapsed || zeroSize) {
                stateAnomalies.push({
                    type: 'active_toggle_target_hidden',
                    detail: `Button #${btnId} is .active but target ${sel} is hidden/collapsed`,
                    button: '#' + btnId,
                    target: sel,
                    hidden,
                    collapsed,
                    width: r.width,
                    height: r.height,
                });
            }
        }
    } catch (e) {}

    // 3) Empty visible modal/drawer
    try {
        const containers = document.querySelectorAll('.modal, .drawer, .diff-drawer, .terminal-drawer, .scratchpad-panel');
        for (const c of containers) {
            if (!isVisible(c)) continue;
            const hasText = (c.textContent || '').trim().length > 0;
            const hasControls = c.querySelector('button, input, select, textarea, img, svg, canvas, pre, code, table') !== null;
            if (!hasText && !hasControls) {
                stateAnomalies.push({
                    type: 'empty_visible_modal_or_drawer',
                    detail: `Visible ${label(c)} is empty`,
                    selector: label(c),
                });
            }
        }
    } catch (e) {}

    // 4) Broken images
    try {
        const imgs = Array.from(document.querySelectorAll('img'));
        for (const img of imgs) {
            if (img.complete && img.naturalWidth === 0 && (img.getAttribute('src') || '').trim() !== '') {
                stateAnomalies.push({
                    type: 'broken_image',
                    detail: `Image failed to load: ${img.getAttribute('src')}`,
                    src: img.getAttribute('src'),
                    selector: label(img),
                });
            }
        }
    } catch (e) {}

    // 5) Duplicate DOM IDs
    try {
        const idCounts = {};
        document.querySelectorAll('[id]').forEach(el => {
            const id = el.id;
            if (!id) return;
            idCounts[id] = (idCounts[id] || 0) + 1;
        });
        for (const [id, count] of Object.entries(idCounts)) {
            if (count > 1) {
                stateAnomalies.push({
                    type: 'duplicate_dom_id',
                    detail: `Duplicate id="${id}" appears ${count} times`,
                    id,
                    count,
                });
            }
        }
    } catch (e) {}

    return {
        viewport: { width: vw, height: vh },
        url: window.location.href,
        title: document.title,
        overlaps,
        offscreen_or_clipped: offscreen,
        state_anomalies: stateAnomalies,
    };
})()
"""


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------

@mcp.tool()
async def launch_app(demo: bool = True, cdp_port: int = 9229) -> dict[str, Any]:
    """Launch the HarnessMesh Electron desktop app for UI QA.

    Spawns the local Electron binary with an isolated ``--user-data-dir`` so it
    never collides with the user's running Electron instance lock, waits for the
    CDP endpoint to expose a page target, and waits for the DOM to be ready.

    Args:
        demo: Pass ``--demo`` after ``--`` to launch with demo data.
        cdp_port: Remote debugging port for CDP.

    Returns:
        Dictionary with launch status, pid, cdp_port, user_data_dir, target_url.
    """
    global _app_proc, _app_user_data_dir, _app_cdp_port, _app_demo

    desktop = _desktop_dir()
    if not desktop.exists():
        return {"success": False, "error": f"desktop directory not found: {desktop}"}

    # If a previous QA instance is still managed, close it first.
    if _app_proc is not None and _app_proc.poll() is None:
        await close_app()

    try:
        electron = _electron_executable()
    except FileNotFoundError as exc:
        return {"success": False, "error": str(exc)}

    user_data_dir = tempfile.mkdtemp(prefix="harness_ui_qa_")
    args: list[str] = [
        ".",
        f"--remote-debugging-port={cdp_port}",
        f"--user-data-dir={user_data_dir}",
    ]
    if demo:
        args.extend(["--", "--demo"])

    cmd: list[str] | str
    if electron.suffix.lower() == ".cmd":
        # Windows cannot CreateProcess a .cmd directly without a shell/comspec.
        cmd = f'"{electron}" ' + " ".join(f'"{a}"' for a in args)
    else:
        cmd = [str(electron), *args]

    try:
        create_kwargs: dict[str, Any] = {
            "cwd": str(desktop),
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "stdin": subprocess.DEVNULL,
        }
        if os.name == "nt":
            create_kwargs["creationflags"] = (
                getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                | getattr(subprocess, "CREATE_NO_WINDOW", 0)
            )
        else:
            create_kwargs["start_new_session"] = True
        proc = subprocess.Popen(cmd, **create_kwargs)
    except Exception as exc:
        shutil.rmtree(user_data_dir, ignore_errors=True)
        return {"success": False, "error": f"Failed to spawn Electron: {exc}"}

    _app_proc = proc
    _app_user_data_dir = user_data_dir
    _app_cdp_port = cdp_port
    _app_demo = demo

    # Wait for CDP page target to appear
    target: dict[str, Any] | None = None
    deadline = time.monotonic() + 45.0
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            shutil.rmtree(user_data_dir, ignore_errors=True)
            _app_proc = None
            _app_user_data_dir = None
            return {
                "success": False,
                "error": f"Electron exited early with code {proc.returncode}",
                "pid": proc.pid,
            }
        target = await asyncio.to_thread(_discover_cdp_target_sync, cdp_port, 2.0)
        if target and target.get("type") == "page":
            break
        target = None
        await asyncio.sleep(0.4)

    if not target:
        # Clean up on failure
        await asyncio.to_thread(_kill_process_tree, proc)
        shutil.rmtree(user_data_dir, ignore_errors=True)
        _app_proc = None
        _app_user_data_dir = None
        return {
            "success": False,
            "error": f"Timed out waiting for CDP page target on port {cdp_port}",
            "pid": proc.pid,
        }

    # Wait for app DOM readiness (#chatMessages / .status-bar) and backend handshake
    ws_url = str(target.get("webSocketDebuggerUrl"))
    dom_ready = False
    ws_connected = False
    try:
        async with _CdpSession(ws_url) as cdp:
            dom_deadline = time.monotonic() + 40.0
            while time.monotonic() < dom_deadline:
                state = await cdp.eval_js(
                    """(() => {
                        const chat = document.querySelector('#chatMessages');
                        const sb = document.querySelector('.status-bar');
                        const wsText = (document.getElementById('sbWs')?.textContent || '').trim();
                        const chatInput = document.querySelector('#chatInput');
                        return {
                            chat: !!chat && chat.getBoundingClientRect().height > 0,
                            statusBar: !!sb && sb.getBoundingClientRect().height > 0,
                            wsText,
                            chatInput: !!chatInput,
                            readyState: document.readyState,
                        };
                    })()"""
                )
                if isinstance(state, dict):
                    if state.get("chat") and state.get("statusBar") and state.get("chatInput"):
                        dom_ready = True
                    ws_text = str(state.get("wsText", "")).lower()
                    if "connected" in ws_text or "live" in ws_text or "open" in ws_text:
                        ws_connected = True
                    if dom_ready and ws_connected:
                        break
                    if dom_ready and time.monotonic() > dom_deadline - 30.0:
                        # DOM is ready; backend may take a while but allow a shorter wait
                        pass
                await asyncio.sleep(0.4)
            ready = dom_ready
    except Exception as exc:
        return {
            "success": False,
            "error": f"Failed to connect CDP session: {exc}",
            "pid": proc.pid,
            "cdp_port": cdp_port,
        }

    return {
        "success": bool(ready),
        "pid": proc.pid,
        "cdp_port": cdp_port,
        "user_data_dir": user_data_dir,
        "target_url": str(target.get("url", "")),
        "dom_ready": dom_ready,
        "ws_connected": ws_connected,
        "demo": demo,
    }


@mcp.tool()
async def close_app() -> dict[str, Any]:
    """Gracefully terminate and kill the managed Electron app process tree."""
    global _app_proc, _app_user_data_dir

    proc = _app_proc
    if proc is None:
        return {"success": True, "message": "No app process is currently managed."}

    if proc.poll() is None:
        # First attempt a graceful terminate (non-blocking)
        try:
            if os.name == "nt":
                # Without console, CTRL_BREAK may be ignored; use terminate then kill tree
                proc.terminate()
            else:
                proc.terminate()
        except Exception:
            pass
        try:
            await asyncio.wait_for(asyncio.to_thread(proc.wait, 3), timeout=4.0)
        except Exception:
            pass

    # Ensure entire process tree is gone (Electron spawns GPU/renderer/utility + python server)
    if proc.poll() is None:
        await asyncio.to_thread(_kill_process_tree, proc)
    else:
        # Process exited, but children (python server) may still linger; kill tree by pid
        if os.name == "nt":
            await asyncio.to_thread(
                lambda: subprocess.run(
                    ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                    capture_output=True,
                    timeout=10,
                    check=False,
                )
            )

    _app_proc = None
    user_dir = _app_user_data_dir
    _app_user_data_dir = None
    # Remove temp user data dir in a thread to avoid blocking
    if user_dir:
        await asyncio.to_thread(shutil.rmtree, user_dir, True)

    return {"success": True, "terminated_pid": proc.pid}


@mcp.tool()
async def audit_layout(cdp_port: int = 9229) -> dict[str, Any]:
    """Run a comprehensive live DOM layout/state audit over CDP.

    Returns JSON with keys: overlaps, offscreen_or_clipped, state_anomalies,
    console_errors, failed_requests.
    """
    target = await _discover_cdp_target(cdp_port)
    ws_url = str(target["webSocketDebuggerUrl"])

    async with _CdpSession(ws_url) as cdp:
        result = await cdp.eval_js(_AUDIT_JS)
        await cdp.drain_events(timeout=0.4)
        audit = result if isinstance(result, dict) else {}
        audit.setdefault("overlaps", [])
        audit.setdefault("offscreen_or_clipped", [])
        audit.setdefault("state_anomalies", [])
        audit["console_errors"] = list(cdp.console_errors)
        audit["failed_requests"] = list(cdp.failed_requests)
        return audit


@mcp.tool()
async def click_and_audit(
    selector: str,
    wait_ms: int = 400,
    screenshot_path: str | None = None,
    cdp_port: int = 9229,
) -> dict[str, Any]:
    """Click a DOM element by selector (falling back to JS click), wait, then audit.

    Args:
        selector: CSS selector to click.
        wait_ms: Milliseconds to wait after clicking before auditing.
        screenshot_path: Optional path to save a PNG screenshot after clicking.
        cdp_port: CDP port of the running app.

    Returns:
        Dictionary containing click result, audit, optional screenshot path.
    """
    safe_out_path: Path | None = None
    if screenshot_path:
        try:
            safe_out_path = _resolve_safe_output_path(screenshot_path)
        except ValueError as exc:
            return {"success": False, "error": str(exc)}

    target = await _discover_cdp_target(cdp_port)
    ws_url = str(target["webSocketDebuggerUrl"])
    wait_ms = max(0, int(wait_ms))

    async with _CdpSession(ws_url) as cdp:
        click_js = (
            "(selector => {\n"
            "    const el = document.querySelector(selector);\n"
            "    if (!el) return { found: false, selector };\n"
            "    const r = el.getBoundingClientRect();\n"
            "    const cx = Math.round(r.left + r.width / 2);\n"
            "    const cy = Math.round(r.top + r.height / 2);\n"
            "    const topEl = document.elementFromPoint(cx, cy);\n"
            "    const hitTarget = topEl && (el === topEl || el.contains(topEl) || topEl.contains(el));\n"
            "    if (!hitTarget) {\n"
            "        el.click();\n"
            "        return { found: true, mode: 'js-click', rect: { left: r.left, top: r.top, width: r.width, height: r.height }, "
            "obscuredBy: topEl ? (topEl.id ? '#' + topEl.id : topEl.tagName) : null };\n"
            "    }\n"
            "    return { found: true, mode: 'hit-test-ok', x: cx, y: cy, rect: { left: r.left, top: r.top, width: r.width, height: r.height } };\n"
            "})(" + json.dumps(selector) + ")"
        )

        click_info = await cdp.eval_js(click_js)
        if not isinstance(click_info, dict):
            click_info = {"found": False, "selector": selector}

        if click_info.get("found"):
            # Prefer real mouse events for obscured-aware clicking; also this
            # triggers hover/pointer listeners the app may expect.
            x = click_info.get("x")
            y = click_info.get("y")
            if x is None or y is None:
                rect = click_info.get("rect") or {}
                x = int((rect.get("left", 0)) + (rect.get("width", 0)) / 2)
                y = int((rect.get("top", 0)) + (rect.get("height", 0)) / 2)
            else:
                x, y = int(x), int(y)
            try:
                await cdp.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y})
                await cdp.call(
                    "Input.dispatchMouseEvent",
                    {"type": "mousePressed", "x": x, "y": y, "button": "left", "clickCount": 1},
                )
                await cdp.call(
                    "Input.dispatchMouseEvent",
                    {"type": "mouseReleased", "x": x, "y": y, "button": "left", "clickCount": 1},
                )
            except Exception:
                # Fallback to JS click if input dispatch fails
                await cdp.eval_js(
                    "(selector => { const el = document.querySelector(selector); if (el) el.click(); })("
                    + json.dumps(selector) + ")"
                )
        if wait_ms:
            await asyncio.sleep(wait_ms / 1000.0)

        result_js = await cdp.eval_js(_AUDIT_JS)
        await cdp.drain_events(timeout=0.4)
        audit = result_js if isinstance(result_js, dict) else {}
        audit.setdefault("overlaps", [])
        audit.setdefault("offscreen_or_clipped", [])
        audit.setdefault("state_anomalies", [])
        audit["console_errors"] = list(cdp.console_errors)
        audit["failed_requests"] = list(cdp.failed_requests)

        saved_screenshot: str | None = None
        if safe_out_path is not None:
            shot = await cdp.call("Page.captureScreenshot", {"format": "png"})
            b64_data = shot.get("data")
            if isinstance(b64_data, str) and b64_data:
                safe_out_path.parent.mkdir(parents=True, exist_ok=True)
                safe_out_path.write_bytes(base64.b64decode(b64_data))
                saved_screenshot = str(safe_out_path)

        return {
            "success": bool(click_info.get("found")),
            "selector": selector,
            "click": click_info,
            "audit": audit,
            "screenshot": saved_screenshot,
        }


@mcp.tool()
async def capture_screenshot(path: str, cdp_port: int = 9229) -> dict[str, Any]:
    """Capture a PNG screenshot of the running app via CDP.

    Args:
        path: Output PNG file path.
        cdp_port: CDP port of the running app.

    Returns:
        Dictionary with success and saved path.
    """
    try:
        out_path = _resolve_safe_output_path(path)
    except ValueError as exc:
        return {"success": False, "error": str(exc)}

    target = await _discover_cdp_target(cdp_port)
    ws_url = str(target["webSocketDebuggerUrl"])
    async with _CdpSession(ws_url) as cdp:
        shot = await cdp.call("Page.captureScreenshot", {"format": "png"})
        b64_data = shot.get("data")
        if not isinstance(b64_data, str) or not b64_data:
            return {"success": False, "error": "Page.captureScreenshot returned empty data"}
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(base64.b64decode(b64_data))
        return {"success": True, "path": str(out_path), "bytes": out_path.stat().st_size}


# ---------------------------------------------------------------------------
# Full UI sweep steps
# ---------------------------------------------------------------------------

_SWEEP_STEPS: list[dict[str, Any]] = [
    {
        "name": "01_chats_initial",
        "description": "Initial Chats view",
        "steps": [],  # no interaction; just wait for initial render
        "wait_ms": 900,
    },
    {
        "name": "02_agents_tab",
        "description": "Agents tab",
        "steps": [
            {"click": '#activityBar .activity-item[data-view="agents"]', "wait_ms": 500},
        ],
    },
    {
        "name": "03_files_tab",
        "description": "Files tab",
        "steps": [
            {"click": '#activityBar .activity-item[data-view="files"]', "wait_ms": 500},
            {"click": "#toggleFilesSectionBtn", "wait_ms": 500, "optional": True},
        ],
    },
    {
        "name": "04_diff_drawer",
        "description": "Diff drawer open",
        "steps": [
            {"click": '#activityBar .activity-item[data-view="chats"]', "wait_ms": 300},
            {"click": "#toggleDiffBtn", "wait_ms": 500},
        ],
    },
    {
        "name": "05_terminal_drawer",
        "description": "Terminal drawer open",
        "steps": [
            {"click": "#toggleDiffBtn", "wait_ms": 300, "optional": True},
            {"click": "#terminalToggleBtn", "wait_ms": 700},
        ],
    },
    {
        "name": "06_workflows_modal",
        "description": "Workflows modal (Pipeline tab)",
        "steps": [
            {"click": "#terminalToggleBtn", "wait_ms": 300, "optional": True},
            {"click": "#workflowsBtn", "wait_ms": 600},
        ],
    },
    {
        "name": "07_workflows_templates",
        "description": "Workflows modal - Templates tab",
        "steps": [
            {"click": '#workflowsModal .modal-tab[data-tab="templates"]', "wait_ms": 700},
        ],
    },
    {
        "name": "08_hooks_modal",
        "description": "Hooks modal",
        "steps": [
            {"click": "#workflowsModalClose", "wait_ms": 400, "optional": True},
            {"click": "#workflowsCancelBtn", "wait_ms": 400, "optional": True},
            {"click": "#hooksBtn", "wait_ms": 700},
        ],
    },
    {
        "name": "09_shortcuts_modal",
        "description": "Shortcuts modal",
        "steps": [
            {"click": "#hooksModalClose", "wait_ms": 400, "optional": True},
            {"click": "#hooksModalCancel", "wait_ms": 400, "optional": True},
            {"click": "#shortcutsBtn", "wait_ms": 700},
        ],
    },
    {
        "name": "10_preferences_popover",
        "description": "Preferences popover",
        "steps": [
            {"click": "#shortcutsModalClose", "wait_ms": 400, "optional": True},
            {"click": "#shortcutsModalDone", "wait_ms": 400, "optional": True},
            {"click": "#prefsBtn", "wait_ms": 500},
        ],
    },
    {
        "name": "11_light_theme",
        "description": "Preferences popover - Light theme",
        "steps": [
            {"click": '[data-pref-theme="light"]', "wait_ms": 600},
        ],
    },
    {
        "name": "12_analytics_modal",
        "description": "Analytics modal",
        "steps": [
            {"click": '[data-pref-theme="dark"]', "wait_ms": 300, "optional": True},
            {"click": "#prefsBtn", "wait_ms": 300, "optional": True},
            {"click": "#analyticsBtn", "wait_ms": 800},
        ],
    },
]


@mcp.tool()
async def full_ui_sweep(
    output_dir: str,
    demo: bool = True,
    cdp_port: int = 9229,
) -> dict[str, Any]:
    """Launch the app, sweep through the main UI views, audit and screenshot each.

    Steps: initial Chats, Agents tab, Files tab, Diff drawer, Terminal drawer,
    Workflows modal + Templates tab, Hooks modal, Shortcuts modal, Preferences
    popover + Light theme, Analytics modal. Writes ``sweep_report.json`` and a
    PNG screenshot per view into ``output_dir``, then closes the app cleanly.

    Returns:
        Concise summary dictionary including per-step issues and report path.
    """
    try:
        out_dir = _resolve_safe_output_path(output_dir)
    except ValueError as exc:
        return {"success": False, "error": str(exc)}
    out_dir.mkdir(parents=True, exist_ok=True)

    launch = await launch_app(demo=demo, cdp_port=cdp_port)
    if not launch.get("success"):
        return {"success": False, "error": launch.get("error", "Failed to launch app"), "launch": launch}

    report_steps: list[dict[str, Any]] = []
    total_issues = 0

    try:
        target = await _discover_cdp_target(cdp_port)
        ws_url = str(target["webSocketDebuggerUrl"])

        async with _CdpSession(ws_url) as cdp:
            # Let initial data load and WS connect
            await asyncio.sleep(1.0)

            for spec in _SWEEP_STEPS:
                step_name = spec["name"]
                step_issues: list[str] = []

                for action in spec.get("steps", []):
                    selector = action["click"]
                    optional = bool(action.get("optional", False))
                    do_wait = int(action.get("wait_ms", 400))
                    try:
                        clicked = await cdp.eval_js(
                            "(selector => { const el = document.querySelector(selector); "
                            "if (!el) return false; el.click(); return true; })("
                            + json.dumps(selector) + ")"
                        )
                        if not clicked and not optional:
                            step_issues.append(f"missing selector for click: {selector}")
                    except Exception as exc:
                        if not optional:
                            step_issues.append(f"click error ({selector}): {exc}")
                    if do_wait:
                        await asyncio.sleep(do_wait / 1000.0)

                await asyncio.sleep(int(spec.get("wait_ms", 400)) / 1000.0)

                audit_raw = await cdp.eval_js(_AUDIT_JS)
                audit = audit_raw if isinstance(audit_raw, dict) else {}
                overlaps = audit.get("overlaps", [])
                offscreen = audit.get("offscreen_or_clipped", [])
                anomalies = audit.get("state_anomalies", [])

                shot_path = out_dir / f"{step_name}.png"
                try:
                    shot = await cdp.call("Page.captureScreenshot", {"format": "png"})
                    b64_data = shot.get("data")
                    if isinstance(b64_data, str) and b64_data:
                        shot_path.write_bytes(base64.b64decode(b64_data))
                    else:
                        step_issues.append("screenshot returned empty data")
                except Exception as exc:
                    step_issues.append(f"screenshot error: {exc}")

                issue_count = len(overlaps) + len(offscreen) + len(anomalies) + len(step_issues)
                total_issues += issue_count
                report_steps.append(
                    {
                        "name": step_name,
                        "description": spec["description"],
                        "screenshot": str(shot_path) if shot_path.exists() else None,
                        "overlaps": overlaps,
                        "offscreen_or_clipped": offscreen,
                        "state_anomalies": anomalies,
                        "issues": step_issues,
                        "issue_count": issue_count,
                    }
                )

            await cdp.drain_events(timeout=0.4)
            console_errors = list(cdp.console_errors)
            failed_requests = list(cdp.failed_requests)
    except Exception as exc:
        await close_app()
        return {"success": False, "error": f"Sweep failed: {exc}", "steps": report_steps}
    finally:
        await close_app()

    report = {
        "suite": "ui-qa-sweep",
        "cdp_port": cdp_port,
        "demo": demo,
        "output_dir": str(out_dir),
        "step_count": len(report_steps),
        "total_issues": total_issues,
        "console_errors": console_errors,
        "failed_requests": failed_requests,
        "steps": report_steps,
    }
    report_path = out_dir / "sweep_report.json"
    report_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")

    step_summary = []
    for s in report_steps:
        step_summary.append(
            {
                "name": s["name"],
                "description": s["description"],
                "overlaps": len(s["overlaps"]),
                "offscreen_or_clipped": len(s["offscreen_or_clipped"]),
                "state_anomalies": len(s["state_anomalies"]),
                "issues": s["issues"],
                "issue_count": s["issue_count"],
                "screenshot": s["screenshot"],
            }
        )

    return {
        "success": total_issues == 0,
        "suite": "ui-qa-sweep",
        "output_dir": str(out_dir),
        "report_path": str(report_path),
        "step_count": len(report_steps),
        "total_issues": total_issues,
        "console_errors": len(console_errors),
        "failed_requests": len(failed_requests),
        "steps": step_summary,
    }


# ---------------------------------------------------------------------------
# CLI / MCP entry point
# ---------------------------------------------------------------------------

def _mcp_config_snippet() -> dict[str, Any]:
    """Return a ready-to-paste MCP client config section for this server."""
    python_executable = sys.executable
    return {
        "mcpServers": {
            "harness-mesh-ui-qa": {
                "command": python_executable,
                "args": ["-m", "harness_mesh.ui_qa_mcp"],
                "env": {},
            }
        }
    }


def main(argv: list[str] | None = None) -> None:
    """CLI entry point: stdio MCP server or direct --sweep mode."""
    parser = argparse.ArgumentParser(
        prog="python -m harness_mesh.ui_qa_mcp",
        description="HarnessMesh UI QA MCP Server",
    )
    parser.add_argument(
        "--sweep",
        action="store_true",
        help="Run full_ui_sweep directly and print JSON summary",
    )
    parser.add_argument(
        "--out",
        type=str,
        default="ui_qa_sweep",
        help="Output directory for --sweep (default: ./ui_qa_sweep)",
    )
    parser.add_argument(
        "--cdp-port",
        type=int,
        default=9229,
        help="CDP remote debugging port (default: 9229)",
    )
    parser.add_argument(
        "--no-demo",
        action="store_true",
        help="Do not pass --demo to the Electron app (default uses demo)",
    )
    parser.add_argument(
        "--print-config",
        action="store_true",
        help="Print the MCP server config snippet and exit",
    )
    args = parser.parse_args(argv)

    if args.print_config:
        print(json.dumps(_mcp_config_snippet(), indent=2))
        return

    if args.sweep:
        summary = asyncio.run(
            full_ui_sweep(
                output_dir=args.out,
                demo=not args.no_demo,
                cdp_port=args.cdp_port,
            )
        )
        print(json.dumps(summary, indent=2, ensure_ascii=False))
        raise SystemExit(0 if summary.get("success") else 1)

    asyncio.run(mcp.run_stdio_async())


if __name__ == "__main__":
    main()
