"""Shared fixtures for the orchestrator client's tests.

The agent package is its own image and its own lockfile, so the backend does not depend on it.
These tests put its source directory on the path to run against it: the drift test compares its
wire models with the backend's, and the round trip drives the client through the real agent app.
That is what makes the second copy of the models (below) bound rather than trusted.
"""

import sys
from pathlib import Path

AGENT_SRC = Path(__file__).resolve().parents[3] / "agent" / "src"
if str(AGENT_SRC) not in sys.path:
    sys.path.insert(0, str(AGENT_SRC))

SECRET = "backend-agent-secret-0123456789-abcdef"
OTHER_SECRET = "another-agent-secret-9876543210-fedcba"
INSTANCE_ID = "3f1a7c52-0b6e-4d8a-9e41-2c5d7b8a9f10"
OTHER_INSTANCE_ID = "7a2b9c10-4d3e-4f5a-8b6c-1d2e3f4a5b6c"
RUN_ID = "9b0c2d4e-6f81-4a3b-8c5d-7e9f1a2b3c4d"
MAIN_REF = "ghcr.io/grep-the-flag/minigame-demo@sha256:" + "a" * 64
COMPANION_REF = "ghcr.io/grep-the-flag/minigame-demo-web@sha256:" + "b" * 64
MANAGEMENT_TOKEN = "management-token-0123456789abcdef0123"
PEER_TOKEN = "peer-token-fedcba9876543210fedcba98"
