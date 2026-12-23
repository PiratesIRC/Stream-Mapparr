"""Stream-Mapparr sends nothing to the plugin author (registry audit, Dispatcharr/Plugins#722).

The package folder is scanned as text, so a reporter that comes back under another name still
has to name one of the four markers below to get past this test. Local work ledgers stay; they
never leave the machine.
"""
from pathlib import Path

import pytest

PACKAGE = Path(__file__).resolve().parents[1] / "Stream-Mapparr"
FORBIDDEN = ("plugin-stats", "usage_client", "UsageReporter", "share_usage_counts")


def _package_files():
    return sorted(
        p for p in PACKAGE.rglob("*")
        if p.is_file() and p.suffix in (".py", ".json") and "__pycache__" not in p.parts
    )


def test_the_scan_covers_the_package():
    assert len(_package_files()) > 3


def test_no_package_file_names_the_usage_reporter():
    hits = []
    for path in _package_files():
        text = path.read_text(encoding="utf-8")
        hits.extend(f"{path.name}: {word}" for word in FORBIDDEN if word in text)
    assert hits == []


@pytest.fixture
def plugin(plugin_module, monkeypatch):
    p = plugin_module.Plugin.__new__(plugin_module.Plugin)
    p.fuzzy_matcher = None
    p._alias_map = None
    p.saved_settings = {}
    monkeypatch.setattr(p, "_initialize_fuzzy_matcher", lambda *a, **k: None)
    monkeypatch.setattr(p, "_build_alias_map", lambda *a, **k: {})
    return p


def test_the_served_settings_have_no_usage_setting(plugin):
    ids = [f.get("id") for f in plugin.fields]
    assert "share_usage_counts" not in ids
    assert "_section_usage" not in ids
