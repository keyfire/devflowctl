"""Test suite defaults: isolate core tests from host plugins and locale."""

from __future__ import annotations

import pytest

from devflowctl import i18n, plugins


@pytest.fixture(autouse=True)
def _isolate_core_env(monkeypatch):
    monkeypatch.setenv(plugins.ENV_DISABLE, "1")
    monkeypatch.delenv("DEVFLOWCTL_CONFIG_DIR", raising=False)
    i18n.set_lang("ru")
    yield
    i18n.set_lang(None)
