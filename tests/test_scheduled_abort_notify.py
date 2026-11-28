"""A scheduled run that stops at the settings check must tell the operator.

Measured 2026-11-28: a settings save on 2026-11-26 left profile_name empty, and
the 05:00 run on 11-27 and 11-28 stopped with "Cannot load channels - Profile
Name: Not configured". The only record was an ERROR log line, which docker logs
keeps for about ten hours, so two daily runs were lost before anyone saw it.
"""
import logging
import types

log = logging.getLogger("t")


def _plugin(plugin_module):
    p = plugin_module.Plugin.__new__(plugin_module.Plugin)
    p.version = "test"
    return p


def _wire(monkeypatch, p, load_status="error"):
    sent = []
    monkeypatch.setattr(p, "_wait_for_iptv_checker_completion", lambda settings, logger: True)
    monkeypatch.setattr(
        p, "load_process_channels_action",
        lambda settings, logger, context=None:
        {"status": load_status, "message": "Cannot load channels - Profile Name: Not configured"})
    monkeypatch.setattr(p, "sort_streams_action",
                        lambda *a, **k: {"status": "success"})
    monkeypatch.setattr(p, "add_streams_to_channels_action",
                        lambda *a, **k: {"status": "success"})
    import notify_bridge
    bridge = types.SimpleNamespace(
        SCHEDULED_RUN_FILE="/x",
        write_scheduled_run_ts=lambda path, ts: None,
        emit_scheduled_failure=notify_bridge.emit_scheduled_failure)
    monkeypatch.setattr(p, "_notify_bridge", lambda: bridge)
    client = types.SimpleNamespace(notify=lambda **kw: sent.append(kw) or True)
    monkeypatch.setattr(p, "_notify_client", lambda: client)
    return sent


def test_a_failed_load_on_the_timer_path_sends_one_error_notification(plugin_module, monkeypatch):
    p = _plugin(plugin_module)
    sent = _wire(monkeypatch, p)
    result = p._run_scheduled_sequence_body({"notify_enabled": True}, log)
    assert result["status"] == "error"
    assert len(sent) == 1
    event = sent[0]
    assert event["severity"] == "error"
    assert event["event"] == "scheduled_run_failed"
    assert event["source"] == "stream-mapparr"
    assert "Profile Name" in event["body"]
    assert event["dedup_key"].startswith("scheduled_run_failed:")


def test_a_failed_load_on_the_triggered_path_names_the_trigger(plugin_module, monkeypatch):
    p = _plugin(plugin_module)
    sent = _wire(monkeypatch, p)
    p._run_scheduled_sequence_body({"notify_enabled": True}, log, trigger="IPTV Checker scan")
    assert len(sent) == 1
    assert "IPTV Checker scan" in sent[0]["body"]


def test_nothing_is_sent_when_notifications_are_switched_off(plugin_module, monkeypatch):
    p = _plugin(plugin_module)
    sent = _wire(monkeypatch, p)
    p._run_scheduled_sequence_body({"notify_enabled": False}, log)
    p._run_scheduled_sequence_body({}, log)
    assert sent == []


def test_a_successful_load_sends_no_failure_notification(plugin_module, monkeypatch):
    p = _plugin(plugin_module)
    sent = _wire(monkeypatch, p, load_status="success")
    p._run_scheduled_sequence_body({"notify_enabled": True, "scheduled_sort_streams": True}, log)
    assert sent == []


def test_a_failing_emit_never_changes_the_returned_result(plugin_module, monkeypatch):
    p = _plugin(plugin_module)
    _wire(monkeypatch, p)

    def boom(**kw):
        raise RuntimeError("spool gone")
    monkeypatch.setattr(p, "_notify_client", lambda: types.SimpleNamespace(notify=boom))
    result = p._run_scheduled_sequence_body({"notify_enabled": True}, log)
    assert result["status"] == "error"
    assert "Profile Name" in result["message"]


def test_the_bridge_dedups_by_day():
    from notify_bridge import emit_scheduled_failure
    sent = []
    emit_scheduled_failure(lambda **kw: sent.append(kw) or True, {"notify_enabled": True},
                           "m", today="2026-11-28")
    assert sent[0]["dedup_key"] == "scheduled_run_failed:2026-11-28"


def _body(message):
    from notify_bridge import emit_scheduled_failure
    sent = []
    emit_scheduled_failure(lambda **kw: sent.append(kw) or True, {"notify_enabled": True}, message)
    return sent[0]["body"]


def test_exception_text_never_reaches_the_event_body():
    """Review finding F1 (DR-003): str(e) from the validator must not leave the box."""
    body = _body("Cannot load channels - Validation error: connection to server at "
                 "\"db.internal\" (10.0.0.5), port 5432 failed: password=hunter2")
    for leaked in ("db.internal", "10.0.0.5", "5432", "hunter2", "connection to server"):
        assert leaked not in body
    assert "unexpected error" in body


def test_a_db_error_is_named_without_its_text():
    body = _body("Cannot load channels - DB error: could not translate host name \"pg01\"")
    assert "Database" in body
    assert "pg01" not in body


def test_only_the_setting_name_is_sent_for_a_known_failure():
    body = _body("Cannot load channels - Profile Name: Not configured; "
                 "Channel Groups: 'Secret Group' not found")
    assert "Profile Name" in body
    assert "Channel Groups" in body
    assert "Secret Group" not in body


def test_the_bridge_returns_false_and_never_raises_on_a_bad_notify():
    from notify_bridge import emit_scheduled_failure

    def boom(**kw):
        raise OSError("x")
    assert emit_scheduled_failure(boom, {"notify_enabled": True}, "m") is False
