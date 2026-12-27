"""Stream-Mapparr's emit layer for the Newsflasharr notification service.

This module owns the guard boundary. The vendored client's notify() never
raises, but the code around it can, and a bug here must never break
Stream-Mapparr's real work. Every public function in this file is written so a
failure is reported rather than thrown.

Settings are read from the dict passed in on every call and never cached on an
instance. A value primed on one entry path and read back with getattr on another
fails silently, with no crash and no log line, which is a failure this codebase
has shipped before.
"""
import json
import os
import time

_TRIGGERS = ("never", "scheduled", "every_run")
_DEFAULT_TRIGGER = "scheduled"

# Which report files are emailed. A notification carries ONE attachment, so
# "both" means two emails per run and either single format means one.
_FORMATS = ("html", "csv", "both")
_DEFAULT_FORMAT = "both"

# The plugin key. Newsflasharr routing and deduplication both key on it, so it
# must stay stable.
SOURCE = "stream-mapparr"

# The event name every report notification carries. Newsflasharr routing rules
# match on it, so it must stay stable. "usage_report" matches the naming the
# other report callers on this installation already use (dustarr and
# metricsarr both emit usage_report), so an operator reading the routing rules
# sees one convention rather than three.
EVENT = "usage_report"

# The event a scheduled or triggered run sends when it stops at the settings
# check. Separate from EVENT so a routing rule can send it somewhere else.
FAILURE_EVENT = "scheduled_run_failed"

# The validator's error prefixes, mapped to the name the failure event may
# carry. Only these names leave the box: the text after a prefix can hold a
# group name or, for the DB and Validation error items, raw exception text
# (review finding F1, rule DR-003), so it is never sent.
_FAILURE_SETTINGS = (
    ("Profile Name", "Profile Name"),
    ("Channel Groups", "Channel Groups"),
    ("Timezone", "Timezone"),
    ("Channel Databases", "Channel Databases"),
    ("Email A Report After", "Email A Report After"),
    ("Email delivery", "Email delivery"),
    ("DB error", "Database"),
)


def _failed_setting_names(message):
    """The allowlisted setting names found in a load failure message, in order."""
    text = str(message or "")
    _, _, detail = text.partition(" - ")
    names = []
    for item in (detail or text).split(";"):
        item = item.strip()
        for prefix, name in _FAILURE_SETTINGS:
            if item.startswith(prefix) and name not in names:
                names.append(name)
                break
    return names

# Everything Newsflasharr needs configured before it can send mail at all. Only
# the PRESENCE of each is ever checked or reported: smtp_password is one of
# them and its value must never reach a log line or a toast.
SMTP_REQUIRED = ("smtp_server", "smtp_username", "smtp_password", "smtp_to")


def routes_to_smtp(nf_settings, source=SOURCE, event=EVENT):
    """Would a report from this plugin actually reach the email channel?

    Newsflasharr sends an event to `default_channels` when no rule matches it,
    so a missing routing rule is invisible from this side: the spool write
    succeeds, a delivery is recorded, and the mail goes somewhere other than
    the inbox. This is the check that makes that visible.

    `routing_rules` is stored as a JSON string, not a list, so it is parsed
    defensively; a list is accepted too in case that ever changes. A rule with
    no source or no event is a wildcard and matches. Never raises.
    """
    nf_settings = nf_settings if isinstance(nf_settings, dict) else {}
    raw = nf_settings.get("routing_rules")
    rules = raw if isinstance(raw, list) else []
    if isinstance(raw, str):
        try:
            rules = json.loads(raw)
        except (ValueError, TypeError):
            rules = []
    for rule in rules if isinstance(rules, list) else []:
        if not isinstance(rule, dict):
            continue
        match = rule.get("match") if isinstance(rule.get("match"), dict) else {}
        if match.get("source") not in (None, source):
            continue
        if match.get("event") not in (None, event):
            continue
        if any("smtp" in str(c).lower() for c in (rule.get("channels") or [])):
            return True
    return "smtp" in str(nf_settings.get("default_channels") or "").lower()


def is_enabled(settings):
    """Is the Newsflasharr master toggle on?

    Public on purpose. The Email Report Now button needs this check to fail fast
    before it does any work, and a caller in another module must not reach for a
    private helper: nothing would pin that call, so an ordinary rename in this
    file would break the button silently.
    """
    value = (settings or {}).get("notify_enabled", False)
    if isinstance(value, str):
        value = value.lower() in ("true", "yes", "1")
    return bool(value)


def resolve_report_trigger(settings):
    """Return "never", "scheduled" or "every_run", never anything else.

    An unrecognised or missing value resolves to "scheduled" rather than raising
    or guessing. dict.get cannot distinguish absent from present-but-None, and
    Dispatcharr never prunes a stored setting when its field is removed.
    """
    value = (settings or {}).get("notify_report_on", _DEFAULT_TRIGGER)
    if not isinstance(value, str):
        return _DEFAULT_TRIGGER
    value = value.strip().lower()
    return value if value in _TRIGGERS else _DEFAULT_TRIGGER


def resolve_report_format(settings):
    """Return "html", "csv" or "both", never anything else.

    An unrecognised or missing value resolves to "both". That is the safe
    direction here: the operator still receives the report rather than silently
    receiving nothing, which is what falling back to a single format could do if
    that format later failed to render.
    """
    value = (settings or {}).get("notify_report_format", _DEFAULT_FORMAT)
    if not isinstance(value, str):
        return _DEFAULT_FORMAT
    value = value.strip().lower()
    return value if value in _FORMATS else _DEFAULT_FORMAT


def should_emit(settings, is_scheduled):
    """Return (bool, reason). The reason is operator-readable when False."""
    if not is_enabled(settings):
        return False, "notifications to Newsflasharr are switched off"
    trigger = resolve_report_trigger(settings)
    if trigger == "never":
        return False, "the report trigger is set to never"
    if trigger == "scheduled" and not is_scheduled:
        return False, "the report trigger is set to scheduled runs only"
    return True, None


def emit_reports(notify_fn, settings, written, *, is_scheduled):
    """Emit one notification per report file. Returns {"sent", "skipped_reason"}.

    `notify_fn` is injected rather than imported so tests can observe the call
    without a spool directory.

    Each path must be a caller-owned, never-rewritten timestamped file that
    already exists on disk. An email send re-reads the attachment path on every
    retry attempt, so a file rewritten in place would be a different file on the
    second attempt. A path that is missing is skipped rather than sent, because
    a green task result does not prove an artifact was published.

    ONE event is emitted, so ONE email arrives.

    A notification carries a single attachment: Newsflasharr's delivery path
    classifies one extension, reads one file and hands the sender one attachment
    tuple, and the vendored client exposes `attachment` as one value. So both
    files in one message is not something this plugin can choose; it would need
    the notification service and the client vendored into six plugins to change.

    Sending two events instead produced two emails per run, which is not what an
    operator wants from one report. The HTML page is now the attachment whenever
    it exists, matching what the IPTV Checker plugin does, because it contains
    everything the CSV does in a form that reads on a phone. The CSV is chosen
    only when the format setting explicitly asks for the CSV alone. Both files
    are still WRITTEN either way; the setting decides which one travels.
    """
    result = {"sent": 0, "skipped_reason": None}
    try:
        allowed, reason = should_emit(settings, is_scheduled)
        if not allowed:
            result["skipped_reason"] = reason
            return result
        written = written or {}
        if written.get("error"):
            result["skipped_reason"] = written["error"]
            return result
        wanted = resolve_report_format(settings)
        # Preference order, first existing file wins. "csv" asks for the CSV
        # alone; everything else prefers the HTML page and falls back to the CSV
        # only if the page is missing, so a render failure still delivers
        # something rather than nothing.
        if wanted == "csv":
            order = (("csv_path", "CSV report"), ("html_path", "HTML report"))
        else:
            order = (("html_path", "HTML report"), ("csv_path", "CSV report"))
        for key, label in order:
            path = written.get(key)
            if not path or not os.path.isfile(path):
                continue
            other = "csv_path" if key == "html_path" else "html_path"
            body = f"Attached: {os.path.basename(path)}"
            other_path = written.get(other)
            if other_path and os.path.isfile(other_path):
                # Name the file that was written but not sent, so the operator
                # knows it exists rather than assuming it was not produced.
                body += (f"\nAlso written, not attached: "
                         f"{os.path.basename(other_path)}")
            ok = notify_fn(
                source=SOURCE,
                title=f"Stream-Mapparr {label} ready",
                body=body,
                event=EVENT,
                severity="info",
                kind="event",
                dedup_key=None,
                url=None,
                attachment=path,
            )
            if ok:
                result["sent"] += 1
            # One email per report, whether that send succeeded or not. Falling
            # through to the second file on failure would turn a declined send
            # into the two-email behaviour this replaced.
            break
    except Exception as e:
        result["skipped_reason"] = f"the emit path raised and was contained: {type(e).__name__}"
    return result


def emit_scheduled_failure(notify_fn, settings, message, *, trigger=None, today=None):
    """Send one error event when a scheduled or triggered run stopped early.

    Measured 2026-11-28: a settings save left the channel profile empty, and
    two daily runs stopped at the settings check with only an ERROR log line,
    which docker logs keeps for about ten hours. This event is that line made
    visible. It obeys the master toggle only: Email A Report After governs
    reports, and this is not a report. The dedup key carries the date, so a
    run that fails in several workers or on several slots sends one event a
    day. Returns True when the client accepted the event. Never raises.
    """
    try:
        if not is_enabled(settings):
            return False
        if trigger is None:
            what = "The scheduled run"
        else:
            what = f"The run triggered by {trigger}"
        day = today or time.strftime("%Y-%m-%d")
        names = _failed_setting_names(message)
        if names:
            cause = "the settings check failed on " + ", ".join(names)
        else:
            cause = "an unexpected error, written to the container log"
        body = (f"{what} stopped before it changed any channel: {cause}. "
                "Nothing was sorted or matched. Run Validate Settings to see "
                "which setting needs fixing.")
        return bool(notify_fn(
            source=SOURCE,
            title="Stream-Mapparr scheduled run stopped",
            event=FAILURE_EVENT,
            body=body,
            severity="error",
            kind="event",
            dedup_key=f"{FAILURE_EVENT}:{day}",
        ))
    except Exception:
        return False


def write_scheduled_run_ts(path, now):
    """Record that the SCHEDULED path completed a run.

    Written by the scheduled path only, never by an action or a button. That
    restriction is the whole point: Newsflasharr's absence detector stamps a
    timestamp on any successful attachment send and cannot tell a scheduled run
    from a button press, so an operator pressing the button occasionally would
    keep it fresh forever and a dead schedule would never surface.

    Never raises. A health signal must not break the run it reports on.
    """
    tmp = f"{path}.tmp-{os.getpid()}"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"last_scheduled_run_ts": float(now)}, f)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except Exception:
            pass


def read_scheduled_run_ts(path):
    """Return the recorded timestamp, or None when it cannot be established.

    Absent, unreadable and corrupt all read as None, meaning "never ran". That
    is the safe direction: an unreadable health signal must not be mistaken for
    a healthy one.
    """
    try:
        with open(path, encoding="utf-8") as f:
            value = json.load(f).get("last_scheduled_run_ts")
        return float(value) if value is not None else None
    except Exception:
        return None
