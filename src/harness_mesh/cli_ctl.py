"""Agent-native CLI control and automated QA tool (`harness-ctl`) for HarnessMesh.

Provides direct REST control over a running HarnessMesh server, an automated
API QA suite (`qa-api`, optionally spawning an isolated demo server), and a
Chrome DevTools Protocol (CDP) UI QA suite (`qa-ui`) for the Electron app.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

DEFAULT_BASE_URL = "http://127.0.0.1:8765"
VALID_PERMISSIONS = ("read_only", "worktree_write", "ask_approval", "turbo")


class CliError(RuntimeError):
    """Raised when an API or CLI operation fails."""


def _validate_base_url(base_url: str) -> str:
    """Validate base URL scheme and strip trailing slashes."""
    parsed = urllib.parse.urlparse(base_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise CliError(f"Invalid --base-url (must be http/https): {base_url}")
    return base_url.rstrip("/")


def _encode_segment(value: str) -> str:
    """URL-encode a single path segment safely."""
    return urllib.parse.quote(value, safe="")


def _build_opener(url: str) -> urllib.request.OpenerDirector:
    """Build a urllib opener that bypasses environment proxies for loopback hosts."""
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    if host in {"127.0.0.1", "localhost", "::1"}:
        return urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener()


class HarnessClient:
    """Minimal stdlib HTTP client for HarnessMesh REST API."""

    def __init__(self, base_url: str = DEFAULT_BASE_URL, timeout: float = 30.0) -> None:
        self.base_url = _validate_base_url(base_url)
        self.timeout = timeout
        self._opener = _build_opener(self.base_url)

    def request_raw(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> tuple[int, str, str]:
        """Perform an HTTP request and return (status_code, content_type, body_text)."""
        url = f"{self.base_url}{path}"
        data: bytes | None = None
        headers: dict[str, str] = {"Accept": "application/json, text/markdown, text/plain"}
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"

        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with self._opener.open(req, timeout=timeout or self.timeout) as resp:
                status = int(resp.status)
                content_type = resp.headers.get("Content-Type", "")
                body = resp.read().decode("utf-8", errors="replace")
                return status, content_type, body
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            detail = err_body
            try:
                parsed = json.loads(err_body)
                if isinstance(parsed, dict) and "detail" in parsed:
                    detail = str(parsed["detail"])
            except json.JSONDecodeError:
                pass
            raise CliError(f"HTTP {exc.code} on {method} {path}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise CliError(f"Connection error on {method} {url}: {exc.reason}") from exc

    def request_json(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> Any:
        """Perform an HTTP request and decode a JSON response."""
        _, _, body = self.request_raw(method, path, payload=payload, timeout=timeout)
        try:
            return json.loads(body)
        except json.JSONDecodeError as exc:
            raise CliError(f"Invalid JSON response from {method} {path}: {body[:200]}") from exc


def _write_stdout(text: str) -> None:
    sys.stdout.write(text + "\n")
    sys.stdout.flush()


def _write_stderr(text: str) -> None:
    sys.stderr.write(text + "\n")
    sys.stderr.flush()


def _emit(data: Any, as_json: bool, human_text: str | None = None) -> None:
    """Emit command output as JSON or concise human-readable text."""
    if as_json or human_text is None:
        _write_stdout(json.dumps(data, indent=2, ensure_ascii=False))
    else:
        _write_stdout(human_text)


def _find_free_port() -> int:
    """Bind an ephemeral port on 127.0.0.1 and return it."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _init_temp_git_repo(repo_dir: Path) -> None:
    """Initialize a minimal git repository for demo server QA."""
    repo_dir.mkdir(parents=True, exist_ok=True)
    (repo_dir / "README.md").write_text("# HarnessMesh QA Temp Repo\n", encoding="utf-8")

    def _git(*args: str) -> None:
        res = subprocess.run(
            ["git", *args],
            cwd=str(repo_dir),
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode != 0:
            raise CliError(f"git {' '.join(args)} failed: {res.stderr.strip() or res.stdout.strip()}")

    _git("init")
    _git("config", "user.email", "qa@harness-mesh.local")
    _git("config", "user.name", "HarnessMesh QA")
    _git("add", "README.md")
    _git("commit", "-m", "Initial QA commit")


def _wait_for_health(base_url: str, proc: subprocess.Popen[str], timeout_s: float = 20.0) -> None:
    """Poll /api/health until the spawned server responds 200 OK."""
    client = HarnessClient(base_url, timeout=2.0)
    deadline = time.monotonic() + timeout_s
    last_err = ""
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            stdout, stderr = proc.communicate(timeout=2)
            raise CliError(
                f"Demo server exited early (code={proc.returncode}): "
                f"{(stderr or stdout).strip()[:400]}"
            )
        try:
            data = client.request_json("GET", "/api/health", timeout=1.5)
            if isinstance(data, dict) and data.get("status") == "ok":
                return
        except CliError as exc:
            last_err = str(exc)
        time.sleep(0.25)
    raise CliError(f"Timed out waiting for demo server at {base_url}/api/health: {last_err}")


def run_qa_api(base_url: str, spawn_demo: bool = False) -> dict[str, Any]:
    """Run automated API QA assertions and return a structured report."""
    checks: list[dict[str, Any]] = []
    proc: subprocess.Popen[str] | None = None
    temp_dir: Path | None = None
    target_url = base_url

    def record(name: str, passed: bool, detail: Any) -> None:
        checks.append({"name": name, "passed": bool(passed), "detail": detail})

    try:
        if spawn_demo:
            temp_dir = Path(tempfile.mkdtemp(prefix="harness_qa_repo_"))
            _init_temp_git_repo(temp_dir)
            port = _find_free_port()
            target_url = f"http://127.0.0.1:{port}"
            proc = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "harness_mesh.server.api",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(port),
                    "--repo",
                    str(temp_dir),
                    "--demo",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            _wait_for_health(target_url, proc, timeout_s=20.0)

        client = HarnessClient(target_url, timeout=15.0)

        # 1. Health OK
        try:
            health = client.request_json("GET", "/api/health")
            ok = isinstance(health, dict) and health.get("status") == "ok"
            record("health", ok, health)
        except Exception as exc:
            record("health", False, str(exc))

        # 2. State OK
        try:
            state = client.request_json("GET", "/api/state")
            ok = (
                isinstance(state, dict)
                and bool(state.get("mode"))
                and bool(state.get("repo"))
                and isinstance(state.get("active_task"), dict)
                and isinstance(state.get("agents"), list)
                and len(state["agents"]) > 0
            )
            record(
                "state",
                ok,
                {
                    "mode": state.get("mode") if isinstance(state, dict) else None,
                    "agent_count": len(state.get("agents", [])) if isinstance(state, dict) else 0,
                },
            )
        except Exception as exc:
            record("state", False, str(exc))

        # 3. New task has hop_count == 0
        task_id: str | None = None
        qa_title = "QA Smoke Session"
        try:
            created = client.request_json("POST", "/api/tasks", {"title": qa_title})
            task_obj = created.get("task") if isinstance(created, dict) else None
            task_id = str(task_obj.get("id", "")) if isinstance(task_obj, dict) else None
            hop_count = task_obj.get("hop_count") if isinstance(task_obj, dict) else None
            ok = bool(task_id) and hop_count == 0
            record("new_task_hop_count", ok, {"task_id": task_id, "hop_count": hop_count})
        except Exception as exc:
            record("new_task_hop_count", False, str(exc))

        # 4. Scratchpad roundtrip
        marker = f"QA scratchpad roundtrip {int(time.time())}"
        try:
            put_res = client.request_json("PUT", "/api/task/scratchpad", {"content": marker})
            get_res = client.request_json("GET", "/api/task/scratchpad")
            ok = (
                isinstance(put_res, dict)
                and put_res.get("content") == marker
                and isinstance(get_res, dict)
                and get_res.get("content") == marker
            )
            record("scratchpad_roundtrip", ok, {"expected": marker, "actual": get_res.get("content") if isinstance(get_res, dict) else None})
        except Exception as exc:
            record("scratchpad_roundtrip", False, str(exc))

        # 5. Model discovery
        try:
            models_res = client.request_json("GET", "/api/models/discover")
            models_map = models_res.get("models") if isinstance(models_res, dict) else None
            ok = isinstance(models_map, dict) and len(models_map) > 0
            record(
                "model_discovery",
                ok,
                {"providers": sorted(models_map.keys()) if isinstance(models_map, dict) else []},
            )
        except Exception as exc:
            record("model_discovery", False, str(exc))

        # 6. Analytics for task
        try:
            if not task_id:
                raise CliError("No task_id available from new_task_hop_count")
            analytics = client.request_json("GET", f"/api/tasks/{_encode_segment(task_id)}/analytics")
            totals = analytics.get("totals") if isinstance(analytics, dict) else None
            ok = (
                isinstance(analytics, dict)
                and isinstance(analytics.get("handoffs"), list)
                and isinstance(analytics.get("timeline"), list)
                and isinstance(analytics.get("agent_stats"), dict)
                and isinstance(totals, dict)
                and totals.get("total_hops") == 0
            )
            record("task_analytics", ok, {"totals": totals})
        except Exception as exc:
            record("task_analytics", False, str(exc))

        # 7. Markdown export for task
        try:
            if not task_id:
                raise CliError("No task_id available from new_task_hop_count")
            status, content_type, body = client.request_raw(
                "GET", f"/api/tasks/{_encode_segment(task_id)}/export"
            )
            ok = (
                status == 200
                and "# HarnessMesh Session Export" in body
                and qa_title in body
                and marker in body
            )
            record(
                "task_export",
                ok,
                {"status": status, "content_type": content_type, "length": len(body)},
            )
        except Exception as exc:
            record("task_export", False, str(exc))

        # 8. Agent presets
        try:
            presets_res = client.request_json("GET", "/api/agents/presets")
            presets = presets_res.get("presets") if isinstance(presets_res, dict) else None
            ok = isinstance(presets, list) and len(presets) > 0
            record(
                "agent_presets",
                ok,
                {"count": len(presets) if isinstance(presets, list) else 0},
            )
        except Exception as exc:
            record("agent_presets", False, str(exc))

    finally:
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5.0)
        if temp_dir is not None:
            shutil.rmtree(temp_dir, ignore_errors=True)

    passed_count = sum(1 for c in checks if c["passed"])
    all_passed = bool(checks) and passed_count == len(checks)
    return {
        "suite": "qa-api",
        "base_url": target_url,
        "spawn_demo": spawn_demo,
        "passed": all_passed,
        "summary": {"passed": passed_count, "failed": len(checks) - passed_count, "total": len(checks)},
        "checks": checks,
    }


def _discover_cdp_target(cdp_port: int) -> dict[str, Any]:
    """Query Chrome DevTools Protocol /json endpoint and select the Electron page target."""
    if not (1 <= cdp_port <= 65535):
        raise CliError(f"Invalid --cdp-port: {cdp_port}")
    url = f"http://127.0.0.1:{cdp_port}/json"
    opener = _build_opener(url)
    try:
        with opener.open(url, timeout=5.0) as resp:
            targets = json.loads(resp.read().decode("utf-8", errors="replace"))
    except Exception as exc:
        raise CliError(f"Failed to query CDP targets at {url}: {exc}") from exc

    if not isinstance(targets, list) or not targets:
        raise CliError(f"No CDP targets found at {url}")

    # Prefer page targets that are not DevTools itself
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

    raise CliError(f"No CDP target with webSocketDebuggerUrl found at {url}")


async def _run_qa_ui_async(cdp_port: int, screenshot_path: str | None = None) -> dict[str, Any]:
    """Connect to Electron via CDP, run DOM/layout assertions, and optionally capture PNG."""
    import websockets

    target = _discover_cdp_target(cdp_port)
    ws_url = str(target["webSocketDebuggerUrl"])
    target_url = str(target.get("url", ""))

    checks: list[dict[str, Any]] = []
    saved_screenshot: str | None = None
    msg_id = 0

    def record(name: str, passed: bool, detail: Any) -> None:
        checks.append({"name": name, "passed": bool(passed), "detail": detail})

    async def cdp_call(ws: Any, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        nonlocal msg_id
        msg_id += 1
        req_id = msg_id
        await ws.send(json.dumps({"id": req_id, "method": method, "params": params or {}}))
        while True:
            raw = await asyncio.wait_for(ws.recv(), timeout=15.0)
            msg = json.loads(raw)
            if msg.get("id") == req_id:
                if "error" in msg:
                    raise CliError(f"CDP {method} error: {msg['error']}")
                result = msg.get("result", {})
                return result if isinstance(result, dict) else {}

    async def eval_js(ws: Any, expression: str) -> Any:
        res = await cdp_call(
            ws,
            "Runtime.evaluate",
            {
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": True,
            },
        )
        if "exceptionDetails" in res:
            raise CliError(f"JS exception: {res['exceptionDetails']}")
        return res.get("result", {}).get("value")

    async with websockets.connect(ws_url, max_size=25 * 1024 * 1024) as ws:
        await cdp_call(ws, "Runtime.enable")
        await cdp_call(ws, "Page.enable")

        # 1. #chatInput visible & width >= 200px
        chat_info = await eval_js(
            ws,
            """(() => {
                const el = document.querySelector('#chatInput');
                if (!el) return { exists: false };
                const rect = el.getBoundingClientRect();
                const style = window.getComputedStyle(el);
                const visible = style.display !== 'none' && style.visibility !== 'hidden' && rect.width > 0 && rect.height > 0;
                return { exists: true, visible, width: rect.width, height: rect.height };
            })()""",
        )
        chat_ok = (
            isinstance(chat_info, dict)
            and bool(chat_info.get("exists"))
            and bool(chat_info.get("visible"))
            and float(chat_info.get("width", 0)) >= 200.0
        )
        record("chat_input_visible", chat_ok, chat_info)

        # 2. #toggleDiffBtn visible & right <= window.innerWidth - 135
        diff_btn_info = await eval_js(
            ws,
            """(() => {
                const el = document.querySelector('#toggleDiffBtn');
                if (!el) return { exists: false };
                const rect = el.getBoundingClientRect();
                const style = window.getComputedStyle(el);
                const visible = style.display !== 'none' && style.visibility !== 'hidden' && rect.width > 0 && rect.height > 0;
                return {
                    exists: true,
                    visible,
                    right: rect.right,
                    innerWidth: window.innerWidth,
                    maxRight: window.innerWidth - 135
                };
            })()""",
        )
        diff_btn_ok = (
            isinstance(diff_btn_info, dict)
            and bool(diff_btn_info.get("exists"))
            and bool(diff_btn_info.get("visible"))
            and float(diff_btn_info.get("right", 1e9)) <= float(diff_btn_info.get("maxRight", 0))
        )
        record("toggle_diff_btn_layout", diff_btn_ok, diff_btn_info)

        # 3. Clicking #closeDrawerBtn collapses #diffDrawer and clicking #toggleDiffBtn reopens it
        drawer_info = await eval_js(
            ws,
            """(async () => {
                const drawer = document.querySelector('#diffDrawer');
                const closeBtn = document.querySelector('#closeDrawerBtn');
                const toggleBtn = document.querySelector('#toggleDiffBtn');
                if (!drawer || !closeBtn || !toggleBtn) {
                    return { exists: false };
                }
                const sleep = (ms) => new Promise(r => setTimeout(r, ms));
                if (drawer.classList.contains('collapsed')) {
                    toggleBtn.click();
                    await sleep(220);
                }
                closeBtn.click();
                await sleep(220);
                const collapsedClass = drawer.classList.contains('collapsed');
                const collapsedWidth = drawer.getBoundingClientRect().width;
                const collapsedOk = collapsedClass || collapsedWidth <= 2;

                toggleBtn.click();
                await sleep(220);
                const reopenedClass = !drawer.classList.contains('collapsed');
                const reopenedWidth = drawer.getBoundingClientRect().width;
                const reopenedOk = reopenedClass && reopenedWidth > 50;

                return {
                    exists: true,
                    collapsedOk,
                    collapsedClass,
                    collapsedWidth,
                    reopenedOk,
                    reopenedClass,
                    reopenedWidth
                };
            })()""",
        )
        drawer_ok = (
            isinstance(drawer_info, dict)
            and bool(drawer_info.get("exists"))
            and bool(drawer_info.get("collapsedOk"))
            and bool(drawer_info.get("reopenedOk"))
        )
        record("diff_drawer_toggle", drawer_ok, drawer_info)

        # 4. Clicking #newSessionBtn shows "Hops: 0 /"
        session_info = await eval_js(
            ws,
            """(async () => {
                const btn = document.querySelector('#newSessionBtn');
                const counter = document.querySelector('#hopCounter');
                if (!btn || !counter) return { exists: false };
                const sleep = (ms) => new Promise(r => setTimeout(r, ms));
                btn.click();
                for (let i = 0; i < 20; i++) {
                    await sleep(100);
                    const text = (counter.textContent || '').trim();
                    if (text === 'Hops: 0' || text.includes('Hops: 0 /')) {
                        return { exists: true, text, matched: true };
                    }
                }
                return { exists: true, text: (counter.textContent || '').trim(), matched: false };
            })()""",
        )
        session_ok = isinstance(session_info, dict) and bool(session_info.get("matched"))
        record("new_session_hops_zero", session_ok, session_info)

        # Optional screenshot
        if screenshot_path:
            shot = await cdp_call(ws, "Page.captureScreenshot", {"format": "png"})
            b64_data = shot.get("data")
            if not isinstance(b64_data, str) or not b64_data:
                raise CliError("Page.captureScreenshot returned empty data")
            out_path = Path(screenshot_path)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(base64.b64decode(b64_data))
            saved_screenshot = str(out_path)

    passed_count = sum(1 for c in checks if c["passed"])
    all_passed = bool(checks) and passed_count == len(checks)
    return {
        "suite": "qa-ui",
        "cdp_port": cdp_port,
        "target_url": target_url,
        "passed": all_passed,
        "summary": {"passed": passed_count, "failed": len(checks) - passed_count, "total": len(checks)},
        "checks": checks,
        "screenshot": saved_screenshot,
    }


def run_qa_ui(cdp_port: int, screenshot_path: str | None = None) -> dict[str, Any]:
    """Synchronous wrapper for CDP UI QA suite."""
    return asyncio.run(_run_qa_ui_async(cdp_port, screenshot_path))


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser supporting global flags before or after subcommands."""
    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument(
        "--base-url",
        default=argparse.SUPPRESS,
        help=f"HarnessMesh API base URL (default: {DEFAULT_BASE_URL})",
    )
    shared.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        dest="as_json",
        help="Emit machine-readable JSON output",
    )

    parser = argparse.ArgumentParser(
        prog="harness-ctl",
        description="Agent-native CLI control and automated QA tool for HarnessMesh.",
    )
    parser.add_argument(
        "--base-url",
        default=DEFAULT_BASE_URL,
        help=f"HarnessMesh API base URL (default: {DEFAULT_BASE_URL})",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        default=False,
        dest="as_json",
        help="Emit machine-readable JSON output",
    )

    sub = parser.add_subparsers(dest="command", required=True)

    # Top-level simple GET commands
    sub.add_parser("health", parents=[shared], help="Check server health (/api/health)")
    sub.add_parser("state", parents=[shared], help="Fetch full server state (/api/state)")
    sub.add_parser("models", parents=[shared], help="Discover available models (/api/models/discover)")
    sub.add_parser("files", parents=[shared], help="List workspace files (/api/workspace/files)")

    # tasks subcommands
    tasks_p = sub.add_parser("tasks", parents=[shared], help="Manage tasks/sessions")
    tasks_sub = tasks_p.add_subparsers(dest="tasks_action", required=True)

    tasks_list = tasks_sub.add_parser("list", parents=[shared], help="List recent tasks")
    tasks_list.add_argument("--limit", type=int, default=30, help="Max tasks to return")

    tasks_new = tasks_sub.add_parser("new", parents=[shared], help="Create a new session task")
    tasks_new.add_argument("--title", default="Interactive Session", help="Task title")

    tasks_select = tasks_sub.add_parser("select", parents=[shared], help="Select active task by ID")
    tasks_select.add_argument("task_id", help="Task ID")

    tasks_analytics = tasks_sub.add_parser("analytics", parents=[shared], help="Get task analytics")
    tasks_analytics.add_argument("task_id", help="Task ID")

    tasks_export = tasks_sub.add_parser("export", parents=[shared], help="Export task as Markdown")
    tasks_export.add_argument("task_id", help="Task ID")

    # send
    send_p = sub.add_parser("send", parents=[shared], help="Send a user message to the active task")
    send_p.add_argument("message", nargs="+", help="Message text to send")

    # perm
    perm_p = sub.add_parser("perm", parents=[shared], help="Set an agent's permission profile")
    perm_p.add_argument("agent_id", help="Target agent ID")
    perm_p.add_argument("profile", choices=VALID_PERMISSIONS, help="Permission profile")

    # approvals subcommands
    approvals_p = sub.add_parser("approvals", parents=[shared], help="Manage pending approvals")
    approvals_sub = approvals_p.add_subparsers(dest="approvals_action", required=True)
    approvals_sub.add_parser("list", parents=[shared], help="List pending approvals")

    approvals_approve = approvals_sub.add_parser("approve", parents=[shared], help="Approve a request")
    approvals_approve.add_argument("request_id", help="Approval request ID")

    approvals_reject = approvals_sub.add_parser("reject", parents=[shared], help="Reject a request")
    approvals_reject.add_argument("request_id", help="Approval request ID")

    # worktree operations
    diff_p = sub.add_parser("diff", parents=[shared], help="Get git diff for an agent worktree")
    diff_p.add_argument("agent_id", help="Agent ID")

    verify_p = sub.add_parser("verify", parents=[shared], help="Run verification command in agent worktree")
    verify_p.add_argument("agent_id", help="Agent ID")
    verify_p.add_argument("--cmd", default=None, help="Explicit shell command to run (auto-detected if omitted)")

    discard_p = sub.add_parser("discard", parents=[shared], help="Discard changes in an agent worktree")
    discard_p.add_argument("agent_id", help="Agent ID")

    # scratchpad subcommands
    sp_p = sub.add_parser("scratchpad", parents=[shared], help="Read or update shared task scratchpad")
    sp_sub = sp_p.add_subparsers(dest="scratchpad_action", required=True)
    sp_sub.add_parser("get", parents=[shared], help="Get scratchpad content")
    sp_set = sp_sub.add_parser("set", parents=[shared], help="Set scratchpad content")
    sp_set.add_argument("text", nargs="+", help="Scratchpad markdown text")

    # qa-api
    qa_api_p = sub.add_parser("qa-api", parents=[shared], help="Run automated API QA suite")
    qa_api_p.add_argument(
        "--spawn-demo",
        action="store_true",
        default=False,
        help="Spawn an isolated temporary demo server for QA",
    )

    # qa-ui
    qa_ui_p = sub.add_parser("qa-ui", parents=[shared], help="Run automated CDP UI QA checks")
    qa_ui_p.add_argument("--cdp-port", type=int, required=True, help="Electron --qa-port CDP port")
    qa_ui_p.add_argument("--screenshot", default=None, help="Optional PNG screenshot output path")

    # bridge-send (VS Code integration)
    bridge_p = sub.add_parser(
        "bridge-send",
        parents=[shared],
        help="Send active file + optional line range + prompt to running HarnessMesh server",
    )
    bridge_p.add_argument("--file", required=True, help="Path to file to include as context")
    bridge_p.add_argument("--lines", default=None, help="Line range (e.g., 10-45), max 4000 chars")
    bridge_p.add_argument("--agent", default=None, help="Target agent ID (prepended as @<agent>)")
    bridge_p.add_argument("prompt", nargs="+", help="Prompt to send")

    return parser


def _dispatch(args: argparse.Namespace) -> int:
    """Execute parsed CLI command and return process exit code."""
    as_json = bool(getattr(args, "as_json", False))
    base_url = str(getattr(args, "base_url", DEFAULT_BASE_URL))
    cmd = str(args.command)

    if cmd == "qa-api":
        report = run_qa_api(base_url=base_url, spawn_demo=bool(args.spawn_demo))
        _emit(report, as_json=True)
        return 0 if report["passed"] else 1

    if cmd == "qa-ui":
        report = run_qa_ui(cdp_port=int(args.cdp_port), screenshot_path=args.screenshot)
        _emit(report, as_json=True)
        return 0 if report["passed"] else 1

    client = HarnessClient(base_url)

    if cmd == "health":
        data = client.request_json("GET", "/api/health")
        _emit(data, as_json, f"status={data.get('status')} version={data.get('version')}")
        return 0

    if cmd == "state":
        data = client.request_json("GET", "/api/state")
        active = data.get("active_task") or {}
        agents = data.get("agents") or []
        summary = (
            f"mode={data.get('mode')} repo={data.get('repo')} "
            f"task={active.get('id')} hops={active.get('hop_count')}/{active.get('max_hops')} "
            f"agents={len(agents)}"
        )
        _emit(data, as_json, summary)
        return 0

    if cmd == "models":
        data = client.request_json("GET", "/api/models/discover")
        models_map = data.get("models") or {}
        lines = [f"{prov}: {len(items)} models" for prov, items in models_map.items()]
        _emit(data, as_json, "\n".join(lines) if lines else "No models discovered.")
        return 0

    if cmd == "files":
        data = client.request_json("GET", "/api/workspace/files")
        files = data.get("files") or []
        _emit(data, as_json, "\n".join(files) if files else "(no files)")
        return 0

    if cmd == "tasks":
        action = str(args.tasks_action)
        if action == "list":
            limit = max(1, min(int(args.limit), 100))
            data = client.request_json("GET", f"/api/tasks?limit={limit}")
            active_id = data.get("active_task_id")
            lines = []
            for t in data.get("tasks") or []:
                marker = "*" if t.get("id") == active_id else " "
                lines.append(
                    f"{marker} {t.get('id')}  [{t.get('status')}]  "
                    f"hops={t.get('hop_count')}/{t.get('max_hops')}  {t.get('title')}"
                )
            _emit(data, as_json, "\n".join(lines) if lines else "(no tasks)")
            return 0
        if action == "new":
            data = client.request_json("POST", "/api/tasks", {"title": str(args.title)})
            task = data.get("task") or {}
            _emit(data, as_json, f"created task={task.get('id')} title={task.get('title')}")
            return 0
        if action == "select":
            tid = _encode_segment(str(args.task_id))
            data = client.request_json("POST", f"/api/tasks/{tid}/select")
            task = data.get("task") or {}
            _emit(data, as_json, f"selected task={task.get('id')} title={task.get('title')}")
            return 0
        if action == "analytics":
            tid = _encode_segment(str(args.task_id))
            data = client.request_json("GET", f"/api/tasks/{tid}/analytics")
            totals = data.get("totals") or {}
            _emit(
                data,
                as_json,
                f"messages={totals.get('total_messages')} hops={totals.get('total_hops')} "
                f"tokens={totals.get('total_tokens')} duration_s={totals.get('total_duration_s')}",
            )
            return 0
        if action == "export":
            tid = _encode_segment(str(args.task_id))
            _, _, markdown = client.request_raw("GET", f"/api/tasks/{tid}/export")
            _emit({"task_id": str(args.task_id), "markdown": markdown}, as_json, markdown)
            return 0

    if cmd == "send":
        content = " ".join(args.message)
        data = client.request_json("POST", "/api/message", {"content": content})
        _emit(data, as_json, f"status={data.get('status')} task_id={data.get('task_id')}")
        return 0

    if cmd == "perm":
        aid = _encode_segment(str(args.agent_id))
        data = client.request_json(
            "POST",
            f"/api/agents/{aid}/permission",
            {"profile": str(args.profile)},
        )
        _emit(data, as_json, f"agent={data.get('agent_id')} profile={data.get('profile')}")
        return 0

    if cmd == "approvals":
        action = str(args.approvals_action)
        if action == "list":
            data = client.request_json("GET", "/api/approvals")
            items = data.get("approvals") or []
            lines = [
                f"{a.get('id')}  agent={a.get('agent_id')}  tool={a.get('tool_name')}  status={a.get('status')}"
                for a in items
            ]
            _emit(data, as_json, "\n".join(lines) if lines else "(no pending approvals)")
            return 0
        if action == "approve":
            rid = _encode_segment(str(args.request_id))
            data = client.request_json("POST", f"/api/approvals/{rid}/approve")
            _emit(data, as_json, f"approved request_id={data.get('request_id')}")
            return 0
        if action == "reject":
            rid = _encode_segment(str(args.request_id))
            data = client.request_json("POST", f"/api/approvals/{rid}/reject")
            _emit(data, as_json, f"rejected request_id={data.get('request_id')}")
            return 0

    if cmd == "diff":
        aid = _encode_segment(str(args.agent_id))
        data = client.request_json("GET", f"/api/agents/{aid}/diff")
        _emit(data, as_json, str(data.get("diff", "")))
        return 0

    if cmd == "verify":
        aid = _encode_segment(str(args.agent_id))
        data = client.request_json(
            "POST",
            f"/api/worktree/{aid}/verify",
            {"command": args.cmd},
            timeout=130.0,
        )
        human = f"passed={data.get('passed')} exit_code={data.get('exit_code')} cmd={data.get('command')}\n{data.get('output', '')}"
        _emit(data, as_json, human)
        return 0 if data.get("passed") else 1

    if cmd == "discard":
        aid = _encode_segment(str(args.agent_id))
        data = client.request_json("POST", f"/api/worktree/{aid}/discard")
        _emit(data, as_json, f"status={data.get('status')} agent={data.get('agent_id')} {data.get('message', '')}")
        return 0

    if cmd == "scratchpad":
        action = str(args.scratchpad_action)
        if action == "get":
            data = client.request_json("GET", "/api/task/scratchpad")
            _emit(data, as_json, str(data.get("content", "")))
            return 0
        if action == "set":
            content = " ".join(args.text)
            data = client.request_json("PUT", "/api/task/scratchpad", {"content": content})
            _emit(data, as_json, str(data.get("content", "")))
            return 0

    if cmd == "bridge-send":
        file_path = Path(args.file).expanduser().resolve()
        if not file_path.exists() or not file_path.is_file():
            raise CliError(f"File not found or not a file: {args.file}")

        # Read file content (with optional line range)
        try:
            full_content = file_path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            raise CliError(f"File is not valid UTF-8 text: {args.file}")
        except Exception as exc:
            raise CliError(f"Failed to read file: {exc}")

        content_to_send = full_content
        line_info = ""
        if args.lines:
            try:
                parts = args.lines.split("-")
                if len(parts) != 2:
                    raise ValueError
                start = max(1, int(parts[0]))
                end = int(parts[1])
                if end < start:
                    raise ValueError
                lines = full_content.splitlines()
                # Clamp to file bounds
                start = min(start, len(lines) + 1)
                end = min(end, len(lines))
                if start <= end:
                    selected_lines = lines[start - 1:end]
                    content_to_send = "\n".join(selected_lines)
                    line_info = f" (lines {start}-{end})"
                else:
                    content_to_send = ""
                    line_info = " (empty range)"
            except Exception:
                raise CliError(f"Invalid --lines format (expected 'start-end', e.g., '10-45'): {args.lines}")

        # Cap at 4000 chars
        if len(content_to_send) > 4000:
            content_to_send = content_to_send[:4000] + "\n... [truncated to 4000 chars]"
            line_info += " [truncated]"

        # Build formatted message
        prompt_text = " ".join(args.prompt)
        agent_prefix = f"@{args.agent} " if args.agent else ""
        formatted_message = (
            f"{agent_prefix}{prompt_text}\n\n"
            f"File: {file_path}{line_info}\n"
            f"```\n{content_to_send}\n```"
        )

        data = client.request_json("POST", "/api/message", {"content": formatted_message})
        _emit(data, as_json, f"status={data.get('status')} task_id={data.get('task_id')}")
        return 0

    raise CliError(f"Unknown command: {cmd}")


def main(argv: list[str] | None = None) -> int:
    """Entry point for `harness-ctl` console script."""
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return _dispatch(args)
    except CliError as exc:
        if getattr(args, "as_json", False) or getattr(args, "command", None) in {"qa-api", "qa-ui"}:
            _write_stdout(json.dumps({"passed": False, "error": str(exc)}, indent=2))
        else:
            _write_stderr(f"error: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
