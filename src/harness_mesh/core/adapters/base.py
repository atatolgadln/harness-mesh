"""Base adapter interface for HarnessMesh agents.

Defines the contract that all agent adapters must implement
to integrate with the orchestration system.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from typing import Any

from harness_mesh.core.models import AgentConfig, AgentEvent


class BaseAgentAdapter(ABC):
    """Abstract base class for agent adapters.

    All agent backends (Claude, OpenAI, local models, etc.) must
    implement this interface to work with the orchestrator.
    """

    def __init__(self, config: AgentConfig) -> None:
        self.config = config
        self._running = False
        self._session_id: str | None = None

    @property
    def id(self) -> str:
        """Unique agent identifier."""
        return self.config.id

    @property
    def is_running(self) -> bool:
        """Whether the agent is currently running."""
        return self._running

    @property
    def session_id(self) -> str | None:
        """Current session identifier."""
        return self._session_id

    @abstractmethod
    async def start(self, workdir: str, mcp_config_path: str | None = None) -> None:
        """Initialize and start the agent.

        Args:
            workdir: Working directory for the agent (usually a git worktree).
            mcp_config_path: Optional path to MCP configuration file.
        """
        pass

    @abstractmethod
    def send(
        self, prompt: str, session_id: str | None = None
    ) -> AsyncIterator[AgentEvent]:
        """Send a prompt to the agent and stream events.

        Args:
            prompt: The prompt/message to send to the agent.
            session_id: Optional session identifier for continuity.

        Yields:
            AgentEvent objects representing the agent's response stream.
        """
        pass

    @abstractmethod
    def build_command(self, prompt: str, session_id: str | None = None) -> list[str]:
        """Build the CLI command for the given prompt and permission profile.
        
        This method is deterministic and unit-testable.
        
        Args:
            prompt: The prompt/message to send to the agent.
            session_id: Optional session identifier for continuity.
            
        Returns:
            List of command arguments.
        """
        pass

    @abstractmethod
    async def stop(self) -> None:
        """Stop the agent and clean up resources."""
        pass

    async def __aenter__(self) -> BaseAgentAdapter:
        return self

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        await self.stop()
