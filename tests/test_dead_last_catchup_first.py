"""Rank Dead Streams Last (issue 77) and Prefer Catch-up Streams.

IPTV Checker writes {} into stream_stats for a stream it found dead, while a
stream nobody tested holds None. Sort turned both into {} and ranked them alike,
and the same-country step runs after the quality sort, so a dead stream could
stand ahead of a working one. Matching loads no stats at all, so both rules read
what they need from the database, once per run.
"""
import csv
import json
import logging
import types
from unittest.mock import MagicMock

import pytest

LOGGER = logging.getLogger("dead_last_test")

HD = {"width": 1920, "height": 1080, "source_fps": 50, "video_bitrate": 5000}
SD = {"width": 640, "height": 480, "source_fps": 25, "video_bitrate": 900}
SLATE = {"width": 1920, "height": 1080, "source_fps": 50, "video_bitrate": 190}

DEAD_ON = {"rank_dead_streams_last": True}
CATCHUP_ON = {"prefer_catchup_streams": True}


class _Rows(list):
    def first(self):
        return self[0] if self else None


class _Manager:
    """Stream.objects over {id: (stats, is_catchup)}, recording each bulk read."""

    def __init__(self, table, fail_on_call=None, rows=None):
        self.table, self.fail_on_call, self.rows = table, fail_on_call, rows or {}
        self.reads = []

    def filter(self, id__in):
        manager, ids = self, list(id__in)

        class _Query:
            def values_list(self, *fields):
                manager.reads.append((len(ids), fields))
                if manager.fail_on_call == len(manager.reads):
                    raise RuntimeError("secret-host refused")
                pick = {"id": lambda i: i,
                        "stream_stats": lambda i: manager.table[i][0],
                        "is_catchup": lambda i: manager.table[i][1]}
                return [tuple(pick[f](i) for f in fields) for i in ids if i in manager.table]
        return _Query()

    def get(self, id):
        return self.rows[id]


def _stream_model(manager, with_catchup=True):
    body = {"objects": manager, "DoesNotExist": type("DoesNotExist", (Exception,), {})}
    if with_catchup:
        body["is_catchup"] = False
    return type("Stream", (), body)


def _plugin(plugin_module):
    return plugin_module.Plugin.__new__(plugin_module.Plugin)


def _dicts(*ids):
    return [{"id": i, "name": f"s{i}"} for i in ids]


def _ids(streams):
    return [s["id"] for s in streams]


def _facts(plugin_module, monkeypatch, table, settings, **kw):
    manager = _Manager(table, **{k: v for k, v in kw.items() if k == "fail_on_call"})
    monkeypatch.setattr(plugin_module, "Stream",
                        _stream_model(manager, kw.get("with_catchup", True)))
    facts = _plugin(plugin_module)._rank_facts(_dicts(*table), settings, LOGGER)
    return facts, manager


# ------------------------------------------------------------ settings form

def test_both_settings_are_offered_off_by_default_under_stream_ordering(plugin_module):
    inst = _plugin(plugin_module)
    inst.version = "test"
    fields = inst.fields
    ids = [f.get("id") for f in fields]
    at = ids.index("prioritize_quality")
    assert ids[at + 1:at + 4] == ["rank_dead_streams_last", "prefer_catchup_streams",
                                  "allow_same_name_streams"]
    for field in fields[at + 1:at + 3]:
        assert field["type"] == "boolean"
        assert field["default"] is False


# ------------------------------------------------------------ reading the facts

@pytest.mark.parametrize("settings", [{}, None, {"rank_dead_streams_last": "false",
                                                 "prefer_catchup_streams": "false"}])
def test_both_settings_off_reads_nothing_and_returns_the_same_list(
        plugin_module, monkeypatch, settings):
    facts, manager = _facts(plugin_module, monkeypatch, {1: ({}, True)}, settings)
    assert facts is None
    assert manager.reads == []
    streams = _dicts(1, 2)
    assert plugin_module.Plugin._dead_last(streams, facts) is streams
    assert plugin_module.Plugin._catchup_first(streams, facts) is streams


def test_only_an_empty_result_is_dead(plugin_module, monkeypatch):
    table = {1: ({}, False), 2: (None, False), 3: (HD, False)}
    facts, manager = _facts(plugin_module, monkeypatch, table, {"rank_dead_streams_last": "true"})
    assert facts["dead"] == {1}
    assert manager.reads == [(3, ("id", "stream_stats"))]


def test_a_stream_missing_from_the_database_is_not_dead(plugin_module, monkeypatch):
    manager = _Manager({1: ({}, False)})
    monkeypatch.setattr(plugin_module, "Stream", _stream_model(manager))
    facts = _plugin(plugin_module)._rank_facts(_dicts(1, 99), DEAD_ON, LOGGER)
    assert facts["dead"] == {1}


def test_a_dead_stream_with_catchup_gets_no_preference(plugin_module, monkeypatch):
    """With the dead rule off as well: promoting it would put it on air first."""
    table = {1: ({}, True), 2: (HD, True), 3: (None, True), 4: (HD, False)}
    facts, _ = _facts(plugin_module, monkeypatch, table, CATCHUP_ON)
    assert facts["catchup"] == {2, 3}


@pytest.mark.parametrize("demote,expected", [
    (True, set()), ("true", set()), (False, {1}), ("false", {1})])
def test_a_placeholder_with_catchup_follows_the_placeholder_setting(
        plugin_module, monkeypatch, demote, expected):
    facts, _ = _facts(plugin_module, monkeypatch, {1: (SLATE, True)},
                      dict(CATCHUP_ON, demote_content_starved=demote))
    assert facts["catchup"] == expected


def test_the_placeholder_setting_stored_as_text_is_read_correctly(plugin_module):
    resolve = plugin_module.Plugin._resolve_demote_content_starved
    assert resolve({"demote_content_starved": "false"}) is False
    assert resolve({"demote_content_starved": "true"}) is True
    assert resolve(None) is plugin_module.PluginConfig.DEFAULT_DEMOTE_CONTENT_STARVED


def test_a_large_list_is_read_in_chunks(plugin_module, monkeypatch):
    table = {i: (HD, False) for i in range(10001)}
    _, manager = _facts(plugin_module, monkeypatch, table, DEAD_ON)
    assert [n for n, _ in manager.reads] == [10000, 1]


def test_a_failed_read_changes_nothing_and_warns_once_without_the_error_text(
        plugin_module, monkeypatch, caplog):
    table = {i: ({}, False) for i in range(10001)}
    with caplog.at_level(logging.WARNING):
        facts, _ = _facts(plugin_module, monkeypatch, table, DEAD_ON, fail_on_call=2)
    assert facts is None
    assert len(caplog.records) == 1
    assert "RuntimeError" in caplog.text
    assert "secret-host" not in caplog.text


def test_a_dispatcharr_without_catchup_still_ranks_dead_streams(
        plugin_module, monkeypatch, caplog):
    with caplog.at_level(logging.WARNING):
        facts, manager = _facts(plugin_module, monkeypatch, {1: ({}, True), 2: (HD, True)},
                                dict(DEAD_ON, **CATCHUP_ON), with_catchup=False)
    assert facts["dead"] == {1}
    assert facts["prefer_catchup"] is False
    assert manager.reads[0][1] == ("id", "stream_stats")
    assert len(caplog.records) == 1


# ------------------------------------------------------------ the two reorder steps

def test_dead_last_keeps_the_order_inside_each_half(plugin_module):
    facts = {"dead_last": True, "prefer_catchup": False, "dead": {1, 3}, "catchup": set()}
    dead_last = plugin_module.Plugin._dead_last
    assert _ids(dead_last(_dicts(1, 2, 3, 4), facts)) == [2, 4, 1, 3]
    assert _ids(dead_last(_dicts(3, 1), facts)) == [3, 1]


def test_catchup_first_moves_the_same_objects(plugin_module):
    facts = {"dead_last": False, "prefer_catchup": True, "dead": set(), "catchup": {2, 4}}
    streams = _dicts(1, 2, 3, 4)
    out = plugin_module.Plugin._catchup_first(streams, facts)
    assert _ids(out) == [2, 4, 1, 3]
    assert {id(s) for s in out} == {id(s) for s in streams}


# ------------------------------------------------------------ Sort

def _sort(plugin_module, monkeypatch, tmp_path, table, settings, same_country=None,
          custom=(), priorities=None):
    """Run the real sort_streams_action; return (order written or None, exported CSV rows, header)."""
    inst = _plugin(plugin_module)
    inst.saved_settings = {}
    inst.fuzzy_matcher = None
    rows = {i: types.SimpleNamespace(id=i, name=f"s{i}", stream_stats=table[i][0],
                                     m3u_account_id=i, channel_group_id=None,
                                     is_custom=i in custom) for i in table}
    channel = {"id": 9, "name": "CNN", "channel_group_id": None}
    links = MagicMock()
    links.filter.return_value.order_by.return_value.values_list.return_value = list(table)
    members = MagicMock()
    members.filter.return_value.values_list.return_value = [9]
    monkeypatch.setattr(plugin_module, "Stream", _stream_model(_Manager(table, rows=rows)))
    monkeypatch.setattr(plugin_module, "ChannelStream", MagicMock(objects=links))
    monkeypatch.setattr(plugin_module, "ChannelProfileMembership", MagicMock(objects=members))
    monkeypatch.setattr(plugin_module.PluginConfig, "EXPORTS_DIR", str(tmp_path))
    for name, value in {
            "_load_throughput_cache": lambda: setattr(inst, "_throughput_cache", {}),
            "_get_all_profiles": lambda logger: [{"name": "Default", "id": 1}],
            "_get_all_channels": lambda logger: [channel],
            "_zone_routed_map": lambda *a, **k: {},
            "_trigger_frontend_refresh": lambda *a, **k: None,
            "_send_progress_update": lambda *a, **k: None,
            "_prune_exports_after_write": lambda *a, **k: None,
            "_m3u_priority_for": lambda account, _p: (priorities or {}).get(account, 0),
            "_same_country_ids_for": lambda ch, streams, *a, **k: (
                {id(s) for s in streams if s["id"] in same_country} if same_country else None),
    }.items():
        monkeypatch.setattr(inst, name, value, raising=False)
    written = []
    monkeypatch.setattr(inst, "_apply_sorted_order",
                        lambda cid, expected, new, logger: written.append(list(new)) or True)
    result = inst.sort_streams_action(
        dict({"profile_name": "Default", "enable_throughput_sorting": False,
              "enable_scheduled_csv_export": True}, **settings), LOGGER)
    assert result["status"] == "success", result
    text = "".join(p.read_text(encoding="utf-8") for p in tmp_path.glob("*.csv"))
    header = [line for line in text.splitlines() if line.startswith("#")]
    body = list(csv.DictReader(line for line in text.splitlines() if not line.startswith("#")))
    return (written[0] if written else None), body, header


def test_sort_puts_a_dead_same_country_stream_after_a_working_foreign_one(
        plugin_module, monkeypatch, tmp_path):
    table = {1: ({}, False), 2: (HD, False)}
    order, body, header = _sort(plugin_module, monkeypatch, tmp_path, table, DEAD_ON,
                                same_country={1})
    assert order == [2, 1]
    assert body[0]["tiers"].split("; ")[1] == "dead"
    assert "# Rank Dead Streams Last: Yes" in header
    assert "# Prefer Catch-up Streams: No" in header


def test_sort_with_both_settings_off_keeps_the_present_order(plugin_module, monkeypatch, tmp_path):
    table = {1: ({}, True), 2: (HD, False)}
    order, _, _ = _sort(plugin_module, monkeypatch, tmp_path, table, {}, same_country={1})
    assert order is None                    # 1 then 2 already, nothing written


def test_sort_keeps_an_untested_stream_ahead_of_a_dead_one(plugin_module, monkeypatch, tmp_path):
    table = {1: ({}, False), 2: (None, False)}
    order, _, _ = _sort(plugin_module, monkeypatch, tmp_path, table, DEAD_ON)
    assert order == [2, 1]


def test_sort_keeps_a_custom_stream_after_a_dead_one(plugin_module, monkeypatch, tmp_path):
    table = {5: ({}, False), 1: ({}, False), 2: (HD, False)}
    order, _, _ = _sort(plugin_module, monkeypatch, tmp_path, table, DEAD_ON, custom={5})
    assert order == [2, 1, 5]


def test_sort_prefers_catchup_over_quality_and_source_but_not_over_country(
        plugin_module, monkeypatch, tmp_path):
    table = {1: (HD, False), 2: (SD, True), 3: (HD, True)}
    order, _, _ = _sort(plugin_module, monkeypatch, tmp_path, table, CATCHUP_ON,
                        same_country={1, 2}, priorities={1: 0, 2: 5, 3: 0})
    assert order == [2, 1, 3]


def test_sort_dry_run_writes_nothing_and_shows_the_new_order(plugin_module, monkeypatch, tmp_path):
    table = {1: ({}, False), 2: (HD, False)}
    order, body, _ = _sort(plugin_module, monkeypatch, tmp_path, table,
                           dict(DEAD_ON, dry_run_mode=True), same_country={1})
    assert order is None
    assert body[0]["stream_names"] == "s2; s1"


# ------------------------------------------------------------ Match and Assign, Preview

def _match_setup(plugin_module, fuzzy_module, monkeypatch, tmp_path, streams, table):
    """A plugin whose Match and Assign and Preview run for real on one channel."""
    P = plugin_module.Plugin
    inst = _plugin(plugin_module)
    inst.saved_settings = {}
    inst.version = "test"
    inst.fuzzy_matcher = fuzzy_module.FuzzyMatcher(match_threshold=80)
    inst.processed_data_file = str(tmp_path / "processed.json")
    (tmp_path / "processed.json").write_text(json.dumps({
        "profile_name": "Default", "streams": streams,
        "channels": [{"id": 9, "name": "Discovery Channel", "channel_number": 1}],
    }), encoding="utf-8")
    monkeypatch.setattr(plugin_module, "Stream", _stream_model(_Manager(table)))
    monkeypatch.setattr(plugin_module.PluginConfig, "EXPORTS_DIR", str(tmp_path / "out"))
    inst._throughput_state_primed = True
    inst._throughput_sorting_enabled = False
    for name, value in {
            "load_process_channels_action": lambda *a, **k: {"status": "success"},
            "_validate_plugin_settings": lambda *a, **k: (False, []),
            "_load_channels_data": lambda *a, **k: [],
            "_send_progress_update": lambda *a, **k: None,
            "_trigger_frontend_refresh": lambda *a, **k: None,
            "_prune_exports_after_write": lambda *a, **k: None,
            "_m3u_name_map": lambda *a, **k: {},
            "_get_all_m3u_accounts": lambda *a, **k: [],
            "_append_match_tally": lambda *a, **k: None,
            "_record_match_tally": lambda *a, **k: None,
    }.items():
        monkeypatch.setattr(inst, name, value, raising=False)
    written = []
    monkeypatch.setattr(
        inst, "_write_channel_streams",
        lambda cid, ids, *a, **k: written.append(list(ids)) or (len(ids), 0), raising=False)
    assert isinstance(inst, P)
    return inst, written


def _candidates(*rows):
    return [{"id": i, "name": "Discovery Channel", "m3u_account": account, "url": f"u{i}",
             "channel_group": None, "channel_group__name": None, "tvg_id": "",
             "_m3u_priority": 999} for i, account in rows]


def test_match_and_assign_writes_dead_last_and_catchup_first(
        plugin_module, fuzzy_module, monkeypatch, tmp_path):
    streams = _candidates((1, 1), (2, 2), (3, 3))
    table = {1: ({}, False), 2: (HD, False), 3: (HD, True)}
    inst, written = _match_setup(plugin_module, fuzzy_module, monkeypatch, tmp_path, streams, table)
    result = inst.add_streams_to_channels_action(dict(DEAD_ON, **CATCHUP_ON), LOGGER)
    assert result["status"] == "success", result
    assert written == [[3, 2, 1]]


def test_match_and_assign_is_unchanged_with_both_settings_off(
        plugin_module, fuzzy_module, monkeypatch, tmp_path):
    streams = _candidates((1, 1), (2, 2), (3, 3))
    table = {1: ({}, False), 2: (HD, False), 3: (HD, True)}
    inst, written = _match_setup(plugin_module, fuzzy_module, monkeypatch, tmp_path, streams, table)
    assert inst.add_streams_to_channels_action({}, LOGGER)["status"] == "success"
    assert written == [[1, 2, 3]]


@pytest.mark.parametrize("settings,table", [
    (DEAD_ON, {1: ({}, False), 2: (HD, False)}),
    (CATCHUP_ON, {1: (HD, False), 2: (HD, True)}),
])
def test_the_better_copy_survives_when_a_source_repeats_a_name(
        plugin_module, fuzzy_module, monkeypatch, tmp_path, settings, table):
    """Matching keeps the first stream of a name and source, so the order counts before it."""
    streams = _candidates((1, 7), (2, 7))
    inst, written = _match_setup(plugin_module, fuzzy_module, monkeypatch, tmp_path, streams, table)
    assert inst.add_streams_to_channels_action(dict(settings), LOGGER)["status"] == "success"
    assert written == [[2]]


def test_match_and_assign_ranks_a_dead_stream_of_the_first_source_last(
        plugin_module, fuzzy_module, monkeypatch, tmp_path):
    """The quality sort groups by source, so the pre-match order alone is not enough."""
    streams = _candidates((1, 1), (2, 2))
    streams[0]["_m3u_priority"], streams[1]["_m3u_priority"] = 0, 1
    inst, written = _match_setup(plugin_module, fuzzy_module, monkeypatch, tmp_path, streams,
                                 {1: ({}, False), 2: (HD, True)})
    assert inst.add_streams_to_channels_action(dict(DEAD_ON), LOGGER)["status"] == "success"
    assert inst.add_streams_to_channels_action(dict(CATCHUP_ON), LOGGER)["status"] == "success"
    assert written == [[2, 1], [2, 1]]


def test_preview_lists_the_same_order(plugin_module, fuzzy_module, monkeypatch, tmp_path):
    streams = _candidates((1, 1), (2, 2))
    for s in streams:
        s["name"] = f"Discovery Channel {'HD' if s['id'] == 1 else 'FHD'}"
        s["_m3u_priority"] = s["id"]
    inst, _ = _match_setup(plugin_module, fuzzy_module, monkeypatch, tmp_path, streams,
                           {1: ({}, False), 2: (HD, False)})
    result = inst.preview_changes_action(dict(DEAD_ON), LOGGER)
    assert result["status"] == "success", result
    text = "".join(p.read_text(encoding="utf-8") for p in (tmp_path / "out").glob("*.csv"))
    line = next(row for row in text.splitlines()
                if not row.startswith("#") and "Discovery Channel" in row)
    assert line.index("Discovery Channel FHD") < line.index("Discovery Channel HD")


# ------------------------------------------------------------ Match US OTA

@pytest.mark.parametrize("accounts,settings,expected", [
    ((1, 2, 3), {}, [1, 2, 3]),
    ((1, 2, 3), DEAD_ON, [2, 3, 1]),
    ((1, 2, 3), CATCHUP_ON, [3, 1, 2]),
    ((1, 2, 3), dict(DEAD_ON, **CATCHUP_ON), [3, 2, 1]),
    ((7, 7, 8), DEAD_ON, [2, 3]),            # one source repeats the name: the working copy is kept
])
def test_match_us_ota_writes_the_new_order(plugin_module, fuzzy_module, monkeypatch, tmp_path,
                                           accounts, settings, expected):
    streams = [{"id": i, "name": "US: ABC WFAA Dallas", "m3u_account": account, "url": f"u{i}",
                "_m3u_priority": account} for i, account in enumerate(accounts, 1)]
    table = {1: ({}, False), 2: (HD, False), 3: (HD, True)}
    inst, written = _match_setup(plugin_module, fuzzy_module, monkeypatch, tmp_path, streams, table)
    members = MagicMock()
    members.filter.return_value.values_list.return_value = [9]
    monkeypatch.setattr(plugin_module, "ChannelProfileMembership", MagicMock(objects=members))
    for name, value in {
            "validate_settings_action": lambda *a, **k: {"status": "success"},
            "_load_throughput_cache": lambda: setattr(inst, "_throughput_cache", {}),
            "_ensure_matcher_and_aliases": lambda *a, **k: None,
            "_get_all_profiles": lambda logger: [{"name": "Default", "id": 1}],
            "_get_all_channels": lambda logger: [
                {"id": 9, "name": "ABC Dallas (WFAA)", "channel_group_id": None}],
            "_get_all_streams": lambda logger: streams,
    }.items():
        monkeypatch.setattr(inst, name, value, raising=False)
    result = inst.match_us_ota_only_action(
        dict({"profile_name": "Default", "enable_throughput_sorting": False}, **settings), LOGGER)
    assert result["status"] == "success", result
    assert written == [expected]


@pytest.mark.parametrize("accounts,settings,table,expected", [
    ((1, 2), CATCHUP_ON, {1: (HD, False), 2: (HD, True)}, [2, 1]),
    ((7, 7), DEAD_ON, {1: ({}, False), 2: (HD, False)}, [2]),    # the working copy is kept
])
def test_preview_uses_the_streams_match_and_assign_would_write(
        plugin_module, fuzzy_module, monkeypatch, tmp_path, accounts, settings, table, expected):
    streams = _candidates(*enumerate(accounts, 1))
    for s in streams:
        s["_m3u_priority"] = s["m3u_account"]
    inst, _ = _match_setup(plugin_module, fuzzy_module, monkeypatch, tmp_path, streams, table)
    labelled = []
    real = inst._label_streams
    monkeypatch.setattr(inst, "_label_streams",
                        lambda s, *a, **k: labelled.append(_ids(s)) or real(s, *a, **k),
                        raising=False)
    assert inst.preview_changes_action(dict(settings), LOGGER)["status"] == "success"
    assert labelled[0] == expected
