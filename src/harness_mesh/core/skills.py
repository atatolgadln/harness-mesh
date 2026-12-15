"""Antigravity / Gemini and workspace SKILL.md discovery and loading.

Scans workspace and user-level skill directories in priority order, parses YAML
frontmatter without external dependencies, and loads skill instructions for
injection into agent prompts.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

_FRONTMATTER_RE = re.compile(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.DOTALL)


def _strip_quotes(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        return value[1:-1].strip()
    return value


def _parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """Parse minimal YAML frontmatter (name, description) and return (meta, body)."""
    match = _FRONTMATTER_RE.match(text)
    if not match:
        return {}, text

    raw_fm = match.group(1)
    body = text[match.end() :]
    meta: dict[str, str] = {}

    lines = raw_fm.splitlines()
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            idx += 1
            continue

        if ":" in line and not line[0].isspace():
            key, rest = line.split(":", 1)
            key = key.strip()
            val = rest.strip()
            if val in (">", "|", ">-", "|-"):
                block_lines: list[str] = []
                idx += 1
                while idx < len(lines) and (lines[idx].startswith((" ", "\t")) or not lines[idx].strip()):
                    block_lines.append(lines[idx].strip())
                    idx += 1
                meta[key] = " ".join(part for part in block_lines if part).strip()
                continue
            meta[key] = _strip_quotes(val)
        idx += 1

    return meta, body


def _fallback_description(body: str) -> str:
    """Return the first non-empty non-heading line from markdown body."""
    for line in body.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        return stripped[:240]
    return ""


def _skill_search_roots(repo_root: Path | None, home_dir: Path | None = None) -> list[tuple[Path, str]]:
    """Return ordered (skills_dir, source_label) pairs in priority order."""
    roots: list[tuple[Path, str]] = []
    if repo_root is not None:
        resolved = repo_root.resolve()
        roots.append((resolved / ".harness" / "skills", "workspace"))
        roots.append((resolved / ".agents" / "skills", "workspace"))
    effective_home = home_dir if home_dir is not None else Path.home()
    roots.append((effective_home / ".gemini" / "config" / "skills", "antigravity"))
    if repo_root is not None:
        # Claude Code ecosystem: .claude/skills/<name>/SKILL.md, discovered after first-party sources.
        roots.append((repo_root.resolve() / ".claude" / "skills", "claude"))
    return roots


def _command_search_roots(repo_root: Path | None, home_dir: Path | None = None) -> list[tuple[Path, str]]:
    """Return ordered (commands_dir, source_label) pairs for flat ``*.md`` command files."""
    roots: list[tuple[Path, str]] = []
    if repo_root is not None:
        roots.append((repo_root.resolve() / ".claude" / "commands", "claude"))
    return roots


def _is_safe_skill_file(path: Path, root_dir: Path) -> bool:
    """Return True only if ``path`` is a regular non-symlink file inside ``root_dir``."""
    if path.is_symlink():
        return False
    try:
        resolved_root = root_dir.resolve()
        resolved_path = path.resolve()
    except OSError:
        return False
    return resolved_path.is_relative_to(resolved_root)


def discover_skills(
    repo_root: Path | None = None,
    *,
    home_dir: Path | None = None,
) -> list[dict[str, Any]]:
    """Discover SKILL.md files in priority order, deduplicated by skill name.

    Also surfaces Claude-ecosystem ``.claude/commands/*.md`` files (as
    ``source="claude"``) alongside ``.claude/skills/*/SKILL.md``.
    """
    discovered: list[dict[str, Any]] = []
    seen_names: set[str] = set()

    for skills_dir, source in _skill_search_roots(repo_root, home_dir=home_dir):
        if not skills_dir.exists() or not skills_dir.is_dir():
            continue
        for skill_md in sorted(skills_dir.glob("*/SKILL.md")):
            if not _is_safe_skill_file(skill_md, skills_dir) or not skill_md.is_file():
                continue
            try:
                raw = skill_md.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue

            meta, body = _parse_frontmatter(raw)
            name = meta.get("name", "").strip() or skill_md.parent.name
            if not name or name in seen_names:
                continue

            description = meta.get("description", "").strip() or _fallback_description(body)
            seen_names.add(name)
            discovered.append(
                {
                    "name": name,
                    "description": description,
                    "source": source,
                    "path": str(skill_md.resolve()),
                }
            )

    for commands_dir, source in _command_search_roots(repo_root, home_dir=home_dir):
        if not commands_dir.exists() or not commands_dir.is_dir():
            continue
        for command_md in sorted(commands_dir.glob("*.md")):
            if not _is_safe_skill_file(command_md, commands_dir) or not command_md.is_file():
                continue
            try:
                raw = command_md.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue

            meta, body = _parse_frontmatter(raw)
            name = meta.get("name", "").strip() or command_md.stem
            # Namespace command files so they never collide with skill names.
            if not name or name in seen_names:
                continue

            description = meta.get("description", "").strip() or _fallback_description(body)
            seen_names.add(name)
            discovered.append(
                {
                    "name": name,
                    "description": description,
                    "source": source,
                    "path": str(command_md.resolve()),
                }
            )

    return discovered


def load_skill_content(
    skill_name: str,
    repo_root: Path | None = None,
    max_chars: int = 8000,
    *,
    home_dir: Path | None = None,
) -> str | None:
    """Load and cap the markdown body for a discovered skill by exact name."""
    target = skill_name.strip()
    if not target:
        return None

    allowed_roots = [
        root
        for root, _ in (
            _skill_search_roots(repo_root, home_dir=home_dir)
            + _command_search_roots(repo_root, home_dir=home_dir)
        )
    ]

    for skill in discover_skills(repo_root, home_dir=home_dir):
        if skill["name"] == target:
            skill_path = Path(skill["path"])
            if not any(_is_safe_skill_file(skill_path, root) for root in allowed_roots):
                return None
            try:
                raw = skill_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                return None
            _, body = _parse_frontmatter(raw)
            content = body.strip()
            if max_chars > 0 and len(content) > max_chars:
                return content[:max_chars] + "\n... [truncated]"
            return content

    return None
