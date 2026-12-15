"""Mock adapter for testing HarnessMesh.

Simulates an agent that streams tokens, can perform file edits,
and supports @mentioning other agents for integration testing.
"""

from __future__ import annotations

import asyncio
import random
import re
from pathlib import Path
from typing import Any

from harness_mesh.core.adapters.base import BaseAgentAdapter
from harness_mesh.core.models import AgentConfig, AgentEvent, EventType


class MockAdapter(BaseAgentAdapter):
    """Mock agent adapter for testing and development.

    Simulates realistic agent behavior including:
    - Streaming token output
    - Thought events
    - Tool calls (file read/write)
    - @mention parsing for inter-agent communication
    - Configurable response patterns
    """

    def __init__(
        self,
        config: AgentConfig,
        *,
        response_delay: float = 0.05,
        token_chunk_size: int = 3,
        enable_file_ops: bool = True,
        mention_probability: float = 0.1,
    ) -> None:
        super().__init__(config)
        self.response_delay = response_delay
        self.token_chunk_size = token_chunk_size
        self.enable_file_ops = enable_file_ops
        self.mention_probability = mention_probability
        self._workdir: Path | None = None
        self._message_count = 0

    async def start(self, workdir: str, mcp_config_path: str | None = None) -> None:
        """Initialize the mock agent with a working directory."""
        self._workdir = Path(workdir).resolve()
        self._workdir.mkdir(parents=True, exist_ok=True)
        self._running = True
        self._session_id = f"mock-session-{self.config.id}-{random.randint(1000, 9999)}"

    def build_command(self, prompt: str, session_id: str | None = None) -> list[str]:
        """Build the CLI command for the mock adapter (for testing).
        
        This method is deterministic and unit-testable.
        """
        # Mock adapter doesn't use CLI, but return a representation for testing
        profile = self.config.permission_profile
        from harness_mesh.core.models import PermissionProfile
        
        cmd = ["mock-adapter"]
        if profile == PermissionProfile.READ_ONLY:
            cmd.append("--read-only")
        elif profile == PermissionProfile.WORKTREE_WRITE:
            cmd.append("--worktree-write")
        elif profile == PermissionProfile.ASK_APPROVAL:
            cmd.append("--ask-approval")
        elif profile == PermissionProfile.TURBO:
            cmd.append("--turbo")
        cmd.extend(["-m", self.config.model, prompt])
        return cmd

    async def send(
        self, prompt: str, session_id: str | None = None
    ) -> Any:  # AsyncIterator[AgentEvent]
        """Simulate agent response with streaming tokens and optional tool calls."""
        if not self._running:
            raise RuntimeError(f"Agent {self.config.id} not started")

        if session_id:
            self._session_id = session_id

        self._message_count += 1

        # Parse @mentions in prompt
        mentions = self._parse_mentions(prompt)

        # Simulate thinking
        yield AgentEvent(
            type=EventType.THOUGHT,
            agent_id=self.config.id,
            task_id="",
            payload={"thought": f"Processing message #{self._message_count}: {prompt[:50]}..."},
        )

        # Simulate token streaming
        response = self._generate_response(prompt, mentions)
        tokens = self._chunk_text(response)

        for i, chunk in enumerate(tokens):
            await asyncio.sleep(self.response_delay)
            yield AgentEvent(
                type=EventType.TOKEN,
                agent_id=self.config.id,
                task_id="",
                payload={"token": chunk, "index": i, "total": len(tokens)},
            )

        # Simulate potential file operation
        if self.enable_file_ops and random.random() < 0.3:
            async for event in self._simulate_file_operation():
                yield event

        # Simulate @mention if triggered
        if mentions and random.random() < self.mention_probability:
            mentioned = random.choice(mentions)
            yield AgentEvent(
                type=EventType.MESSAGE_POSTED,
                agent_id=self.config.id,
                task_id="",
                payload={
                    "recipient": mentioned,
                    "content": f"Hey @{mentioned}, {self._generate_mention_content()}",
                },
            )

        # Final completion event
        yield AgentEvent(
            type=EventType.STATUS_CHANGED,
            agent_id=self.config.id,
            task_id="",
            payload={"status": "idle", "message_count": self._message_count},
        )

    async def stop(self) -> None:
        """Stop the mock agent."""
        self._running = False
        self._workdir = None

    def _parse_mentions(self, text: str) -> list[str]:
        """Extract @mentions from text."""
        return re.findall(r"@([a-z0-9_-]+)", text)

    def _generate_response(self, prompt: str, mentions: list[str]) -> str:
        """Generate a mock response based on prompt and mentions."""
        responses = [
            f"I'll help with that task. Let me analyze the requirements.",
            f"Understood. I'm working on: {prompt[:60]}...",
            f"Processing your request. Current hop: {self._message_count}.",
            f"Task noted. I'll proceed with the implementation.",
            f"Got it. Let me break this down into steps.",
        ]

        if mentions:
            responses.append(f"I see you mentioned: {', '.join('@' + m for m in mentions)}")

        return random.choice(responses)

    def _generate_mention_content(self) -> str:
        """Generate content for an @mention message."""
        return random.choice([
            "could you review my changes?",
            "please take a look at this approach.",
            "what do you think about this design?",
            "need your input on the next step.",
        ])

    def _chunk_text(self, text: str) -> list[str]:
        """Split text into chunks for streaming simulation."""
        words = text.split()
        chunks = []
        current = []

        for word in words:
            current.append(word)
            if len(current) >= self.token_chunk_size:
                chunks.append(" ".join(current) + " ")
                current = []

        if current:
            chunks.append(" ".join(current))

        return chunks

    async def _simulate_file_operation(self) -> None:
        """Simulate a file read/write operation."""
        if not self._workdir:
            return

        # Create a mock file operation
        test_file = self._workdir / f"mock_output_{self._message_count}.md"
        content = f"# Mock Output\n\nAgent: {self.config.id}\nMessage: {self._message_count}\n"

        try:
            test_file.write_text(content, encoding="utf-8")
            yield AgentEvent(
                type=EventType.TOOL_CALL,
                agent_id=self.config.id,
                task_id="",
                payload={
                    "tool": "write_file",
                    "path": str(test_file.relative_to(self._workdir)),
                    "content": content,
                },
            )
        except OSError:
            pass  # Ignore file errors in mock