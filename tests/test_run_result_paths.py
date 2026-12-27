"""What run() and the scheduled and M3U refresh paths return, on each path.

Moved out of test_usage_reporting.py when usage reporting was removed: these assertions were
about the return values, not about any report.
"""
import types
from unittest.mock import MagicMock

import pytest


@pytest.fixture
def plugin(plugin_module, monkeypatch):
    p = plugin_module.Plugin.__new__(plugin_module.Plugin)
    p.fuzzy_matcher = None          # Plugin.__init__ sets this; run() reads it
    p._alias_map = None
    p.saved_settings = {}
    monkeypatch.setattr(p, "_initialize_fuzzy_matcher", lambda *a, **k: None)
    monkeypatch.setattr(p, "_resolve_match_threshold", lambda *a, **k: 85)
    monkeypatch.setattr(p, "_build_alias_map", lambda *a, **k: {})
    return p


class SyncThread:
    """Runs the target inside start(), so a test sees the background work finish."""
    def __init__(self, target=None, name=None, daemon=None, args=(), kwargs=None):
        self._target, self._args, self._kwargs = target, args, kwargs or {}

    def start(self):
        self._target(*self._args, **self._kwargs)


def test_an_immediate_action_returns_its_result(plugin, monkeypatch):
    monkeypatch.setattr(plugin, "view_last_results_action", lambda s, l: {"status": "success", "message": "ok"})
    assert plugin.run("view_last_results", {"x": 1}, None) == {"status": "success", "message": "ok"}


def test_an_immediate_action_that_returns_an_error_passes_it_through(plugin, monkeypatch):
    error = {"status": "error", "message": "no"}
    monkeypatch.setattr(plugin, "view_last_results_action", lambda s, l: error)
    assert plugin.run("view_last_results", {"x": 1}, None) == error


def test_an_immediate_action_that_raises_becomes_an_error_result(plugin, monkeypatch):
    def boom(s, l):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(plugin, "view_last_results_action", boom)
    assert plugin.run("view_last_results", {"x": 1}, None) == {"status": "error", "message": "RuntimeError"}


def _stub_run_in_request(plugin, monkeypatch, handler):
    monkeypatch.setattr(plugin, "_check_operation_lock", lambda logger: (False, None))
    monkeypatch.setattr(plugin, "_estimate_eta_seconds", lambda settings, logger: 1.0)
    monkeypatch.setattr(plugin, "_should_run_sync", lambda action, eta, lockable: True)
    monkeypatch.setattr(plugin, "_acquire_operation_lock", lambda action, logger: True)
    monkeypatch.setattr(plugin, "_release_operation_lock", lambda logger: None)
    monkeypatch.setattr(plugin, "_send_progress_update", lambda *a, **k: None)
    monkeypatch.setattr(plugin, "add_streams_to_channels_action", handler)


def test_a_run_in_request_action_returns_its_result(plugin, monkeypatch):
    _stub_run_in_request(plugin, monkeypatch, lambda *a, **k: {"status": "success", "message": "ok"})
    assert plugin.run("add_streams_to_channels", {"x": 1}, None) == {"status": "success", "message": "ok"}


def _stub_background(plugin, plugin_module, monkeypatch, handler):
    _stub_run_in_request(plugin, monkeypatch, handler)
    monkeypatch.setattr(plugin, "_should_run_sync", lambda action, eta, lockable: False)
    monkeypatch.setattr(plugin, "_estimate_eta_seconds", lambda settings, logger: None)
    # Never patch the stdlib threading module itself: other code also uses it.
    monkeypatch.setattr(plugin_module, "threading", types.SimpleNamespace(Thread=SyncThread))


def test_a_background_action_returns_the_started_placeholder(plugin, plugin_module, monkeypatch):
    _stub_background(plugin, plugin_module, monkeypatch, lambda *a, **k: {"status": "success", "message": "ok"})
    result = plugin.run("add_streams_to_channels", {"x": 1}, None)
    assert result["background"] is True


def test_a_background_action_returns_the_placeholder_when_its_handler_raises(plugin, plugin_module, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("kaboom")

    _stub_background(plugin, plugin_module, monkeypatch, boom)
    assert plugin.run("add_streams_to_channels", {"x": 1}, None)["background"] is True


def test_a_background_action_returns_the_placeholder_when_the_operation_lock_is_refused(plugin, plugin_module, monkeypatch):
    _stub_background(plugin, plugin_module, monkeypatch, lambda *a, **k: {"status": "success", "message": "ok"})
    monkeypatch.setattr(plugin, "_acquire_operation_lock", lambda action, logger: False)
    assert plugin.run("add_streams_to_channels", {"x": 1}, None)["background"] is True


SCHEDULED_CASES = ["success", "load_failure", "skipped", "raises"]


@pytest.mark.parametrize("case", SCHEDULED_CASES)
def test_a_scheduled_run_returns_its_outcome_on_every_path(plugin, plugin_module, tmp_path, monkeypatch, case):
    fake_bridge = types.SimpleNamespace(SCHEDULED_RUN_FILE=str(tmp_path / "s.json"),
                                        write_scheduled_run_ts=lambda *a, **k: None)
    monkeypatch.setattr(plugin, "_notify_bridge", lambda: fake_bridge)
    monkeypatch.setattr(plugin, "_wait_for_iptv_checker_completion", lambda *a, **k: True)
    monkeypatch.setattr(plugin, "sort_streams_action", lambda *a, **k: {"status": "success", "message": "sorted"})
    monkeypatch.setattr(plugin, "add_streams_to_channels_action",
                        lambda *a, **k: {"status": "success", "message": "added"})
    settings = {}
    if case == "load_failure":
        load_return = {"status": "error", "message": "no channels"}
        monkeypatch.setattr(plugin, "load_process_channels_action", lambda *a, **k: load_return)
    elif case == "raises":
        def boom(*a, **k):
            raise RuntimeError("kaboom")

        monkeypatch.setattr(plugin, "load_process_channels_action", boom)
    else:
        monkeypatch.setattr(plugin, "load_process_channels_action",
                            lambda *a, **k: {"status": "success", "message": "loaded"})
    if case == "skipped":
        settings = {"run_after_iptv_checker_scan": True}
        monkeypatch.setattr(plugin, "_iptv_checker_is_running", lambda logger: True)

    logger = MagicMock()
    if case == "raises":
        with pytest.raises(RuntimeError):
            plugin._run_scheduled_sequence(settings, logger)
    else:
        returned = plugin._run_scheduled_sequence(settings, logger)
        expected = {
            "success": {"status": "success"},
            "load_failure": {"status": "error", "message": "no channels"},
            "skipped": {"status": "skipped",
                        "message": "Left to the IPTV Checker trigger, because a scan is in progress"},
        }[case]
        assert returned == expected


def test_an_m3u_refresh_run_returns_the_action_result(plugin, monkeypatch):
    monkeypatch.setattr(plugin, "_should_auto_match_on_refresh", lambda settings: True)
    monkeypatch.setattr(plugin, "_acquire_m3u_refresh_flock", lambda logger: object())
    monkeypatch.setattr(plugin, "_release_m3u_refresh_flock", lambda fd, logger: None)
    monkeypatch.setattr(plugin, "_clear_m3u_refresh_pending", lambda logger: None)
    monkeypatch.setattr(plugin, "_m3u_refresh_pending_set", lambda logger=None: False)
    monkeypatch.setattr(plugin, "_check_operation_lock", lambda logger: (False, None))
    monkeypatch.setattr(plugin, "_acquire_operation_lock", lambda action, logger: True)
    monkeypatch.setattr(plugin, "_release_operation_lock", lambda logger: None)
    monkeypatch.setattr(plugin, "add_streams_to_channels_action",
                        lambda *a, **k: {"status": "success", "message": "added"})
    context = {"settings": {"x": 1}}
    result = plugin.on_m3u_refresh_action({"payload": {"account_name": "A"}}, MagicMock(), context)
    assert result == {"status": "success", "message": "added"}


def test_a_disabled_m3u_refresh_returns_none(plugin, monkeypatch):
    monkeypatch.setattr(plugin, "_should_auto_match_on_refresh", lambda settings: False)
    assert plugin.on_m3u_refresh_action({"payload": {}}, MagicMock(), {"settings": {}}) is None
