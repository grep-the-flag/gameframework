"""`GF_PLAYER_TCP_HOST` is validated at startup as a lowercase DNS name or an IP literal: it is a
certificate's subject alternative name now (SDK contract section 6, the certificate profile), and a
value in any other form would put a name in a certificate that no client ever matches.

Each refusal is its own case, as for `GF_EVENT_DOMAIN`
(tests/proxy/test_traefik_config.py)."""

import pytest
from pydantic import ValidationError

from gameframework.config import Settings


@pytest.mark.parametrize(
    "host",
    [
        "event.example.com",
        "play.ctf-2026.example.org",
        "localhost",
        "192.0.2.10",
        "2001:db8::1",
        "::1",
        "host.example.4c",
        "1st.example.com",
    ],
    ids=[
        "dns",
        "dns-hyphen-digits",
        "single-label",
        "ipv4",
        "ipv6",
        "ipv6-loopback",
        "last-label-letters-and-digits",
        "first-label-starts-with-a-digit",
    ],
)
def test_a_lowercase_dns_name_or_an_ip_literal_is_accepted_as_the_player_tcp_host(
    monkeypatch: pytest.MonkeyPatch, host: str
) -> None:
    monkeypatch.setenv("GF_PLAYER_TCP_HOST", host)
    assert Settings().player_tcp_host == host  # type: ignore[call-arg]


@pytest.mark.parametrize(
    "host",
    [
        "",
        "Play.example.com",
        "PLAY.EXAMPLE.COM",
        ".play.example.com",
        "play.example.com.",
        "play..example.com",
        "pl_ay.example.com",
        " play.example.com",
        "play.example.com:2222",
        "*.example.com",
        "spiel.exämple.com",
        "https://play.example.com",
        "[::1]",
        "fe80::1%eth0",
        "192.0.2.10:22",
        "300.1.1.1",
        "play.example.123",
        "1234",
    ],
    ids=[
        "blank",
        "uppercase-label",
        "all-uppercase",
        "leading-dot",
        "trailing-dot",
        "empty-label",
        "underscore",
        "whitespace",
        "port",
        "wildcard",
        "non-ascii",
        "url",
        "bracketed-ipv6",
        "ipv6-zone-id",
        "ipv4-with-port",
        "numeric-last-label-that-is-no-ip",
        "numeric-last-label-after-a-name",
        "single-numeric-label",
    ],
)
def test_a_player_tcp_host_that_is_neither_is_refused_at_startup(
    monkeypatch: pytest.MonkeyPatch, host: str
) -> None:
    monkeypatch.setenv("GF_PLAYER_TCP_HOST", host)
    with pytest.raises(ValidationError) as excinfo:
        Settings()  # type: ignore[call-arg]
    assert [error["loc"] for error in excinfo.value.errors()] == [("player_tcp_host",)]
