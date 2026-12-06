"""The allowlist: the seven commands of contract §0, each with the request schema of §5.

A request has no field for a mount, a capability, a network mode, a privileged flag, an
entrypoint override, a command or an environment variable (§0): every model forbids extra
fields, so a field this document does not define is `400 invalid_request`. Only requests are
defined here; the dry driver answers none of them, and the responses arrive with the driver that
can (§5, §6).
"""

import re
from abc import abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Annotated, LiteralString, NoReturn

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    StringConstraints,
    ValidationError,
    model_validator,
)
from pydantic_core import InitErrorDetails, PydanticCustomError

from gfagent.audit import AuditSubject

# Identifiers are lowercase UUIDs (contract §1).
UuidStr = Annotated[
    str,
    StringConstraints(pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"),
]
Alias = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9-]{0,62}$")]
# A DNS name: dot-separated labels of lowercase letters, digits and hyphens.
DnsName = Annotated[
    str,
    StringConstraints(
        max_length=253,
        pattern=r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)*$",
    ),
]
Port = Annotated[int, Field(ge=1, le=65535)]

_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{32,128}")


def _token(value: SecretStr) -> SecretStr:
    # The message is fixed: a rejected credential is never echoed.
    if not _TOKEN_RE.fullmatch(value.get_secret_value()):
        raise ValueError("must match ^[A-Za-z0-9_-]{32,128}$")
    return value


def _unique_ports(ports: list[int]) -> list[int]:
    if len(set(ports)) != len(ports):
        raise ValueError("must not repeat a port")
    return ports


Token = Annotated[SecretStr, AfterValidator(_token)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class CommandRequest(_Strict):
    """The body of a command. What it names goes into the audit record."""

    @abstractmethod
    def subject(self) -> AuditSubject:
        """The identifiers this request names, never a secret or a value."""


class Callback(_Strict):
    host: DnsName


class Resources(_Strict):
    cpu: str
    memory: str
    pids: int


class Container(_Strict):
    image: str
    alias: Alias | None
    publishes: bool
    resources: Resources


class Credentials(_Strict):
    management_token: Token
    peer_token: Token | None


def _refuse(title: str, errors: list[tuple[tuple[str, ...], LiteralString]]) -> NoReturn:
    # A rule across fields is attributed to the field that violates it, so the answer can name it.
    raise ValidationError.from_exception_data(
        title,
        [
            InitErrorDetails(
                type=PydanticCustomError("invalid_combination", message), loc=loc, input=None
            )
            for loc, message in errors
        ],
    )


class DeployInstanceRequest(CommandRequest):
    instance_id: UuidStr
    run_id: UuidStr
    minigame_id: str
    callback: Callback | None
    main: Container
    companion: Container | None
    credentials: Credentials

    @model_validator(mode="after")
    def _a_second_container_changes_what_is_required(self) -> "DeployInstanceRequest":
        two = self.companion is not None
        errors: list[tuple[tuple[str, ...], LiteralString]] = []
        if (self.credentials.peer_token is not None) != two:
            errors.append(
                (
                    ("credentials", "peer_token"),
                    "must be set exactly when the instance has a companion",
                )
            )
        if (self.main.alias is not None) != two:
            errors.append(
                (("main", "alias"), "must be set exactly when the instance has a companion")
            )
        if self.companion is not None:
            if self.companion.alias is None:
                errors.append((("companion", "alias"), "must be set"))
            elif self.companion.alias == self.main.alias:
                errors.append(
                    (("companion", "alias"), "must differ from the main container's alias")
                )
        peer = self.credentials.peer_token
        if (
            peer is not None
            and peer.get_secret_value() == self.credentials.management_token.get_secret_value()
        ):
            errors.append((("credentials", "peer_token"), "must differ from management_token"))
        if errors:
            _refuse("DeployInstanceRequest", errors)
        return self

    def subject(self) -> AuditSubject:
        images = [self.main.image] + ([self.companion.image] if self.companion else [])
        return AuditSubject(instance_id=self.instance_id, run_id=self.run_id, image_refs=images)


class InstanceRequest(CommandRequest):
    """`remove_instance`, `stop_instance` and `start_instance` take the same body."""

    instance_id: UuidStr

    def subject(self) -> AuditSubject:
        return AuditSubject(instance_id=self.instance_id)


class QueryObservedStateRequest(CommandRequest):
    instance_ids: list[UuidStr] | None
    image_refs: Annotated[list[str], Field(max_length=256)]

    def subject(self) -> AuditSubject:
        return AuditSubject(image_refs=list(self.image_refs))


class ApplyProxyEntrypointsRequest(CommandRequest):
    run_id: UuidStr
    ports: Annotated[list[Port], AfterValidator(_unique_ports)]

    def subject(self) -> AuditSubject:
        return AuditSubject(run_id=self.run_id, ports=list(self.ports))


class PreloadImageRequest(CommandRequest):
    image_ref: str

    def subject(self) -> AuditSubject:
        return AuditSubject(image_refs=[self.image_ref])


@dataclass(frozen=True)
class CommandSpec:
    request_model: type[CommandRequest]
    # A command that changes something writes two audit records, accepted and finished; a
    # read writes one (contract §8).
    mutating: bool


COMMANDS: Mapping[str, CommandSpec] = {
    "deploy_instance": CommandSpec(DeployInstanceRequest, mutating=True),
    "remove_instance": CommandSpec(InstanceRequest, mutating=True),
    "stop_instance": CommandSpec(InstanceRequest, mutating=True),
    "start_instance": CommandSpec(InstanceRequest, mutating=True),
    "query_observed_state": CommandSpec(QueryObservedStateRequest, mutating=False),
    "apply_proxy_entrypoints": CommandSpec(ApplyProxyEntrypointsRequest, mutating=True),
    "preload_image": CommandSpec(PreloadImageRequest, mutating=True),
}
