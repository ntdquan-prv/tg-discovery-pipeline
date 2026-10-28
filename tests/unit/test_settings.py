from pathlib import Path

import pytest
from pydantic import ValidationError

from tg_pipeline.demo.config import DEFAULT_CONFIG, FOLDER, load_config
from tg_pipeline.settings import DemoSettings


def test_empty_provider_key_means_not_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SERPAPI_API_KEY", "")
    monkeypatch.setenv("EXA_API_KEY", "exa-key")

    settings = DemoSettings()

    assert settings.serpapi_api_key is None
    assert settings.exa_api_key is not None
    assert settings.exa_api_key.get_secret_value() == "exa-key"


def test_secrets_do_not_leak_into_repr(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SERPAPI_API_KEY", "serp-key")
    monkeypatch.setenv("AWS_BEDROCK_API_TOKEN", "bedrock-token")

    assert "serp-key" not in repr(DemoSettings())
    assert "bedrock-token" not in repr(DemoSettings())


def test_governance_switches_are_off_unless_set(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = DemoSettings()
    assert settings.accepted == frozenset()
    assert settings.keep_google_details is False

    monkeypatch.setenv("ACCEPTED_TERMS", "serpapi_events, serpapi_maps")
    assert DemoSettings().accepted == {"serpapi_events", "serpapi_maps"}


def test_the_shipped_config_files_are_valid() -> None:
    for path in [DEFAULT_CONFIG, *sorted((FOLDER / "examples").glob("*.toml"))]:
        config = load_config(path)
        assert config.cities, path
        assert Path(config.run.output_dir).is_absolute()


def test_an_unknown_key_in_the_config_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "bad.toml"
    path.write_text(
        '[run]\ncountry = "US"\ncountry_name = "United States"\nbudget = 5\n'
        '[[cities]]\nname = "New York"\ntimezone = "America/New_York"\n',
        encoding="utf-8",
    )

    with pytest.raises(ValidationError, match="budget"):
        load_config(path)


def test_a_budget_override_above_the_cap_is_rejected() -> None:
    config = load_config(DEFAULT_CONFIG)

    with pytest.raises(ValidationError):
        config.run.budget_usd = 50
