"""PTY Terminal Manager for HarnessMesh.

Provides cross-platform PTY session management with pywinpty on Windows
and asyncio.create_subprocess_exec fallback on Unix-like systems.
"""

from __future__ import annotations

import asyncio
import os
import secrets
import signal
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

# Try to import pywinpty for Windows
try:
    import pywinpty  # type: ignore[import-untyped]

    PYWINPTY_AVAILABLE = True
except ImportError:
    PYWINPTY_AVAILABLE = False


@dataclass
class PTYSession:
    """Represents an active PTY session."""

    session_id: str
    backend: str  # "pywinpty" or "asyncio"
    cwd: str
    process: Any = field(default=None, repr=False)
    pty: Any = field(default=None, repr=False)  # pywinpty.PtyProcess or asyncio subprocess
    _closed: bool = field(default=False, repr=False)
    _reader_tasks: list[asyncio.Task[Any]] = field(default_factory=list, repr=False)

    def is_closed(self) -> bool:
        return self._closed


class PTYManager:
    """Manages PTY terminal sessions with cross-platform support."""

    def __init__(self, repo_path: Path) -> None:
        self._repo_path = repo_path.resolve()
        self._sessions: dict[str, PTYSession] = {}
        self._lock = asyncio.Lock()

    @property
    def repo_path(self) -> Path:
        return self._repo_path

    def _validate_cwd(self, cwd: str | None) -> Path:
        """Validate and resolve cwd to be within repo_path."""
        if cwd is None:
            return self._repo_path

        target = Path(cwd).resolve()
        try:
            target.relative_to(self._repo_path)
        except ValueError:
            # If cwd is outside repo_path, fall back to repo_path
            return self._repo_path
        return target

    async def create_session(
        self,
        cols: int = 120,
        rows: int = 30,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
    ) -> PTYSession:
        """Create a new PTY session.

        Args:
            cols: Terminal columns (default 120)
            rows: Terminal rows (default 30)
            cwd: Working directory (must be within repo_path)
            env: Additional environment variables

        Returns:
            PTYSession with session_id, backend, and cwd
        """
        async with self._lock:
            # 8 hex chars preserves existing 8-char session_id API/test contract
            session_id = secrets.token_hex(4)
            safe_cwd = self._validate_cwd(cwd)

            # Prepare environment
            session_env = os.environ.copy()
            if env:
                session_env.update(env)
            session_env.update({
                "TERM": "xterm-256color",
                "COLUMNS": str(cols),
                "LINES": str(rows),
            })

            if sys.platform == "win32" and PYWINPTY_AVAILABLE:
                return await self._create_windows_session(session_id, safe_cwd, cols, rows, session_env)
            else:
                return await self._create_unix_session(session_id, safe_cwd, cols, rows, session_env)

    async def _create_windows_session(
        self,
        session_id: str,
        cwd: Path,
        cols: int,
        rows: int,
        env: dict[str, str],
    ) -> PTYSession:
        """Create a PTY session using pywinpty on Windows."""
        # Use cmd.exe as the default shell on Windows
        shell = os.environ.get("COMSPEC", "cmd.exe")

        pty = pywinpty.PtyProcess.spawn(
            [shell],
            cwd=str(cwd),
            env=env,
            cols=cols,
            rows=rows,
        )

        session = PTYSession(
            session_id=session_id,
            backend="pywinpty",
            cwd=str(cwd),
            process=pty,
            pty=pty,
        )
        self._sessions[session_id] = session
        return session

    async def _create_unix_session(
        self,
        session_id: str,
        cwd: Path,
        cols: int,
        rows: int,
        env: dict[str, str],
    ) -> PTYSession:
        """Create a PTY session using asyncio.create_subprocess_exec."""
        # On Windows, use cmd.exe; on Unix, use the default shell
        if sys.platform == "win32":
            shell = os.environ.get("COMSPEC", "cmd.exe")
            # cmd.exe doesn't support start_new_session, so we handle it differently
            process = await asyncio.create_subprocess_exec(
                shell,
                cwd=str(cwd),
                env=env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                creationflags=0x00000200,  # CREATE_NEW_PROCESS_GROUP
            )
        else:
            shell = os.environ.get("SHELL", "/bin/bash")
            process = await asyncio.create_subprocess_exec(
                shell,
                cwd=str(cwd),
                env=env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                start_new_session=True,
            )

        session = PTYSession(
            session_id=session_id,
            backend="asyncio",
            cwd=str(cwd),
            process=process,
            pty=process,
        )
        self._sessions[session_id] = session
        return session

    def get_session(self, session_id: str) -> PTYSession | None:
        """Get a session by ID."""
        return self._sessions.get(session_id)

    async def write_input(self, session_id: str, data: str) -> bool:
        """Write input data to a PTY session.

        Args:
            session_id: Session identifier
            data: Input data to send

        Returns:
            True if written successfully, False if session not found or closed
        """
        session = self._sessions.get(session_id)
        if not session or session.is_closed():
            return False

        try:
            if session.backend == "pywinpty":
                session.pty.write(data)
            else:
                if session.process.stdin:
                    session.process.stdin.write(data.encode("utf-8", errors="replace"))
                    await session.process.stdin.drain()
            return True
        except (BrokenPipeError, OSError, AttributeError):
            return False

    async def resize(self, session_id: str, cols: int, rows: int) -> bool:
        """Resize the PTY session.

        Args:
            session_id: Session identifier
            cols: New column count
            rows: New row count

        Returns:
            True if resized successfully, False otherwise
        """
        session = self._sessions.get(session_id)
        if not session or session.is_closed():
            return False

        try:
            if session.backend == "pywinpty":
                session.pty.set_size(cols, rows)
            else:
                # For asyncio subprocess, we can't easily resize the PTY
                # but we can update the environment variables
                pass
            return True
        except (OSError, AttributeError):
            return False

    async def read_output(self, session_id: str, max_bytes: int = 4096) -> bytes | None:
        """Read output from a PTY session (non-blocking).

        Args:
            session_id: Session identifier
            max_bytes: Maximum bytes to read

        Returns:
            Output bytes or None if session not found/closed/error
        """
        session = self._sessions.get(session_id)
        if not session or session.is_closed():
            return None

        try:
            if session.backend == "pywinpty":
                # pywinpty read is blocking, so we use a thread
                data = await asyncio.get_event_loop().run_in_executor(
                    None, session.pty.read, max_bytes
                )
                return data.encode("utf-8", errors="replace") if isinstance(data, str) else data
            else:
                if session.process.stdout:
                    data = await asyncio.wait_for(
                        session.process.stdout.read(max_bytes),
                        timeout=0.1,
                    )
                    return data
        except (asyncio.TimeoutError, OSError, AttributeError):
            return b""
        return b""

    async def wait_exit(self, session_id: str) -> int | None:
        """Wait for session process to exit and return exit code.

        Args:
            session_id: Session identifier

        Returns:
            Exit code or None if session not found
        """
        session = self._sessions.get(session_id)
        if not session:
            return None

        try:
            if session.backend == "pywinpty":
                # pywinpty doesn't have a direct wait, poll for exit
                while session.pty.isalive():
                    await asyncio.sleep(0.1)
                return session.pty.exitstatus
            else:
                return await session.process.wait()
        except (OSError, AttributeError):
            return -1

    async def close_session(self, session_id: str) -> bool:
        """Gracefully close a PTY session.

        Args:
            session_id: Session identifier

        Returns:
            True if closed successfully, False if not found
        """
        async with self._lock:
            session = self._sessions.pop(session_id, None)
            if not session:
                return False

            session._closed = True

            # Cancel any attached reader tasks first so they stop using the session.
            reader_tasks = list(getattr(session, "_reader_tasks", ()))
            for task in reader_tasks:
                if not task.done():
                    task.cancel()
            for task in reader_tasks:
                if task is asyncio.current_task():
                    continue
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                except Exception:
                    pass

            if session.backend == "pywinpty":
                if session.pty is not None and session.pty.isalive():
                    # Gracefully close the PTY: terminate then force kill if needed.
                    try:
                        session.pty.terminate(force=False)
                    except (ProcessLookupError, OSError, AttributeError):
                        pass
                    deadline = asyncio.get_running_loop().time() + 2.0
                    while session.pty.isalive() and asyncio.get_running_loop().time() < deadline:
                        await asyncio.sleep(0.05)
                    if session.pty.isalive():
                        try:
                            session.pty.terminate(force=True)
                        except (ProcessLookupError, OSError, AttributeError):
                            pass
                return True

            # asyncio subprocess: close stdin, terminate, then force kill if needed.
            process = session.process
            if process is not None:
                # Close stdin pipe so interactive shells see EOF.
                try:
                    stdin = getattr(process, "stdin", None)
                    if stdin is not None and not stdin.is_closing():
                        stdin.close()
                        try:
                            await asyncio.wait_for(stdin.wait_closed(), timeout=0.5)
                        except Exception:
                            pass
                except Exception:
                    pass

                if process.returncode is None:
                    try:
                        process.terminate()
                    except (ProcessLookupError, OSError):
                        pass

                    try:
                        await asyncio.wait_for(process.wait(), timeout=2.0)
                    except asyncio.TimeoutError:
                        try:
                            process.kill()
                        except (ProcessLookupError, OSError):
                            pass
                        try:
                            await asyncio.wait_for(process.wait(), timeout=2.0)
                        except (asyncio.TimeoutError, ProcessLookupError, OSError):
                            pass
                    except (ProcessLookupError, OSError, RuntimeError):
                        pass

            return True

    async def close_all(self) -> int:
        """Close all active PTY sessions.

        Returns:
            Number of sessions closed
        """
        session_ids = list(self._sessions.keys())
        closed = 0
        for session_id in session_ids:
            if await self.close_session(session_id):
                closed += 1
        return closed

    def list_sessions(self) -> list[dict[str, Any]]:
        """List all active sessions."""
        return [
            {
                "session_id": s.session_id,
                "backend": s.backend,
                "cwd": s.cwd,
                "closed": s.is_closed(),
            }
            for s in self._sessions.values()
        ]