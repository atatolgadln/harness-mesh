"""Standalone PyInstaller entrypoint for HarnessMesh backend.

Handles both the FastAPI + WebSocket server (default) and the stdio MCP server
(when invoked with ``--mcp``) from a single frozen executable.
"""

from __future__ import annotations

import multiprocessing
import sys


def main() -> None:
    """Dispatch between MCP stdio server and FastAPI backend server."""
    multiprocessing.freeze_support()

    if "--mcp" in sys.argv[1:]:
        remaining = [arg for arg in sys.argv[1:] if arg != "--mcp"]
        from harness_mesh.core.mcp_server import main as mcp_main

        mcp_main(remaining)
        return

    from harness_mesh.server.api import main as api_main

    api_main()


if __name__ == "__main__":
    main()
