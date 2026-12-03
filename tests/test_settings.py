import os

import pytest

from poe2_advisor import settings


@pytest.fixture(autouse=True)
def reset_sanitize_flag(monkeypatch):
    monkeypatch.setattr(settings, "_no_proxy_sanitized", False)


def test_trust_env_disabled_by_default(monkeypatch):
    monkeypatch.delenv("POE2_ADVISOR_TRUST_ENV", raising=False)
    assert settings.trust_env() is False


@pytest.mark.parametrize("value", ["1", "true", "TRUE", "yes", "on"])
def test_trust_env_opt_in_values(monkeypatch, value):
    monkeypatch.setenv("POE2_ADVISOR_TRUST_ENV", value)
    assert settings.trust_env() is True


def test_trust_env_rejects_other_values(monkeypatch):
    monkeypatch.setenv("POE2_ADVISOR_TRUST_ENV", "0")
    assert settings.trust_env() is False


def test_trust_env_sanitizes_ipv6_no_proxy(monkeypatch):
    monkeypatch.setenv("POE2_ADVISOR_TRUST_ENV", "1")
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.setenv("NO_PROXY", "localhost,::1,[::1],127.0.0.1")
    assert settings.trust_env() is True
    assert os.environ["NO_PROXY"] == "localhost,127.0.0.1"


def test_trust_env_disabled_keeps_no_proxy(monkeypatch):
    monkeypatch.delenv("POE2_ADVISOR_TRUST_ENV", raising=False)
    monkeypatch.setenv("NO_PROXY", "localhost,[::1]")
    assert settings.trust_env() is False
    assert os.environ["NO_PROXY"] == "localhost,[::1]"
