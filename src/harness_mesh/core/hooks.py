"""Lifecycle hooks (``.harness/hooks.json``) and granular tool permissions.

HarnessMesh lets a workspace declare shell commands that run around specific
lifecycle events (``PreToolUse``, ``PostEdit``, ``PreMerge``) plus a set of
glob-based allow / ask / deny rules for individual tool invocations.

The config file lives at ``<repo_root>/.harness/hooks.json``::

    {
      "hooks": {
        "PreToolUse": [{"command": "...", "matcher": "*"}],
        "PostEdit": [{"command": "...", "matcher": "*"}],
        "PreMerge": [{"command": "...", "matcher": "*"}]
      },
      "permissions": {
        "allow": ["Bash(pytest:*)", "Read(*)"],
        "ask": ["Bash(git push:*)"],
        "deny": ["Write(.env*)", "Write(*.pem)"]
      }
    }

Everything in this module is pure stdlib (``fnmatch``, ``json``, ``asyncio``,
``pathlib``, ``typing``) so it can be imported anywhere without optional deps.
"""

from __future__ import annotations

import asyncio
import fnmatch
import json
import os
from pathlib import Path
from typing import Any

HOOKS_DIR = ".harness"
HOOKS_FILENAME = "hooks.json"

KNOWN_EVENTS: tuple[str, ...] = ("PreToolUse", "PostEdit", "PreMerge")
PERMISSION_KINDS: tuple[str, ...] = ("allow", "ask", "deny")

# Hard cap on how much of a hook's combined stdout/stderr we echo back.
_MAX_OUTPUT_CHARS = 4000

_SCRUBBED_ENV_VARS: tuple[str, ...] = (
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "GITHUB_TOKEN",
    "GH_TOKEN",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    "HARNESS_API_TOKEN",
)

_SHELL_META_TOKENS: tuple[str, ...] = ("&&", "||", ";", "|", "`", "$(", "\n", "\r")


def hooks_config_path(repo_root: Path) -> Path:
    """Return the path of the hooks config file for ``repo_root``."""
    return Path(repo_root) / HOOKS_DIR / HOOKS_FILENAME


def _empty_config() -> dict[str, Any]:
    """Return a fresh, normalized empty config."""
    return {
        "hooks": {event: [] for event in KNOWN_EVENTS},
        "permissions": {kind: [] for kind in PERMISSION_KINDS},
    }


def _normalize_config(raw: Any) -> dict[str, Any]:
    """Coerce arbitrary JSON into the normalized config shape.

    Never raises: malformed entries are dropped so callers always receive a
    well-formed ``{"hooks": {...}, "permissions": {...}}`` dict.
    """
    config = _empty_config()
    if not isinstance(raw, dict):
        return config

    hooks_raw = raw.get("hooks")
    if isinstance(hooks_raw, dict):
        for event, entries in hooks_raw.items():
            if not isinstance(event, str) or not isinstance(entries, list):
                continue
            normalized_entries: list[dict[str, str]] = []
            for entry in entries:
                if isinstance(entry, str):
                    # Tolerate a bare command string.
                    normalized_entries.append({"command": entry, "matcher": "*"})
                    continue
                if not isinstance(entry, dict):
                    continue
                command = entry.get("command")
                if not isinstance(command, str) or not command.strip():
                    continue
                matcher = entry.get("matcher")
                if not isinstance(matcher, str) or not matcher.strip():
                    matcher = "*"
                normalized_entries.append({"command": command, "matcher": matcher})
            config["hooks"][event] = normalized_entries

    permissions_raw = raw.get("permissions")
    if isinstance(permissions_raw, dict):
        for kind in PERMISSION_KINDS:
            rules = permissions_raw.get(kind)
            if not isinstance(rules, list):
                continue
            config["permissions"][kind] = [
                rule.strip() for rule in rules if isinstance(rule, str) and rule.strip()
            ]

    return config


def load_hooks_config(repo_root: Path | None) -> dict[str, Any]:
    """Load and normalize ``<repo_root>/.harness/hooks.json``.

    Returns an empty, normalized config when the repo root is unknown, the file
    is missing, or its contents are not valid JSON / not an object.
    """
    if repo_root is None:
        return _empty_config()

    path = hooks_config_path(repo_root)
    try:
        if not path.is_file():
            return _empty_config()
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return _empty_config()

    return _normalize_config(raw)


def save_hooks_config(repo_root: Path, config: dict[str, Any]) -> Path:
    """Write a normalized config to ``<repo_root>/.harness/hooks.json``.

    Returns the written path. Invalid shapes are normalized rather than raising
    so the server can accept partially-specified payloads from the UI.
    """
    path = hooks_config_path(repo_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    normalized = _normalize_config(config)
    path.write_text(json.dumps(normalized, indent=2) + "\n", encoding="utf-8")
    return path


def _split_rule(rule: str) -> tuple[str, str] | None:
    """Split a rule like ``Bash(pytest:*)`` into ``("Bash", "pytest:*")``.

    A bare ``Bash`` (no parentheses) matches every target for that tool. Rules
    with unbalanced parentheses are treated as invalid and ignored.
    """
    rule = rule.strip()
    if not rule:
        return None
    paren = rule.find("(")
    if paren == -1:
        return rule, "*"
    if not rule.endswith(")"):
        return None
    tool = rule[:paren].strip()
    target = rule[paren + 1 : -1].strip()
    if not tool:
        return None
    if target.endswith(")") and rule.count("(") > rule.count(")"):
        target = target[:-1].strip()
    return tool, target or "*"


def _rule_matches(rule: str, tool_name: str, target: str, descriptor: str) -> bool:
    """Return True if ``rule`` matches the given tool invocation.

    Matching is case-insensitive on the tool name and uses :mod:`fnmatch`
    globs on the target. Supported forms:

    * ``Tool``                  -> any target for ``Tool``
    * ``Tool(*)``               -> any target for ``Tool``
    * ``Tool(glob)``            -> glob over the target
    * ``Tool(prefix:*)``        -> glob over the target (``pytest -q`` matches
      ``Bash(pytest:*)`` because ``:`` separators are treated as ``*``)
    * ``Tool(full descriptor)`` -> glob over ``Tool(target)`` as a whole
    """
    split = _split_rule(rule)
    if split is None:
        return False
    rule_tool, rule_target = split
    if not fnmatch.fnmatch(tool_name.lower(), rule_tool.lower()):
        return False

    if rule_target == "*":
        return True

    # ``pytest:*`` style prefixes: treat the colon as a wildcard boundary so
    # ``Bash(pytest:*)`` matches ``Bash(pytest -q)`` and ``Bash(pytest)``.
    if rule_target.endswith(":*"):
        prefix = rule_target[:-2].strip()
        if not prefix:
            return False
        if any(tok in target for tok in _SHELL_META_TOKENS):
            return False
        clean_target = target.strip()
        return (
            clean_target == prefix
            or clean_target.startswith(prefix + " ")
            or clean_target.startswith(prefix + "/")
            or clean_target.startswith(prefix + "\\")
        )

    candidates = {target.strip(), descriptor}
    for candidate in candidates:
        if fnmatch.fnmatch(candidate, rule_target):
            return True
        if fnmatch.fnmatch(f"{tool_name}({candidate})", rule):
            return True

    return False


def evaluate_tool_permission(
    tool_name: str,
    target: str,
    repo_root: Path | None = None,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Evaluate granular allow / ask / deny permissions for a tool invocation.

    Precedence is ``deny`` > ``ask`` > ``allow`` > ``default``. Passing
    ``config`` skips loading from disk; otherwise the config is read from
    ``repo_root``.
    """
    tool_name = (tool_name or "").strip()
    target = (target or "").strip()
    descriptor = f"{tool_name}({target})"

    effective = config if config is not None else load_hooks_config(repo_root)
    effective = _normalize_config(effective)
    permissions = effective["permissions"]

    for kind in ("deny", "ask", "allow"):
        for rule in permissions.get(kind, []):
            if _rule_matches(rule, tool_name, target, descriptor):
                return {"decision": kind, "matched_rule": rule, "descriptor": descriptor}

    return {"decision": "default", "matched_rule": None, "descriptor": descriptor}


def _hook_matches(event_name: str, hook: dict[str, Any], context: dict[str, Any]) -> bool:
    """Decide whether a hook entry applies to this invocation.

    ``matcher`` is matched against the tool name (``PreToolUse``) or the
    ``agent_id`` / ``target`` / ``event`` fields of the context. ``*`` always
    matches.
    """
    matcher = hook.get("matcher") or "*"
    if matcher == "*":
        return True
    candidates = [
        context.get("tool"),
        context.get("agent_id"),
        context.get("target"),
        context.get("file"),
        event_name,
    ]
    return any(isinstance(c, str) and fnmatch.fnmatch(c, matcher) for c in candidates)


async def run_lifecycle_hooks(
    event_name: str,
    repo_root: Path,
    *,
    cwd: Path | None = None,
    context: dict[str, Any] | None = None,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """Run the hooks configured for ``event_name`` sequentially.

    Each hook command runs through the platform shell inside ``cwd`` (defaults
    to ``repo_root``) with the ``HARNESS_HOOK_EVENT`` and
    ``HARNESS_HOOK_CONTEXT`` (JSON) environment variables set. For blocking
    events (``PreToolUse`` / ``PreMerge``) execution stops at the first
    non-zero exit code and ``passed`` becomes False.

    Returns ``{"event", "passed", "results": [{"command", "exit_code", "output"}]}``.
    """
    config = load_hooks_config(repo_root)
    hooks = config["hooks"].get(event_name, [])
    ctx = dict(context or {})
    run_cwd = Path(cwd) if cwd is not None else Path(repo_root)

    results: list[dict[str, Any]] = []
    stop_on_failure = event_name in ("PreToolUse", "PreMerge")

    for hook in hooks:
        if not _hook_matches(event_name, hook, ctx):
            continue
        command = hook.get("command", "")
        env = dict(os.environ)
        for var in _SCRUBBED_ENV_VARS:
            env.pop(var, None)
        env["HARNESS_HOOK_EVENT"] = event_name
        try:
            env["HARNESS_HOOK_CONTEXT"] = json.dumps(ctx, default=str)
        except (TypeError, ValueError):
            env["HARNESS_HOOK_CONTEXT"] = "{}"

        exit_code = -1
        output = ""
        try:
            proc = await asyncio.create_subprocess_shell(
                command,
                cwd=str(run_cwd),
                env=env,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                limit=2 * 1024 * 1024,
            )
        except (OSError, ValueError) as exc:
            results.append({"command": command, "exit_code": -1, "output": f"[hook error] {exc}"})
            if stop_on_failure:
                break
            continue

        try:
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
            exit_code = proc.returncode if proc.returncode is not None else -1
            output = (stdout or b"").decode("utf-8", errors="replace")
        except asyncio.TimeoutError:
            proc.kill()
            try:
                await proc.communicate()
            except Exception:
                pass
            exit_code = -1
            output = f"Hook timed out after {timeout:g} seconds\n$ {command}"

        output = output.strip()
        if len(output) > _MAX_OUTPUT_CHARS:
            output = output[:_MAX_OUTPUT_CHARS] + "\n... [truncated]"

        results.append({"command": command, "exit_code": exit_code, "output": output})

        if stop_on_failure and exit_code != 0:
            break

    passed = all(result["exit_code"] == 0 for result in results)
    return {"event": event_name, "passed": passed, "results": results}
