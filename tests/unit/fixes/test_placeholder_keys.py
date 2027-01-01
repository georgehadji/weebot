"""A key that reads REDACTED is not a key.

On 2027-01-01 five provider keys in a real .env held the word REDACTED. `health` still said
"All 6 LLM providers available", and every model call failed with a 401.
"""

from __future__ import annotations

import pytest

from weebot.config.settings import _PROVIDER_KEYS, WeebotSettings, is_placeholder_key
from weebot.infrastructure.observability.health_checks import HealthCheckService, HealthStatus


def _settings(**keys: str) -> WeebotSettings:
    return WeebotSettings(
        _env_file=None, **{**dict.fromkeys(_PROVIDER_KEYS.values()), **keys}
    )


async def _llm_health(monkeypatch, settings):
    monkeypatch.setattr("weebot.config.settings.get_settings", lambda: settings)
    return await HealthCheckService().check_llm_ports()


@pytest.mark.parametrize(
    "value", ["REDACTED", "<REDACTED>", "***REDACTED***", "change_me", "your-api-key", "<your_key>"]
)
def test_stand_in_text_is_a_placeholder(value):
    assert is_placeholder_key(value)


@pytest.mark.parametrize("value", [None, "", "sk-or-v1-0a1b2c", "sk-ant-test", "ds-test", "xai-test"])
def test_a_key_or_no_value_is_not(value):
    assert not is_placeholder_key(value)


@pytest.mark.asyncio
async def test_health_names_the_placeholder_and_does_not_count_it(monkeypatch):
    settings = _settings(xai_api_key="xai-test", openrouter_api_key="REDACTED")
    health = await _llm_health(monkeypatch, settings)

    assert health.status is HealthStatus.DEGRADED
    assert health.metadata["configured"] == ["xai"]
    assert "OPENROUTER_API_KEY" in health.message
    assert "available" not in health.message


@pytest.mark.asyncio
async def test_only_placeholders_means_no_provider(monkeypatch):
    settings = _settings(openrouter_api_key="REDACTED")
    health = await _llm_health(monkeypatch, settings)

    assert health.status is HealthStatus.UNHEALTHY
    assert "OPENROUTER_API_KEY" in health.message
    with pytest.raises(ValueError, match="OPENROUTER_API_KEY"):
        settings.validate_at_least_one_key()
