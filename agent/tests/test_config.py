import ipaddress

import pytest
from pydantic import ValidationError

from gfagent.config import Settings

from .conftest import SECRET, make_settings

# Contract §1: the agent bounds every runtime operation, and these are the defaults.
DEADLINES = {
    "query_observed_state": 10.0,
    "deploy_instance": 120.0,
    "remove_instance": 60.0,
    "stop_instance": 60.0,
    "start_instance": 60.0,
    "apply_proxy_entrypoints": 90.0,
    "preload_image": 600.0,
}


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GF_AGENT_SECRET", raising=False)
    monkeypatch.delenv("GF_AGENT_LISTEN_HOST", raising=False)
    monkeypatch.setenv("GF_AGENT_PROXY_STATIC_PORTS", "80,443")
    monkeypatch.setenv("GF_AGENT_PEER_WORKER", "gf-worker")
    monkeypatch.setenv("GF_AGENT_PEER_INGRESS", "gf-callback-ingress")
    monkeypatch.setenv("GF_AGENT_PEER_PROXY", "gf-proxy")
    monkeypatch.setenv("GF_AGENT_PROXY_PROBE_NETWORK", "gf-proxy-probe")
    monkeypatch.setenv("GF_AGENT_PROXY_PING_PORT", "8080")
    monkeypatch.delenv("GF_AGENT_PROXY_BIND_ADDRESS", raising=False)
    monkeypatch.delenv("GF_AGENT_INSTANCE_NETWORK_POOL", raising=False)
    monkeypatch.delenv("GF_AGENT_SETTLE_SECONDS", raising=False)
    monkeypatch.delenv("GF_AGENT_STOP_GRACE_SECONDS", raising=False)
    monkeypatch.delenv("GF_AGENT_CONTAINER_DISK_LIMIT", raising=False)
    for command in DEADLINES:
        monkeypatch.delenv(f"GF_AGENT_{command.upper()}_DEADLINE_SECONDS", raising=False)


def test_the_secret_has_no_default() -> None:
    with pytest.raises(ValidationError) as excinfo:
        Settings()  # type: ignore[call-arg]
    assert [error["loc"] for error in excinfo.value.errors()] == [("secret",)]


@pytest.mark.parametrize("blank", ["", "   ", " " * 40])
def test_a_blank_secret_is_an_absent_secret(monkeypatch: pytest.MonkeyPatch, blank: str) -> None:
    # An empty variable is a value, not an absence: GF_AGENT_SECRET= arrives as "".
    monkeypatch.setenv("GF_AGENT_SECRET", blank)
    with pytest.raises(ValidationError) as excinfo:
        Settings()  # type: ignore[call-arg]
    assert [error["loc"] for error in excinfo.value.errors()] == [("secret",)]


@pytest.mark.parametrize(
    ("secret", "host"),
    [("first-secret-" + "a" * 20, "10.0.0.5"), ("second-secret-" + "b" * 20, "gf-agent")],
)
def test_both_settings_are_read_from_the_environment(
    monkeypatch: pytest.MonkeyPatch, secret: str, host: str
) -> None:
    # Two different source values: a hard-coded constant would satisfy only one of the rows.
    monkeypatch.setenv("GF_AGENT_SECRET", secret)
    monkeypatch.setenv("GF_AGENT_LISTEN_HOST", host)
    settings = Settings()  # type: ignore[call-arg]
    assert settings.secret.get_secret_value() == secret
    assert settings.listen_host == host


def test_the_listen_host_defaults_to_loopback() -> None:
    assert make_settings().listen_host == "127.0.0.1"


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "0:0:0:0:0:0:0:0", "", "  "])
def test_the_agent_refuses_to_listen_on_every_interface(
    monkeypatch: pytest.MonkeyPatch, host: str
) -> None:
    # Contract §1: the control-plane interface only, never all interfaces.
    monkeypatch.setenv("GF_AGENT_SECRET", SECRET)
    monkeypatch.setenv("GF_AGENT_LISTEN_HOST", host)
    with pytest.raises(ValidationError) as excinfo:
        Settings()  # type: ignore[call-arg]
    assert [error["loc"] for error in excinfo.value.errors()] == [("listen_host",)]


@pytest.mark.parametrize("host", ["127.0.0.1", "10.20.0.3", "::1", "fd00::5", "gf-agent"])
def test_a_specific_listen_host_is_accepted(host: str) -> None:
    assert make_settings(listen_host=host).listen_host == host


def test_the_secret_is_not_rendered_by_the_settings_or_by_their_errors() -> None:
    settings = make_settings()
    assert SECRET not in repr(settings)
    assert SECRET not in str(settings)
    with pytest.raises(ValidationError) as excinfo:
        make_settings(listen_host="0.0.0.0")
    assert SECRET not in str(excinfo.value)


def test_a_secret_of_32_characters_is_the_shortest_accepted() -> None:
    assert make_settings(secret="a" * 32).secret.get_secret_value() == "a" * 32
    with pytest.raises(ValidationError) as excinfo:
        make_settings(secret="a" * 31)
    assert [error["loc"] for error in excinfo.value.errors()] == [("secret",)]


@pytest.mark.parametrize(
    "secret",
    [
        "a" * 31 + "\t",
        "a" * 16 + "\n" + "a" * 16,
        "a" * 40 + "\x7f",
        "a" * 40 + "\x00",
        "\u00e9" * 40,
        "a" * 40 + "\u2603",
    ],
    ids=["tab", "newline", "delete", "nul", "latin-1", "outside-latin-1"],
)
def test_a_secret_must_be_printable_ascii(secret: str) -> None:
    with pytest.raises(ValidationError) as excinfo:
        make_settings(secret=secret)
    assert [error["loc"] for error in excinfo.value.errors()] == [("secret",)]


def test_every_printable_ascii_character_is_accepted_inside_a_secret() -> None:
    # Spaces too, so long as the secret neither starts nor ends with one (below).
    printable = "a" + "".join(chr(code) for code in range(0x20, 0x7F)) + "z"
    assert len(printable) >= 32
    assert make_settings(secret=printable).secret.get_secret_value() == printable


def test_a_rejected_secret_is_not_rendered_by_the_error() -> None:
    # The failing input is the secret itself here: a non-blank secret can now be refused.
    short = "short-secret-in-the-error-xyz"
    with pytest.raises(ValidationError) as excinfo:
        make_settings(secret=short)
    assert short not in str(excinfo.value)
    assert short not in repr(excinfo.value)


def test_the_proxy_static_ports_have_no_default(monkeypatch: pytest.MonkeyPatch) -> None:
    # Contract §11: what makes `port_reserved` decidable is configuration, never a guess.
    monkeypatch.delenv("GF_AGENT_PROXY_STATIC_PORTS")
    monkeypatch.setenv("GF_AGENT_SECRET", SECRET)
    with pytest.raises(ValidationError) as excinfo:
        Settings()  # type: ignore[call-arg]
    assert [error["loc"] for error in excinfo.value.errors()] == [("proxy_static_ports",)]


@pytest.mark.parametrize(
    ("value", "ports"),
    [("80,443", [80, 443]), (" 8080 , 9000 ", [8080, 9000]), ("65535", [65535]), ("1", [1])],
)
def test_the_proxy_static_ports_are_read_from_the_environment(
    monkeypatch: pytest.MonkeyPatch, value: str, ports: list[int]
) -> None:
    monkeypatch.setenv("GF_AGENT_SECRET", SECRET)
    monkeypatch.setenv("GF_AGENT_PROXY_STATIC_PORTS", value)
    assert Settings().proxy_static_ports == ports  # type: ignore[call-arg]


@pytest.mark.parametrize("value", ["", "  ", ",", "80,x", "0", "65536", "-1", "80;443", "8o"])
def test_malformed_proxy_static_ports_are_refused(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("GF_AGENT_SECRET", SECRET)
    monkeypatch.setenv("GF_AGENT_PROXY_STATIC_PORTS", value)
    with pytest.raises(ValidationError) as excinfo:
        Settings()  # type: ignore[call-arg]
    assert {error["loc"][0] for error in excinfo.value.errors()} == {"proxy_static_ports"}


@pytest.mark.parametrize(
    "secret",
    [" " + "a" * 40, "a" * 40 + " ", "  " + "a" * 40 + "  ", " " + "a" * 31, "a" * 31 + " "],
    ids=["leading", "trailing", "both", "leading-short-after-trim", "trailing-short-after-trim"],
)
def test_a_secret_with_leading_or_trailing_whitespace_is_refused(secret: str) -> None:
    # HTTP trims the whitespace around a header value, so such a secret could never be
    # presented as configured: the agent would start and authenticate no one.
    with pytest.raises(ValidationError) as excinfo:
        make_settings(secret=secret)
    assert [error["loc"] for error in excinfo.value.errors()] == [("secret",)]
    assert secret not in str(excinfo.value)


def test_the_whitespace_rule_applies_to_the_environment_variable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GF_AGENT_SECRET", SECRET + " ")
    with pytest.raises(ValidationError) as excinfo:
        Settings()  # type: ignore[call-arg]
    assert [error["loc"] for error in excinfo.value.errors()] == [("secret",)]


PEERS = {
    "peer_worker": "GF_AGENT_PEER_WORKER",
    "peer_ingress": "GF_AGENT_PEER_INGRESS",
    "peer_proxy": "GF_AGENT_PEER_PROXY",
}


@pytest.mark.parametrize(("field", "variable"), PEERS.items())
def test_a_peer_has_no_default(monkeypatch: pytest.MonkeyPatch, field: str, variable: str) -> None:
    # Contract §11: the identity of the three long-lived peers is deployment configuration. A
    # default would be a container name the stack may not have, found at the first deploy.
    monkeypatch.setenv("GF_AGENT_SECRET", SECRET)
    monkeypatch.delenv(variable)
    with pytest.raises(ValidationError) as excinfo:
        Settings()  # type: ignore[call-arg]
    assert [error["loc"] for error in excinfo.value.errors()] == [(field,)]


@pytest.mark.parametrize(("field", "variable"), PEERS.items())
@pytest.mark.parametrize("value", ["", "  ", "x", "has space", "-leading", "a/b", "gf-worker\n"])
def test_a_peer_must_be_a_container_name(
    monkeypatch: pytest.MonkeyPatch, field: str, variable: str, value: str
) -> None:
    monkeypatch.setenv("GF_AGENT_SECRET", SECRET)
    monkeypatch.setenv(variable, value)
    with pytest.raises(ValidationError) as excinfo:
        Settings()  # type: ignore[call-arg]
    assert [error["loc"] for error in excinfo.value.errors()] == [(field,)]


@pytest.mark.parametrize(("field", "variable"), PEERS.items())
@pytest.mark.parametrize("value", ["gf-stack_worker.1", "ab", "Proxy9"])
def test_a_peer_is_read_from_the_environment(
    monkeypatch: pytest.MonkeyPatch, field: str, variable: str, value: str
) -> None:
    # Three different source values per peer: a constant would satisfy one row of each.
    monkeypatch.setenv("GF_AGENT_SECRET", SECRET)
    monkeypatch.setenv(variable, value)
    assert getattr(Settings(), field) == value  # type: ignore[call-arg]


def test_the_settle_period_defaults_to_the_contracts_three_seconds() -> None:
    assert make_settings().settle_seconds == 3.0


@pytest.mark.parametrize(("value", "seconds"), [("0.5", 0.5), ("7", 7.0), ("0", 0.0)])
def test_the_settle_period_is_read_from_the_environment(
    monkeypatch: pytest.MonkeyPatch, value: str, seconds: float
) -> None:
    monkeypatch.setenv("GF_AGENT_SECRET", SECRET)
    monkeypatch.setenv("GF_AGENT_SETTLE_SECONDS", value)
    assert Settings().settle_seconds == seconds  # type: ignore[call-arg]


@pytest.mark.parametrize("value", ["", "-1", "soon", "nan", "inf"])
def test_a_malformed_settle_period_is_refused(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("GF_AGENT_SECRET", SECRET)
    monkeypatch.setenv("GF_AGENT_SETTLE_SECONDS", value)
    with pytest.raises(ValidationError) as excinfo:
        Settings()  # type: ignore[call-arg]
    assert [error["loc"] for error in excinfo.value.errors()] == [("settle_seconds",)]


@pytest.mark.parametrize(("command", "seconds"), DEADLINES.items())
def test_each_commands_deadline_defaults_to_the_contracts(command: str, seconds: float) -> None:
    assert getattr(make_settings(), f"{command}_deadline_seconds") == seconds


@pytest.mark.parametrize("command", DEADLINES)
@pytest.mark.parametrize("value", ["0.5", "45"])
def test_each_commands_deadline_is_read_from_its_own_variable(
    monkeypatch: pytest.MonkeyPatch, command: str, value: str
) -> None:
    # Two source values, and every other command's deadline left alone: a variable read by the
    # wrong field, or a constant, would fail one of them.
    monkeypatch.setenv("GF_AGENT_SECRET", SECRET)
    monkeypatch.setenv(f"GF_AGENT_{command.upper()}_DEADLINE_SECONDS", value)
    settings = Settings()  # type: ignore[call-arg]
    for other, default in DEADLINES.items():
        expected = float(value) if other == command else default
        assert getattr(settings, f"{other}_deadline_seconds") == expected


@pytest.mark.parametrize("command", DEADLINES)
@pytest.mark.parametrize("value", ["", "0", "-1", "soon", "nan", "inf"])
def test_a_malformed_deadline_is_refused(
    monkeypatch: pytest.MonkeyPatch, command: str, value: str
) -> None:
    monkeypatch.setenv("GF_AGENT_SECRET", SECRET)
    monkeypatch.setenv(f"GF_AGENT_{command.upper()}_DEADLINE_SECONDS", value)
    with pytest.raises(ValidationError) as excinfo:
        Settings()  # type: ignore[call-arg]
    assert [error["loc"] for error in excinfo.value.errors()] == [(f"{command}_deadline_seconds",)]


def test_the_stop_grace_defaults_to_ten_seconds() -> None:
    assert make_settings().stop_grace_seconds == 10.0


@pytest.mark.parametrize(("value", "seconds"), [("0", 0.0), ("2.5", 2.5), ("30", 30.0)])
def test_the_stop_grace_is_read_from_the_environment(
    monkeypatch: pytest.MonkeyPatch, value: str, seconds: float
) -> None:
    monkeypatch.setenv("GF_AGENT_SECRET", SECRET)
    monkeypatch.setenv("GF_AGENT_STOP_GRACE_SECONDS", value)
    assert Settings().stop_grace_seconds == seconds  # type: ignore[call-arg]


@pytest.mark.parametrize("value", ["", "-1", "soon", "nan", "inf"])
def test_a_malformed_stop_grace_is_refused(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("GF_AGENT_SECRET", SECRET)
    monkeypatch.setenv("GF_AGENT_STOP_GRACE_SECONDS", value)
    with pytest.raises(ValidationError) as excinfo:
        Settings()  # type: ignore[call-arg]
    assert [error["loc"] for error in excinfo.value.errors()] == [("stop_grace_seconds",)]


# --- the proxy: its probe network, its ping, the address its entrypoints bind on (§5.6, §11) ----

PROXY_REQUIRED = {
    "proxy_probe_network": "GF_AGENT_PROXY_PROBE_NETWORK",
    "proxy_ping_port": "GF_AGENT_PROXY_PING_PORT",
}


@pytest.mark.parametrize(("field", "variable"), PROXY_REQUIRED.items())
def test_the_probe_network_and_the_ping_port_have_no_default(
    monkeypatch: pytest.MonkeyPatch, field: str, variable: str
) -> None:
    # A default is a network or a port the stack may not have, found out at the first start.
    monkeypatch.setenv("GF_AGENT_SECRET", SECRET)
    monkeypatch.delenv(variable)
    with pytest.raises(ValidationError) as excinfo:
        Settings()  # type: ignore[call-arg]
    assert [error["loc"] for error in excinfo.value.errors()] == [(field,)]


@pytest.mark.parametrize("value", ["gf-proxy-probe", "stack_probe.1"])
def test_the_probe_network_is_read_from_the_environment(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("GF_AGENT_SECRET", SECRET)
    monkeypatch.setenv("GF_AGENT_PROXY_PROBE_NETWORK", value)
    assert Settings().proxy_probe_network == value  # type: ignore[call-arg]


@pytest.mark.parametrize("value", ["", "  ", "x", "has space", "-leading", "a/b"])
def test_the_probe_network_must_be_a_network_name(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("GF_AGENT_SECRET", SECRET)
    monkeypatch.setenv("GF_AGENT_PROXY_PROBE_NETWORK", value)
    with pytest.raises(ValidationError) as excinfo:
        Settings()  # type: ignore[call-arg]
    assert [error["loc"] for error in excinfo.value.errors()] == [("proxy_probe_network",)]


@pytest.mark.parametrize(("value", "port"), [("8080", 8080), ("1", 1), ("65535", 65535)])
def test_the_ping_port_is_read_from_the_environment(
    monkeypatch: pytest.MonkeyPatch, value: str, port: int
) -> None:
    monkeypatch.setenv("GF_AGENT_SECRET", SECRET)
    monkeypatch.setenv("GF_AGENT_PROXY_PING_PORT", value)
    assert Settings().proxy_ping_port == port  # type: ignore[call-arg]


@pytest.mark.parametrize("value", ["", "0", "65536", "-1", "http"])
def test_a_malformed_ping_port_is_refused(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("GF_AGENT_SECRET", SECRET)
    monkeypatch.setenv("GF_AGENT_PROXY_PING_PORT", value)
    with pytest.raises(ValidationError) as excinfo:
        Settings()  # type: ignore[call-arg]
    assert [error["loc"] for error in excinfo.value.errors()] == [("proxy_ping_port",)]


def test_the_entrypoints_bind_on_every_interface_by_default() -> None:
    # Contract §11: "default every interface" — Docker's blank host address, which is what an
    # unqualified published port of the stack's own carries.
    assert make_settings().proxy_bind_address == ""


@pytest.mark.parametrize("value", ["127.0.0.1", "192.0.2.10", "0.0.0.0", "::", "fd00::7"])
def test_the_bind_address_is_read_from_the_environment(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("GF_AGENT_SECRET", SECRET)
    monkeypatch.setenv("GF_AGENT_PROXY_BIND_ADDRESS", value)
    assert Settings().proxy_bind_address == value  # type: ignore[call-arg]


@pytest.mark.parametrize("value", ["localhost", "10.0.0", "10.0.0.1:80", " 10.0.0.1", "any"])
def test_a_bind_address_that_is_not_an_address_is_refused(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    # The runtime binds an address, never a name: a name would be found out at the first
    # recreate, with the edge already stopped.
    monkeypatch.setenv("GF_AGENT_SECRET", SECRET)
    monkeypatch.setenv("GF_AGENT_PROXY_BIND_ADDRESS", value)
    with pytest.raises(ValidationError) as excinfo:
        Settings()  # type: ignore[call-arg]
    assert [error["loc"] for error in excinfo.value.errors()] == [("proxy_bind_address",)]


# M3 Task 20, item (n), ruled (Q13, N3): every per-instance network is a /28 of one pool, default
# 10.213.128.0/17, the composition's GF_INSTANCE_NETWORK_POOL under the agent's own prefix (Daniel's
# ruling, PR 2).


def test_the_instance_network_pool_defaults_to_the_ruled_range() -> None:
    assert make_settings().instance_network_pool == ipaddress.IPv4Network("10.213.128.0/17")


@pytest.mark.parametrize("pool", ["10.99.0.0/16", "172.30.4.0/28"])
def test_the_instance_network_pool_is_read_from_the_environment(
    monkeypatch: pytest.MonkeyPatch, pool: str
) -> None:
    monkeypatch.setenv("GF_AGENT_SECRET", SECRET)
    monkeypatch.setenv("GF_AGENT_INSTANCE_NETWORK_POOL", pool)
    assert Settings().instance_network_pool == ipaddress.IPv4Network(pool)  # type: ignore[call-arg]


@pytest.mark.parametrize(
    "value",
    ["", "10.213.128.1/17", "10.213.128.0/29", "10.213.128.0/32", "fd00:213::/48", "instances"],
    ids=["blank", "host-bits", "narrower-than-28", "one-address", "ipv6", "name"],
)
def test_an_instance_network_pool_that_holds_no_ipv4_28_is_refused_at_startup(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    # Daniel's ruling (PR 2): such a pool holds no network of the ruled size.
    monkeypatch.setenv("GF_AGENT_SECRET", SECRET)
    monkeypatch.setenv("GF_AGENT_INSTANCE_NETWORK_POOL", value)
    with pytest.raises(ValidationError) as excinfo:
        Settings()  # type: ignore[call-arg]
    assert [error["loc"] for error in excinfo.value.errors()] == [("instance_network_pool",)]


# Contract §3.4 and §11 (M3 Task 20, item (h), ruled Q7): one size for the installation, the storage
# driver's quota on every game container. Unset, the composition's default; empty, no bound.


def test_the_container_disk_limit_defaults_to_one_gibibyte(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GF_AGENT_SECRET", SECRET)
    assert Settings().container_disk_limit == 1024**3  # type: ignore[call-arg]


def test_an_empty_container_disk_limit_switches_the_bound_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GF_AGENT_SECRET", SECRET)
    monkeypatch.setenv("GF_AGENT_CONTAINER_DISK_LIMIT", "")
    assert Settings().container_disk_limit is None  # type: ignore[call-arg]


@pytest.mark.parametrize(
    ("value", "size"),
    [
        ("1g", 1024**3),
        ("1G", 1024**3),
        ("512m", 512 * 1024**2),
        ("64M", 64 * 1024**2),
        ("2048k", 2048 * 1024),
        ("1t", 1024**4),
        ("1048576", 1048576),
    ],
)
def test_the_container_disk_limit_is_a_size_read_from_the_environment(
    monkeypatch: pytest.MonkeyPatch, value: str, size: int
) -> None:
    # Docker's notation for a size, binary multiples, as `--storage-opt size=1g` reads it.
    monkeypatch.setenv("GF_AGENT_SECRET", SECRET)
    monkeypatch.setenv("GF_AGENT_CONTAINER_DISK_LIMIT", value)
    assert Settings().container_disk_limit == size  # type: ignore[call-arg]


@pytest.mark.parametrize("value", ["  ", "0", "0g", "-1g", "1.5g", "1 g", "g", "1x", "1gb", "one"])
def test_a_container_disk_limit_that_is_not_a_size_is_refused_at_startup(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    # Empty is the one way to switch the bound off; anything else that is not a size of at least
    # one byte names no bound and is refused, never read as none.
    monkeypatch.setenv("GF_AGENT_SECRET", SECRET)
    monkeypatch.setenv("GF_AGENT_CONTAINER_DISK_LIMIT", value)
    with pytest.raises(ValidationError) as excinfo:
        Settings()  # type: ignore[call-arg]
    assert [error["loc"] for error in excinfo.value.errors()] == [("container_disk_limit",)]
