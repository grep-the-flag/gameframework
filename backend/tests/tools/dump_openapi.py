"""Dumps the application's OpenAPI schema, the document the frontend's types are generated from.

    cd backend && uv run python -m tests.tools.dump_openapi          # to standard output
    cd backend && uv run python -m tests.tools.dump_openapi --write  # rewrites the committed copy

The committed copy is `frontend/src/api/openapi.json` (M4 Task 6; ADR-0004: the schema is the
contract). `tests/api/test_openapi_contract.py::test_the_committed_schema_is_current` fails when it
differs from what this prints, and names the second command.

The application is built from settings, and `Settings` has no default for the values a deployment
must choose (ADR-0007, M2 Task 3). Importing `gameframework.main` builds it, so the minimum
non-production environment is set here first, as `tests/conftest.py` does for a test run, and only
where the caller has not set a value. Nothing here is a deployment's: the schema depends on no
setting, and no value below reaches a file, a socket or a database.
"""

import json
import os
import sys
from pathlib import Path

_ENVIRONMENT = {
    "GF_DATABASE_URL": "postgresql+psycopg://gameframework:gameframework@localhost:5432/gameframework",
    "GF_FRONTEND_ORIGIN": "https://app.event.example.com",
    "GF_DATA_DIR": "/nonexistent/gameframework-schema-dump",
    "GF_COOKIE_DOMAIN": "event.example.com",
    "GF_PLAYER_TCP_HOST": "event.example.com",
    "GF_EVENT_DOMAIN": "event.example.com",
    "GF_TCP_PORT_RANGE": "20000-29999",
    "GF_PLAYER_NETWORK_CIDR": "192.0.2.0/24",
    "GF_PROXY_SECRET": "schema-dump-proxy-secret-0123456789",
    "GF_AGENT_URL": "http://gf-agent:8000",
    "GF_AGENT_SECRET": "schema-dump-agent-secret-0123456789",
    "GF_VAULT_KEY": "1:dGVzdC12YXVsdC1rZXktMDEyMzQ1Njc4OWFiY2RlZmc=",
}
for _name, _value in _ENVIRONMENT.items():
    os.environ.setdefault(_name, _value)

COMMITTED = Path(__file__).resolve().parents[3] / "frontend" / "src" / "api" / "openapi.json"


def render() -> str:
    from gameframework.main import create_app

    return json.dumps(create_app().openapi(), indent=2, sort_keys=True) + "\n"


def main(arguments: list[str]) -> int:
    if arguments not in ([], ["--write"]):
        print("usage: python -m tests.tools.dump_openapi [--write]", file=sys.stderr)
        return 2
    text = render()
    if arguments:
        COMMITTED.parent.mkdir(parents=True, exist_ok=True)
        COMMITTED.write_text(text)
        print(f"wrote {COMMITTED}", file=sys.stderr)
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
