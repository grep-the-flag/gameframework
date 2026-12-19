import copy
from collections.abc import Callable
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel

from gfagent.audit import AuditRecord
from gfagent.commands import COMMANDS, CommandRequest, CommandSpec
from gfagent.config import Settings
from gfagent.main import create_app

SECRET = "agent-secret-0123456789-abcdefghij"
WRONG_SECRET = "wrong-secret-9876543210-zyxwvutsrq"

INSTANCE_ID = "3f1a7c52-0b6e-4d8a-9e41-2c5d7b8a9f10"
RUN_ID = "9b0c2d4e-6f81-4a3b-8c5d-7e9f1a2b3c4d"
MAIN_REF = "ghcr.io/grep-the-flag/minigame-demo@sha256:" + "a" * 64
COMPANION_REF = "ghcr.io/grep-the-flag/minigame-demo-web@sha256:" + "b" * 64
MANAGEMENT_TOKEN = "management-token-0123456789abcdef0123"
PEER_TOKEN = "peer-token-fedcba9876543210fedcba98"

# Orchestrator agent contract §0: the allowlist is exactly these seven.
CONTRACT_COMMANDS = [
    "deploy_instance",
    "remove_instance",
    "stop_instance",
    "start_instance",
    "query_observed_state",
    "apply_proxy_entrypoints",
    "preload_image",
]

_RESOURCES = {"cpu": "0.5", "memory": "256M", "pids": 256}

DEPLOY_ONE: dict[str, Any] = {
    "instance_id": INSTANCE_ID,
    "run_id": RUN_ID,
    "minigame_id": "slide-puzzle",
    "callback": {"host": "callback.event.example.com"},
    "main": {"image": MAIN_REF, "alias": None, "publishes": True, "resources": dict(_RESOURCES)},
    "companion": None,
    "credentials": {"management_token": MANAGEMENT_TOKEN, "peer_token": None},
}

DEPLOY_TWO: dict[str, Any] = {
    **DEPLOY_ONE,
    "minigame_id": "command-injection",
    "main": {"image": MAIN_REF, "alias": "main", "publishes": False, "resources": dict(_RESOURCES)},
    "companion": {
        "image": COMPANION_REF,
        "alias": "companion",
        "publishes": True,
        "resources": dict(_RESOURCES),
    },
    "credentials": {"management_token": MANAGEMENT_TOKEN, "peer_token": PEER_TOKEN},
}

# One valid request body per command, transcribed from contract §5.
BODIES: dict[str, dict[str, Any]] = {
    "deploy_instance": DEPLOY_ONE,
    "remove_instance": {"instance_id": INSTANCE_ID},
    "stop_instance": {"instance_id": INSTANCE_ID},
    "start_instance": {"instance_id": INSTANCE_ID},
    "query_observed_state": {"instance_ids": None, "image_refs": [MAIN_REF]},
    "apply_proxy_entrypoints": {"run_id": RUN_ID, "ports": [20001, 20002]},
    "preload_image": {"image_ref": MAIN_REF},
}

AUTH = {"Authorization": f"Bearer {SECRET}"}

# Contract §11: the proxy's static ports, so that `port_reserved` is decidable.
PROXY_STATIC_PORTS = [80, 443, 8080]


def make_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "secret": SECRET,
        "proxy_static_ports": PROXY_STATIC_PORTS,
        "peer_worker": "gf-worker",
        "peer_ingress": "gf-callback-ingress",
        "peer_proxy": "gf-proxy",
        "proxy_probe_network": "gf-proxy-probe",
        "proxy_ping_port": 8080,
        # M3 Task 20, item (h): the test configuration switches the disk bound off, as an empty
        # variable does; the tests of the bound set it themselves.
        "container_disk_limit": "",
    }
    return Settings(**{**values, **overrides})  # type: ignore[arg-type]


HANDLE = "gf-" + INSTANCE_ID.replace("-", "") + "-main"
COMPANION_HANDLE = "gf-" + INSTANCE_ID.replace("-", "") + "-companion"
DIGEST = "sha256:" + "a" * 64

OBSERVED_STATE: dict[str, Any] = {
    "contract_version": 1,
    "observed_at": "2026-12-06T13:32:08.299592Z",
    "runtime": {
        "driver": "compose",
        "security_options": ["name=seccomp,profile=builtin"],
        "container_disk_limit": {"bytes": 1073741824, "enforced": True},
    },
    "instances": [
        {
            "instance_id": INSTANCE_ID,
            "run_id": RUN_ID,
            "minigame_id": "command-injection",
            "containers": [
                {
                    "role": "main",
                    "handle": HANDLE,
                    "state": "running",
                    "health": "none",
                    "image_digest": DIGEST,
                    "started_at": "2026-12-06T13:30:00Z",
                    "finished_at": None,
                    "exit_code": None,
                    "oom_killed": False,
                    "restart_count": 0,
                },
                {
                    "role": "companion",
                    "handle": COMPANION_HANDLE,
                    "state": "missing",
                    "health": "none",
                    "image_digest": None,
                    "started_at": None,
                    "finished_at": None,
                    "exit_code": None,
                    "oom_killed": False,
                    "restart_count": 0,
                },
            ],
            "networks": [
                {
                    "kind": "mgmt",
                    "name": "gf-mgmt-" + INSTANCE_ID.replace("-", ""),
                    "members": [HANDLE, "gf-worker"],
                }
            ],
        }
    ],
    "images": [{"image_ref": MAIN_REF, "present": True, "digest": DIGEST}],
    "services": {
        "proxy": {
            "handle": "gf-proxy",
            "state": "running",
            "health": "healthy",
            "configured_entrypoints": [20001, 20002],
        },
        "callback_ingress": {
            "handle": "gf-callback-ingress",
            "state": "running",
            "health": "healthy",
        },
    },
}

# One valid response body per command, transcribed from contract §5 and §6.
RESPONSES: dict[str, dict[str, Any]] = {
    "deploy_instance": {
        "instance_id": INSTANCE_ID,
        "already_deployed": False,
        "containers": [
            {"role": "main", "handle": HANDLE, "image_digest": DIGEST, "state": "running"}
        ],
        "networks": [{"kind": "mgmt", "name": "gf-mgmt-" + INSTANCE_ID.replace("-", "")}],
    },
    "remove_instance": {
        "instance_id": INSTANCE_ID,
        "already_absent": False,
        "removed": {
            "containers": [HANDLE],
            "networks": ["gf-mgmt-" + INSTANCE_ID.replace("-", "")],
        },
    },
    "stop_instance": {
        "instance_id": INSTANCE_ID,
        "containers": [{"role": "main", "handle": HANDLE, "state": "exited"}],
    },
    "start_instance": {
        "instance_id": INSTANCE_ID,
        "containers": [{"role": "main", "handle": HANDLE, "state": "running"}],
    },
    "query_observed_state": OBSERVED_STATE,
    "apply_proxy_entrypoints": {
        "run_id": RUN_ID,
        "recreated": True,
        "proxy": {"handle": "gf-proxy", "state": "running", "healthy": True},
        "configured": [20001, 20002],
        "bound": [20001, 20002],
        "missing": [],
    },
    "preload_image": {"image_ref": MAIN_REF, "digest": DIGEST, "pulled": True, "size_bytes": 1234},
}


def body_with(base: dict[str, Any], path: str, value: Any) -> dict[str, Any]:
    """A deep copy of `base` with one value set at a dotted path, or removed when the value is
    the `...` sentinel."""
    body = copy.deepcopy(base)
    *parents, leaf = path.split(".")
    node: Any = body
    for key in parents:
        node = node[key]
    if value is ...:
        del node[leaf]
    else:
        node[leaf] = value
    return body


class ListAuditSink:
    def __init__(self) -> None:
        self.records: list[AuditRecord] = []

    def emit(self, record: AuditRecord) -> None:
        self.records.append(record)

    def dumped(self) -> str:
        return "\n".join(record.model_dump_json() for record in self.records)


class RecordingDriver:
    """A driver double that records what it is asked and answers with the contract's example
    response for the command; `on_call` runs inside `execute`, so a test can look at the world
    while the driver is being called."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, CommandRequest]] = []
        self.on_call: Callable[[], None] | None = None
        self.raises: Exception | None = None

    async def execute(self, command: str, request: CommandRequest) -> BaseModel:
        self.calls.append((command, request))
        if self.on_call is not None:
            self.on_call()
        if self.raises is not None:
            raise self.raises
        return COMMANDS[command].response_model.model_validate(RESPONSES[command])


@pytest.fixture
def settings() -> Settings:
    return make_settings()


@pytest.fixture
def audit() -> ListAuditSink:
    return ListAuditSink()


@pytest.fixture
def driver() -> RecordingDriver:
    return RecordingDriver()


MakeClient = Callable[..., TestClient]


@pytest.fixture
def make_client(settings: Settings, audit: ListAuditSink, driver: RecordingDriver) -> MakeClient:
    def make(
        *,
        commands: dict[str, CommandSpec] | None = None,
        peer: tuple[str, int] = ("127.0.0.1", 50000),
        settings: Settings = settings,
    ) -> TestClient:
        app = create_app(settings, driver=driver, audit=audit, commands=commands)
        # A server-side failure is the response under test, not a test error; and the peer is
        # pinned to a real socket address, as the backend's client pins its own.
        return TestClient(app, raise_server_exceptions=False, client=peer)

    return make


@pytest.fixture
def client(make_client: MakeClient) -> TestClient:
    return make_client()


def narrowed(without: str) -> dict[str, CommandSpec]:
    return {name: spec for name, spec in COMMANDS.items() if name != without}
