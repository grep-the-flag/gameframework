"""The effective `resources` of an instance's containers (SDK contract §2.1; data-model.md §3.15;
api-surface.md §2.8).

The manifest states the author's default sizing; the operator's `resources_override` replaces it
whole, for the main container and, in a two-container minigame, under a `companion` key for the
second. What is deployed (the `start` job) and what the operator reads before the run starts
(`GET /minigames`) are this one computation, which is why it lives where the API process may import
it: the handlers belong to the worker (ADR-0021).
"""

from typing import Any

from pydantic import ValidationError

from gameframework.db.models.runtime import MinigameInstance
from gameframework.services.orchestrator_models import Resources

# SDK contract §2.1: the container PID limit a manifest may omit; the caller applies it so the
# agent never invents one (orchestrator-agent-contract.md §5.1).
DEFAULT_PIDS = 256


class SizingError(Exception):
    """The resources an instance would run with are refused: a missing `cpu`, a `pids` that is not
    a number, a key the model does not know. The message names the instance and where they came
    from."""


def _resources(raw: dict[str, Any]) -> Resources:
    """One container's effective resources, a full replacement of the manifest's (data-model.md
    §3.15): `pids` is optional and defaults to the SDK contract's 256."""
    own = {key: value for key, value in raw.items() if key != "companion"}
    return Resources.model_validate({"pids": DEFAULT_PIDS, **own})


def effective_resources(
    instance: MinigameInstance, manifest: dict[str, Any]
) -> tuple[Resources, Resources | None]:
    """The effective resources of the main container and, where the manifest declares one, the
    companion: the instance's override where it carries one, the manifest's otherwise."""
    override: dict[str, Any] | None = instance.resources_override
    companion: dict[str, Any] | None = manifest.get("companion")
    source = "resources_override" if override is not None else "the manifest's resources"
    try:
        main = _resources(override if override is not None else manifest["resources"])
        second = None
        if companion is not None:
            second = _resources((override or {}).get("companion", companion["resources"]))
    except ValidationError as exc:
        reasons = "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors())
        raise SizingError(
            f"minigame {instance.minigame_id} (instance {instance.id}): "
            f"{source} is refused: {reasons}"
        ) from exc
    return main, second
