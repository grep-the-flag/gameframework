"""The backend's wire models are a second copy of the agent's, because the two packages share no
code. This is what keeps the copy honest: for every command, the JSON schema of each model is the
agent's, so a field, a type, a pattern or an enum added on one side fails here on the other."""

from typing import Any

import pytest
from gfagent.commands import COMMANDS  # type: ignore[import-not-found]
from pydantic import BaseModel

from gameframework.services import orchestrator_models as backend

# command -> (the backend's request model, the backend's response model)
BACKEND: dict[str, tuple[type[BaseModel], type[BaseModel]]] = {
    "deploy_instance": (backend.DeployInstanceRequest, backend.DeployInstanceResponse),
    "remove_instance": (backend.InstanceRequest, backend.RemoveInstanceResponse),
    "stop_instance": (backend.InstanceRequest, backend.InstanceContainersResponse),
    "start_instance": (backend.InstanceRequest, backend.InstanceContainersResponse),
    "query_observed_state": (backend.QueryObservedStateRequest, backend.ObservedState),
    "apply_proxy_entrypoints": (
        backend.ApplyProxyEntrypointsRequest,
        backend.ApplyProxyEntrypointsResponse,
    ),
    "preload_image": (backend.PreloadImageRequest, backend.PreloadImageResponse),
}


def _without_descriptions(node: Any) -> Any:
    # A docstring becomes a `description`: documentation, not wire shape.
    if isinstance(node, dict):
        return {k: _without_descriptions(v) for k, v in node.items() if k != "description"}  # type: ignore[reportUnknownVariableType]
    if isinstance(node, list):
        return [_without_descriptions(v) for v in node]  # type: ignore[reportUnknownVariableType]
    return node


def _schema(model: Any) -> dict[str, Any]:
    return _without_descriptions(model.model_json_schema(mode="validation"))


def test_the_backend_models_every_command_the_agent_allows() -> None:
    assert sorted(BACKEND) == sorted(COMMANDS)


@pytest.mark.parametrize("command", sorted(BACKEND))
def test_the_request_schema_is_the_agents(command: str) -> None:
    assert _schema(BACKEND[command][0]) == _schema(COMMANDS[command].request_model)


@pytest.mark.parametrize("command", sorted(BACKEND))
def test_the_response_schema_is_the_agents(command: str) -> None:
    assert _schema(BACKEND[command][1]) == _schema(COMMANDS[command].response_model)
