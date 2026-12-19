import ipaddress
import re
from typing import Annotated, Any

from pydantic import Field, SecretStr, StringConstraints, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

# Printable ASCII, at least 32 characters. One encoding on both sides of the comparison
# (auth.py) is only well-defined because the secret is ASCII.
_SECRET_RE = re.compile(r"[\x20-\x7e]{32,}")


# What Docker accepts as a container's or a network's name: the two ends of an identity the stack
# gives, so a blank value, a path or a name with a space names nothing.
ContainerName = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]+$")]
NetworkName = ContainerName

# Contract §3.3 (M3 Task 20, item (n), ruled Q13): the size of every per-instance network, and the
# pool they are carved from unless the deployment names another.
INSTANCE_NETWORK_PREFIX = 28
DEFAULT_INSTANCE_NETWORK_POOL = ipaddress.IPv4Network("10.213.128.0/17")

# Contract §3.4 and §11 (M3 Task 20, item (h), ruled Q7): the size every game container may write,
# as the composition's default gives it, and Docker's notation for a size: a whole number of bytes
# with an optional unit, binary multiples, as `--storage-opt size=1g` reads it.
DEFAULT_CONTAINER_DISK_LIMIT = 1024**3
_SIZE = re.compile(r"(\d+)([kmgt]?)", re.IGNORECASE)
_SIZE_UNITS = {"": 1, "k": 1024, "m": 1024**2, "g": 1024**3, "t": 1024**4}


class Settings(BaseSettings):
    # `hide_input_in_errors`: a secret refused for its length or its characters is the failing
    # input, and without this the ValidationError prints it.
    model_config = SettingsConfigDict(env_prefix="GF_AGENT_", hide_input_in_errors=True)

    # Contract §2.1: the shared secret, from the deployment's secret mechanism. No default,
    # and a blank value is an absent one (an empty variable arrives as ""): an agent
    # without a secret refuses to start rather than answering anyone. A secret shorter than
    # 32 characters, outside printable ASCII, or padded with whitespace is refused the same way.
    secret: SecretStr
    # Contract §1 and §11: the control-plane address the agent listens on. Defaults to
    # loopback, which is reachable by nothing outside the container: a deployment that does
    # not name its control-plane address gets an agent that fails closed.
    listen_host: str = "127.0.0.1"
    # Contract §11: the proxy's static ports, so that `port_reserved` is decidable. No default:
    # an empty default would make the check pass everything. `NoDecode` for the reason the
    # backend gives its own list settings: `GF_AGENT_PROXY_STATIC_PORTS=80,443` is not JSON.
    proxy_static_ports: Annotated[
        list[Annotated[int, Field(ge=1, le=65535)]], NoDecode, Field(min_length=1)
    ]

    # Contract §11: the identity of the three long-lived peers the agent joins to per-instance
    # networks and reports on, as the names of their containers. No default: a default is a
    # name the stack may not have, found out at the first deploy. A blank value is a refusal.
    peer_worker: ContainerName
    peer_ingress: ContainerName
    peer_proxy: ContainerName
    # Contract §5.6 and §11: the network the stack gives the agent and the proxy alone, over which
    # the agent asks the proxy's ping and probes its entrypoints, and the port the ping answers
    # on. No default, for the reason the peers have none.
    proxy_probe_network: NetworkName
    proxy_ping_port: Annotated[int, Field(ge=1, le=65535)]
    # Contract §5.6 and §11: the host address a run's entrypoint ports are published on, default
    # every interface — Docker's blank host address, as the stack's own unqualified ports carry.
    proxy_bind_address: str = ""
    # Contract §3.3 and §11 (M3 Task 20, item (n), ruled Q13): the pool every per-instance network
    # is created out of, a /28 each, so that a player network that holds none of it keeps every
    # game outside the proxy's allowlist. The composition's GF_INSTANCE_NETWORK_POOL, which the
    # backend also reads. IPv4 and no narrower than a /28, with no host bits: any other value holds
    # no network of the ruled size and is refused here (Daniel's ruling, PR 2).
    instance_network_pool: ipaddress.IPv4Network = DEFAULT_INSTANCE_NETWORK_POOL
    # Contract §3.4 and §11 (M3 Task 20, item (h), ruled Q7): the storage driver's quota on every
    # game container, in bytes, applied only where the agent's probe at its start saw a quota
    # enforced. Unset, the composition's default; an empty variable switches the bound off (None),
    # and is the only value that does.
    container_disk_limit: Annotated[int, Field(ge=1)] | None = DEFAULT_CONTAINER_DISK_LIMIT
    # Contract §5.1 step 8: how long a started container is watched before the deploy counts it
    # as started. The contract's default; `nan` and `inf` would never settle or never watch.
    settle_seconds: float = Field(default=3.0, ge=0, allow_inf_nan=False)
    # Contract §5.2-§5.3: how long a container is given to stop before it is killed. The grace is
    # a stop's own, which is why a removal and a stop use it and a deploy's rollback does not.
    stop_grace_seconds: float = Field(default=10.0, ge=0, allow_inf_nan=False)
    # Contract §1: the agent bounds every runtime operation, and these are its defaults. An
    # expired one is `504 deadline_exceeded`. A caller's own timeout exceeds the agent's.
    query_observed_state_deadline_seconds: float = Field(default=10.0, gt=0, allow_inf_nan=False)
    deploy_instance_deadline_seconds: float = Field(default=120.0, gt=0, allow_inf_nan=False)
    remove_instance_deadline_seconds: float = Field(default=60.0, gt=0, allow_inf_nan=False)
    stop_instance_deadline_seconds: float = Field(default=60.0, gt=0, allow_inf_nan=False)
    start_instance_deadline_seconds: float = Field(default=60.0, gt=0, allow_inf_nan=False)
    apply_proxy_entrypoints_deadline_seconds: float = Field(default=90.0, gt=0, allow_inf_nan=False)
    preload_image_deadline_seconds: float = Field(default=600.0, gt=0, allow_inf_nan=False)

    @field_validator("secret")
    @classmethod
    def _secret_is_long_printable_ascii(cls, value: SecretStr) -> SecretStr:
        secret = value.get_secret_value()
        # HTTP trims the whitespace around a header value, so a secret that starts or ends with
        # one could never be presented as configured: the agent would start and authenticate no
        # one. This also refuses a blank value, whatever its length: 40 spaces are printable.
        if secret != secret.strip() or not _SECRET_RE.fullmatch(secret):
            # The rule, never the value.
            raise ValueError(
                "must be at least 32 printable ASCII characters, "
                "with no leading or trailing whitespace"
            )
        return value

    @field_validator("proxy_static_ports", mode="before")
    @classmethod
    def _parse_proxy_static_ports(cls, value: Any) -> Any:
        if isinstance(value, str):
            return [int(part) for part in value.split(",") if part.strip()]
        return value

    @field_validator("proxy_bind_address")
    @classmethod
    def _bind_address_is_an_address(cls, value: str) -> str:
        # The runtime publishes on an address, never a name, and a wrong one is found out with the
        # edge already stopped: refused here, at startup.
        if value:
            ipaddress.ip_address(value)
        return value

    @field_validator("instance_network_pool")
    @classmethod
    def _instance_network_pool_holds_a_network(
        cls, value: ipaddress.IPv4Network
    ) -> ipaddress.IPv4Network:
        if value.prefixlen > INSTANCE_NETWORK_PREFIX:
            raise ValueError(f"must be no narrower than a /{INSTANCE_NETWORK_PREFIX}")
        return value

    @field_validator("container_disk_limit", mode="before")
    @classmethod
    def _container_disk_limit_is_a_size(cls, value: Any) -> Any:
        if value is None or value == "":
            return None
        if isinstance(value, str):
            found = _SIZE.fullmatch(value)
            size = int(found[1]) * _SIZE_UNITS[found[2].lower()] if found else 0
            if size < 1:
                raise ValueError(
                    "must be a size of at least one byte, a whole number with an optional unit "
                    "k, m, g or t, or empty to switch the bound off"
                )
            return size
        return value

    @field_validator("listen_host")
    @classmethod
    def _listen_host_is_not_every_interface(cls, value: str) -> str:
        # Contract §1: "never on all interfaces". The wildcard addresses and a blank host
        # (which a server reads as the wildcard) are refused here, at startup.
        host = value.strip()
        if not host:
            raise ValueError("must not be blank")
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            return value  # a name: whatever it resolves to is the deployment's statement
        if address.is_unspecified:
            raise ValueError("must name the control-plane interface, not every interface")
        return value
