"""Cross-project session index for the HarnessMesh desktop sidebar.

Keeps a lightweight JSON index of every known project (repository) and its
recent chat sessions so the UI can present a Claude Code / Antigravity style
categorized session list spanning all workspaces the user has opened.

The index lives in ``~/.harness-mesh/sessions_index.json`` by default and can
be overridden with the ``HARNESS_SESSIONS_INDEX`` environment variable (used
by the test-suite so the developer's home directory is never touched).
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from harness_mesh.core.models import TaskCard

# Titles that indicate "the user has not named this session yet".
DEFAULT_TITLE_PLACEHOLDERS: set[str] = {"Interactive Session", "New Session", ""}

# Maximum number of tasks persisted per project entry in the index.
MAX_INDEXED_TASKS = 30
# Title length used for indexed entries (keeps the JSON compact).
INDEX_TITLE_LEN = 80

_FALLBACK_TITLE = "New Session"

# Leading @agent mentions, /command tokens and @file:path tokens.
_LEADING_AGENT_RE = re.compile(r"^(?:\s*@[A-Za-z0-9_.-]+\s*)+")
_COMMAND_RE = re.compile(r"(?:^|\s)/[A-Za-z0-9_:-]+")
_FILE_TOKEN_RE = re.compile(r"@file:\S+")
_MARKDOWN_RE = re.compile(r"[#*`>~_\[\]|]+")
_WHITESPACE_RE = re.compile(r"\s+")


def generate_auto_title(content: str, max_len: int = 48) -> str:
    """Derive a human-friendly session title from the first user message.

    Strips leading ``@agent`` mentions, ``/command`` tokens, ``@file:path``
    tokens and Markdown syntax, then takes the first non-empty line, collapses
    whitespace and truncates on a word boundary.

    Args:
        content: Raw user message text.
        max_len: Maximum title length (excluding the ellipsis character).

    Returns:
        A capitalized title, or ``"New Session"`` when nothing remains.
    """
    if max_len < 1:
        return _FALLBACK_TITLE

    text = content or ""

    # Remove file references and slash commands anywhere in each line.
    text = _FILE_TOKEN_RE.sub(" ", text)
    text = _COMMAND_RE.sub(" ", text)

    lines: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line
        # Strip leading @agent mentions on the first line of the message.
        if not lines and not line.strip():
            continue
        leading = _LEADING_AGENT_RE.match(line)
        if leading:
            line = line[leading.end():]
        line = _MARKDOWN_RE.sub(" ", line)
        line = _WHITESPACE_RE.sub(" ", line).strip()
        if line:
            lines.append(line)
            break

    title = lines[0] if lines else ""
    # A leading markdown header such as "# Fix the bug" becomes "Fix the bug".
    title = title.strip()
    if not title:
        return _FALLBACK_TITLE

    if len(title) > max_len:
        truncated = title[:max_len].rstrip()
        # Prefer the last full word boundary when one exists reasonably late.
        boundary = truncated.rfind(" ")
        if boundary >= max(1, int(max_len * 0.5)):
            truncated = truncated[:boundary].rstrip()
        title = truncated.rstrip(" ,.;:-") + "…"

    return title[:1].upper() + title[1:] if title else _FALLBACK_TITLE


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _index_path() -> Path:
    """Return the active session index path (env-overridable)."""
    override = os.environ.get("HARNESS_SESSIONS_INDEX")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".harness-mesh" / "sessions_index.json"


def _iso(value: Any) -> str:
    """Normalize a datetime/str into an ISO string."""
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value.isoformat()
    if isinstance(value, str):
        return value
    return _now_iso()


def _task_payload(task: TaskCard) -> dict[str, Any]:
    """Serialize the minimal task fields stored in the index."""
    title = (task.title or "").strip() or _FALLBACK_TITLE
    if len(title) > INDEX_TITLE_LEN:
        title = title[:INDEX_TITLE_LEN].rstrip() + "…"
    return {
        "id": task.id,
        "title": title,
        "hop_count": int(task.hop_count or 0),
        "status": task.status,
        "created_at": _iso(task.created_at),
        "updated_at": _iso(task.updated_at),
    }


def load_session_index() -> dict[str, Any]:
    """Load the cross-project session index (empty structure when missing/corrupt)."""
    path = _index_path()
    try:
        raw = path.read_text(encoding="utf-8")
    except (FileNotFoundError, OSError):
        return {"projects": {}}
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return {"projects": {}}
    if not isinstance(data, dict):
        return {"projects": {}}
    projects = data.get("projects")
    if not isinstance(projects, dict):
        data["projects"] = {}
    return data


def _save_session_index(data: dict[str, Any]) -> None:
    """Persist the index atomically (best-effort; never breaks a request)."""
    path = _index_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".idx-", suffix=".json", dir=str(path.parent))
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(data, handle, indent=2, ensure_ascii=False)
            tmp_path.replace(path)
        except BaseException:
            with suppress(OSError):
                tmp_path.unlink()
            raise
    except OSError:
        # Index persistence is a convenience; a read-only home dir must not
        # break chat/session operations.
        return


def _is_ephemeral_temp_repo(path: Path) -> bool:
    """Return True if path looks like an automated test/temp repo (skipped unless env-overridden)."""
    if os.environ.get("HARNESS_SESSIONS_INDEX"):
        return False
    low = str(path).lower()
    if "pytest-of-" in low or "harness_qa_" in low or "hm_smoke_" in low:
        return True
    try:
        tmp_root = Path(tempfile.gettempdir()).resolve()
        path.resolve().relative_to(tmp_root)
        return True
    except (OSError, ValueError):
        return False


def sync_project_tasks(repo_path: Path, tasks: list[TaskCard]) -> None:
    """Upsert the index entry for ``repo_path`` with its most recent tasks."""
    resolved = Path(repo_path).resolve()
    if _is_ephemeral_temp_repo(resolved):
        return
    data = load_session_index()
    projects = data.setdefault("projects", {})

    # Deduplicate case-variant Windows paths (e.g. c:\... vs C:\...)
    norm_target = os.path.normcase(str(resolved))
    for existing_key in [k for k in projects if os.path.normcase(k) == norm_target and k != str(resolved)]:
        projects.pop(existing_key, None)

    ordered = sorted(
        tasks,
        key=lambda t: _iso(t.updated_at),
        reverse=True,
    )
    projects[str(resolved)] = {
        "repo_path": str(resolved),
        "project_name": resolved.name,
        "updated_at": _now_iso(),
        "tasks": [_task_payload(t) for t in ordered[:MAX_INDEXED_TASKS]],
    }
    _save_session_index(data)


def remove_task_from_index(repo_path: Path, task_id: str) -> None:
    """Remove ``task_id`` from the ``repo_path`` project entry (pruning empty projects)."""
    data = load_session_index()
    projects = data.get("projects")
    if not isinstance(projects, dict):
        return

    key = str(Path(repo_path).resolve())
    entry = projects.get(key)
    if not isinstance(entry, dict):
        return

    tasks = [t for t in entry.get("tasks", []) if isinstance(t, dict) and t.get("id") != task_id]
    if tasks:
        entry["tasks"] = tasks
        entry["updated_at"] = _now_iso()
    else:
        projects.pop(key, None)
    _save_session_index(data)


def _sorted_tasks(tasks: list[Any]) -> list[dict[str, Any]]:
    """Sort task dicts newest-first and cap at MAX_INDEXED_TASKS."""
    clean = [t for t in tasks if isinstance(t, dict)]
    clean.sort(key=lambda t: str(t.get("updated_at") or t.get("created_at") or ""), reverse=True)
    return clean[:MAX_INDEXED_TASKS]


def get_grouped_sessions(
    active_repo: Path,
    active_tasks: list[TaskCard],
    active_task_id: str | None,
) -> dict[str, Any]:
    """Return the grouped, categorized session list for the sidebar.

    The active project is always first (``is_active: True``). Stale projects
    (missing directory or zero tasks) are filtered out.
    """
    resolved = Path(active_repo).resolve()
    # Keep the index fresh for the repo currently open in the workspace.
    sync_project_tasks(resolved, active_tasks)

    data = load_session_index()
    projects_raw = data.get("projects") if isinstance(data.get("projects"), dict) else {}
    active_key = str(resolved)

    groups: list[dict[str, Any]] = []

    active_entry = projects_raw.get(active_key) or {
        "updated_at": _now_iso(),
        "tasks": [_task_payload(t) for t in active_tasks],
    }
    groups.append({
        "repo_path": active_key,
        "project_name": resolved.name,
        "is_active": True,
        "updated_at": active_entry.get("updated_at") or _now_iso(),
        "tasks": _sorted_tasks(list(active_entry.get("tasks", []))),
    })

    norm_active = os.path.normcase(active_key)
    others: list[dict[str, Any]] = []
    for key, entry in projects_raw.items():
        if os.path.normcase(key) == norm_active or not isinstance(entry, dict):
            continue
        tasks = entry.get("tasks") or []
        if not tasks:
            continue
        try:
            path = Path(key)
        except (TypeError, ValueError):
            continue
        if _is_ephemeral_temp_repo(path) or not path.exists() or not path.is_dir():
            continue
        others.append({
            "repo_path": key,
            "project_name": entry.get("project_name") or path.name,
            "is_active": False,
            "updated_at": entry.get("updated_at") or "",
            "tasks": _sorted_tasks(list(tasks)),
        })

    others.sort(key=lambda g: str(g.get("updated_at") or ""), reverse=True)
    groups.extend(others)

    return {
        "active_repo": active_key,
        "active_task_id": active_task_id,
        "projects": groups,
    }
