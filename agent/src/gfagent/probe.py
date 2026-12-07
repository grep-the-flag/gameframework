"""The agent's probes of the edge proxy (contract §5.6, steps 2 and 3): Traefik's ping, and one TCP
connect per entrypoint. Each answers yes or no and never raises: what the probes saw is the report,
and the caller judges it."""

import http.client
import socket
from typing import Protocol


class Prober(Protocol):
    def ping(self, address: str, port: int) -> bool: ...

    def connect(self, address: str, port: int) -> bool: ...


class SocketProber:
    """The probes, made from the agent's own network namespace — over the probe network, which is
    the one the proxy's address is taken from."""

    def __init__(self, timeout: float = 1.0) -> None:
        self.timeout = timeout

    def ping(self, address: str, port: int) -> bool:
        # Traefik's ping answers `200` once its entrypoints are up, and `503` while it shuts down.
        connection = http.client.HTTPConnection(address, port, timeout=self.timeout)
        try:
            connection.request("GET", "/ping")
            return connection.getresponse().status == 200
        except (OSError, http.client.HTTPException):
            return False
        finally:
            connection.close()

    def connect(self, address: str, port: int) -> bool:
        # A connect that is accepted measures the socket the proxy actually bound, rather than the
        # configuration that asked for it (M3 findings F7).
        try:
            with socket.create_connection((address, port), timeout=self.timeout):
                return True
        except OSError:
            return False
