import pytest

from gameframework.config import Settings

from .conftest import OTHER_SECRET, SECRET


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GF_AGENT_SECRET", raising=False)
    monkeypatch.delenv("GF_AGENT_URL", raising=False)


def test_the_agent_settings_default_to_absent() -> None:
    # Like the vault key: absence is refused where it is used (`orchestrator_from_settings`), not
    # at boot, which would refuse an installation whose stack does not run the agent yet.
    settings = Settings()  # type: ignore[call-arg]
    assert (settings.agent_url, settings.agent_secret) == (None, None)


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
def test_a_blank_agent_setting_is_an_absent_one(
    monkeypatch: pytest.MonkeyPatch, blank: str
) -> None:
    monkeypatch.setenv("GF_AGENT_SECRET", blank)
    monkeypatch.setenv("GF_AGENT_URL", blank)
    settings = Settings()  # type: ignore[call-arg]
    assert (settings.agent_url, settings.agent_secret) == (None, None)


def test_the_agent_secret_is_not_rendered(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GF_AGENT_SECRET", SECRET)
    settings = Settings()  # type: ignore[call-arg]
    assert SECRET not in repr(settings)
    assert SECRET not in str(settings)
