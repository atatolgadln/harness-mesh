"""Secret / PII pre-commit scanner.

Pure-stdlib (`re` only) detector for commonly leaked credentials and PII in
text / diffs. Every finding carries a line number, a finding type, a severity
and a **redacted** snippet — raw secrets are never returned to the caller.
"""

from __future__ import annotations

import re
from typing import Any


class _Pattern:
    """A single compiled detection rule."""

    __slots__ = ("name", "severity", "regex")

    def __init__(self, name: str, severity: str, regex: re.Pattern[str]) -> None:
        self.name = name
        self.severity = severity
        self.regex = regex


# High-severity credential patterns. Order matters: specific vendor prefixes run
# before the generic OpenAI `sk-` rule so findings are labelled precisely.
_HIGH_PATTERNS: tuple[_Pattern, ...] = (
    _Pattern(
        "private_key",
        "high",
        re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA |PGP )?PRIVATE KEY-----"),
    ),
    _Pattern("anthropic_key", "high", re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{16,}")),
    _Pattern("nvidia_nim_key", "high", re.compile(r"\bnvapi-[A-Za-z0-9_\-]{20,}")),
    _Pattern("github_token", "high", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}")),
    _Pattern("github_token", "high", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}")),
    _Pattern("google_api_key", "high", re.compile(r"\bAIza[0-9A-Za-z_\-]{30,}")),
    _Pattern("aws_access_key", "high", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    _Pattern("stripe_key", "high", re.compile(r"\b(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{16,}")),
    _Pattern("openai_key", "high", re.compile(r"\bsk-(?!ant-)[A-Za-z0-9_\-]{16,}")),
    _Pattern(
        "api_key_assignment",
        "high",
        re.compile(r"api_key\s*=\s*[\"'][^\"'\s]{12,}[\"']", re.IGNORECASE),
    ),
    _Pattern(
        "password_assignment",
        "high",
        re.compile(r"password\s*=\s*[\"'][^\"'\s]{6,}[\"']", re.IGNORECASE),
    ),
    _Pattern(
        "bearer_token",
        "high",
        re.compile(r"\bBearer\s+[A-Za-z0-9\-_\.]{20,}", re.IGNORECASE),
    ),
)

# Warning-severity PII patterns (surfaced, but do not block a commit by default).
_WARNING_PATTERNS: tuple[_Pattern, ...] = (
    _Pattern(
        "ssn",
        "warning",
        re.compile(r"(?<!\d)\d{3}-\d{2}-\d{4}(?!\d)"),
    ),
    _Pattern(
        "email",
        "warning",
        re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b"),
    ),
)

_ALL_PATTERNS: tuple[_Pattern, ...] = _HIGH_PATTERNS + _WARNING_PATTERNS


def _finding_type_name(pattern_name: str) -> str:
    """Human-friendly finding type label, e.g. ``openai_key`` -> ``OpenAI API key``."""
    return {
        "private_key": "Private key",
        "anthropic_key": "Anthropic API key",
        "nvidia_nim_key": "NVIDIA NIM API key",
        "github_token": "GitHub token",
        "google_api_key": "Google AI API key",
        "aws_access_key": "AWS access key",
        "stripe_key": "Stripe API key",
        "openai_key": "OpenAI API key",
        "api_key_assignment": "Hardcoded API key",
        "password_assignment": "Hardcoded password",
        "bearer_token": "Bearer token",
        "ssn": "SSN-like PII",
        "email": "Email address",
    }.get(pattern_name, pattern_name)


def _redact(snippet: str) -> str:
    """Redact a matched snippet, keeping only a short identifying prefix.

    Guarantees the raw secret never leaves this module: for anything longer than
    a handful of characters only the first ``4`` chars plus an ellipsis survive.
    """
    cleaned = snippet.strip()
    if "-----BEGIN" in cleaned:
        # Private key headers carry no secret material themselves.
        label = cleaned.split("-----BEGIN", 1)[1].strip(" -")
        return f"-----BEGIN {label or 'PRIVATE KEY'}-----[REDACTED]"
    if len(cleaned) <= 8:
        return "[REDACTED]"
    return cleaned[:4] + "…[REDACTED]"


def scan_text_for_secrets(text: str) -> list[dict[str, Any]]:
    """Scan ``text`` for leaked secrets and PII.

    Returns a list of findings, each a dict::

        {
            "line": 12,
            "type": "OpenAI API key",
            "severity": "high" | "warning",
            "snippet": "<redacted preview>",
        }

    API keys / private keys / hardcoded credentials are ``high`` severity;
    emails and SSN-like PII are reported as ``warning`` only.
    """
    if not text:
        return []

    findings: list[dict[str, Any]] = []
    seen: set[tuple[int, str, str]] = set()

    for line_no, line in enumerate(text.splitlines(), start=1):
        for pattern in _ALL_PATTERNS:
            for match in pattern.regex.finditer(line):
                finding_type = _finding_type_name(pattern.name)
                key = (line_no, finding_type, pattern.severity)
                if key in seen:
                    continue
                seen.add(key)
                findings.append(
                    {
                        "line": line_no,
                        "type": finding_type,
                        "severity": pattern.severity,
                        "snippet": _redact(match.group(0)),
                    }
                )

    findings.sort(key=lambda f: (f["line"], 0 if f["severity"] == "high" else 1))
    return findings


def high_severity_findings(findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Filter findings down to the blocking (high severity) ones."""
    return [f for f in findings if f.get("severity") == "high"]
