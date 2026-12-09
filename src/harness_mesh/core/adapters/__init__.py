"""Adapters package for HarnessMesh.

Provides the base adapter interface and built-in implementations
for integrating with different agent backends.
"""

from harness_mesh.core.adapters.antigravity import AntigravityAdapter
from harness_mesh.core.adapters.base import AgentEvent, BaseAgentAdapter
from harness_mesh.core.adapters.claude_code import ClaudeCodeAdapter
from harness_mesh.core.adapters.copilot import CopilotAdapter
from harness_mesh.core.adapters.opencode import OpenCodeAdapter

__all__ = [
    "BaseAgentAdapter",
    "AgentEvent",
    "AntigravityAdapter",
    "ClaudeCodeAdapter",
    "CopilotAdapter",
    "OpenCodeAdapter",
]
