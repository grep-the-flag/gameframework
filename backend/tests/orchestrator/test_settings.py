import pytest
from pydantic import ValidationError

from gameframework.config import Settings

from .conftest import OTHER_SECRET, SECRET


@pytest.fixture(autouse=True)
def valid_env(monkeypatch: pytest.MonkeyPatch) -> None:
    # Both settings valid, so a test that spoils one is refused for that one alone.
    monkeypatch.setenv("GF_AGENT_SECRET", SECRET)
    monkeypatch.setenv("GF_AGENT_URL", "http://gf-agent:8000")


AGENT_SETTINGS = [
    pytest.param("GF_AGENT_URL", "agent_url", id="url"),
    pytest.param("GF_AGENT_SECRET", "agent_secret", id="secret"),
]


@pytest.mark.parametrize(("variable", "field"), AGENT_SETTINGS)
def test_startup_is_refused_without_an_agent_setting(
    monkeypatch: pytest.MonkeyPatch, variable: str, field: str
) -> None:
    # Required, no default, like `proxy_secret`: the stack always runs the agent, so an
    # installation without one is misconfigured, and `start` would find that out at the first
    # command instead of at boot.
    monkeypatch.delenv(variable)
    with pytest.raises(ValidationError) as excinfo:
        Settings()  # type: ignore[call-arg]
    assert [error["loc"] for error in excinfo.value.errors()] == [(field,)]
    assert SECRET not in str(excinfo.value)


@pytest.mark.parametrize(
    ("secret", "url"), [(SECRET, "http://gf-agent:8000"), (OTHER_SECRET, "http://10.0.0.9:9000")]
)
def test_the_agent_settings_are_read_from_the_environment(
    monkeypatch: pytest.MonkeyPatch, secret: str, url: str
) -> None:
    # Two source values, so that a constant cannot satisfy both rows. GF_AGENT_SECRET is the
    # name the agent reads for the same secret.
    monkeypatch.setenv("GF_AGENT_SECRET", secret)
    monkeypatch.setenv("GF_AGENT_URL", url)
    settings = Settings()  # type: ignore[call-arg]
    assert settings.agent_secret is not None
    assert settings.agent_secret.get_secret_value() == secret
    assert settings.agent_url == url


@pytest.mark.parametrize("blank", ["", "   "])
@pytest.mark.parametrize(("variable", "field"), AGENT_SETTINGS)
def test_a_blank_agent_setting_is_refused_as_a_missing_one(
    monkeypatch: pytest.MonkeyPatch, variable: str, field: str, blank: str
) -> None:
    # `GF_AGENT_URL=` arrives as "", which is a value and not an absence; it is refused as the
    # missing setting it is.
    monkeypatch.setenv(variable, blank)
    with pytest.raises(ValidationError) as excinfo:
        Settings()  # type: ignore[call-arg]
    assert [error["loc"] for error in excinfo.value.errors()] == [(field,)]


def test_the_agent_secret_is_not_rendered(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GF_AGENT_SECRET", SECRET)
    settings = Settings()  # type: ignore[call-arg]
    assert SECRET not in repr(settings)
    assert SECRET not in str(settings)


@pytest.mark.parametrize(
    "secret",
    [" " + SECRET, SECRET + " ", "  " + SECRET + "  ", "\t" + SECRET, SECRET + "\n"],
    ids=["leading", "trailing", "both", "leading-tab", "trailing-newline"],
)
def test_an_agent_secret_with_leading_or_trailing_whitespace_is_refused_at_startup(
    monkeypatch: pytest.MonkeyPatch, secret: str
) -> None:
    # HTTP trims the whitespace around a header value, so the agent could never be sent such a
    # secret as configured. Refused here, as the agent refuses it at its own startup.
    monkeypatch.setenv("GF_AGENT_SECRET", secret)
    with pytest.raises(ValidationError) as excinfo:
        Settings()  # type: ignore[call-arg]
    assert [error["loc"] for error in excinfo.value.errors()] == [("agent_secret",)]
    assert SECRET not in str(excinfo.value)


def test_whitespace_inside_an_agent_secret_is_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    inner = SECRET[:10] + " " + SECRET[10:]
    monkeypatch.setenv("GF_AGENT_SECRET", inner)
    settings = Settings()  # type: ignore[call-arg]
    assert settings.agent_secret is not None
    assert settings.agent_secret.get_secret_value() == inner
