import pytest
from pydantic import ValidationError

from gfagent.config import Settings

from .conftest import SECRET, make_settings


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GF_AGENT_SECRET", raising=False)
    monkeypatch.delenv("GF_AGENT_LISTEN_HOST", raising=False)
    monkeypatch.setenv("GF_AGENT_PROXY_STATIC_PORTS", "80,443")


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
