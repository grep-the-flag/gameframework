import ipaddress

from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="GF_AGENT_")

    # Contract §2.1: the shared secret, from the deployment's secret mechanism. No default,
    # and a blank value is an absent one (an empty variable arrives as ""): an agent
    # without a secret refuses to start rather than answering anyone.
    secret: SecretStr
    # Contract §1 and §11: the control-plane address the agent listens on. Defaults to
    # loopback, which is reachable by nothing outside the container: a deployment that does
    # not name its control-plane address gets an agent that fails closed.
    listen_host: str = "127.0.0.1"

    @field_validator("secret")
    @classmethod
    def _secret_is_not_blank(cls, value: SecretStr) -> SecretStr:
        if not value.get_secret_value().strip():
            raise ValueError("must not be blank")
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
