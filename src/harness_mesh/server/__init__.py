"""Server package for HarnessMesh.

Provides the FastAPI + WebSocket bridge for the Desktop App,
exposing the Orchestrator via REST and real-time event streams.
"""

from harness_mesh.server.api import create_app, main

__all__ = ["create_app", "main"]
