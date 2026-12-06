import pytest
from pydantic import ValidationError

from gfagent.config import Settings

from .conftest import SECRET


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GF_AGENT_SECRET", raising=False)
    monkeypatch.delenv("GF_AGENT_LISTEN_HOST", raising=False)


def test_the_secret_has_no_default() -> None:
    with pytest.raises(ValidationError) as excinfo:
        Settings()  # type: ignore[call-arg]
    assert [error["loc"] for error in excinfo.value.errors()] == [("secret",)]


@pytest.mark.parametrize("blank", ["", "   "])
def test_a_blank_secret_is_an_absent_secret(monkeypatch: pytest.MonkeyPatch, blank: str) -> None:
    # An empty variable is a value, not an absence: GF_AGENT_SECRET= arrives as "".
    monkeypatch.setenv("GF_AGENT_SECRET", blank)
    with pytest.raises(ValidationError) as excinfo:
        Settings()  # type: ignore[call-arg]
    assert [error["loc"] for error in excinfo.value.errors()] == [("secret",)]


@pytest.mark.parametrize(("secret", "host"), [("first-secret", "10.0.0.5"), ("second", "gf-agent")])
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
    assert Settings(secret=SECRET).listen_host == "127.0.0.1"  # type: ignore[call-arg]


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
    assert Settings(secret=SECRET, listen_host=host).listen_host == host  # type: ignore[call-arg]


def test_the_secret_is_not_rendered_by_the_settings_or_by_their_errors() -> None:
    settings = Settings(secret=SECRET)  # type: ignore[call-arg]
    assert SECRET not in repr(settings)
    assert SECRET not in str(settings)
    with pytest.raises(ValidationError) as excinfo:
        Settings(secret=SECRET, listen_host="0.0.0.0")  # type: ignore[call-arg]
    assert SECRET not in str(excinfo.value)
