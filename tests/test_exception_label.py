"""Exception text and stream URLs stay out of logs, returned messages and reports.

Users paste the container log into support threads. A database error names the
host and can carry the login, and a failed throughput probe logged the whole
stream URL, which holds the provider login. 127 places in plugin.py put
exception text into a string, so the rule is enforced on the source here
instead of being remembered at each one.
"""
import ast
import json
import logging
import pathlib
import re
import types
import urllib.error
from unittest.mock import MagicMock

import pytest

PACKAGE = pathlib.Path(__file__).resolve().parent.parent / "Stream-Mapparr"
LOGGER = logging.getLogger("exception_label_test")
SECRET = 'connection to server at "db.example" (192.0.2.5) failed: password=hunter2'
LEAKS = ("db.example", "192.0.2.5", "hunter2")


class OperationalError(Exception):
    """Stands in for the database driver's own error class."""


# ------------------------------------------------------------ the label

@pytest.mark.parametrize("exc,expected", [
    (OperationalError(SECRET), "OperationalError"),
    (ValueError(SECRET), "ValueError"),
    (KeyError(SECRET), "KeyError"),
    (TypeError("top level must be a list"), "TypeError: top level must be a list"),
    (AttributeError("no attribute 'x'"), "AttributeError: no attribute 'x'"),
    (urllib.error.URLError(SECRET), "URLError"),
    (urllib.error.HTTPError("http://h.example/user/pass", 403, "no", {}, None), "HTTPError 403"),
])
def test_the_label_keeps_only_text_that_cannot_hold_connection_details(
        plugin_module, exc, expected):
    assert plugin_module._exc_label(exc) == expected


def test_the_label_explains_a_file_error_without_the_path(plugin_module):
    label = plugin_module._exc_label(FileNotFoundError(2, "No such file", "/secret/path"))
    assert label.startswith("FileNotFoundError: ")
    assert "secret" not in label
    assert "No such file" in label


def test_the_label_keeps_what_is_wrong_with_json_and_a_regex(plugin_module):
    with pytest.raises(json.JSONDecodeError) as bad_json:
        json.loads("{")
    with pytest.raises(re.error) as bad_regex:
        re.compile("(")
    assert "line 1 column" in plugin_module._exc_label(bad_json.value)
    assert "unterminated subpattern" in plugin_module._exc_label(bad_regex.value)


def test_a_subclass_of_a_safe_type_is_not_trusted(plugin_module):
    class DriverTypeError(TypeError):
        pass
    assert plugin_module._exc_label(DriverTypeError(SECRET)) == "DriverTypeError"


# ------------------------------------------------------------ the source rule

BANNED = {"format_exc", "exc_info", "print_exc", "format_exception", "format_exception_only"}
SAFE_CALLS = {"_exc_label", "_log_exception", "type", "isinstance"}


def _violations(source):
    tree = ast.parse(source)
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and (node.attr in BANNED or node.attr == "exception"):
            found.append((node.lineno, node.attr))
        if isinstance(node, ast.keyword) and node.arg in BANNED:
            found.append((node.value.lineno, node.arg))
        if not (isinstance(node, ast.ExceptHandler) and node.name):
            continue
        allowed = set()
        for sub in ast.walk(node):
            if isinstance(sub, ast.Call):
                name = sub.func.attr if isinstance(sub.func, ast.Attribute) else getattr(sub.func, "id", "")
                if name in SAFE_CALLS:
                    allowed.update(id(arg) for arg in sub.args)
            # A JSON error's own position fields, never .args or .filename.
            if isinstance(sub, ast.Attribute) and sub.attr in ("msg", "lineno", "colno"):
                allowed.add(id(sub.value))
        found += [(sub.lineno, node.name) for sub in ast.walk(node)
                  if isinstance(sub, ast.Name) and sub.id == node.name and id(sub) not in allowed]
    return sorted(set(found))


@pytest.mark.parametrize("name", ["plugin.py", "reports.py", "notify_bridge.py", "fuzzy_matcher.py"])
def test_no_exception_text_is_used_directly(name):
    assert _violations((PACKAGE / name).read_text(encoding="utf-8")) == []


def _handler(line):
    return f"""
def f():
    try:
        pass
    except Exception as e:
        {line}
"""


@pytest.mark.parametrize("line", [
    'log.error(f"x {e}")', 'log.error(f"x {str(e)[:50]}")', 'log.error("x %s", e)',
    'log.error("x " + str(e))', 'return {"message": e}', 'saved = e', 'log.error(e.args)',
    'log.error(f"{e.filename}")', 'log.exception("x")', 'log.error("x", exc_info=True)',
    'log.error(traceback.format_exc())', 'log.error(sys.exc_info())',
])
def test_the_source_rule_can_fail(line):
    source = _handler(line)
    assert _violations(source), line


@pytest.mark.parametrize("line", [
    'log.error(f"x {_exc_label(e)}")', 'self._log_exception(log, "x", e)',
    'log.error(type(e).__name__)', 'log.error(f"{e.msg} at line {e.lineno}")',
])
def test_the_source_rule_accepts_the_safe_forms(line):
    source = _handler(line)
    assert _violations(source) == []


# ------------------------------------------------------------ the real paths

def _raise(*a, **k):
    raise OperationalError(SECRET)


@pytest.fixture
def broken(plugin_module, monkeypatch):
    """A plugin whose every database read fails with a message holding a login."""
    p = plugin_module.Plugin.__new__(plugin_module.Plugin)
    p.version = "test"
    p.saved_settings = {}
    p.fuzzy_matcher = None
    dead = MagicMock()
    for name in ("all", "count", "filter", "values", "values_list"):
        getattr(dead, name).side_effect = OperationalError(SECRET)
    for model in ("Channel", "ChannelGroup", "ChannelProfile", "ChannelProfileMembership",
                  "ChannelStream", "Stream"):
        monkeypatch.setattr(plugin_module, model, MagicMock(objects=dead))
    monkeypatch.setattr(p, "_ensure_matcher_and_aliases", lambda *a, **k: None)
    monkeypatch.setattr(p, "_load_throughput_cache",
                        lambda: setattr(p, "_throughput_cache", {}))
    monkeypatch.setattr(p, "_legacy_settings", lambda s: s)
    return p


def _clean(caplog, *results):
    text = caplog.text + " ".join(str(r) for r in results)
    for leak in LEAKS:
        assert leak not in text
    return caplog.text


def test_the_settings_check_logs_the_type_and_keeps_the_text_out(broken, caplog):
    with caplog.at_level(logging.DEBUG):
        result = broken.validate_settings_action({"profile_name": "Default"}, LOGGER)
    assert result["status"] == "error"
    assert "OperationalError" in _clean(caplog, result)


def test_an_unexpected_settings_check_error_is_logged_by_type(broken, caplog, monkeypatch):
    monkeypatch.setattr(broken, "_validate_custom_aliases_setting", _raise)
    monkeypatch.setattr(broken, "_get_system_timezone", _raise)
    with caplog.at_level(logging.DEBUG):
        _errors, lines = broken._validate_plugin_settings({"profile_name": "Default"}, LOGGER)
    assert "OperationalError" in _clean(caplog, lines)


def test_a_failed_load_and_its_progress_line_stay_clean(broken, caplog, monkeypatch):
    monkeypatch.setattr(broken, "_validate_plugin_settings", lambda *a: (False, []))
    with caplog.at_level(logging.DEBUG):
        result = broken.load_process_channels_action({"profile_name": "Default"}, LOGGER)
        broken._send_progress_update("load_process_channels", "error", 0, result["message"])
    assert result == {"status": "error", "message": "Error loading channels: OperationalError"}
    assert "OperationalError" in _clean(caplog, result)


@pytest.mark.parametrize("trigger", [None, "IPTV Checker scan"])
def test_a_scheduled_run_that_cannot_load_stays_clean(broken, caplog, monkeypatch, trigger):
    monkeypatch.setattr(broken, "_validate_plugin_settings", lambda *a: (False, []))
    monkeypatch.setattr(broken, "_notify_scheduled_failure", lambda *a: None)
    with caplog.at_level(logging.DEBUG):
        result = broken._run_scheduled_sequence({"profile_name": "Default"}, LOGGER, trigger=trigger)
    assert "Failed to load channels" in _clean(caplog, result)


def test_a_sort_that_fails_stays_clean(broken, caplog):
    with caplog.at_level(logging.DEBUG):
        result = broken.sort_streams_action({"profile_name": "Default"}, LOGGER)
    assert result["message"] == "Error sorting streams: OperationalError"
    text = _clean(caplog, result)
    assert "in sort_streams_action" in text          # the stack frames are still there


def test_the_iptv_checker_handler_stays_clean(broken, caplog, monkeypatch):
    monkeypatch.setattr(broken, "_check_operation_lock", lambda logger: (False, None))
    monkeypatch.setattr(broken, "_acquire_operation_lock", lambda *a: True)
    monkeypatch.setattr(broken, "_release_operation_lock", lambda *a: None)
    monkeypatch.setattr(broken, "_run_scheduled_sequence", _raise)
    with caplog.at_level(logging.DEBUG):
        broken.on_iptv_checker_scan_action(
            {}, LOGGER, {"settings": {"run_after_iptv_checker_scan": True}})
    assert "OperationalError" in _clean(caplog)


def test_a_message_that_names_a_setting_keeps_its_text(broken, caplog, monkeypatch):
    monkeypatch.setattr(broken, "_notify_scheduled_failure", lambda *a: None)
    monkeypatch.setattr(broken, "load_process_channels_action", lambda *a, **k: {
        "status": "error", "message": "Profile 'Sports' not found."})
    with caplog.at_level(logging.DEBUG):
        broken._run_scheduled_sequence({}, LOGGER, trigger="x")
    assert "Profile 'Sports' not found." in caplog.text


# ------------------------------------------------------------ the throughput probe

URL = "http://host.example/live/user1/pass1/1.ts"


@pytest.mark.parametrize("outcome", ["open fails", "read fails", "almost no data"])
def test_a_probe_never_logs_the_stream_url(plugin_module, monkeypatch, caplog, outcome):
    def read(_n, data=[b"x", b""]):
        if outcome == "read fails":
            raise OSError(f"reset by {URL}")
        return data.pop(0) if data else b""

    def urlopen(req, timeout):
        if outcome == "open fails":
            raise urllib.error.URLError(f"cannot open {URL}")
        return types.SimpleNamespace(read=read, close=lambda: None, geturl=lambda: URL)

    monkeypatch.setattr(plugin_module.urllib.request, "urlopen", urlopen)
    p = plugin_module.Plugin.__new__(plugin_module.Plugin)
    with caplog.at_level(logging.DEBUG):
        p._probe_stream_throughput(URL, 1, None, LOGGER, stream_id=4711)
    assert "stream 4711" in caplog.text
    for leak in ("host.example", "user1", "pass1"):
        assert leak not in caplog.text


def test_the_probe_result_holds_the_host_without_a_login(plugin_module, monkeypatch):
    login = "user1:" + "pass1"
    data = [b"x" * 70000]
    response = types.SimpleNamespace(
        read=lambda n: data.pop() if data else b"", close=lambda: None,
        geturl=lambda: f"http://{login}@host.example:8080/1.ts")
    monkeypatch.setattr(plugin_module.urllib.request, "urlopen", lambda req, timeout: response)
    p = plugin_module.Plugin.__new__(plugin_module.Plugin)
    mbps, edge = p._probe_stream_throughput(URL, 1, None, LOGGER, stream_id=4711)
    assert mbps > 0
    assert edge == "host.example:8080"


def test_no_log_call_prints_the_probe_host():
    tree = ast.parse((PACKAGE / "plugin.py").read_text(encoding="utf-8"))
    printed = [n.lineno for n in ast.walk(tree)
               if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
               and n.func.attr in ("debug", "info", "warning", "error")
               for v in ast.walk(n) if isinstance(v, ast.Name) and v.id in ("edge", "edge_host", "edges")]
    assert printed == []
