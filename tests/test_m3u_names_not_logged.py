"""An M3U source name never reaches the log: it is often the provider's host name.

The log lines give the account id instead. A typed name that matches no source
has no id, so its position in the setting is given.
"""
import logging
from unittest.mock import MagicMock

import pytest

LOGGER = logging.getLogger("m3u_names_test")
ACCOUNTS = [{"id": 6, "name": "tv.provider-a.example"}, {"id": 10, "name": "provider-b.example"}]


def _plugin(plugin_module, monkeypatch):
    p = plugin_module.Plugin.__new__(plugin_module.Plugin)
    monkeypatch.setattr(p, "_get_all_m3u_accounts", lambda logger: ACCOUNTS, raising=False)
    return p


def test_the_priority_order_gives_ids(plugin_module):
    ids = {a["name"]: a["id"] for a in ACCOUNTS}
    text = plugin_module.Plugin._m3u_order_for_log(
        ["provider-b.example", "*", "tv.provider-a.example"], ids)
    assert text == "source 10 (priority 0), every other source (priority 1), source 6 (priority 2)"


@pytest.mark.parametrize("raw,missing,expected", [
    ("typo.example, provider-b.example", ["typo.example"], "1"),
    ("a.example, , provider-b.example,b.example", ["a.example", "b.example"], "1, 4"),
])
def test_an_unknown_source_is_given_by_position(plugin_module, raw, missing, expected):
    assert plugin_module.Plugin._m3u_missing_positions(raw, missing) == expected


@pytest.mark.parametrize("payload,label", [
    ({"account_name": "provider-b.example"}, "source 10"),
    ({"account_name": "renamed.example"}, "an unknown source"),
    ({}, "an unknown source"),
])
@pytest.mark.parametrize("busy", [False, True])
def test_the_refresh_lines_give_the_id(plugin_module, monkeypatch, caplog, payload, label, busy):
    p = _plugin(plugin_module, monkeypatch)
    for name, value in {
            "_should_auto_match_on_refresh": lambda s: True,
            "_acquire_m3u_refresh_flock": lambda logger: None if busy else 3,
            "_release_m3u_refresh_flock": lambda *a: None,
            "_set_m3u_refresh_pending": lambda logger: None,
            "_clear_m3u_refresh_pending": lambda logger: None,
            "_m3u_refresh_pending_set": lambda logger=None: False,
            "_check_operation_lock": lambda logger: (True, {}),
    }.items():
        monkeypatch.setattr(p, name, value, raising=False)
    with caplog.at_level(logging.DEBUG):
        p.on_m3u_refresh_action({"payload": payload}, LOGGER, {"settings": {}})
    assert label in caplog.text
    assert ".example" not in caplog.text


def test_a_failed_lookup_does_not_stop_the_refresh(plugin_module, monkeypatch):
    p = _plugin(plugin_module, monkeypatch)
    monkeypatch.setattr(p, "_get_all_m3u_accounts", MagicMock(side_effect=RuntimeError("down")))
    assert p._m3u_label_for_log("provider-b.example", LOGGER) == "an unknown source"


@pytest.mark.parametrize("action", ["load", "sort"])
def test_load_and_sort_log_no_source_name(plugin_module, monkeypatch, caplog, action):
    """The real actions, with a list holding one unknown and one known source."""
    p = _plugin(plugin_module, monkeypatch)
    p.saved_settings, p.fuzzy_matcher, p.version = {}, None, "test"
    for model, ids in (("ChannelProfileMembership", [9]), ("ChannelStream", [])):
        rows = MagicMock()
        rows.objects.filter.return_value.values_list.return_value = ids
        monkeypatch.setattr(plugin_module, model, rows)
    for name, value in {
            "_validate_plugin_settings": lambda *a: (False, []),
            "_legacy_settings": lambda s: s,
            "_ensure_matcher_and_aliases": lambda *a, **k: None,
            "_load_throughput_cache": lambda: setattr(p, "_throughput_cache", {}),
            "_get_all_profiles": lambda logger: [{"id": 1, "name": "TV"}],
            "_get_all_groups": lambda logger: [],
            "_get_all_channels": lambda logger: [
                {"id": 9, "name": "News", "channel_group_id": None}],
            "_get_stream_groups": lambda logger: [],
            "_get_all_streams": lambda logger: [
                {"id": 1, "name": "News", "m3u_account": 10, "channel_group__name": "G"}],
            "_send_progress_update": lambda *a, **k: None,
    }.items():
        monkeypatch.setattr(p, name, value, raising=False)
    settings = {"profile_name": "TV", "selected_m3us": "typo.example, provider-b.example"}
    run = p.load_process_channels_action if action == "load" else p.sort_streams_action
    with caplog.at_level(logging.DEBUG):
        result = run(settings, LOGGER)
    assert "source 10 (priority 0)" in caplog.text, result
    assert ".example" not in caplog.text
