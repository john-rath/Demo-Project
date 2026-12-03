"""
Regression tests for opt-in shared plugins (config.yaml -> shared_plugins).

Bug (2026-12-03): cli._load_shared_plugins registered every
verticals/_shared/plugins/*.py for every vertical, so the retail simulator
ran the Identity Proxy heap-leak plugin, which drives the identity-proxy-jvm
container that only exists in healthcare's mock-app compose profile. Shared
plugins now load only when a vertical lists them under ``shared_plugins``.
"""

from pathlib import Path

from dd_demo_toolkit import cli
from dd_demo_toolkit.config import ConfigLoader

_TOOLKIT_ROOT = Path(__file__).resolve().parent.parent


class _FakeEngine:
    def __init__(self):
        self.plugins = []

    def register_plugin(self, plugin):
        self.plugins.append(plugin)


def _loaded_names(monkeypatch, config):
    monkeypatch.chdir(_TOOLKIT_ROOT)
    engine = _FakeEngine()
    cli._load_shared_plugins(engine, config)
    return [type(p).__name__ for p in engine.plugins]


def test_no_shared_plugins_by_default(monkeypatch):
    assert _loaded_names(monkeypatch, {}) == []
    assert _loaded_names(monkeypatch, None) == []


def test_retail_loads_no_shared_plugins(monkeypatch):
    config = ConfigLoader(str(_TOOLKIT_ROOT / "verticals")).load_vertical("retail")
    assert not config.get("shared_plugins")
    assert _loaded_names(monkeypatch, config) == []


def test_healthcare_opts_into_identity_proxy(monkeypatch):
    config = ConfigLoader(str(_TOOLKIT_ROOT / "verticals")).load_vertical("healthcare")
    assert "identity_proxy_heap_leak" in config["shared_plugins"]
    assert _loaded_names(monkeypatch, config) == ["IdentityProxyHeapLeak"]


def test_unknown_shared_plugin_is_skipped(monkeypatch):
    assert _loaded_names(monkeypatch, {"shared_plugins": ["does_not_exist"]}) == []


def test_only_shared_plugin_users_opt_in():
    """identity-proxy runs only in the mock-app profile (healthcare)."""
    loader = ConfigLoader(str(_TOOLKIT_ROOT / "verticals"))
    users = {
        v
        for v in loader.list_verticals()
        if loader.load_vertical(v).get("shared_plugins")
    }
    assert users == {"healthcare"}
