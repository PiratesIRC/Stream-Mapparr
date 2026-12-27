"""
Dispatcharr Stream-Mapparr Plugin
Automatically adds matching streams to channels based on name similarity and quality
"""

import logging
import json
import csv
import os
import re
import urllib.request
import urllib.error
import time
import sys
import traceback
import types
import unicodedata
import pytz
try:
    import fcntl  # POSIX-only; provides the cross-worker scheduler flock (bug-069)
except ImportError:  # Windows / non-Docker test host
    fcntl = None
from datetime import datetime, timezone as dt_timezone
from django.utils import timezone
import threading

# Import FuzzyMatcher from the same directory
from .fuzzy_matcher import FuzzyMatcher
from .aliases import CHANNEL_ALIASES, COUNTRY_ALIASES as ALIAS_COUNTRY_OVERRIDES
from . import country as country_detect
from . import sm_fields
try:
    from . import storage  # data-dir layout and the carry-over from /data (bound below)
except ImportError:  # loaded as a bare module, as _notify_bridge allows
    import storage

# Whether this Dispatcharr draws the 0.34 settings form (Plugin._host_draws_034_form).
# Cached for the life of the module; a reload asks again, which is cheap.
_FORM_034_STATE = {}
# Import fuzzy_matcher version for CSV header
from . import fuzzy_matcher

# Django model imports - direct ORM access (plugins run inside Django backend)
from apps.channels.models import Channel, ChannelGroup, ChannelProfile, ChannelProfileMembership, ChannelStream, Stream
from core.utils import send_websocket_update

# Background scheduling state — parked OUTSIDE this module so it survives module
# RE-IMPORT (bug-136). Module-level globals only survive Plugin re-instantiation;
# Dispatcharr's loader can force-reload plugins (purge from sys.modules + re-exec)
# on the request path — its connect-event dispatch runs discover_plugins() on every
# client_connect/disconnect/channel_start/stop, and the reload-token protocol can
# ping-pong force reloads between worker processes indefinitely. With globals, every
# re-import wiped the bug-127 idempotence state, started a NEW scheduler thread per
# event dispatch and orphaned the old one (its stop Event died with the discarded
# module namespace) — leaking ~one thread per channel zap until the gevent worker
# starved and nginx 504'd.
#
# The state lives in a synthetic sys.modules entry whose name dodges all three of
# the loader's purge patterns (predicates copied from Dispatcharr's
# apps/plugins/loader.py as of 2026-07 — re-check them on Dispatcharr upgrades):
#   - _unload_package / _unload_alias purge `<name>` and `<name>.<sub>` for the
#     package/alias name (alias for this folder = "stream_mapparr"); our name's
#     leading underscore means it shares NO prefix with either, so even a sloppier
#     future bare-startswith predicate cannot match it.
#   - _unload_path_modules purges modules whose __file__ is under the plugin dir;
#     a bare types.ModuleType has no __file__ (do not add one).
_SCHEDULER_STATE_MODULE = "_stream_mapparr_scheduler_state"


def _scheduler_state():
    """Process-wide scheduler state that survives plugin module re-imports.

    Attributes:
      bg_thread   — the live scheduler thread, or None
      stop_event  — threading.Event owned by the LIVE thread (one per thread, so a
                    stop can never un-stop a wedged predecessor via clear())
      signature   — _scheduler_signature_for() tuple the live arm was performed
                    with; the version component means a hot-reloaded code update
                    still supersedes a thread running old code (bug-136)
      armed_live  — whether that arm actually STARTED a thread (False for an
                    empty or unparseable scheduled_times), so the fast path
                    compares against the achievable outcome and an invalid
                    schedule doesn't send every request down the locked path
      lock        — RLock serializing stop-then-start (bug-065 QA: concurrent
                    Plugin() construction must not orphan a thread)
      db_checked  — whether this process has already read the schedule out of the
                    plugin's database row. Plugin construction is on the
                    per-request path, so that read happens once (bug-127), and it
                    is only recorded once the read SUCCEEDS, so a database that
                    was not ready during container start gets asked again
    """
    state = sys.modules.get(_SCHEDULER_STATE_MODULE)
    if state is None:
        candidate = types.ModuleType(_SCHEDULER_STATE_MODULE)
        candidate.__doc__ = "Stream-Mapparr scheduler state (bug-136); not an importable module."
        candidate.bg_thread = None
        candidate.stop_event = None
        candidate.signature = None
        candidate.armed_live = False
        candidate.db_checked = False
        candidate.lock = threading.RLock()
        # setdefault is atomic under the GIL: concurrent first calls converge on one
        state = sys.modules.setdefault(_SCHEDULER_STATE_MODULE, candidate)
    return state

# Setup logging - Dispatcharr provides a pre-configured logger via context
LOGGER = logging.getLogger("plugins.stream_mapparr")


def coerce_timezone(value):
    """Return a valid IANA timezone name, or "UTC" as a safe fallback.

    Accepts whatever Dispatcharr has stored for its global time zone — None,
    blank, non-string, or an invalid name all return "UTC". pytz is imported
    lazily so this helper stays usable even where pytz is absent.
    """
    if not isinstance(value, str) or not value.strip():
        return "UTC"
    candidate = value.strip()
    try:
        import pytz
        pytz.timezone(candidate)
    except Exception:
        return "UTC"
    return candidate


def _sre_parse_pattern(pattern_text):
    """Parse a regex into the stdlib's internal tree. Private API — 3.11+ moved
    sre_parse to re._parser. Isolated here so tests can monkeypatch it."""
    try:
        from re import _parser as sre_parse  # Python 3.11+
    except ImportError:  # pragma: no cover - Python <= 3.10
        import sre_parse
    return sre_parse.parse(pattern_text), sre_parse.MAXREPEAT


def _pattern_is_unsafe(pattern_text):
    """True when the pattern can backtrack exponentially — an UNBOUNDED repeat
    whose body contains another unbounded repeat or an alternation ((x+)+,
    (x*)*, (a|ab)+ shapes) — or when safety cannot be verified (fails CLOSED).
    Bounded nesting like (\\d{1,3}\\.){3} stays allowed. Polynomial patterns are
    accepted; runtime containment (input caps + cumulative budget) bounds them.
    Spec §4 gate 3 (issue #36)."""
    try:
        parsed, maxrepeat = _sre_parse_pattern(pattern_text)
    except Exception:
        return True  # cannot verify -> reject

    def walk(sub, inside_unbounded):
        for op, av in sub:
            name = str(op)
            if name in ("MAX_REPEAT", "MIN_REPEAT"):
                lo, hi, body = av
                unbounded = hi == maxrepeat
                if unbounded and inside_unbounded:
                    return True
                if walk(body, inside_unbounded or unbounded):
                    return True
            elif name == "BRANCH":
                if inside_unbounded:
                    return True
                for branch in av[1]:
                    if walk(branch, inside_unbounded):
                        return True
            elif name == "SUBPATTERN":
                if walk(av[-1], inside_unbounded):
                    return True
            elif name in ("ASSERT", "ASSERT_NOT"):
                if walk(av[1], inside_unbounded):
                    return True
            elif name == "ATOMIC_GROUP":  # 3.11+: (?>...) cannot backtrack out
                if walk(av, False):
                    return True
            # POSSESSIVE_REPEAT (3.11+, a*+) falls through deliberately: possessive
            # repeats cannot backtrack, so nesting inside them is not a ReDoS vector.
        return False

    try:
        return walk(parsed, False)
    except Exception:
        return True  # unexpected tree shape -> fail closed


def _escape_invisibles(text):
    """Render non-printing characters visibly for Test Regex Rules samples
    (spec §6: the flagship use case is INVISIBLE junk — two identical-looking
    strings teach the user nothing). Escapes all Unicode category C* chars and
    the Box Drawing / Block Elements ranges (U+2500-U+259F)."""
    out = []
    for ch in text:
        if unicodedata.category(ch)[0] == "C" or 0x2500 <= ord(ch) <= 0x259F:
            out.append(f"\\u{ord(ch):04x}" if ord(ch) <= 0xFFFF else f"\\U{ord(ch):08x}")
        else:
            out.append(ch)
    return "".join(out)


# Exception types whose text names code or a position in the user's own JSON or
# pattern, never a host, a login or a path. Compared exactly, not by isinstance:
# a driver may subclass one of them and put anything in the message.
_EXC_TEXT_IS_SAFE = frozenset({
    TypeError, AttributeError, NameError, UnboundLocalError, IndexError,
    ImportError, ModuleNotFoundError, json.JSONDecodeError, re.error,
})


def _exc_label(exc):
    """What a log line, a returned message or a report may say about an exception.

    Users paste logs into support threads, and the text of a database error can
    hold the host and the login. tests/test_exception_label.py refuses any other
    use of a caught exception in this file.
    """
    name = type(exc).__name__
    if type(exc) in _EXC_TEXT_IS_SAFE:
        return f"{name}: {exc}"
    if isinstance(exc, urllib.error.HTTPError):
        return f"{name} {exc.code}"
    errno = getattr(exc, "errno", None)
    if isinstance(exc, OSError) and isinstance(errno, int) and errno > 0:
        return f"{name}: {os.strerror(errno)}"
    return name


def _coerce_bool(value, default=False):
    """The ONE place a stored setting becomes a boolean.

    Dispatcharr stores some booleans as the strings "true" and "false", so the
    same setting can arrive as either type. This existed in several spellings,
    and they disagreed: the report renderer accepted "on" and the resolvers did
    not, so a setting stored that way printed Yes in an export preamble while
    the run treated it as off. The preamble exists to record what the run did,
    so a renderer that can disagree with the run is worse than no renderer.
    The accepted set is the one the resolvers have always used.
    """
    if value is None:
        value = default
    if isinstance(value, str):
        return value.strip().lower() in ("true", "yes", "1")
    return bool(value)


def _yes_no(value, default=False):
    """Render a setting as Yes or No for a person, not as a Python boolean."""
    return "Yes" if _coerce_bool(value, default) else "No"

def _mname(stream):
    """The name MATCHING should see: regex-transformed when the choke point ran,
    raw otherwise (structural degrade — Sort's self-built dicts etc. never pass
    the choke point). An emptied match_name is intentionally returned as-is:
    the len<2 guards downstream skip it. Ordering/gating/display consumers must
    keep reading stream['name'] directly (spec §5 table)."""
    mn = stream.get("match_name")
    return stream["name"] if mn is None else mn


def _apply_regex_rules_to_streams(streams, rules, logger=None):
    """Stamp stream['match_name'] on every dict (spec §5), under the §4 gate-4
    containment: input length cap, per-name output-growth cap (revert + stop),
    cumulative wall-clock budget (disable rules for the rest of the pass),
    cooperative time.sleep(0) yields (gevent). ONE aggregate warning per pass."""
    cfg = PluginConfig
    counters = {"changed": 0, "skipped_long": 0, "growth_reverted": 0,
                "emptied": 0, "rule_errors": 0, "budget_tripped": False}
    if not rules:
        for s in streams:
            s["match_name"] = s.get("name") or ""
        return counters

    deadline = time.monotonic() + cfg.REGEX_PASS_BUDGET_S
    for i, s in enumerate(streams):
        if i and i % cfg.REGEX_YIELD_EVERY == 0:
            time.sleep(0)  # gevent: yield the worker between batches
        name = s.get("name") or ""
        if counters["budget_tripped"]:
            s["match_name"] = name
            continue
        if time.monotonic() >= deadline:
            counters["budget_tripped"] = True
            s["match_name"] = name
            continue
        if len(name) > cfg.REGEX_NAME_MAX_LEN:
            counters["skipped_long"] += 1
            s["match_name"] = name
            continue
        limit = max(cfg.REGEX_GROWTH_FACTOR * len(name), cfg.REGEX_GROWTH_FLOOR)
        result = name
        for compiled, replacement in rules:
            before = result
            try:
                result = compiled.sub(replacement, result)
            except Exception:
                counters["rule_errors"] += 1
                result = before
                continue
            if len(result) > limit:
                counters["growth_reverted"] += 1
                result = before
                break
        s["match_name"] = result
        if result != name:
            counters["changed"] += 1
            if not result.strip():
                counters["emptied"] += 1

    if logger and any(v for k, v in counters.items() if k != "changed"):
        logger.warning(
            "[Stream-Mapparr] regex pre-processing containment: "
            f"{counters['skipped_long']} name(s) over {cfg.REGEX_NAME_MAX_LEN} chars skipped, "
            f"{counters['growth_reverted']} growth-capped, {counters['emptied']} emptied "
            f"(unmatchable), {counters['rule_errors']} rule error(s)"
            + (", TIME BUDGET EXCEEDED - rules disabled for the rest of this run"
               if counters["budget_tripped"] else ""))
    return counters


def _plugin_key_for_dir(path):
    """The key Dispatcharr's loader gives a plugin installed in this folder."""
    return os.path.basename(os.path.normpath(path)).replace(" ", "_").lower()


# ============================================================================
# CONFIGURATION DEFAULTS - Modify these values to change plugin defaults
# ============================================================================

class PluginConfig:
    """
    Centralized configuration for all plugin default settings.
    Modify these values to change the plugin's default behavior.

    This configuration class contains ALL default values used throughout the plugin,
    making it easy to customize defaults without searching through the entire codebase.

    Categories:
    - Plugin Metadata: Version number
    - Matching Settings: Fuzzy matching behavior
    - Tag Filtering: Which tag types to ignore by default
    - Profile & Group Settings: Default profile/group selections
    - Rate Limiting: Operation pacing settings
    - Scheduling Settings: Timezone, schedule format, CSV export
    - Cache Settings: How long to cache data
    - File Paths: Where to store data files
    - Quality Tag Ordering: Priority order for channels and streams
    """

    # === PLUGIN METADATA ===
    PLUGIN_VERSION = "1.26.3611656"
    FUZZY_MATCHER_MIN_VERSION = "25.358.0200"  # Requires custom ignore tags Unicode fix

    # Match sensitivity presets (maps select value to threshold number)
    SENSITIVITY_MAP = {
        "relaxed": 70,
        "normal": 80,
        "strict": 90,
        "exact": 95,
    }

    # === MATCHING SETTINGS ===
    DEFAULT_FUZZY_MATCH_THRESHOLD = 85          # Minimum similarity score (0-100)
    DEFAULT_OVERWRITE_STREAMS = True            # Replace existing streams vs append
    DEFAULT_KEEP_CUSTOM_STREAMS = True          # Issue 70: custom streams stay last on a channel
    DEFAULT_AUTO_MATCH_ON_M3U_REFRESH = False   # opt-in: run Match & Assign after each M3U refresh
    DEFAULT_VISIBLE_CHANNEL_LIMIT = 1           # Channels per group to enable
    DEFAULT_RESTRICT_MATCHING_TO_COUNTRY = False  # Only match streams from same detected country/group
    # Empty by design. A provider prefix is often a PLATFORM rather than a
    # country, and the same platform means different countries in different
    # markets, so no mapping is correct for every installation.
    DEFAULT_STREAM_PREFIX_COUNTRIES = ""

    # === TAG FILTERING SETTINGS ===
    DEFAULT_IGNORE_QUALITY_TAGS = True          # Ignore [4K], HD, (SD), etc.
    DEFAULT_IGNORE_REGIONAL_TAGS = True         # Ignore East, West, etc.
    DEFAULT_IGNORE_GEOGRAPHIC_TAGS = True       # Ignore US:, UK:, FR:, etc.
    DEFAULT_IGNORE_MISC_TAGS = True             # Ignore (CX), (Backup), etc.
    DEFAULT_IGNORE_TAGS = ""                    # Custom user-defined tags

    # === PROFILE & GROUP SETTINGS ===
    DEFAULT_PROFILE_NAME = ""                   # Required by user
    DEFAULT_SELECTED_GROUPS = ""                # Empty = all groups
    DEFAULT_SELECTED_STREAM_GROUPS = ""         # Empty = all stream groups
    DEFAULT_SELECTED_M3US = ""                  # Empty = all M3U sources
    # Whether the group lists above name the groups to process or the groups to skip.
    # "include" reproduces the original behavior, so an installation that never
    # touches these settings is unaffected. There is deliberately no equivalent for
    # DEFAULT_SELECTED_M3US: that list's ORDER carries source priority, and an
    # exclusion list leaves no way to express an order for the sources that remain.
    GROUP_FILTER_MODES = ("include", "exclude")
    DEFAULT_GROUP_FILTER_MODE = "include"        # Channel groups: process only / skip
    DEFAULT_STREAM_GROUP_FILTER_MODE = "include" # Stream groups: process only / skip
    DEFAULT_CUSTOM_ALIASES = ""                 # Empty = built-in aliases only
    DEFAULT_STREAM_NAME_REGEX_RULES = ""        # Empty = feature disabled
    DEFAULT_PRIORITIZE_QUALITY = False          # When true, sort quality before M3U source priority
    DEFAULT_RANK_DEAD_STREAMS_LAST = False      # When true, streams IPTV Checker found dead go last (issue 77)
    DEFAULT_PREFER_CATCHUP_STREAMS = False      # When true, streams with catch-up go ahead of quality and source

    # === NEWSFLASHARR NOTIFICATIONS ===
    # DEFAULT_NOTIFY_ENABLED must stay False. It is an integration-template
    # invariant, not a style choice: a released plugin must never start writing
    # into another plugin's spool directory the moment it upgrades.
    DEFAULT_NOTIFY_ENABLED = False              # Opt-in: emit to the Newsflasharr service
    NOTIFY_REPORT_TRIGGERS = ("never", "scheduled", "every_run")
    DEFAULT_NOTIFY_REPORT_ON = "scheduled"      # Which runs email a report
    # A notification carries ONE attachment, so "both" means two emails per run.
    NOTIFY_REPORT_FORMATS = ("html", "csv", "both")
    DEFAULT_NOTIFY_REPORT_FORMAT = "both"       # Which report files are emailed
    DEFAULT_ALLOW_SAME_NAME_STREAMS = False     # Opt-in: keep distinct same-named streams from one source (bug-140)

    # === EPG-AWARE PLACEHOLDER MATCHING ===
    DEFAULT_EPG_PLACEHOLDER_MATCHING_ENABLED = False   # Opt-in: resolve placeholder names via current EPG programme
    DEFAULT_EPG_PLACEHOLDER_NAME_PATTERNS = (
        r"^PPV EVENT \d+$" "\n"
        r"^LIVE EVENT \d+$" "\n"
        r"^PPV \d+ \|?$" "\n"
        r"^HBO \d+$" "\n"
        r"^MAX \d+$" "\n"
        r"^Triller TV \| Event \d+$"
    )
    DEFAULT_EPG_TITLE_CLEANUP_RULES = (
        '[["^Next Event:\\\\s*", ""], '
        '["\\\\s+at \\\\d{1,2}:\\\\d{2}\\\\s*[AP]M on \\\\w+ \\\\d{1,2}$", ""]]'
    )
    DEFAULT_EPG_SKIP_TITLES = "Signing Off,No Event Today,No Game Today"  # Idle/no-signal placeholder titles to ignore
    DEFAULT_EPG_CHANNEL_SCHEDULE_CLEANUP_RULES = (
        '[["(?i)\\\\s*\\\\|\\\\s*\\\\w+\\\\s*@\\\\s*\\\\d{1,2}(?::\\\\d{2})?\\\\s*[AP]?M?\\\\s*$", ""]]'
    )
    DEFAULT_EPG_WATCH_SOURCE_STREAMS = ""       # Empty = feature disabled. Comma-separated exact stream names.

    # === RATE LIMITING DELAYS (seconds) - used for pacing ORM operations ===
    DEFAULT_RATE_LIMITING = "none"              # Options: none, low, medium, high
    RATE_LIMIT_NONE = 0.0                       # No rate limiting
    RATE_LIMIT_LOW = 0.1                        # 10 operations/second
    RATE_LIMIT_MEDIUM = 0.5                     # 2 operations/second
    RATE_LIMIT_HIGH = 2.0                       # 1 operation/2 seconds

    # === SCHEDULING SETTINGS ===
    DEFAULT_TIMEZONE = "UTC"                     # Fallback when Dispatcharr's global Time Zone is unset/invalid
    DEFAULT_SCHEDULED_TIMES = ""                # Empty = no scheduling
    DEFAULT_ENABLE_CSV_EXPORT = True            # Create CSV when streams added

    SCHEDULER_CHECK_INTERVAL = 30               # Seconds between schedule checks
    SCHEDULER_TIME_WINDOW = 30                  # ± seconds to trigger scheduled run
    SCHEDULER_ERROR_WAIT = 60                   # Seconds to wait after error
    SCHEDULER_STOP_TIMEOUT = 5                  # Seconds to wait for graceful shutdown
    SCHEDULER_DB_REFRESH_INTERVAL = 300         # Seconds between re-reads of the saved schedule
    # Readouts go to Plugin.BUG_REPORT_DIR (/config/stream-mapparr, a host bind
    # mount on many installations) when it can be written, else here. Dispatcharr's
    # plugin guide asks plugins to write only under /data, and a stock image has no
    # writable /config.
    READOUT_FALLBACK_DIR = "/data/stream_mapparr_readouts"

    # === CACHE SETTINGS ===

    # === FILE PATHS ===
    # Fill Mirror Backups writes each changed channel's previous stream order
    # here before it writes anything. It sits in the plugin data directory, which
    # Dispatcharr's discovery skips, so nothing there is ever loaded as a plugin.
    CHANNEL_SNAPSHOT_DIR = "/data/stream_mapparr_snapshots"
    # Shared reports folder: the Newsflasharr side reads it, so it is not per-plugin.
    REPORT_DIR = "/data/stream_mapparr_reports"
    EXPORTS_DIR = "/data/exports"
    # /data/exports is SHARED. Measured 2026-09-05 it held 130 files from at
    # least seven plugins, so anything that DELETES in there must select on
    # this plugin's own prefix AND the suffix. A glob of *.csv destroys other
    # projects' reports, and one file in there has no suffix at all.
    CSV_EXPORT_PREFIX = "stream_mapparr_"
    CSV_EXPORT_SUFFIX = ".csv"
    SECONDS_PER_DAY = 86400
    DEFAULT_CSV_EXPORT_RETENTION_DAYS = 0   # 0 keeps everything
    PROCESSED_DATA_FILE = "/data/stream_mapparr_processed.json"
    SETTINGS_FILE = "/data/stream_mapparr_settings.json"
    # Dispatcharr keys a plugin by the folder it is installed in, and the Hub
    # installer writes underscores where a hand-copied folder keeps hyphens, so
    # the key is computed from this file's own folder rather than written out.
    PLUGIN_DB_KEY = _plugin_key_for_dir(os.path.dirname(os.path.abspath(__file__)))
    OPERATION_LOCK_FILE = "/data/stream_mapparr_operation.lock"
    SCHEDULER_LAST_RUN_FILE = "/data/stream_mapparr_scheduler_last_run.json"  # cross-worker slot claim (bug-069)
    MATCH_TALLY_FILE = "/data/stream_mapparr_match_counts.jsonl"  # append-only lifetime tally of streams matched, kept on this install
    SCHEDULER_LOCK_FILE = "/data/stream_mapparr_scheduler.lock"               # flock guard for the claim
    M3U_REFRESH_LOCK_FILE = "/data/stream_mapparr_m3u_refresh.lock"       # flock: serialize event-driven auto-match (whole run)
    M3U_REFRESH_PENDING_FILE = "/data/stream_mapparr_m3u_refresh_pending" # dirty-flag: a later account arrived mid-run -> rerun once
    M3U_REFRESH_LOCK_STALE_SECONDS = 1800   # break a leaked/forked-fd auto-match flock older than this
    PROGRESS_STATE_FILE = "/data/stream_mapparr_progress.json"      # live op progress (View Check Progress)
    LAST_RESULTS_FILE = "/data/stream_mapparr_last_results.json"    # last completed run (View Last Results)
    PICK_LIST_NAMES_FILE = "/data/stream_mapparr_pick_list_names.json"  # names last seen by on_m3u_refresh
    PROGRESS_TOAST_MIN_INTERVAL = 5  # default seconds between live progress toasts
    PROGRESS_STALE_SECONDS = 180     # a 'running' flag older than this is treated as stalled/crashed

    # === OPERATION LOCK SETTINGS ===
    OPERATION_LOCK_TIMEOUT_MINUTES = 10  # Lock expires after 10 minutes (in case of errors)

    # === PROGRESS TRACKING SETTINGS ===
    # Matching walks the whole stream pool once per channel group, so the work is
    # groups TIMES streams. An earlier model used groups alone at 0.8s each, which
    # therefore degraded as the pool grew: it was 3.4x low on a 1,670-stream pool
    # and 39x low on a 19,493-stream one (35s predicted against 1382s measured).
    #
    # One rate explains every measurement taken so far:
    #
    #   groups  streams   measured
    #       13    ~1670      35.0s
    #       29    ~1670      78.0s
    #       44    19493    1382.1s
    #
    # Fitting on the largest run gives 1.61 s per group per 1000 streams, and
    # applying that backwards implies pools of 1,671 and 1,669 for the two
    # historical runs, which agree with each other as they should.
    #
    # This is the FALLBACK only. _observed_rate replaces it with a rate measured
    # on this installation as soon as one run has completed, because the matcher's
    # speed depends on the machine and on the shape of the channel names.
    ESTIMATED_SECONDS_PER_GROUP_PER_1K_STREAMS = 1.61
    # Bounds on a rate MEASURED on this installation, used to reject a reading
    # from a run that was cut short or that sat behind a lock. The floor was
    # 0.01 and rejected a real 0.008 measured on a live box: 117 groups over
    # 19,493 streams in 18.2 seconds. That installation could never learn its
    # own speed, so every estimate stayed 200 times too high, permanently.
    #
    # The floor was then 0.001 and rejected a real 0.0009 measured on a live
    # installation on 2026-11-22 (100 groups over 33,743 streams in 2.9 seconds), so the
    # "started in background" message estimated 47 minutes for a run that took
    # 5.6 seconds. The floor no longer guards the synchronous path: the dispatch
    # decision takes the SLOWER of the measured rate and the shipped fallback
    # (_dispatch_rate), so a low measured rate cannot send a job inline
    # (bug-117). It now only rejects a reading that rounds to almost nothing.
    MEASURED_MIN_RATE = 0.0001
    MEASURED_MAX_RATE = 1000.0
    # Retained: the throughput probe paces itself per stream, not per group.
    ESTIMATED_SECONDS_PER_ITEM = 0.8
    RUN_TIMING_FILE = "/data/stream_mapparr_run_timing.json"
    SCHEDULED_RUN_FILE = "/data/stream_mapparr_scheduled_run.json"  # Newsflasharr's schedule-alive stamp

    # === SYNC vs BACKGROUND DISPATCH (bug-117) ===
    # Dispatcharr's uWSGI runs `gevent = 400` with `gevent-early-monkey-patch = true`,
    # so threading.Thread is a greenlet and the matcher's CPU-bound loop never yields:
    # running it in-request freezes the WHOLE worker, not just that request. A wrong
    # call here costs a dead web UI and an nginx 504 (proxy_read_timeout = 300s), so
    # the gate is deliberately biased toward the background path.
    #
    # ESTIMATED_SECONDS_PER_ITEM is tuned on one machine and measured ~3.4x optimistic
    # in the field (13 groups/35s, 29 groups/78s ⇒ 2.7s/group), and _estimate_eta_seconds
    # sizes the job from the PREVIOUS run's cached processed_data — so it also misses a
    # group-selection change entirely. ETA_SAFETY_FACTOR brackets both errors.
    SYNC_THRESHOLD_SECONDS = 5
    ETA_SAFETY_FACTOR = 4.0

    # === IPTV CHECKER INTEGRATION SETTINGS ===
    DEFAULT_FILTER_DEAD_STREAMS = False  # Filter streams with 0x0 resolution (requires IPTV Checker)
    DEFAULT_WAIT_FOR_IPTV_CHECKER = False  # Wait for IPTV Checker to complete before scheduled runs
    DEFAULT_IPTV_CHECKER_MAX_WAIT_HOURS = 6  # Maximum hours to wait for IPTV Checker
    DEFAULT_RUN_AFTER_IPTV_CHECKER_SCAN = False  # Run the scheduled sequence when IPTV Checker finishes a scheduled scan
    IPTV_CHECKER_TRIGGER_LABEL = "IPTV Checker scan"  # Names the trigger in logs and the CSV header
    IPTV_CHECKER_PROGRESS_FILE = "/data/iptv_checker_progress.json"  # IPTV Checker progress file (legacy path)
    # IPTV Checker's new progress files, beside its data dir. The Hub install route sets the
    # slug to hyphens. IPTV Checker writes the same bytes to these AND the legacy path during
    # the rollout; _iptv_checker_progress_path() picks the newest existing one.
    IPTV_CHECKER_PROGRESS_CANDIDATES = (
        "/data/plugins/_data/iptv_checker.progress.json",
        "/data/plugins/_data/iptv-checker.progress.json",
    )
    IPTV_CHECKER_CHECK_INTERVAL = 60  # Check IPTV Checker status every 60 seconds

    # === THROUGHPUT PROBE SETTINGS ===
    DEFAULT_ENABLE_THROUGHPUT_SORTING = True   # Probe + sort by measured throughput
    DEFAULT_PROBE_DURATION_SECONDS = 8         # Window over which bytes are summed
    DEFAULT_PROBE_CACHE_TTL_MINUTES = 30       # Re-probe interval
    DEFAULT_PROBE_RATE_PER_MINUTE = 6          # Global cap on probes/min per run
    DEFAULT_BITRATE_SAFETY_MARGIN = 1.10       # Margin over nominal to count as healthy
    DEFAULT_PROBE_PER_ACCOUNT_DELAY = 1.0      # Min seconds between probes for same M3U account
    DEFAULT_PROBE_USER_AGENT = "VLC/3.0.20 LibVLC/3.0.20"
    THROUGHPUT_CACHE_FILE = "/data/stream_mapparr_throughput_cache.json"
    PROBE_HEALTHY_MARGIN_MULTIPLIER = 1.5      # > nominal*1.5 -> healthy; between 1.10..1.5 -> marginal

    # === CONTENT BITRATE SANITY (issue 40) ===
    # A placeholder stream, a looping slate or a static card, reports a high
    # resolution while carrying almost no video. The throughput probe cannot
    # catch it: the probe measures DELIVERY SPEED against the nominal bitrate
    # for the claimed resolution, and a tiny payload arrives many times faster
    # than realtime, so a slate is tiered healthy. This compares the CONTENT
    # bitrate already recorded in the stream stats against a floor keyed to the
    # claimed resolution, so it needs no probing of its own.
    DEFAULT_DEMOTE_CONTENT_STARVED = True
    DEFAULT_CONTENT_BITRATE_FLOOR_KBPS = 300   # Below this while claiming >= 720p
    CONTENT_STARVED_MIN_HEIGHT = 720           # Floor only applies at 720p and above
    # A video_bitrate this many times the output bitrate is left over from before
    # the stream became a placeholder. Measured: normal streams reach 3.1 times,
    # placeholders start at 4.2 times.
    PLACEHOLDER_OLD_BITRATE_RATIO = 4.0
    PLACEHOLDER_SAMPLE_RATE_HZ = 44100         # Audio format of the provider placeholder
    PLACEHOLDER_AUDIO_KBPS = 44.0
    PLACEHOLDER_AUDIO_TOLERANCE_KBPS = 2.0
    # Measured bitrate breaks a tie after resolution and FPS, rounded down to
    # this step so run-to-run variation does not reorder near-equal streams.
    # Medians measured on a live box: 720p HEVC 1,502, 1080p HEVC 2,491 kbps.
    DEFAULT_BITRATE_SORT_STEP_KBPS = 500       # 0 turns the tie-breaker off
    # Two streams in different steps change places only when the later one's
    # bitrate is more than this percentage above the earlier one's. Measured
    # 2026-11-03: half the step changes between two scans were moves under
    # 500 kbps, and 357 streams crossed a step and crossed back.
    DEFAULT_BITRATE_SORT_TOLERANCE_PCT = 20    # 0 compares the steps only
    DEAD_FILTER_QUERY_CHUNK = 10000            # ids per stream_stats query; PostgreSQL caps bound parameters at 65,535
    # Marker shown in the CSV export and the emailed report, so a demotion is
    # visible rather than silent. Plain ASCII on purpose: the CSV is opened in
    # spreadsheets and the report is emailed, and neither is a safe place for a
    # character that may not survive an encoding round trip.
    CONTENT_STARVED_LABEL = "placeholder"
    DEAD_LABEL = "dead"                        # Sort export, only when Rank Dead Streams Last is on

    # Nominal bitrate (Mbps) heuristics keyed by (height_bucket, fps_band).
    # These are coarse — only used to decide if a measured throughput is "enough".
    # height_bucket: 2160, 1080, 720, 480, 360 (closest match floors down)
    # fps_band: "low" (<35), "high" (>=35)
    NOMINAL_BITRATE_TABLE = {
        (2160, "low"):  16.0,
        (2160, "high"): 25.0,
        (1080, "low"):  4.0,
        (1080, "high"): 6.0,
        (720,  "low"):  2.5,
        (720,  "high"): 4.0,
        (480,  "low"):  1.5,
        (480,  "high"): 2.0,
        (360,  "low"):  0.8,
        (360,  "high"): 1.2,
    }
    NOMINAL_BITRATE_FALLBACK_MBPS = 2.5  # When stats are missing, assume ~720p30

    # === QUALITY TAG ORDERING ===
    # Order for prioritizing channels (higher quality first)
    CHANNEL_QUALITY_TAG_ORDER = ["[4K]", "[UHD]", "[FHD]", "[HD]", "[SD]", "[Unknown]", "[Slow]", ""]

    # Order for sorting streams (higher quality first)
    STREAM_QUALITY_ORDER = [
        "[4K]", "(4K)", "4K",
        "[UHD]", "(UHD)", "UHD",
        "[FHD]", "(FHD)", "FHD",
        "[HD]", "(HD)", "HD", "(H)",
        "[SD]", "(SD)", "SD",
        "(F)", "(D)",
        "Slow", "[Slow]", "(Slow)"
    ]

    # === REGEX STREAM-NAME PRE-PROCESSING (issue #36) ===
    REGEX_RULES_MAX = 50
    REGEX_PATTERN_MAX_LEN = 500        # chars, pattern and replacement each
    REGEX_NAME_MAX_LEN = 500           # names longer than this skip pre-processing
    REGEX_GROWTH_FACTOR = 4            # per-name output cap: max(4x original, floor)
    REGEX_GROWTH_FLOOR = 1000
    REGEX_PASS_BUDGET_S = 5.0          # cumulative wall-clock per application pass
    REGEX_YIELD_EVERY = 500            # names between time.sleep(0) yields
    REGEX_TEST_SAMPLES = 20
    # What a Dispatcharr toast actually shows. It clips at roughly this many
    # characters, takes the cut from the MIDDLE, adds no ellipsis and collapses
    # newlines, so anything longer loses its middle and says nothing about it.
    TOAST_BUDGET_CHARS = 280

# ============================================================================
# END CONFIGURATION
# ============================================================================

# Bind the state paths to the plugin data directory, once per import. The literals above are
# the legacy /data paths: storage.bind records them in LEGACY_PATHS, then rebinds each constant
# (legacy mode, or a failed carry-over, leaves every one of them as it is).
storage.bind(PluginConfig, __file__, LOGGER)

def format_eta(seconds):
    """Human-readable duration: '45s', '1m 30s', '1h 1m'. Clamps None/negative to 0s."""
    seconds = int(max(0, seconds or 0))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m {seconds % 60}s"
    return f"{seconds // 3600}h {(seconds % 3600) // 60}m"


def _progress_toast_interval_for(total_items):
    """Adaptive seconds between live progress toasts (matches IPTV Checker cadence)."""
    if not total_items:
        return PluginConfig.PROGRESS_TOAST_MIN_INTERVAL
    return 3 if total_items <= 50 else 5 if total_items <= 200 else 10


# US broadcast network labels, for the call-letter match guard. Many stations
# carry a second network on a subchannel under the same call letters (WEVV is
# CBS on its main channel and FOX on DT2), so a call-letter match alone put FOX,
# ABC, NBC and CW streams on CBS channels: 77 of them in group US: CBS,
# measured 2026-11-22. MY, MYTV and MYNETWORK are one network. A label may be
# followed directly by a channel number ("RK: KGO ABC7 BAY AREA", "FOX2"): 106
# of 29,243 provider names write it that way (measured 2026-11-22). A letter
# after the label still ends the match, so CNBC and ABCDEF name no network.
_NETWORK_LABEL_RE = re.compile(r'\b(ABC|NBC|CBS|FOX|CW|PBS|MYTV|MYNETWORK|MY)(?=\d|\b)', re.IGNORECASE)


def networks_named(name):
    """The set of US broadcast networks a channel or stream name names."""
    found = set()
    for m in _NETWORK_LABEL_RE.finditer(name or ''):
        label = m.group(1).upper()
        found.add('MY' if label.startswith('MY') else label)
    return found


def network_conflicts(channel_name, stream_name):
    """True when the stream names another network and not the channel's own.

    The channel must name exactly one network; with none or several the answer
    is False, because there is nothing to compare. A stream that names no
    network, or that names the channel's network among others, does not
    conflict.
    """
    channel_nets = networks_named(channel_name)
    if len(channel_nets) != 1:
        return False
    stream_nets = networks_named(stream_name)
    return bool(stream_nets) and not (channel_nets & stream_nets)


# Stream ordering tables for a zoned channel (lower = assigned earlier/primary).
# bug-068 routing policy, named so the two tables are greppable side by side:
_WEST_CHANNEL_ZONE_RANK = {'WEST': 0, 'DEFAULT': 2, 'EAST': 2}   # West: own > East+generic
_EAST_CHANNEL_ZONE_RANK = {'EAST': 0, 'DEFAULT': 0, 'WEST': 2}   # Default/East: East+generic > West


def _zone_affinity_rank(channel_zone, stream_zone):
    """Stream ordering priority for a zoned channel (lower = assigned earlier).
    An unmarked (generic) feed is the East feed in a US lineup, so it ranks
    with EAST on both sides (issue 55). West channel: WEST > East+generic.
    Default/East channel: East+generic > West."""
    table = _WEST_CHANNEL_ZONE_RANK if channel_zone == 'WEST' else _EAST_CHANNEL_ZONE_RANK
    return table.get(stream_zone, 1)


def _eta_from_progress(elapsed, progress):
    """Linear-extrapolated seconds remaining from elapsed time and percent done."""
    return elapsed * (100 - progress) / progress if 0 < progress < 100 else 0


def _same_but_for_word_breaks(left, right):
    """Are two names identical once spaces are removed?

    THE FAULT THIS COMPLETES. Normalisation splits a name at an internal
    capital, so the channel "UnXplained Zone" is compared as "un xplained zone"
    while a provider writing it in upper case gives "unxplained zone". Widening
    the token gate got the pair as far as the similarity comparison, and then
    the single missing space cost enough score to fail: 0.938 for that pair,
    0.947 for "magellan tv wildest" against "magellantv wildest", and 0.889 for
    "euro news" against "euronews", all under a threshold of 95. MEASURED on the
    deployed build, which is how it was found: the gate change alone fixed
    nothing.

    Removing the spaces keeps every other character, so this can only be true of
    names spelled identically. It is not a fuzzy comparison and does not lower
    the threshold for anything else: "premier sports 1" and "premier sports 2"
    still differ, and "game show" is still not "game show central".
    """
    if not left or not right:
        return False
    return left.replace(" ", "") == right.replace(" ", "")


def estimate_run_seconds(groups, streams, rate=None):
    """Predict how long a matching run will take, in seconds.

    Matching walks the stream pool once per channel group, so the work is the
    PRODUCT of the two, not the group count alone. `rate` is seconds per group
    per 1000 streams; when None the shipped fallback is used. Never raises and
    never returns a negative number: the result feeds the sync-versus-background
    dispatch decision, and a bad value there freezes a worker.
    """
    try:
        g = max(0, int(groups or 0))
        s = max(0, int(streams or 0))
    except (TypeError, ValueError):
        return 0.0
    if rate is None:
        rate = PluginConfig.ESTIMATED_SECONDS_PER_GROUP_PER_1K_STREAMS
    return g * (s / 1000.0) * float(rate)


class ProgressTracker:
    """
    Tracks operation progress with ETA calculation and periodic updates.
    Provides minute-by-minute progress reporting with estimated time remaining.
    """
    def __init__(self, total_items, action_id, logger, context=None, send_progress_callback=None, plugin=None, stream_count=None):
        """
        Initialize progress tracker.
        
        Args:
            total_items: Total number of items to process
            action_id: Action identifier for logging
            logger: Logger instance
            context: Optional context for WebSocket updates
            send_progress_callback: Callback function for sending progress updates
        """
        self.total_items = total_items
        self.action_id = action_id
        self.logger = logger
        self.context = context
        self.send_progress_callback = send_progress_callback

        # Hand the owning Plugin the item count so its live progress toasts use
        # the adaptive cadence (3s/5s/10s) matched to this job's size.
        if plugin is not None:
            plugin._op_total_items = total_items

        # Kept for record_timing, which reports the run's real cost back so the
        # next estimate is calibrated on this installation rather than shipped.
        self.plugin = plugin
        self.stream_count = stream_count

        # Time tracking
        self.start_time = time.time()
        self.last_update_time = self.start_time
        # Adaptive cadence (IPTV-Checker parity): tighter updates for small jobs.
        self.update_interval = _progress_toast_interval_for(total_items)
        
        # Progress tracking
        self.processed_items = 0
        self.last_reported_progress = 0
        
        # Base progress range (0-100)
        self.base_progress_start = 0
        self.base_progress_end = 100
        
        # Opening estimate. When the caller passes the stream pool this uses the
        # same model as the dispatcher, so the toast and View Check Progress no
        # longer disagree: the toast used to say 30 seconds for a run the live
        # ETA then reported as 30 minutes, because this line multiplied the
        # group count by a flat per-group constant and ignored the pool.
        if stream_count:
            rate = plugin._observed_rate(PluginConfig.RUN_TIMING_FILE) if plugin else None
            initial_eta_seconds = estimate_run_seconds(total_items, stream_count, rate=rate)
        else:
            initial_eta_seconds = total_items * PluginConfig.ESTIMATED_SECONDS_PER_ITEM
        initial_eta_str = self._format_eta(initial_eta_seconds)
        
        self.logger.info(f"[Stream-Mapparr] {action_id}: Starting to process {total_items} items (estimated ~{initial_eta_str})")
    
    def record_timing(self):
        """Hand the run's real cost to the plugin so the next estimate improves.

        Called when the run completes. Never raises: this is diagnostics, and a
        failure here must not turn a finished run into a failed one.
        """
        try:
            if self.plugin is None or not self.stream_count:
                return
            self.plugin._record_run_timing(
                PluginConfig.RUN_TIMING_FILE,
                groups=self.total_items,
                streams=self.stream_count,
                duration=time.time() - self.start_time)
        except Exception:
            pass

    def set_progress_range(self, start, end):
        """
        Set the progress range for this tracker within the overall operation.
        For example, if this tracker handles 30-80% of the overall progress.
        """
        self.base_progress_start = start
        self.base_progress_end = end
    
    def update(self, items_processed=1):
        """
        Update progress by incrementing processed items.
        Automatically sends progress updates every minute.
        
        Args:
            items_processed: Number of items just processed (default: 1)
        """
        self.processed_items += items_processed
        current_time = time.time()
        
        # Check if we should send an update (every minute)
        time_since_update = current_time - self.last_update_time
        
        # Always send update if it's been more than update_interval seconds
        should_update = time_since_update >= self.update_interval
        
        # Also send update if we're at 100%
        is_complete = self.processed_items >= self.total_items
        
        if should_update or is_complete:
            self._send_update()
            self.last_update_time = current_time
    
    def _send_update(self):
        """Send a progress update with ETA calculation"""
        # Calculate progress percentage within our range
        if self.total_items > 0:
            progress_ratio = min(1.0, self.processed_items / self.total_items)
        else:
            progress_ratio = 1.0
        
        # Map to our progress range
        progress = self.base_progress_start + (progress_ratio * (self.base_progress_end - self.base_progress_start))
        progress = int(progress)
        
        # Calculate ETA
        elapsed_time = time.time() - self.start_time
        
        if self.processed_items > 0 and self.processed_items < self.total_items:
            # Calculate time per item
            time_per_item = elapsed_time / self.processed_items
            items_remaining = self.total_items - self.processed_items
            eta_seconds = time_per_item * items_remaining
            
            # Format ETA
            eta_str = self._format_eta(eta_seconds)
            message = f"Processed {self.processed_items}/{self.total_items} items. ETA: {eta_str}"
        elif self.processed_items >= self.total_items:
            # Complete
            elapsed_str = self._format_time(elapsed_time)
            message = f"Completed {self.total_items} items in {elapsed_str}"
        else:
            # Just started
            message = f"Processing {self.total_items} items..."
        
        # Log the update
        self.logger.info(f"[Stream-Mapparr] {self.action_id}: {message}")
        
        # Send WebSocket update if callback provided
        if self.send_progress_callback and progress != self.last_reported_progress:
            self.send_progress_callback(self.action_id, 'running', progress, message, self.context)
            self.last_reported_progress = progress
    
    def _format_eta(self, seconds):
        """Format ETA in human-readable format"""
        return format_eta(seconds)
    
    def _format_time(self, seconds):
        """Format elapsed time in human-readable format"""
        return self._format_eta(seconds)
    
    def force_update(self):
        """Force an immediate progress update regardless of time interval"""
        self._send_update()
        self.last_update_time = time.time()


class SmartRateLimiter:
    """
    Handles rate limiting with configurable delays to pace ORM write operations.
    """
    def __init__(self, setting_value="medium", logger=None):
        self.logger = logger
        self.disabled = setting_value == "none"

        # Define delays (seconds) based on settings - uses PluginConfig values
        if self.disabled:
            self.base_delay = PluginConfig.RATE_LIMIT_NONE
        elif setting_value == "high":
            self.base_delay = PluginConfig.RATE_LIMIT_HIGH
        elif setting_value == "low":
            self.base_delay = PluginConfig.RATE_LIMIT_LOW
        else:
            self.base_delay = PluginConfig.RATE_LIMIT_MEDIUM

    def wait(self):
        """Call this before an operation to pace execution."""
        if not self.disabled and self.base_delay > 0:
            time.sleep(self.base_delay)

class _M3URefreshHold:
    """The two M3U refresh lock files, both flock-held, handed out as one (dual-path rollout only).

    fileno() is the new path's descriptor, the one callers pass back. close() closes both.
    """

    def __init__(self, new_fd, old_fd):
        self.files = (old_fd, new_fd)

    def fileno(self):
        return self.files[1].fileno()

    def close(self):
        for handle in self.files:
            try:
                handle.close()
            except OSError:
                pass


_LEGACY_PROGRESS_WARNED = False


def _iptv_checker_progress_path():
    """The IPTV Checker progress file to read, or the legacy path when none exists.

    Candidates are IPTV_CHECKER_PROGRESS_CANDIDATES in order, then the legacy
    IPTV_CHECKER_PROGRESS_FILE. Missing files are skipped. The existing file with
    the newest mtime wins; on a tie the earlier candidate wins. When no candidate
    exists the legacy path is returned, so callers see the same missing file as
    before this helper existed, and one WARNING per process names the paths checked.
    """
    global _LEGACY_PROGRESS_WARNED
    best_path, best_mtime = None, None
    for candidate in (*PluginConfig.IPTV_CHECKER_PROGRESS_CANDIDATES,
                      PluginConfig.IPTV_CHECKER_PROGRESS_FILE):
        try:
            mtime = os.path.getmtime(candidate)
        except OSError:
            continue
        if best_mtime is None or mtime > best_mtime:
            best_path, best_mtime = candidate, mtime
    if best_path is not None:
        return best_path
    if not _LEGACY_PROGRESS_WARNED:
        _LEGACY_PROGRESS_WARNED = True
        LOGGER.warning(
            "IPTV Checker progress file not found at any candidate path (%s); "
            "reading the legacy path %s",
            ", ".join(PluginConfig.IPTV_CHECKER_PROGRESS_CANDIDATES),
            PluginConfig.IPTV_CHECKER_PROGRESS_FILE)
    return PluginConfig.IPTV_CHECKER_PROGRESS_FILE


class Plugin:
    """Dispatcharr Stream-Mapparr Plugin"""

    name = "Stream-Mapparr"
    version = PluginConfig.PLUGIN_VERSION
    description = "🎯 Automatically add matching streams to channels based on name similarity and quality precedence with enhanced fuzzy matching"

    @property
    def fields(self):
        """Dynamically generate settings fields including channel database selection."""
        # Discover channel profiles for dropdown
        profile_options = []
        try:
            for p in ChannelProfile.objects.all().values('id', 'name'):
                profile_options.append({"value": p['name'], "label": p['name']})
        except Exception:
            pass
        if not profile_options:
            profile_options = [{"value": "_none", "label": "(no profiles found - create one in Dispatcharr)"}]

        static_fields = [
            {
                "id": "_section_quickstart",
                "label": "🚀 Quick Start",
                "type": "info",
                "description": "New here? Typical workflow: 1) ✅ Validate Settings, 2) choose a Channel Profile and Channel Groups below, 3) 👁️ Preview Changes, which is a dry run that changes nothing and writes a CSV report, 4) ✅ Match & Assign Streams. 🔄 Sort Alternate Streams reorders streams a channel already has, without rematching. Preview first, every time: with Overwrite Existing Streams on, Match & Assign REPLACES a channel's entire stream list. Most runs finish in the background, so use 📊 View Status instead of waiting on the popup, which disappears after a few seconds and truncates long text. The CSV export in /data/exports is the full report.",
            },
            {
                "id": "version_status",
                "type": "info",
                "label": f"Current version: {self.version}",
            },
            {
                "id": "_section_matching",
                "label": "🎯 Matching and Run Behaviour",
                "type": "info",
                "description": "How a run treats the streams a channel already has, and how close a name has to be before it counts as a match. Overwrite Existing Streams is the setting with the largest effect here: with it on, Match and Assign replaces a channel's whole stream list rather than adding to it, so a channel can end a run with fewer streams than it started with. Dry Run Mode applies to manual actions and scheduled runs alike.",
            },
            {
                "id": "overwrite_streams",
                "label": "🔄 Overwrite Existing Streams",
                "type": "boolean",
                "default": PluginConfig.DEFAULT_OVERWRITE_STREAMS,
                "help_text": "If enabled, all existing streams will be removed and replaced with matched streams. If disabled, only new streams will be added (existing streams preserved).",
            },
            {
                "id": "keep_custom_streams",
                "label": "📌 Keep Custom Streams Last",
                "type": "boolean",
                "default": PluginConfig.DEFAULT_KEEP_CUSTOM_STREAMS,
                "help_text": "If enabled, custom streams already on a channel (streams you or another plugin created in Dispatcharr, not from an M3U source) are kept when Overwrite Existing Streams replaces the list, and Sort keeps them after the provider streams. Use this with a fallback plugin such as Could Not Dispatch. If disabled, Overwrite removes them like any other stream.",
            },
            {
                "id": "dry_run_mode",
                "label": "🧪 Dry Run Mode",
                "type": "boolean",
                "default": False,
                "help_text": "When enabled, preview actions without making database changes. Exports CSV report only. When disabled, actually perform stream matching, sorting, and assignment. Applies to both manual actions and scheduled runs.",
            },
            {
                "id": "auto_match_on_m3u_refresh",
                "label": "⚡ Auto-match after M3U refresh",
                "type": "boolean",
                "default": PluginConfig.DEFAULT_AUTO_MATCH_ON_M3U_REFRESH,
                "help_text": "When enabled, automatically run Match & Assign after each M3U refresh that completes successfully. A refresh that ends in an error does not trigger it. Requires a Profile to be selected. Concurrent per-account refreshes are coalesced into a single match.",
            },
            {
                "id": "match_sensitivity",
                "label": "Match Sensitivity",
                "type": "select",
                "default": "normal",
                "options": [
                    {"value": "relaxed", "label": "Relaxed (70) - more matches, more false positives"},
                    {"value": "normal", "label": "Normal (80) - balanced"},
                    {"value": "strict", "label": "Strict (90) - fewer matches, high confidence"},
                    {"value": "exact", "label": "Exact (95) - near-exact matches only"},
                ],
                "help_text": "Controls how closely stream names must match channel names.",
            },
            {
                "id": "_section_scope",
                "label": "📌 Scope: What Gets Processed",
                "type": "info",
                "description": "Which channels a run touches, and which streams it is allowed to consider. The Channel Database is part of the scope rather than a tuning option: it decides which country list loads, and that list is the primary signal for a channel's country, so leaving it on the wrong country makes Restrict Matching To Same Country drop the streams you wanted. M3U Sources is ordered, and that order sets source priority; the channel and stream group lists can each act as an include list or an exclude list.",
            },
            {
                "id": "profile_name",
                "label": "Channel Profile",
                "type": "select",
                "default": "",
                "options": profile_options,
                "help_text": "Channel profile to process. Channels enabled in this profile will be matched.",
            },
            {
                "id": "selected_groups",
                "label": "📁 Channel Groups (comma-separated)",
                "type": "string",
                "default": PluginConfig.DEFAULT_SELECTED_GROUPS,
                "placeholder": "Sports, News, Entertainment",
                "help_text": "The channel groups this plugin should act on. Leave empty for all groups. How the list is read depends on the Channel Groups Mode setting directly below.",
            },
            {
                "id": "group_filter_mode",
                "label": "🔀 Channel Groups Mode",
                "type": "select",
                "default": PluginConfig.DEFAULT_GROUP_FILTER_MODE,
                "options": [
                    {"value": "include", "label": "Process only the groups listed above"},
                    {"value": "exclude", "label": "Process all groups except those listed above"},
                ],
                "help_text": "Decides whether the Channel Groups list names the groups to process or the groups to skip. Use the second option when another tool owns a group and this plugin should leave it alone, for example a static group holding event channels created elsewhere. The second option also means a channel group you create later is processed automatically, whereas listing groups to process means a new group is skipped until you add it. Leaving the Channel Groups box empty processes every group either way. A group name that does not exist is reported as an error by Validate Settings in both modes, because a typo in the second mode would process the group you meant to skip.",
            },
            {
                "id": "selected_stream_groups",
                "label": "📺 Stream Groups (comma-separated)",
                "type": "string",
                "default": PluginConfig.DEFAULT_SELECTED_STREAM_GROUPS,
                "placeholder": "TVE, Cable, Satellite",
                "help_text": "The stream groups to draw candidate streams from when matching. Leave empty for all stream groups. Multiple groups can be specified separated by commas. How the list is read depends on the Stream Groups Mode setting directly below.",
            },
            {
                "id": "stream_group_filter_mode",
                "label": "🔀 Stream Groups Mode",
                "type": "select",
                "default": PluginConfig.DEFAULT_STREAM_GROUP_FILTER_MODE,
                "options": [
                    {"value": "include", "label": "Use only the stream groups listed above"},
                    {"value": "exclude", "label": "Use all stream groups except those listed above"},
                ],
                "help_text": "Decides whether the Stream Groups list names the stream groups to draw from or the stream groups to skip. This is resolved separately from the Channel Groups Mode setting, so excluding a channel group does not also invert the stream group list. Leaving the Stream Groups box empty uses every stream group either way.",
            },
            {
                "id": "selected_m3us",
                "label": "📡 M3U Sources (comma-separated, prioritized)",
                "type": "string",
                "default": PluginConfig.DEFAULT_SELECTED_M3US,
                "placeholder": "IPTV Provider 1, Local M3U, Sports",
                "help_text": "Specific M3U sources to use when matching, or leave empty for all M3U sources. Multiple M3U sources can be specified separated by commas. Order matters: streams from earlier M3U sources are prioritized over later ones when sorting by quality. Without a * entry, Match and Assign uses only the sources listed. Add * to stand for every other source, so nothing is left out: \"Free Provider, *\" puts Free Provider first and every other source after it, including sources added later.",
            },
            {
                "id": "_section_name_preprocessing",
                "label": "📝 Name Pre-processing",
                "type": "info",
                "description": "Rewrite rules applied to names before matching. Aliases map a channel name to the names a provider actually uses. Regex rules rewrite incoming stream names for matching only: the rewritten name is never saved, it is recomputed on every run, and country detection, zone detection and the duplicate check all still read the original name, so a rule that strips a country prefix does not blind those.",
            },
            {
                "id": "custom_aliases",
                "label": "🔤 Custom Aliases (JSON)",
                "type": "text",
                "default": PluginConfig.DEFAULT_CUSTOM_ALIASES,
                "placeholder": '{"Channel A": ["Stream Name", "Alt Name"], "Channel B": ["Stream Name"]}',
                "help_text": 'One JSON object mapping each channel name to extra stream-name aliases (a bare string is accepted as a single alias). Put every channel in the same object, for example {"Rai 1": ["RAI 1 Full HD"], "Rai 2": ["Rai due"]}, not a list of separate objects. Streams whose name exactly matches an alias are force-matched to that channel. Validate Settings reports entries that cannot be used. Leave blank to use built-in aliases only.',
            },
            {
                "id": "stream_name_regex_rules",
                "label": "🧹 Stream Name Regex Rules (JSON)",
                "type": "text",
                "default": PluginConfig.DEFAULT_STREAM_NAME_REGEX_RULES,
                "placeholder": '[["\\\\s*▎\\\\s*", " "], ["\\\\bVIP\\\\b", ""]]',
                "help_text": "JSON list of [find, replace] regex pairs applied in order "
                             "to stream names before matching. Python regex syntax; use "
                             "(?i) for case-insensitive. Affects MATCHING only: stream "
                             "names in Dispatcharr are never modified, and quality "
                             "sorting, zone routing, country restriction and duplicate "
                             "detection still read the original name. Use the Test Regex "
                             "Rules action to preview the effect.",
            },
            {
                "id": "_section_notifications",
                "label": "📧 Notifications",
                "type": "info",
                "description": "Sending run reports out through Newsflasharr. The report is built from raw stream names rather than from a CSV export, because an export labels every stream with its M3U account name and that name is the provider hostname. One attachment is sent per notification, so choosing both formats sends two emails. Note that the report is produced by Match and Assign only, so a schedule that runs Sort alone sends nothing.",
            },
            {
                "id": "notify_enabled",
                "label": "Send notifications to Newsflasharr",
                "type": "boolean",
                "default": PluginConfig.DEFAULT_NOTIFY_ENABLED,
                "help_text": "Requires the Newsflasharr plugin. What routes where is "
                             "configured in Newsflasharr's routing rules, keyed on this "
                             "plugin's name. Stream-Mapparr does not require Newsflasharr "
                             "to be installed: with it absent or disabled, nothing is sent "
                             "and nothing fails.",
            },
            {
                "id": "notify_report_on",
                "label": "📧 Email A Report After",
                "type": "select",
                "default": PluginConfig.DEFAULT_NOTIFY_REPORT_ON,
                "options": [
                    {"value": "never", "label": "Never, do not email reports"},
                    {"value": "scheduled", "label": "Scheduled runs only"},
                    {"value": "every_run", "label": "Every run that produces a report"},
                ],
                "help_text": "Which runs send the report by email. The report files are "
                             "built specifically for sending: they never contain your M3U "
                             "source names, stream URLs or server addresses, which the CSV "
                             "exports in /data/exports do contain. This setting does "
                             "nothing unless Send notifications to Newsflasharr is on above.",
            },
            {
                "id": "notify_report_format",
                "label": "📎 Email Report Format",
                "type": "select",
                "default": PluginConfig.DEFAULT_NOTIFY_REPORT_FORMAT,
                "options": [
                    {"value": "html", "label": "HTML page"},
                    {"value": "csv", "label": "CSV"},
                    {"value": "both", "label": "Write both, email the HTML page"},
                ],
                "help_text": "Which report file gets emailed. One email is sent per run "
                             "and it carries one attachment, because a notification can "
                             "carry only one. The HTML page holds everything the CSV does "
                             "and reads on a phone, so it is the one that travels unless "
                             "you pick CSV. Both files are always written to the shared reports "
                             "folder /data/plugins/_shared/newsflasharr/stream-mapparr/, and the email names the one it "
                             "did not attach so you know it is there.",
            },
            {
                "id": "_section_epg_matching",
                "label": "📡 EPG-Aware Placeholder Matching",
                "type": "info",
                "description": (
                    "Some providers give PPV/event slots generic placeholder names "
                    "(e.g. 'PPV EVENT 04') on both the channel and the raw stream, while "
                    "the real event title only ever appears in EPG programme data. When "
                    "enabled, a channel or stream whose name matches one of the patterns "
                    "below is matched using its CURRENTLY AIRING EPG programme title "
                    "instead of its literal name, so a channel you have named for a "
                    "specific event (e.g. 'AEW Redemption') can match a generically-named "
                    "incoming stream once that event is the one airing on it. "
                    "Matching only: Channel.name and Stream.name are never modified."
                ),
            },
            {
                "id": "epg_placeholder_matching_enabled",
                "label": "📡 Enable EPG-Based Placeholder Matching",
                "type": "boolean",
                "default": PluginConfig.DEFAULT_EPG_PLACEHOLDER_MATCHING_ENABLED,
                "help_text": "Master toggle for EPG-aware placeholder matching. Off by default.",
            },
            {
                "id": "epg_placeholder_name_patterns",
                "label": "🏷️ Placeholder Name Patterns (one regex per line)",
                "type": "text",
                "default": PluginConfig.DEFAULT_EPG_PLACEHOLDER_NAME_PATTERNS,
                "placeholder": "^PPV EVENT \\d+$",
                "help_text": "A channel or stream name is only ever treated as a generic "
                             "placeholder (eligible for EPG substitution) if it matches one "
                             "of these regexes. Anything else (e.g. 'Dodgers', 'AEW "
                             "Redemption') is matched exactly as it is today, no behavior "
                             "change. One Python regex per line.",
            },
            {
                "id": "epg_title_cleanup_rules",
                "label": "🧽 EPG Title Cleanup Rules (JSON)",
                "type": "text",
                "default": PluginConfig.DEFAULT_EPG_TITLE_CLEANUP_RULES,
                "placeholder": '[["^Next Event:\\\\s*", ""], ["\\\\s+at \\\\d{1,2}:\\\\d{2}\\\\s*[AP]M on \\\\w+ \\\\d{1,2}$", ""]]',
                "help_text": "Same [find, replace] JSON format as Stream Name Regex Rules "
                             "above, applied to the raw EPG programme title before it's used "
                             "for matching (e.g. strips a 'Next Event: X at 6:00AM on Jul 26' "
                             "wrapper down to just 'X').",
            },
            {
                "id": "epg_skip_titles",
                "label": "⏭️ Skip Titles (comma-separated)",
                "type": "string",
                "default": PluginConfig.DEFAULT_EPG_SKIP_TITLES,
                "placeholder": "Signing Off",
                "help_text": "If the cleaned current EPG title matches one of these "
                             "(case-insensitive), the channel/stream is left on its literal "
                             "placeholder name for this pass, there's no useful event "
                             "signal available (e.g. the slot is idle).",
            },
            {
                "id": "epg_channel_schedule_cleanup_rules",
                "label": "🗓️ Channel Schedule Suffix Cleanup Rules (JSON)",
                "type": "text",
                "default": PluginConfig.DEFAULT_EPG_CHANNEL_SCHEDULE_CLEANUP_RULES,
                "placeholder": '[["(?i)\\\\s*\\\\|\\\\s*\\\\w+\\\\s*@\\\\s*\\\\d{1,2}(?::\\\\d{2})?\\\\s*[AP]?M?\\\\s*$", ""]]',
                "help_text": "Same [find, replace] JSON format as the other regex rules above, "
                             "applied to the CHANNEL name (not the stream) whenever EPG-based "
                             "placeholder matching is enabled, before it's compared against a "
                             "resolved EPG title. Without provider-assigned channel numbers, a "
                             "natural convention is to name event channels with an inline "
                             "schedule, e.g. 'WWE Monday Night Raw | Monday @ 5', the default "
                             "rule strips that trailing '| Weekday @ Time' annotation so the "
                             "channel compares as 'WWE Monday Night Raw' against the real EPG "
                             "title instead of losing the match to score dilution from the "
                             "schedule text. Adjust or clear if your naming convention differs.",
            },
            {
                "id": "epg_watch_source_streams",
                "label": "📡 EPG Event Watch, Source Streams (comma-separated exact names)",
                "type": "string",
                "default": PluginConfig.DEFAULT_EPG_WATCH_SOURCE_STREAMS,
                "placeholder": "ESPN, ESPN 2, ESPN News",
                "help_text": "Some events (e.g. a WWE PPV with ESPN pre-show coverage) never get "
                             "their own dedicated placeholder stream, they only ever appear as "
                             "time-boxed programming on a real, permanently-named channel like "
                             "'ESPN'. List those channels' exact stream names here (case-"
                             "insensitive, comma-separated) to make them eligible as an EXTRA "
                             "alternate stream for any channel whose full cleaned name is "
                             "contained in that stream's current EPG programme title (e.g. "
                             "channel 'WWE SummerSlam' matches while ESPN's guide currently reads "
                             "'WWE SummerSlam Special'). A watched stream's own identity is never "
                             "touched, it keeps matching its own literally-named channel exactly "
                             "as before; this only adds it as a candidate elsewhere, only while "
                             "its current programme title actually contains the target channel's "
                             "name. Empty disables this (default). Requires EPG-based placeholder "
                             "matching to be enabled above.",
            },
            {
                "id": "_section_stream_selection",
                "label": "🔀 Stream Selection and Ordering",
                "type": "info",
                "description": "Which streams a channel is given and the order they are placed in. These settings decide the failover order, so the first entry is the one that plays. Quality, audio layout and codec preferences are applied within a channel, while Restrict Matching To Same Country and the tag settings decide which streams are eligible at all. Rate Limiting paces the database writes rather than the matching itself.",
            },
            {
                "id": "prioritize_quality",
                "label": "⭐ Prioritize Quality Before Source",
                "type": "boolean",
                "default": PluginConfig.DEFAULT_PRIORITIZE_QUALITY,
                "help_text": "When enabled, alternate streams will be sorted by quality first and then by M3U source priority. When disabled, M3U source priority is applied before quality.",
            },
            {
                "id": "rank_dead_streams_last",
                "label": "🩺 Rank Dead Streams Last",
                "type": "boolean",
                "default": PluginConfig.DEFAULT_RANK_DEAD_STREAMS_LAST,
                "help_text": "When enabled, streams IPTV Checker found dead, black or frozen are placed after every other stream of the channel, even when the working one is from another country. Nothing is removed, and a stream that was never tested is not treated as dead. A stream that recovers moves back up after IPTV Checker tests it again. Requires IPTV Checker.",
            },
            {
                "id": "prefer_catchup_streams",
                "label": "⏪ Prefer Catch-up Streams",
                "type": "boolean",
                "default": PluginConfig.DEFAULT_PREFER_CATCHUP_STREAMS,
                "help_text": "When enabled, streams with catch-up are placed ahead of quality and M3U source priority. The first stream is also the one that plays live, so a lower quality stream with catch-up can become the live picture. The same-country and East/West rules still come first, and a dead stream gets no preference, nor does a placeholder stream when Demote Placeholder Streams is on. Dispatcharr's archive playback finds a catch-up stream anywhere in the channel's list, so this is only needed when you want it first.",
            },
            {
                "id": "allow_same_name_streams",
                "label": "🧬 Keep Same-Named Streams From One Source",
                "type": "boolean",
                "default": PluginConfig.DEFAULT_ALLOW_SAME_NAME_STREAMS,
                "help_text": "When disabled (default), streams sharing a name within the same M3U source are treated as duplicates and only the first is assigned. Enable this if your provider publishes several genuinely different feeds under one identical name (for example four 'DAZN F1' streams) - they will then all be assigned as failover alternates. Streams sharing a name across DIFFERENT sources are always kept either way, and true duplicates (same name, source and URL) are always collapsed.",
            },
            {
                "id": "restrict_matching_to_country",
                "label": "🌎 Restrict Matching To Same Country",
                "type": "boolean",
                "default": PluginConfig.DEFAULT_RESTRICT_MATCHING_TO_COUNTRY,
                "help_text": "When enabled, channels only match streams detected as the same country. Detection checks the channel database entry first, then the group name, then the channel name (bare, '|'-delimited or multi-token country markers all count). Streams with no recognizable country marker are not dropped; they are kept as lower-priority alternates behind same-country matches. Same-named channels for different countries (for example a CANADA and a UK channel both named CNN) are matched separately instead of being merged. OTA broadcast channels (matched by FCC callsign) are exempt from this filter. When disabled, legacy cross-country matching behavior is used. Works best with a single Channel Database selected: choosing 'All' means a channel name that appears in several databases with disagreeing countries (for example CNN, TNT or USA Network) is treated as ambiguous, and the filter is skipped for that channel rather than guessing.",
            },
            {
                "id": "stream_prefix_countries",
                # Deliberately a single-line input, so the label says comma
                # separated. Dispatcharr renders "string" as a one-line TextInput
                # and only "text" as a Textarea, so a label promising one entry
                # per line would describe something the box cannot accept. The
                # parser takes either separator; the label has to match the
                # control the operator is actually given.
                "label": "🏷️ Stream Prefix Countries (comma-separated)",
                "type": "string",
                "default": PluginConfig.DEFAULT_STREAM_PREFIX_COUNTRIES,
                "placeholder": "NOW=UK, GO=US",
                "help_text": "Tell the country filter what a provider prefix means, as "
                             "PREFIX=COUNTRY entries separated by commas, for example "
                             "NOW=UK, GO=US. Use this when a "
                             "prefix names a platform rather than a country, so the plugin "
                             "cannot know it: NOW is Sky's service in the United Kingdom "
                             "and also in Italy, which is why no default can be right for "
                             "everyone. A prefix listed here is only consulted when nothing "
                             "else identified the stream, so it fills a gap and never "
                             "overrules a country the provider stated. It matches only at "
                             "the start of a name, as NOW: or (NOW), never the word inside "
                             "a title. An entry naming a country this plugin does not know "
                             "is ignored. Leave empty to change nothing.",
            },
            {
                "id": "ignore_tags",
                "label": "🏷️ Ignore Tags (comma-separated)",
                "type": "string",
                "default": PluginConfig.DEFAULT_IGNORE_TAGS,
                "placeholder": "4K, [4K], \" East\", \"[Dead]\"",
                "help_text": "Tags to ignore when matching streams. Use quotes to preserve spaces/special chars (e.g., \" East\" for tags with leading space).",
            },
            {
                "id": "tag_handling",
                "label": "Tag Handling",
                "type": "select",
                "default": "strip_all",
                "options": [
                    {"value": "strip_all", "label": "Strip All Tags - best for most setups"},
                    {"value": "keep_regional", "label": "Keep Regional Tags - preserve East/West/Pacific"},
                    {"value": "keep_all", "label": "Keep All Tags - strict, exact matching only"},
                ],
                "help_text": "Controls which tags are removed during name matching. 'Strip All' removes quality, regional, geographic, and misc tags for best matching.",
            },
            {
                "id": "audio_channels_priority",
                "label": "🔊 Audio Channels Priority",
                "type": "string",
                "default": "",
                "placeholder": "7.1, 5.1, stereo, mono",
                "help_text": "Comma-separated audio channel layouts, most preferred first (e.g. '7.1, 5.1, stereo, mono'). Case-insensitive substring match. Anything not listed (or missing audio info) sorts last. Leave blank to disable.",
            },
            {
                "id": "audio_codec_priority",
                "label": "🎚️ Audio Codec Priority",
                "type": "string",
                "default": "",
                "placeholder": "eac3, ac3, aac, mp2",
                "help_text": "Comma-separated audio codecs, most preferred first (e.g. 'eac3, ac3, aac, mp2'). Case-insensitive substring match. Anything not listed (or missing audio info) sorts last. Leave blank to disable. Channel layout is ranked before codec.",
            },
            {
                "id": "bitrate_sort_step_kbps",
                "label": "📶 Bitrate Sort Step (kbps)",
                "type": "number",
                "default": PluginConfig.DEFAULT_BITRATE_SORT_STEP_KBPS,
                "help_text": "When two streams match on resolution, frame rate and audio, the one with the higher video bitrate measured by IPTV Checker or Dispatcharr is placed first. Bitrates are rounded down to this step before they are compared, so streams within the same step keep their current order and small changes between checks do not reorder them. A stream with no measured bitrate is placed after one that has a bitrate. Set 0 to turn this off.",
            },
            {
                "id": "bitrate_sort_tolerance_pct",
                "label": "📶 Bitrate Sort Tolerance (%)",
                "type": "number",
                "default": PluginConfig.DEFAULT_BITRATE_SORT_TOLERANCE_PCT,
                "help_text": "Two streams in different bitrate steps change places only when the higher bitrate is more than this percentage above the lower one. Otherwise they keep their current order. A stream's measured bitrate varies from one IPTV Checker scan to the next, and without this a small change across a step boundary reorders the channel on every scan. Set 0 to compare the steps only.",
            },
            {
                "id": "visible_channel_limit",
                "label": "👁️ Visible Channel Limit",
                "type": "number",
                "default": PluginConfig.DEFAULT_VISIBLE_CHANNEL_LIMIT,
                "help_text": "Number of channels that will be visible and have streams added. Channels are prioritized by quality tags, then by channel number.",
            },
            {
                "id": "rate_limiting",
                "label": "⏳ Rate Limiting",
                "type": "select",
                "options": [
                    {"label": "None (Disabled)", "value": "none"},
                    {"label": "Low (Fast)", "value": "low"},
                    {"label": "Medium (Standard)", "value": "medium"},
                    {"label": "High (Slow)", "value": "high"},
                ],
                "default": PluginConfig.DEFAULT_RATE_LIMITING,
                "help_text": "Controls delay between operations. None=No delays, Low=Fast, Medium=Standard, High=Slow/Safe.",
            },
            {
                "id": "_section_iptv_checker",
                "label": "🔌 IPTV Checker Integration",
                "type": "info",
                "description": "Working alongside the IPTV Checker plugin, which marks streams it finds dead. A scheduled run can wait for a check that is already in progress so it does not assign streams the checker is about to condemn. The wait has a cap, and when the cap expires the run proceeds anyway and says so in the log. A scheduled run claims its time slot before the wait begins, so a wait that times out still uses up that slot for the day.",
            },
            {
                "id": "filter_dead_streams",
                "label": "🚫 Filter Dead Streams",
                "type": "boolean",
                "default": PluginConfig.DEFAULT_FILTER_DEAD_STREAMS,
                "help_text": "Skip streams with 0x0 resolution (dead streams detected by IPTV Checker). Requires IPTV Checker to have run first and updated stream metadata.",
            },
            {
                "id": "wait_for_iptv_checker",
                "label": "⏳ Wait for IPTV Checker Completion",
                "type": "boolean",
                "default": PluginConfig.DEFAULT_WAIT_FOR_IPTV_CHECKER,
                "help_text": "When running on schedule, wait for IPTV Checker to complete before starting stream assignment. Ensures dead streams are filtered out. Only applies to scheduled runs, not manual runs.",
            },
            {
                "id": "iptv_checker_max_wait_hours",
                "label": "⏲️ IPTV Checker Max Wait (hours)",
                "type": "number",
                "default": PluginConfig.DEFAULT_IPTV_CHECKER_MAX_WAIT_HOURS,
                "help_text": "Maximum hours to wait for IPTV Checker to complete. If IPTV Checker is still running after this time, Stream-Mapparr will proceed anyway. Default: 6 hours.",
            },
            {
                "id": "run_after_iptv_checker_scan",
                "label": "\U0001f501 Run After IPTV Checker Scan",
                "type": "boolean",
                "default": PluginConfig.DEFAULT_RUN_AFTER_IPTV_CHECKER_SCAN,
                "help_text": "When IPTV Checker finishes a scheduled scan, run the same steps the schedule below runs (Fill Mirror Backups, Sort Alternate Streams and Match and Assign, whichever are ticked). IPTV Checker must have its 'Trigger Stream-Mapparr' setting on. A run already in progress is left alone and the next scan tries again.",
            },
            {
                "id": "_section_scheduling",
                "label": "⏰ Scheduling",
                "type": "info",
                "description": "When the plugin runs on its own, and which steps a scheduled run performs. Sort Streams and Match and Assign Streams are independent toggles, so a schedule that only reorders a channel's existing streams is a valid schedule. Times use Dispatcharr's configured Time Zone from General Settings, not this machine's clock. A schedule saved here is picked up by every worker process within five minutes, so a change does not need a container restart.",
            },
            {
                "id": "scheduled_times",
                "label": "⏰ Scheduled Run Times (24-hour format)",
                "type": "string",
                "default": PluginConfig.DEFAULT_SCHEDULED_TIMES,
                "placeholder": "0600,1300,1800",
                "help_text": "Comma-separated times to run automatically each day (24-hour format). Example: 0600,1300,1800 runs at 6 AM, 1 PM, and 6 PM daily. Times are interpreted in Dispatcharr's configured Time Zone (General Settings). Leave blank to disable scheduling.",
            },
            {
                "id": "scheduled_sort_streams",
                "label": "🔄 Schedule: Sort Streams",
                "type": "boolean",
                "default": False,
                "help_text": "When enabled, scheduled runs will sort existing alternate streams by quality (4K -> UHD -> FHD -> HD -> SD). Only affects channels that already have multiple streams assigned.",
            },
            {
                "id": "scheduled_match_streams",
                "label": "✅ Schedule: Match & Assign Streams",
                "type": "boolean",
                "default": True,
                "help_text": "When enabled, scheduled runs will match and assign new streams to channels using fuzzy matching. This is the main stream assignment feature.",
            },
            {
                "id": "scheduled_fill_mirror_backups",
                "label": "🪞 Schedule: Fill Mirror Backups",
                "type": "boolean",
                "default": False,
                "help_text": "When enabled, scheduled runs add each channel's mirror stream from every other active M3U account in the same server group whose provider host the channel has no stream from yet, matched by provider stream id. Runs before Sort Streams, so the added mirrors are sorted in the same run. Adds only, never removes.",
            },
            {
                "id": "enable_scheduled_csv_export",
                "label": "📄 Enable CSV Export",
                "type": "boolean",
                "default": PluginConfig.DEFAULT_ENABLE_CSV_EXPORT,
                "help_text": "If enabled, a CSV file will be created when streams are matched, sorted, or assigned (both manual and scheduled runs). Always creates CSV in dry run mode regardless of this setting.",
            },
            {
                "id": "csv_export_retention_days",
                "label": "🗓 Delete CSV Exports Older Than (Days)",
                "type": "number",
                "default": PluginConfig.DEFAULT_CSV_EXPORT_RETENTION_DAYS,
                "help_text": "After each report is written, delete this plugin's older reports from /data/exports. Zero, the default, keeps everything and is what you have until you change it. Only files this plugin wrote are ever considered: that directory is shared with several other plugins and their reports are never touched. The newest report always survives, and so does the one just written, so a small number here cannot empty the directory. Age is taken from the file's modification time. This applies to manual runs as well as scheduled ones; the Clear CSV Exports button still clears everything regardless of this setting.",
            },
            {
                "id": "_section_throughput",
                "label": "📈 Throughput Probe and Placeholder Demotion",
                "type": "info",
                "description": "Measuring streams to inform the ordering above. Probing opens a real connection to the provider and therefore consumes one of your connection slots, which is why the rate is capped and results are cached. Placeholder demotion is separate and needs no probe: it ranks last any stream that claims a high resolution while carrying too little video to be one, which a speed measurement cannot detect because a still image arrives faster than realtime.",
            },
            {
                "id": "enable_throughput_sorting",
                "label": "🚀 Enable Throughput-Based Sorting",
                "type": "boolean",
                "default": PluginConfig.DEFAULT_ENABLE_THROUGHPUT_SORTING,
                "help_text": "When enabled, alternate streams are sorted by a measured-throughput tier (healthy/marginal/unknown/insufficient) before the existing resolution/FPS sort. Probes run via the 'Probe Stream Throughput' action, sorting falls back to resolution/FPS only for streams without a fresh probe.",
            },
            {
                "id": "probe_duration_seconds",
                "label": "⏱️ Probe Duration (seconds)",
                "type": "number",
                "default": PluginConfig.DEFAULT_PROBE_DURATION_SECONDS,
                "help_text": "Length of each throughput probe. Long enough to clear TCP slow-start, short enough to not stall ranking.",
            },
            {
                "id": "probe_cache_ttl_minutes",
                "label": "🗄️ Probe Cache TTL (minutes)",
                "type": "number",
                "default": PluginConfig.DEFAULT_PROBE_CACHE_TTL_MINUTES,
                "help_text": "How long a cached throughput measurement is considered fresh. Older entries are re-probed.",
            },
            {
                "id": "probe_rate_per_minute",
                "label": "📈 Probe Rate (probes / minute)",
                "type": "number",
                "default": PluginConfig.DEFAULT_PROBE_RATE_PER_MINUTE,
                "help_text": "Maximum probes initiated per minute during a single run. Probes are also serialized per M3U account to avoid concurrent-connection limits.",
            },
            {
                "id": "bitrate_safety_margin",
                "label": "📏 Bitrate Safety Margin",
                "type": "string",
                "default": str(PluginConfig.DEFAULT_BITRATE_SAFETY_MARGIN),
                "placeholder": "1.10",
                "help_text": "Multiplier applied to the stream's nominal bitrate. Streams below nominal × this value are tagged 'insufficient' and ranked last.",
            },
            {
                "id": "demote_content_starved",
                "label": "🩻 Demote Placeholder Streams",
                "type": "boolean",
                "default": PluginConfig.DEFAULT_DEMOTE_CONTENT_STARVED,
                "help_text": "Rank a stream last when it claims 720p or higher but carries less video than the floor below. Providers serve looping slates and static cards that report a high resolution while carrying almost no picture, and the Bitrate Safety Margin cannot catch them because it measures download speed rather than picture data. Streams are only moved down the order, never removed, and a stream with no measured bitrate is never affected.",
            },
            {
                "id": "content_bitrate_floor_kbps",
                "label": "🩻 Placeholder Bitrate Floor (kbps)",
                "type": "number",
                "default": PluginConfig.DEFAULT_CONTENT_BITRATE_FLOOR_KBPS,
                "help_text": "A stream claiming 720p or higher while carrying less than this many kbps of video is treated as a placeholder and ranked last. The default of 300 is deliberately generous so an efficient encode is not demoted, and standard definition streams are never checked at all. Raise it only if genuine placeholder streams are getting through.",
            },
        ]

        try:
            databases = self._get_channel_databases()
            if databases:
                db_options = [{"value": "_none", "label": "None - no channel database"}]
                for db_info in databases:
                    db_options.append({"value": db_info['id'], "label": db_info['label']})
                if len(databases) > 1:
                    db_options.append({"value": "_all", "label": "All databases"})
                # Default to US if available, else first database
                default_db = "US" if any(d['id'] == 'US' for d in databases) else databases[0]['id']
                database_field = {
                    "id": "channel_database",
                    "label": "Channel Database",
                    "type": "select",
                    "default": default_db,
                    "options": db_options,
                    "help_text": "Which country's channel list to load for name and callsign "
                                 "matching. This also decides a channel's country, which is the "
                                 "signal Restrict Matching To Same Country filters on, so a "
                                 "database that does not cover the channels you are processing "
                                 "makes that filter drop the streams you wanted to keep.",
                }
            else:
                database_field = {
                    "id": "no_databases_found",
                    "type": "info",
                    "label": "No channel databases found. Place XX_channels.json files in the plugin directory.",
                }
        except Exception as e:
            LOGGER.error(f"[Stream-Mapparr] Error loading channel databases for settings: {_exc_label(e)}")
            database_field = {
                "id": "database_error",
                "type": "info",
                "label": f"Error loading channel databases: {_exc_label(e)}",
            }

        # The channel database defines matching SCOPE rather than tuning it: it decides
        # which country's channel list loads, and that list is the primary signal for a
        # channel's country. Appended last it sat below the throughput probe settings,
        # where an operator processing a UK group never saw that it was still on the US
        # default, and the country filter then dropped their UK streams as foreign.
        # Anchored on profile_name rather than a fixed index so that reordering the list
        # above cannot silently move this somewhere meaningless.
        anchor = next((i for i, f in enumerate(static_fields)
                       if f.get("id") == "profile_name"), len(static_fields))
        static_fields.insert(anchor, database_field)

        return static_fields

    def get_fields(self, context=None):
        """The settings form for Dispatcharr 0.34 and later.

        Dispatcharr 0.34 calls this at discovery and on a reload instead of
        reading ``fields``; 0.33 and earlier never call it and keep the flat
        form, which holds no field type they do not know. The 0.34 form groups
        the settings into collapsible sections and draws nine text settings and
        the Channel Database select as
        pick lists and tables under new ids (``sm_fields``). The loader does not
        catch an exception raised here, so any failure falls back to the flat
        form rather than breaking discovery of the plugin.
        """
        flat = self.fields
        try:
            settings = (context or {}).get("settings") or {}
            return sm_fields.build_form(
                flat, settings, self._pick_list_names(),
                sorted(country_detect.KNOWN_COUNTRY_CODES), LOGGER)
        except Exception as exc:
            LOGGER.warning(f"[Stream-Mapparr] Sectioned settings form failed, using the flat form: {_exc_label(exc)}")
            return flat

    def _pick_list_names_changed(self, logger, path=None):
        """True when the pick-list names differ from the ones last recorded.

        Dispatcharr 0.34 calls get_fields only when the plugin loads and serves
        that stored form until the next reload, so an M3U source added later is
        missing from the M3U Sources list until the operator reloads the plugin
        (reported 2026-11-22). The names are recorded in PICK_LIST_NAMES_FILE
        each time they change, so every change is reported exactly once, which
        is what decides whether a reload is requested. The first call only
        records. Any empty list skips the check, because _pick_list_names
        returns an empty list on a database error and that must not be read as
        a change. Never raises; on any error the answer is False.
        """
        path = path or PluginConfig.PICK_LIST_NAMES_FILE
        try:
            current = {k: sorted(set(v)) for k, v in self._pick_list_names().items()}
            if not current or any(not v for v in current.values()):
                return False
            previous = self._read_json_file(path)
            if previous == current:
                return False
            self._write_json_atomic(path, current)
            if not isinstance(previous, dict):
                return False
            changed = sorted(k for k in current if current.get(k) != previous.get(k))
            logger.info(f"[Stream-Mapparr] Settings pick lists changed ({', '.join(changed)}); requesting a plugin reload")
            return True
        except Exception as exc:
            logger.warning(f"[Stream-Mapparr] Could not compare the settings pick-list names: {_exc_label(exc)}")
            return False

    def _with_pick_list_reload(self, result, logger):
        """Add Dispatcharr's plugin-reload request to an on_m3u_refresh result
        when the pick-list names changed, so a new M3U source or stream group
        appears in the settings form without a manual reload.

        Dispatcharr 0.34's run_plugin_action_task reloads the plugin when a
        result carries {"_dispatcharr": {"refresh": "plugin"}}; the reload
        touches the shared reload token, and each web worker reloads on its
        next plugin list request (read in apps/plugins/tasks.py and loader.py,
        2026-11-22). A reload re-imports every plugin in those workers, the same
        as the Plugins page refresh, so it is requested only on a change, not
        on every refresh. Only on a host that draws the 0.34 form. An error
        result is left alone and the names are not recorded, because the task
        raises on an error result before it reads the reload request, so the
        next refresh must still see the change.
        """
        try:
            if isinstance(result, dict) and result.get("status") == "error":
                return result
            if not self._host_draws_034_form() or not self._pick_list_names_changed(logger):
                return result
            out = dict(result) if isinstance(result, dict) else {
                "status": "success",
                "message": "Reloading Stream-Mapparr so its settings lists show the new names.",
            }
            out["_dispatcharr"] = {"refresh": "plugin"}
            return out
        except Exception as exc:
            logger.warning(f"[Stream-Mapparr] Could not request a plugin reload: {_exc_label(exc)}")
            return result

    @staticmethod
    def _pick_list_names():
        """Names for the settings pick lists, keyed by pick-list id. Read once
        when the plugin loads. Never raises: on a database error a list is empty
        and the saved values still show, because they are always options."""
        def m3u_names():
            from apps.m3u.models import M3UAccount
            return M3UAccount.objects.values_list("name", flat=True)

        names = {}
        queries = {
            # Groups that hold at least one channel, and at least one stream:
            # Dispatcharr keeps both kinds in ChannelGroup. order_by() clears the
            # model's default ordering, which DISTINCT would otherwise include:
            # measured 2026-11-19, the stream query returned 22,836 rows for 69
            # group names without it.
            "channel_group_list": lambda: Channel.objects.exclude(channel_group__isnull=True)
                .order_by().values_list("channel_group__name", flat=True).distinct(),
            "stream_group_list": lambda: Stream.objects.exclude(channel_group__isnull=True)
                .order_by().values_list("channel_group__name", flat=True).distinct(),
            "m3u_source_list": m3u_names,
        }
        for new_id, query in queries.items():
            try:
                names[new_id] = [str(n) for n in query() if n]
            except Exception as exc:
                LOGGER.warning(f"[Stream-Mapparr] Could not read names for the {new_id} settings list: {_exc_label(exc)}")
                names[new_id] = []
        return names

    actions = [
        {
            "id": "validate_settings",
            "label": "✅ Validate Settings",
            "description": "Validate all plugin settings (profiles, groups, API connection, etc.)",
            "button_variant": "outline",
            "button_color": "blue",
            "button_label": "✅ Validate",
        },
        {
            "id": "preview_changes",
            "async": True,
            "label": "👁️ Preview Changes (Dry Run)",
            "button_variant": "outline",
            "button_label": "👁️ Preview",
            "description": "Dry run: show which channels would be updated and write a CSV report. Makes no changes.",
            "button_color": "blue",
        },
        {
            "id": "add_streams_to_channels",
            "async": True,
            "label": "✅ Match & Assign Streams",
            "description": "Match and assign streams to channels using fuzzy matching. Respects 'Dry Run Mode' setting - preview only if enabled, actually assigns if disabled. May take several minutes - monitor Docker logs (docker logs -f dispatcharr) for progress and completion.",
            "button_variant": "filled",
            "button_color": "red",
            "button_label": "▶️ Match & Assign",
            "confirm": {
                "required": True,
                "title": "Match & Assign Streams?",
                "message": "This will match and assign (or preview if dry run enabled) streams to channels. Continue?"
            }
        },
        {
            "id": "probe_throughput",
            "async": True,
            "label": "🚀 Probe Stream Throughput",
            "description": "Measure sustained throughput for streams currently assigned to channels in the selected profile. Updates the throughput cache used by alternate-stream sorting. Probes are serialized per M3U account and capped by 'Probe Rate'. Monitor Docker logs for progress.",
            "button_color": "green",
            "button_label": "🚀 Probe Throughput",
            "confirm": {
                "required": True,
                "title": "Probe Stream Throughput?",
                "message": "This will open short HTTP connections to streams currently assigned to channels in the selected profile (one at a time per M3U account). Continue?"
            }
        },
        {
            "id": "sort_streams",
            "async": True,
            "label": "🔄 Sort Alternate Streams",
            "description": "Sort existing alternate streams by quality (4K -> UHD -> FHD -> HD -> SD). Only affects channels with multiple streams already assigned. Respects 'Dry Run Mode' setting. Monitor Docker logs (docker logs -f dispatcharr) for progress.",
            "button_color": "orange",
            "button_label": "🔄 Sort Streams",
            "confirm": {
                "required": True,
                "title": "Sort Alternate Streams?",
                "message": "This will sort (or preview if dry run enabled) existing alternate streams by quality for all channels. Continue?"
            }
        },
        {
            "id": "fill_mirror_backups",
            "async": True,
            "label": "🪞 Fill Mirror Backups",
            "description": "For M3U accounts in a server group that mirror each other, add each channel's matching stream from every other active account whose provider host the channel has no stream from yet, matched by provider stream id. Adds only, never removes. Respects 'Dry Run Mode' setting. Writes a readout of every addition.",
            "button_color": "orange",
            "button_label": "🪞 Fill Mirrors",
            "confirm": {
                "required": True,
                "title": "Fill Mirror Backups?",
                "message": "This will add (or preview if dry run enabled) mirror streams from the other provider hosts in each server group to the channels in the selected profile and groups. No stream is removed. Continue?"
            }
        },
        {
            "id": "match_us_ota_only",
            "async": True,
            "label": "📡 Match US OTA Only",
            "description": "Match ONLY US Over-The-Air broadcast channels by callsign. Uses US_channels.json as authoritative source. Searches streams for uppercase callsigns only (e.g., WKRG, WABC). Respects 'Dry Run Mode' setting. Monitor Docker logs (docker logs -f dispatcharr) for progress.",
            "button_color": "red",
            "button_label": "📡 Match OTA",
            "confirm": {
                "required": True,
                "title": "Match US OTA Only?",
                "message": "This will match and assign (or preview if dry run enabled) streams to US OTA channels using callsign matching only. Channels without valid US callsigns will be skipped. Continue?"
            }
        },
        {
            "id": "manage_channel_visibility",
            "async": True,
            "label": "👁️ Manage Channel Visibility",
            "description": "Disable all channels, then enable only channels with 1 or more streams. Monitor Docker logs (docker logs -f dispatcharr) for progress.",
            "button_color": "red",
            "button_label": "👁️ Manage Visibility",
            "confirm": {
                "required": True,
                "title": "Manage Channel Visibility?",
                "message": "This will disable ALL channels in the profile, then enable only channels with 1 or more streams that are not attached to other channels. Continue?"
            }
        },
        {
            "id": "view_status",
            "label": "📊 View Status",
            "description": "Show the running operation's progress and estimated time, or a summary of the last finished run when nothing is running. Scheduled runs appear here and not in Dispatcharr's Tasks list.",
            "button_variant": "outline",
            "button_color": "blue",
            "button_label": "📊 View Status",
        },
        {
            "id": "email_report_now",
            "label": "📧 Email Report Now",
            "button_label": "📧 Email Now",
            "button_color": "cyan",
            "description": "Build the report now and queue it for email as two "
                           "attachments, an HTML page and a CSV. Requires the "
                           "Newsflasharr plugin installed and enabled, its email "
                           "settings configured, and a routing rule sending this "
                           "plugin to email. This button checks all of that first "
                           "and refuses rather than building a report nobody "
                           "receives. It changes nothing: the run is a dry run. It "
                           "does NOT prove your schedule works, because it runs here "
                           "in the web worker using the settings currently on screen "
                           "while the schedule runs on a background worker using "
                           "stored settings. Validate Settings reports when the "
                           "schedule last actually ran.",
        },
        {
            "id": "update_schedule",
            "label": "💾 Update Schedule",
            "description": "Save settings and update the scheduled run times. Use this after changing any settings.",
            "button_variant": "filled",
            "button_color": "green",
            "button_label": "💾 Save Schedule",
        },
        {
            "id": "cleanup_periodic_tasks",
            "label": "🧹 Cleanup Orphaned Tasks",
            "description": "Remove any orphaned Celery periodic tasks from old plugin versions",
            "button_color": "orange",
            "button_label": "🧹 Cleanup Tasks",
            "confirm": { "required": True, "title": "Cleanup Orphaned Tasks?", "message": "This will remove any old Celery Beat tasks created by previous versions of this plugin. Continue?" }
        },
        {
            "id": "test_regex_rules",
            "label": "🧪 Test Regex Rules",
            "description": "Preview what Stream Name Regex Rules would change (matching only; does not modify anything)",
            "button_variant": "outline",
            "button_color": "blue",
            "button_label": "🧪 Test Rules",
        },
        {
            "id": "check_stream_countries",
            "label": "🌍 Check Stream Country Labels",
            "description": "Compare each stream's group country against its EPG identifier suffix and report where they disagree. Reads two database columns, opens no provider connection, changes nothing.",
            "button_variant": "outline",
            "button_color": "blue",
            "button_label": "🌍 Check Countries",
        },
        {
            "id": "scan_placeholder_names",
            "label": "🔍 Scan for Placeholder Patterns",
            "description": "Group every stream name into a numbered family and report the families no Placeholder Name Pattern covers, with a regex to paste. Reads one database column, changes nothing",
            "button_variant": "outline",
            "button_color": "blue",
            "button_label": "🔍 Scan Placeholders",
        },
        {
            "id": "clear_csv_exports",
            "label": "🗑️ Clear CSV Exports",
            "description": "Delete all CSV export files created by this plugin",
            "button_color": "orange",
            "button_label": "🗑️ Clear Exports",
            "confirm": {
                "required": True,
                "title": "Clear CSV Exports?",
                "message": "This will delete all CSV export files created by this plugin. Continue?"
            }
        },
        {
            "id": "clear_operation_lock",
            "label": "🔓 Clear Operation Lock",
            "description": "Manually clear the operation lock file if it's stuck (e.g., after a container restart). Only use if no operation is actually running.",
            "button_color": "orange",
            "button_label": "🔓 Clear Lock",
            "confirm": {
                "required": True,
                "title": "Clear Operation Lock?",
                "message": "This will clear the operation lock. Only do this if you're certain no operation is currently running. Continue?"
            }
        },
        {
            "id": "report_a_bug",
            "label": "🐛 Report a Bug or Request a Feature",
            "button_label": "🐛 Report a Bug",
            "description": "Write a ready-to-paste bug report to /config/stream-mapparr/ (or the readouts folder in the plugin's data directory when /config cannot be written) with the version, your settings and the latest CSV, and show the issues address.",
            "button_color": "cyan",
        },
        {
            "id": "on_m3u_refresh",
            "label": "Auto-match after M3U refresh",
            "description": "Runs Match & Assign automatically after each successful M3U refresh when 'Auto-match after M3U refresh' is enabled in settings. A refresh that ends in an error does not trigger it.",
            "events": ["m3u_refresh"],
        },
        {
            "id": "on_iptv_checker_scan",
            "label": "Run after IPTV Checker scan",
            "description": "Called by the IPTV Checker plugin when a scheduled scan finishes. Runs the scheduled steps when 'Run After IPTV Checker Scan' is enabled in settings.",
        },
    ]

    # Use config values for quality tag ordering
    CHANNEL_QUALITY_TAG_ORDER = PluginConfig.CHANNEL_QUALITY_TAG_ORDER
    STREAM_QUALITY_ORDER = PluginConfig.STREAM_QUALITY_ORDER

    def __init__(self):
        # -- SINGLETON GUARD --
        # Ensure init logic runs only once even if Dispatcharr instantiates multiple times
        if getattr(self, '_initialized', False):
            return
        self._initialized = True

        # Use config values for file paths
        self.processed_data_file = PluginConfig.PROCESSED_DATA_FILE
        self.settings_file = PluginConfig.SETTINGS_FILE
        self.loaded_channels = []
        self.loaded_streams = []
        self.channel_stream_matches = []
        self.fuzzy_matcher = None
        self._alias_map = None
        self.saved_settings = {}

        LOGGER.info(f"[Stream-Mapparr] {self.name} Plugin v{self.version} initialized")

        # bug-065: Arm the background scheduler on construction. Dispatcharr
        # re-instantiates the Plugin frequently but does NOT reliably invoke
        # on_load in this environment, so bootstrapping the scheduler only from
        # on_load left it permanently un-armed (scheduled runs silently stopped).
        # Mirror the working sibling (event_channel_managarr), which bootstraps
        # from __init__. _start_background_scheduler() stops any prior thread
        # first, so repeated instantiation re-arms rather than stacking threads.
        self._load_settings()

    def on_load(self, context):
        """Called when plugin is loaded"""
        LOGGER.info(f"[Stream-Mapparr] Loading {self.name} v{self.version}")
        self._load_settings()

    def on_unload(self):
        """Called when plugin is unloaded - cleanup schedules"""
        LOGGER.info(f"[Stream-Mapparr] Unloading {self.name}")
        self._stop_background_scheduler()

    def stop(self, context=None):
        """Called by Dispatcharr on disable, delete and reload.

        PluginManager.stop_plugin() calls stop(context), or a "stop" action when
        there is no stop(); it never calls on_unload, so before this the
        scheduler thread survived a disable. On disable and delete this runs
        inside the transaction that holds the plugin row locked, so it only
        signals and joins the thread (at most SCHEDULER_STOP_TIMEOUT seconds)
        and opens no database connection. It reaches only the worker that
        handled the request; the scheduler loop stops itself in the other
        worker when the row says the plugin is disabled (_enabled_in_db).
        """
        LOGGER.info(f"[Stream-Mapparr] Stopping {self.name}")
        self._stop_background_scheduler()

    def _settings_from_db(self):
        """Return the plugin's saved settings from the database row.

        Returns a dict on success, INCLUDING an empty one when the row exists
        with no settings or does not exist at all: that is the database
        answering. Returns None only when it could not be asked, which covers
        running outside Dispatcharr, where the model cannot be imported, and
        being constructed before the database is accepting connections during
        container start. The caller treats those two cases differently, so they
        must not collapse into one value.
        """
        try:
            from apps.plugins.models import PluginConfig as PluginConfigRow
            row = PluginConfigRow.objects.filter(
                key=PluginConfig.PLUGIN_DB_KEY).values_list('settings', flat=True).first()
            if row is None:
                return {}
            # A 0.34 save stores the pick-list and table values under new ids
            # and leaves the old text ids stale, so the row is read through the
            # same write-back run() uses. Without this a schedule picked in the
            # 0.34 form would never reach the scheduler, which reads this row.
            return self._legacy_settings(row) if isinstance(row, dict) else {}
        except Exception:
            return None

    @staticmethod
    def _host_draws_034_form():
        """True when this Dispatcharr calls get_fields and draws its 0.34 form.

        Decided by whether Dispatcharr ships apps.plugins.field_versions, the
        0.34 module that lists the new field types. A process-level answer is
        needed, not a flag set by get_fields, because the scheduler reads the
        database row from Plugin.__init__ before discovery calls get_fields.
        On 0.33 and earlier the answer is False, so a pick-list value left in
        the row by an earlier 0.34 save cannot overwrite a text value the
        operator has since edited in the flat form.
        """
        cached = _FORM_034_STATE.get("supported")
        if cached is None:
            try:
                import importlib.util
                cached = importlib.util.find_spec("apps.plugins.field_versions") is not None
            except Exception:
                cached = False
            _FORM_034_STATE["supported"] = cached
        return cached

    def _legacy_settings(self, settings):
        """``settings`` with the 0.34 pick-list and table values written back
        into the old text settings every parser reads (sm_fields.legacy_settings).
        Returned unchanged on 0.33 and earlier, and on any error."""
        if not isinstance(settings, dict) or not self._host_draws_034_form():
            return settings
        try:
            return sm_fields.legacy_settings(settings)
        except Exception as exc:
            LOGGER.warning(f"[Stream-Mapparr] Could not read the 0.34 settings form values: {_exc_label(exc)}")
            return settings

    def _enabled_in_db(self):
        """Return the plugin row's enabled flag: True, False, or None when unknown.

        None covers a missing row and a read that failed. The scheduler loop
        stops only on an explicit False, so a database outage cannot end a
        schedule that is running. The connection the read checks out is
        returned in the finally, as in _refresh_schedule_from_db, because the
        loop may exit straight after this call.
        """
        try:
            from apps.plugins.models import PluginConfig as PluginConfigRow
            enabled = PluginConfigRow.objects.filter(
                key=PluginConfig.PLUGIN_DB_KEY).values_list('enabled', flat=True).first()
            if enabled is None:
                return None
            return bool(enabled)
        except Exception:
            return None
        finally:
            try:
                from django.db import close_old_connections
                close_old_connections()
            except Exception:
                pass

    def _reconcile_schedule_with_db(self):
        """Make the schedule come from the DATABASE, not from a file that drifts.

        `settings.json` in the plugin data directory is a cache of what the interface
        last wrote; the plugin row in the database is what the interface
        actually saved. They can disagree, and on this installation they did:
        measured 2026-08-12, the row held a daily 05:00 schedule while the file
        held an empty string and had not been written since 2026-07-11, so every
        worker logged "No scheduled times configured" and the daily job had not
        run for a month. Nothing reported a problem, because as far as the
        scheduler could tell there was no schedule to run.

        The database wins in BOTH directions. Adopting only a schedule that
        appears there would revive one the operator had deliberately cleared.

        Cost is the reason for the once-per-process flag: the plugin is
        re-instantiated on Dispatcharr's per-request path, and an unconditional
        query there is the shape that once made every channels API call pay for
        scheduler work (bug-127). The flag lives in the parked scheduler state so
        it survives a module reload (bug-136). A read that FAILED is not
        recorded, so it is retried: the plugin can be built before the database
        is ready, and giving up then would leave the schedule dead until the next
        restart, which is this same failure by another route.
        """
        state = _scheduler_state()
        try:
            if getattr(state, 'db_checked', False):
                return
            db_settings = self._settings_from_db()
            if db_settings is None:
                return                      # could not ask; try again next time
            state.db_checked = True
            if not db_settings:
                return                      # asked, nothing configured
            file_times = (self.saved_settings.get('scheduled_times') or '').strip()
            db_times = (db_settings.get('scheduled_times') or '').strip()
            if file_times == db_times:
                return
            LOGGER.warning(
                f"[Stream-Mapparr] Schedule in the settings file ('{file_times}') disagrees with "
                f"the database ('{db_times}'). Taking the database and rewriting the file.")
            self.saved_settings = dict(db_settings)
            self._save_settings(self.saved_settings)
        except Exception as e:
            # This runs while the plugin is being constructed, on a path
            # Dispatcharr walks constantly, so it must never be the reason a
            # request fails.
            LOGGER.error(f"[Stream-Mapparr] Could not reconcile the schedule with the database: {_exc_label(e)}")

    def _refresh_schedule_from_db(self, settings, scheduled_times):
        """Return the (settings, times) the scheduler loop should use from here on.

        The loop closes over the settings dict and the parsed time list it was
        handed when the thread was armed, and re-arming happens only when the
        Plugin is constructed again. Dispatcharr 0.30.0 constructs it only inside
        PluginManager.discover_plugins, which is cached per process and re-runs
        only when the plugin reload token file is newer or a caller forces a
        reload. A uWSGI worker reaches that through the plugins API; a Celery
        worker discovers once, at worker_ready, and then never again. So without
        this a worker keeps firing the schedule it was armed with at container
        start, and only a restart clears it. Measured 2026-09-05: the job ran at
        both 05:00 and 05:05 for two days after the schedule had been changed to
        05:05 alone.

        _reconcile_schedule_with_db cannot cover this. It is deliberately
        performed at most once per process, on the per-request construction path,
        so it can never see a change made later in that process's life.

        The database is the authority for the same reason it is there: the
        settings file is a cache of what the interface last wrote, and it drifts.
        Nothing is WRITTEN back from here. Every worker process runs this on a
        timer, so writing the file would put concurrent non-atomic writes of
        identical content on a schedule for no gain; the worker that handles the
        interface save already keeps the file current.

        Returns its own arguments, unchanged and by identity, whenever there is
        no reason to act, which is the overwhelmingly common case.
        """
        try:
            db_settings = self._settings_from_db()
        except Exception as e:
            LOGGER.debug(f"[Stream-Mapparr] Could not re-read the schedule: {_exc_label(e)}")
            return settings, scheduled_times
        finally:
            # This thread lives for the life of the process and sleeps between
            # ticks, so a connection opened by the read above would otherwise sit
            # checked out until the next scheduled run. Dispatcharr does the same
            # after its own ORM work outside a request cycle.
            try:
                from django.db import close_old_connections
                close_old_connections()
            except Exception:
                pass

        # None means the read could not be PERFORMED and an empty dict means the
        # row is absent or has never been saved. Neither is an instruction to
        # change a schedule that is demonstrably running, and collapsing them
        # into one value would make a database outage look like a cleared
        # schedule. An explicitly empty scheduled_times inside a real settings
        # dict IS such an instruction and is honoured below.
        if not db_settings:
            return settings, scheduled_times

        # OVERLAY the row onto what the loop already holds; do NOT substitute it.
        # Measured 2026-09-05 on the live installation: the settings FILE the
        # scheduler arms from held 23 keys the database row does not carry AT ALL,
        # 17 of them with real values (tag_handling, visible_channel_limit,
        # rate_limiting, filter_dead_streams, allow_same_name_streams and the EPG
        # settings among them), and NO key existed in both and disagreed. The row is
        # a strict subset. Replacing would have dropped those 17 and made every
        # scheduled run fall back to code defaults for them, silently. Where the row
        # HAS a value it is the authority; where it says nothing it is not evidence
        # of anything. Dispatcharr never prunes a stored setting either, so a key
        # missing from the row is not a key the operator removed.
        current = settings or {}
        merged = dict(current)
        merged.update(db_settings)
        if merged == current:
            return settings, scheduled_times

        db_times = (merged.get('scheduled_times') or '').strip()
        current_times = (current.get('scheduled_times') or '').strip()
        if db_times == current_times:
            LOGGER.info("[Stream-Mapparr] Scheduler adopted settings changed since it was "
                        "armed. The scheduled times are unchanged.")
            return merged, scheduled_times

        parsed = self._parse_scheduled_times(db_times)
        if db_times and not parsed:
            # _parse_scheduled_times drops anything that is not four digits in
            # range, so a malformed value parses to no times at all. Adopting
            # that would disarm the scheduler and look identical to a deliberate
            # clear. Logged once rather than every refresh, because the settings
            # ARE adopted and the next read therefore compares equal.
            LOGGER.warning(
                f"[Stream-Mapparr] Scheduler found an unusable schedule in the database "
                f"('{db_times}'). Keeping the times it is already running.")
            return merged, scheduled_times

        old = [t.strftime('%H:%M') for t in scheduled_times]
        new = [t.strftime('%H:%M') for t in parsed]
        LOGGER.info(f"[Stream-Mapparr] Scheduler adopted a schedule changed since it was "
                    f"armed: {old or 'none'} is now {new or 'none'}.")
        return merged, parsed

    def _record_streams_matched(self, action_id, channels, streams, dry_run):
        """Append one line to the lifetime tally of streams matched, kept on this install.

        Recorded as it happens because it cannot be reconstructed afterwards.
        last_results.json in the plugin data directory holds only the most recent run,
        and a CSV export in /data/exports exists only when the operator has CSV
        export switched on, so neither is a record of what the plugin has done.

        Counts stream-to-channel ASSIGNMENTS WRITTEN, which is work done rather
        than distinct streams: a daily schedule re-matches the same streams and
        counts them again. Anything describing this number in public has to say
        so rather than implying a count of distinct streams.

        A dry run records nothing, because it writes nothing to the database. A
        run that assigned nothing records nothing either: with Overwrite off and
        an unchanged library that is the correct and common outcome on a daily
        schedule, and a line a day carrying a zero would grow the file forever
        while adding nothing to the total.

        Never raises. It must not be capable of failing a run that has already done its work.
        """
        try:
            if dry_run:
                return
            streams = int(streams)
            channels = int(channels)
            if streams <= 0:
                return
            line = json.dumps({
                "ts": time.time(),
                "action": action_id,
                "channels": channels,
                "streams": streams,
            }, sort_keys=True)
            if not self._storage_is_legacy():
                # An old worker may have appended to the old tally since the copy: bring it in first.
                try:
                    storage.sync_tally_tail(PluginConfig.STORAGE_LAYOUT, PluginConfig.MATCH_TALLY_FILE, LOGGER)
                except Exception as e:
                    LOGGER.debug(f"[Stream-Mapparr] Could not append the old tally tail: {_exc_label(e)}")
            with storage.tally_lock(getattr(PluginConfig, "STORAGE_LAYOUT", None)):
                with open(PluginConfig.MATCH_TALLY_FILE, "a", encoding="utf-8") as handle:
                    handle.write(line + "\n")
        except Exception as e:
            LOGGER.debug(f"[Stream-Mapparr] Could not record the streams-matched tally: {_exc_label(e)}")

    def _load_settings(self):
        """Load saved settings from disk, then let the database correct them."""
        try:
            if os.path.exists(self.settings_file):
                with open(self.settings_file, 'r') as f:
                    self.saved_settings = self._legacy_settings(json.load(f))
                    LOGGER.debug("[Stream-Mapparr] Loaded saved settings")
            else:
                self.saved_settings = {}
        except Exception as e:
            LOGGER.error(f"[Stream-Mapparr] Error loading settings: {_exc_label(e)}")
            self.saved_settings = {}
        self._reconcile_schedule_with_db()
        if self.saved_settings:
            self._start_background_scheduler(self.saved_settings)

    def _save_settings(self, settings):
        """Save settings to disk"""
        try:
            storage.atomic_write_json(self.settings_file, settings)
            self.saved_settings = settings
            LOGGER.info("[Stream-Mapparr] Settings saved successfully")
        except Exception as e:
            LOGGER.error(f"[Stream-Mapparr] Error saving settings: {_exc_label(e)}")

    def update_schedule_action(self, settings, logger):
        """Save settings and update scheduled tasks"""
        try:
            scheduled_times_str = settings.get("scheduled_times") or ""
            scheduled_times_str = scheduled_times_str.strip() if scheduled_times_str else ""
            logger.debug(f"[Stream-Mapparr] Update Schedule - scheduled_times value: '{scheduled_times_str}'")

            # Save settings to disk
            self._save_settings(settings)
            
            # Start/restart the background scheduler
            self._start_background_scheduler(settings)
            
            if scheduled_times_str:
                times = self._parse_scheduled_times(scheduled_times_str)
                if times:
                    tz_str = self._get_system_timezone(settings)
                    time_list = [t.strftime('%H:%M') for t in times]
                    return {
                        "status": "success",
                        "message": self._fit_toast([
                            "Schedule updated successfully!",
                            f"Scheduled to run daily at: {', '.join(time_list)} ({tz_str})",
                            "Background scheduler is running.",
                        ])
                    }
                else:
                    return {
                        "status": "error",
                        "message": "Invalid time format. Please use HHMM format (e.g., 0600,1300,1800)"
                    }
            else:
                self._stop_background_scheduler()
                return {
                    "status": "success",
                    "message": "Scheduled times cleared. Background scheduler stopped."
                }
        except Exception as e:
            logger.error(f"[Stream-Mapparr] Error updating schedule: {_exc_label(e)}")
            return {"status": "error", "message": f"Error updating schedule: {_exc_label(e)}"}

    def cleanup_periodic_tasks_action(self, settings, logger):
        """Remove orphaned Celery periodic tasks from old plugin versions"""
        try:
            from django_celery_beat.models import PeriodicTask
            
            # Find all periodic tasks created by this plugin
            tasks = PeriodicTask.objects.filter(name__startswith='stream_mapparr_')
            task_count = tasks.count()
            
            if task_count == 0:
                return {
                    "status": "success",
                    "message": "No orphaned periodic tasks found. Database is clean!"
                }
            
            # Get task names before deletion
            task_names = list(tasks.values_list('name', flat=True))
            
            # Delete the tasks
            deleted = tasks.delete()
            
            logger.info(f"Deleted {deleted[0]} orphaned periodic tasks")
            
            message_parts = [
                f"Successfully removed {task_count} orphaned Celery periodic task(s):",
                ""
            ]
            
            # Show deleted task names
            for task_name in task_names[:10]:
                message_parts.append(f"• {task_name}")
            
            if len(task_names) > 10:
                message_parts.append(f"• ... and {len(task_names) - 10} more tasks")
            
            message_parts.append("")
            message_parts.append("These were leftover from older plugin versions that used Celery scheduling.")
            message_parts.append("The plugin now uses background threading instead.")
            
            return {
                "status": "success",
                "message": self._fit_toast(message_parts)
            }
            
        except ImportError:
            return {
                "status": "error",
                "message": "django_celery_beat not available. No cleanup needed."
            }
        except Exception as e:
            self._log_exception(logger, "Error cleaning up periodic tasks", e)
            return {"status": "error", "message": f"Error cleaning up periodic tasks: {_exc_label(e)}"}

    def _dispatcharr_timezone(self):
        """Resolve the effective timezone from Dispatcharr's global setting.

        Reads Dispatcharr's General Settings -> Time Zone via the official
        core.models.CoreSettings.get_system_time_zone() accessor. Returns "UTC"
        when the value is missing/blank/invalid, or if anything raises (e.g.
        running outside Dispatcharr or during migrations). Validation and the
        UTC fallback live in the module-level coerce_timezone (Django-free, tested).
        """
        try:
            from core.models import CoreSettings
            return coerce_timezone(CoreSettings.get_system_time_zone())
        except Exception as e:
            LOGGER.debug(f"[Stream-Mapparr] Could not read Dispatcharr timezone, using UTC: {_exc_label(e)}")
            return "UTC"

    def _get_system_timezone(self, settings=None):
        """Return the scheduler timezone — Dispatcharr's global Time Zone setting.

        The plugin no longer has its own timezone field; Dispatcharr is the
        single source of truth. `settings` is accepted for call-site
        compatibility but intentionally ignored.
        """
        return self._dispatcharr_timezone()
        
    def _parse_scheduled_times(self, scheduled_times_str):
        """Parse scheduled times string into list of datetime.time objects"""
        if not scheduled_times_str or not scheduled_times_str.strip():
            return []
        
        times = []
        for time_str in scheduled_times_str.split(','):
            time_str = time_str.strip()
            if len(time_str) == 4 and time_str.isdigit():
                hour = int(time_str[:2])
                minute = int(time_str[2:])
                if 0 <= hour < 24 and 0 <= minute < 60:
                    times.append(datetime.strptime(time_str, '%H%M').time())
        return times

    def _storage_is_legacy(self):
        """True while this process keeps using the old /data paths (storage.bind did not rebind)."""
        layout = getattr(PluginConfig, "STORAGE_LAYOUT", None)
        return layout is None or bool(layout.legacy)

    def _rollout_old_path(self, name):
        """The old /data path of a state constant, while this release still honours it.

        Only when storage.ROLLOUT_DUAL_PATHS is on, the process is not in legacy mode and the old
        path differs from the current one. Otherwise None, and the caller uses the one path.
        """
        if not storage.ROLLOUT_DUAL_PATHS or self._storage_is_legacy():
            return None
        old = (getattr(PluginConfig, "LEGACY_PATHS", None) or {}).get(name)
        if not old or old == getattr(PluginConfig, name, None):
            return None
        return old

    def _state_paths(self, name):
        """The current path of a state constant, then its old /data path while the rollout keeps it."""
        paths = [getattr(PluginConfig, name)]
        old = self._rollout_old_path(name)
        if old is not None:
            paths.append(old)
        return paths

    def _ensure_state_dir(self, path):
        """Create the folder of a state file before it is opened, outside legacy mode only."""
        if not self._storage_is_legacy():
            os.makedirs(os.path.dirname(path), exist_ok=True)

    def _read_scheduler_last_run(self):
        """Shared across all worker processes: {time_key: date_str} of which slot
        last ran on which date (the durable cross-worker claim record, bug-069)."""
        data = self._read_json_file(PluginConfig.SCHEDULER_LAST_RUN_FILE)
        return data if isinstance(data, dict) else {}

    def _write_scheduler_last_run(self, data):
        self._write_json_atomic(PluginConfig.SCHEDULER_LAST_RUN_FILE, data)

    def _claim_scheduled_slot(self, time_key, date_str, logger):
        """Atomically claim a scheduled slot across ALL Dispatcharr worker processes
        so the job runs once per slot, not once per worker (bug-069). Returns True
        only for the worker that wins the slot. A cross-process flock makes the
        read-check-stamp atomic; the shared last-run file is the durable record. On
        a non-POSIX host (no fcntl) it degrades to a plain check-and-stamp, which is
        correct for the single-process test/dev case.

        Stamp-early semantics: the slot is recorded at claim time (before the
        up-to-3.5h IPTV-checker wait + run), so a winner that crashes mid-run
        forfeits today's slot rather than risking a partial double-run — re-running
        on the next scheduled day is the safer default for a match/sort job."""
        if not self._storage_is_legacy():
            return self._claim_scheduled_slot_rollout(time_key, date_str, logger)
        lock_fd = None
        try:
            try:
                lock_fd = open(PluginConfig.SCHEDULER_LOCK_FILE, 'a')
                if fcntl is not None:
                    fcntl.flock(lock_fd.fileno(), fcntl.LOCK_EX)  # blocking; held only for the stamp
            except OSError as e:
                logger.warning(f"[Stream-Mapparr] scheduler lock unavailable ({_exc_label(e)}); proceeding without cross-worker guard")
                # QA: close before nulling — if open() succeeded but flock() raised,
                # the fd would otherwise leak (the finally guards on lock_fd not None).
                if lock_fd is not None:
                    try:
                        lock_fd.close()
                    except OSError:
                        pass
                lock_fd = None
            last_run = self._read_scheduler_last_run()
            if last_run.get(time_key) == date_str:
                return False  # another worker already claimed/ran this slot today
            last_run[time_key] = date_str
            self._write_scheduler_last_run(last_run)
            return True
        finally:
            if lock_fd is not None:
                try:
                    if fcntl is not None:
                        fcntl.flock(lock_fd.fileno(), fcntl.LOCK_UN)
                    lock_fd.close()
                except OSError:
                    pass

    @staticmethod
    def _open_scheduler_lock(path):
        """Open a scheduler lock file and take its flock (blocking, held only for the claim)."""
        handle = open(path, 'a')
        try:
            if fcntl is not None:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        except BaseException:
            handle.close()
            raise
        return handle

    def _claim_scheduled_slot_rollout(self, time_key, date_str, logger):
        """Slot claim for a non-legacy process: the slug-independent lock and record.

        While the rollout keeps the old /data pair (see _rollout_old_path), the old lock is taken
        first, the order old code uses, so the two cannot deadlock. The old record is written
        first as well, so a reader of either file sees the claimed slot. Any open, flock or write
        failure logs one ERROR and skips the slot.
        """
        old_lock = self._rollout_old_path("SCHEDULER_LOCK_FILE")
        old_record = self._rollout_old_path("SCHEDULER_LAST_RUN_FILE")
        new_lock = PluginConfig.SCHEDULER_LOCK_FILE
        new_record = PluginConfig.SCHEDULER_LAST_RUN_FILE
        records_paths = [new_record] if old_record is None else [old_record, new_record]
        held = []
        try:
            if old_lock is not None:
                held.append(self._open_scheduler_lock(old_lock))
            os.makedirs(os.path.dirname(new_lock), exist_ok=True)
            held.append(self._open_scheduler_lock(new_lock))
            records = {}
            for path in records_paths:
                data = self._read_json_file(path)
                records[path] = data if isinstance(data, dict) else {}
            if any(record.get(time_key) == date_str for record in records.values()):
                return False  # another worker already claimed/ran this slot today
            for path in records_paths:
                records[path][time_key] = date_str
                storage.atomic_write_json(path, records[path])
            return True
        except Exception as e:
            logger.error(f"[Stream-Mapparr] scheduled slot {time_key} skipped: claim failed ({_exc_label(e)})")
            return False
        finally:
            for handle in reversed(held):
                try:
                    if fcntl is not None:
                        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
                try:
                    handle.close()
                except OSError:
                    pass

    def _acquire_m3u_refresh_flock(self, logger):
        """Non-blocking cross-worker flock held for the whole event-driven auto-match.

        Returns an open, flock-held file object on success, or None if a live
        auto-match holds it. A lock whose mtime is older than
        M3U_REFRESH_LOCK_STALE_SECONDS (e.g. an fd leaked into a forked Celery
        worker) is broken once and retried on a fresh inode. On a host without
        fcntl (Windows/pytest) it degrades to returning the open fd — a
        single-process dev/test run has no cross-process race. Mirrors the sibling
        Event-Channel-Managarr `_acquire_scan_lock` pattern.

        While the rollout keeps the old /data lock (see _rollout_old_path), both are taken, old
        first, and a holder object comes back in place of the file object.
        """
        new_path = PluginConfig.M3U_REFRESH_LOCK_FILE
        old_path = self._rollout_old_path("M3U_REFRESH_LOCK_FILE")
        if old_path is None:
            return self._acquire_m3u_flock_file(new_path, logger)
        old_fd = self._acquire_m3u_flock_file(old_path, logger)
        if old_fd is None:
            return None
        new_fd = self._acquire_m3u_flock_file(new_path, logger)
        if new_fd is None:
            self._release_m3u_refresh_flock(old_fd, logger)
            return None
        return _M3URefreshHold(new_fd, old_fd)

    def _acquire_m3u_flock_file(self, path, logger):
        """Non-blocking flock on one M3U refresh lock file; the stale-break applies to this path."""
        for attempt in (1, 2):
            try:
                self._ensure_state_dir(path)
                fd = open(path, "a")
            except OSError as e:
                logger.warning(f"[Stream-Mapparr] could not open m3u-refresh lock {path}: {_exc_label(e)}")
                return None
            if fcntl is None:
                return fd  # degraded single-process path
            try:
                fcntl.flock(fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except (OSError, IOError):
                fd.close()
                age = None
                stale = False
                try:
                    age = time.time() - os.path.getmtime(path)
                    stale = age > PluginConfig.M3U_REFRESH_LOCK_STALE_SECONDS
                except OSError:
                    stale = False
                if attempt == 1 and stale:
                    logger.warning(f"[Stream-Mapparr] breaking stale m3u-refresh lock (age {age:.0f}s)")
                    try:
                        os.unlink(path)
                    except OSError:
                        pass
                    continue  # retry once on a fresh inode
                return None
            try:
                os.utime(path, None)  # stamp this holder's start for staleness
            except OSError:
                pass
            return fd
        return None

    def _release_m3u_refresh_flock(self, fd, logger):
        if fd is None:
            return
        handles = fd.files if isinstance(fd, _M3URefreshHold) else (fd,)
        for handle in handles:
            try:
                if fcntl is not None:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        try:
            fd.close()   # a holder closes both files
        except OSError:
            pass

    @staticmethod
    def _scheduler_signature_for(settings):
        """Cheap, ORM-free fingerprint of the scheduler-relevant config (bug-127).

        (plugin_version, scheduled_times, settings_fingerprint):
        - scheduled_times decides whether/when the loop runs;
        - the VERSION means a module re-import carrying NEW plugin code (a
          hot-reloaded update) still supersedes a live thread running the old
          code (bug-136);
        - the full-settings fingerprint means a content change that does NOT
          touch the times (e.g. profile_name — which scopes what the scheduled
          Match & Assign REPLACES) still restarts the thread, because
          scheduler_loop closes over its arm-time settings dict and fires the
          actions with it (QA finding M2).
        Kept lock-free and ORM-free: it runs per request on the __init__ path."""
        settings = settings or {}
        raw = settings.get("scheduled_times") or ""
        try:
            fingerprint = json.dumps(settings, sort_keys=True, default=str)
        except (TypeError, ValueError):
            fingerprint = repr(settings)
        return (PluginConfig.PLUGIN_VERSION, raw.strip(), fingerprint)

    def _start_background_scheduler(self, settings):
        """Ensure the background scheduler matches `settings`, idempotently.

        bug-127: __init__ arms the scheduler (bug-065) and Dispatcharr re-instantiates
        the Plugin on nearly every request, so this runs constantly. The old body
        unconditionally took the lock and did a stop (set-event + join) + relaunch of
        the scheduler thread EVERY call; with a schedule configured there was always a
        live thread to join, so each channels API call (e.g. the 'retrieve channels by
        UUIDs' a channel zap fires) paid that cost and serialized behind the lock until
        nginx 504'd. A re-arm with an unchanged schedule is a lock-free no-op; we take
        the lock and (re)start only when the schedule actually changed or the thread
        isn't in its desired state (self-heals a died/orphaned thread).

        bug-136: all state lives in _scheduler_state() (parked in sys.modules), NOT in
        module globals, so the no-op fast path also holds across the module re-imports
        Dispatcharr's loader performs on the request path — a re-import must not leak
        the previous scheduler thread and relaunch."""
        state = _scheduler_state()
        desired = self._scheduler_signature_for(settings)
        # Compare against what the last arm actually ACHIEVED (armed_live), not what
        # the settings ask for: an unparseable scheduled_times legitimately arms to
        # "no thread", and treating that as unfinished business would send every
        # request down the locked path forever (QA finding M1). A live thread dying
        # unexpectedly still self-heals: have_live False != armed_live True.
        # Snapshot the thread ref: this read is lock-free and bg_thread is nullable
        # (stop sets it back to None), so a double attribute read could race a
        # concurrent stop into None.is_alive() under preemptive threads (QA N1).
        thread = state.bg_thread
        have_live = thread is not None and thread.is_alive()
        if state.signature == desired and have_live == state.armed_live:
            return  # already in the settled state — steady-state fast path
        with state.lock:
            have_live = state.bg_thread is not None and state.bg_thread.is_alive()
            if state.signature == desired and have_live == state.armed_live:
                return
            self._start_background_scheduler_locked(settings, state)
            state.signature = desired
            state.armed_live = state.bg_thread is not None and state.bg_thread.is_alive()

    def _start_background_scheduler_locked(self, settings, state):
        """Real (re)start of the scheduler. MUST be called holding state.lock
        (the public _start_background_scheduler wrapper guarantees this)."""
        # Stop existing scheduler if running (state.lock is re-entrant)
        self._stop_background_scheduler()
        
        # Parse scheduled times
        scheduled_times_str = settings.get("scheduled_times") or ""
        scheduled_times_str = scheduled_times_str.strip() if scheduled_times_str else ""
        if not scheduled_times_str:
            LOGGER.info("[Stream-Mapparr] No scheduled times configured, scheduler not started")
            return
        
        scheduled_times = self._parse_scheduled_times(scheduled_times_str)
        if not scheduled_times:
            LOGGER.info("[Stream-Mapparr] No valid scheduled times, scheduler not started")
            return
        
        # Start new scheduler thread. Each thread gets its OWN stop Event, captured
        # by the closure (bug-136): the loop must never resolve the event through
        # module globals (a re-import would strand it), and per-thread events mean a
        # stop can never accidentally revive a wedged predecessor via clear().
        stop_event = threading.Event()

        def scheduler_loop():
            # Rebind, not shadow: the loop re-reads the saved schedule and both
            # names have to change for the thread that is running, otherwise the
            # assignment creates locals and the closure keeps the stale values.
            nonlocal settings, scheduled_times

            import pytz

            # Get timezone from settings
            tz_str = self._get_system_timezone(settings)
            try:
                local_tz = pytz.timezone(tz_str)
            except pytz.exceptions.UnknownTimeZoneError:
                LOGGER.error(f"[Stream-Mapparr] Unknown timezone: {tz_str}, falling back to {PluginConfig.DEFAULT_TIMEZONE}")
                local_tz = pytz.timezone(PluginConfig.DEFAULT_TIMEZONE)

            # Initialize last run tracker to prevent immediate execution
            # when scheduler starts at a time that matches a scheduled time
            last_run = {}

            LOGGER.info(f"[Stream-Mapparr] Scheduler timezone: {tz_str}")
            LOGGER.info("[Stream-Mapparr] Scheduler initialized - will run at next scheduled time (not immediately)")

            # One interval out, not now: the settings this thread was armed with
            # were read moments ago by the caller.
            next_db_refresh = time.monotonic() + PluginConfig.SCHEDULER_DB_REFRESH_INTERVAL

            while not stop_event.is_set():
                try:
                    # Take the schedule from the database rather than from
                    # whatever this thread was armed with, so a change made in
                    # the interface reaches a long-lived worker process that
                    # never constructs the Plugin again.
                    #
                    # state.signature is deliberately NOT updated to match what
                    # is adopted here, and must not be: writing it means taking
                    # state.lock, and _start_background_scheduler_locked holds
                    # that same lock while it joins THIS thread, so acquiring it
                    # from inside the loop can deadlock. Leaving the signature at
                    # its arm-time value costs at most one extra thread restart
                    # the next time the Plugin is constructed with settings that
                    # differ from it, and that restart arms the same schedule.
                    if time.monotonic() >= next_db_refresh:
                        next_db_refresh = time.monotonic() + PluginConfig.SCHEDULER_DB_REFRESH_INTERVAL
                        # stop() reaches only the worker that handled the
                        # disable; this ends the thread in every other one.
                        # Only an explicit False stops it (None is a failed
                        # read), and nothing here touches state.lock.
                        if self._enabled_in_db() is False:
                            LOGGER.info("[Stream-Mapparr] Plugin is disabled; "
                                        "scheduler thread exiting.")
                            break
                        settings, scheduled_times = self._refresh_schedule_from_db(
                            settings, scheduled_times)

                        # The timezone was resolved once, before this loop, and
                        # never again. It comes from Dispatcharr's global Time
                        # Zone setting, so a worker that never reconstructs the
                        # plugin kept firing on the old zone for as long as it
                        # lived. That is the same staleness this refresh exists
                        # to remove, and the schedule help text promises a change
                        # needs no restart. Re-resolved here rather than every
                        # tick because it costs a database read.
                        current_tz = self._get_system_timezone(settings)
                        if current_tz != tz_str:
                            try:
                                local_tz = pytz.timezone(current_tz)
                                LOGGER.info(f"[Stream-Mapparr] Scheduler adopted a timezone "
                                            f"changed since it was armed: {tz_str} is now "
                                            f"{current_tz}.")
                                tz_str = current_tz
                            except pytz.exceptions.UnknownTimeZoneError:
                                LOGGER.error(f"[Stream-Mapparr] Ignoring an unusable timezone "
                                             f"({current_tz}); staying on {tz_str}.")

                    now = datetime.now(local_tz)
                    current_date = now.date()
                    
                    # Check each scheduled time
                    for scheduled_time in scheduled_times:
                        # Create a datetime for the scheduled time today in the local timezone
                        scheduled_dt = local_tz.localize(datetime.combine(current_date, scheduled_time))
                        time_diff = (scheduled_dt - now).total_seconds()
                        
                        # Run if within configured time window and have not run today for this time
                        if -PluginConfig.SCHEDULER_TIME_WINDOW <= time_diff <= PluginConfig.SCHEDULER_TIME_WINDOW and last_run.get(scheduled_time) != current_date:
                            # In-memory guard so THIS thread doesn't re-tick the slot today.
                            last_run[scheduled_time] = current_date
                            # bug-069: claim the slot across ALL Dispatcharr worker
                            # processes so the job runs once per slot, not once per
                            # worker. Losers skip here (before doing any work).
                            time_key = scheduled_time.strftime('%H:%M')
                            if not self._claim_scheduled_slot(time_key, str(current_date), LOGGER):
                                LOGGER.info(f"[Stream-Mapparr] Scheduled slot {time_key} already handled by another worker — skipping duplicate run")
                                continue  # skip THIS slot only; still evaluate other scheduled times
                            LOGGER.info(f"[Stream-Mapparr] Scheduled scan triggered at {now.strftime('%Y-%m-%d %H:%M %Z')}")
                            try:
                                self._run_scheduled_sequence(settings, LOGGER)
                                    
                            except Exception as e:
                                self._log_exception(LOGGER, "Error in scheduled scan", e)
                            
                            # Mark as executed for today's date
                            last_run[scheduled_time] = current_date
                            break
                    
                    # Sleep for configured interval
                    stop_event.wait(PluginConfig.SCHEDULER_CHECK_INTERVAL)

                except Exception as e:
                    self._log_exception(LOGGER, "Error in scheduler loop", e)
                    stop_event.wait(PluginConfig.SCHEDULER_ERROR_WAIT)

        state.stop_event = stop_event
        state.bg_thread = threading.Thread(target=scheduler_loop, name="stream-mapparr-scheduler", daemon=True)
        state.bg_thread.start()
        LOGGER.info(f"[Stream-Mapparr] Background scheduler started for times: {[t.strftime('%H:%M') for t in scheduled_times]}")

    def _stop_background_scheduler(self):
        """Stop the background scheduler thread (whichever module generation started
        it — the thread and its stop Event live in _scheduler_state(), bug-136).

        The event is per-thread and stays set forever: no clear(), so a thread that
        outlives the join timeout still exits at its next wait tick instead of being
        silently revived. A timed-out join RELEASES state.bg_thread anyway (QA
        finding M3): the drained thread exits on its own, and keeping the reference
        would make every later request pay a lock-held join until it did. The arm
        signature is cleared so a subsequent arm with the very same settings (e.g.
        plugin re-enable after on_unload) genuinely restarts."""
        state = _scheduler_state()
        with state.lock:
            thread = state.bg_thread
            if thread and thread.is_alive():
                LOGGER.info("Stopping background scheduler")
                if state.stop_event is not None:
                    state.stop_event.set()
                thread.join(timeout=PluginConfig.SCHEDULER_STOP_TIMEOUT)
                if thread.is_alive():
                    LOGGER.warning(
                        "[Stream-Mapparr] Background scheduler did not stop within "
                        f"{PluginConfig.SCHEDULER_STOP_TIMEOUT}s (a scheduled run may be "
                        "in flight); its stop event is set and it will exit at its next check"
                    )
                else:
                    LOGGER.info("Background scheduler stopped")
            state.bg_thread = None
            state.signature = None
            state.armed_live = False

    ISSUES_URL = "https://github.com/PiratesIRC/Stream-Mapparr/issues"
    BUG_REPORT_DIR = "/config/stream-mapparr"

    def _readout_dir(self):
        """Return the directory readout files are written to.

        BUG_REPORT_DIR when it exists or can be created and is writable, else
        PluginConfig.READOUT_FALLBACK_DIR under /data. When neither can be used it
        returns BUG_REPORT_DIR, so the caller's own write fails and reports the
        error as it did before the fallback existed.
        """
        for directory in (self.BUG_REPORT_DIR, PluginConfig.READOUT_FALLBACK_DIR):
            try:
                os.makedirs(directory, exist_ok=True)
            except (OSError, ValueError):
                continue
            if os.access(directory, os.W_OK):
                return directory
        return self.BUG_REPORT_DIR
    # The webhook FIELD is gone, but Dispatcharr never prunes a stored setting
    # when its field is removed, so the old value survives in the database
    # forever and a bug report must still mask it. It carried a Discord or
    # Slack token in its path and that file is meant to be pasted in public.
    _SECRET_SETTING_KEYS = ("webhook_url",)

    # Settings whose VALUE is one or more M3U account names. On a real
    # installation an account name is the provider's hostname plus an account
    # suffix, so these leak the provider as surely as a credential does.
    # MEASURED 2026-08-09 on a live installation: the bug report file carried the
    # provider hostname three times and the account suffixes three times, in a
    # file whose own opening lines tell the reader to paste it into a PUBLIC issue.
    # The count is kept because it is diagnostically useful and names nothing.
    # m3u_source_list is the Dispatcharr 0.34 pick list that stores the same
    # names as a list (sm_fields.LIST_SETTINGS).
    _ACCOUNT_NAME_SETTING_KEYS = ("selected_m3us", "m3u_source_list")

    def _redact_settings_for_report(self, settings):
        """Settings with secrets and provider identifiers masked.

        For pasting into a public issue AND for emailing, so it must be safe in
        both directions.

        webhook_url carries a Discord or Slack token in its path, so it is masked
        rather than omitted: the reporter still sees THAT one is configured. The
        M3U source list is masked the same way but keeps its COUNT, because how
        many sources are configured is what a maintainer actually needs and the
        names never are.
        """
        out = {}
        for k, v in sorted((settings or {}).items()):
            if k in self._SECRET_SETTING_KEYS and v:
                out[k] = "(set, redacted)"
            elif k in self._ACCOUNT_NAME_SETTING_KEYS and v:
                if isinstance(v, str):
                    count = len([p for p in v.split(",") if p.strip()])
                elif isinstance(v, (list, tuple, set)):
                    count = len(v)
                else:
                    count = 1
                out[k] = f"(set, {count} source(s), redacted)"
            else:
                out[k] = v
        return out

    # A tvg_id like skysports1uhd.uk or cnn.us ends in a country-ish suffix.
    # Anchored to the END and to exactly two letters, so a bare domain such as
    # "bbc.co.uk" yields "uk" and a numeric id yields nothing.
    _TVG_SUFFIX_RE = re.compile(r"\.([A-Za-z]{2})$")
    # A group label like "UK| NEWS" or "US: SPORT". Either separator, because
    # this provider uses both.
    _GROUP_COUNTRY_RE = re.compile(r"^\s*([A-Za-z]{2})\s*[|:]")

    @classmethod
    def _country_label_disagreement(cls, stream):
        """Compare a stream's two independent country signals.

        Returns (group_code, tvg_code) with either side None when that signal is
        absent, so the caller can tell "they disagree" from "only one exists".

        WHY THIS IS WORTH CHECKING. The country restriction trusts the group
        label, and the group label is the provider's claim about where a stream
        is CARRIED. The tvg_id suffix is written by whoever built the EPG and
        usually says where the channel ORIGINATES. Where both exist they mostly
        agree, and a disagreement is worth an operator's eye rather than an
        automatic action: a channel carried in one country and made in another
        is perfectly ordinary, so this REPORTS and never filters.
        """
        stream = stream if isinstance(stream, dict) else {}
        group = stream.get("channel_group__name") or ""
        tvg = (stream.get("tvg_id") or "").strip()
        g_match = cls._GROUP_COUNTRY_RE.match(group)
        t_match = cls._TVG_SUFFIX_RE.search(tvg)
        return (g_match.group(1).upper() if g_match else None,
                t_match.group(1).upper() if t_match else None)

    def check_stream_countries_action(self, settings, logger, context=None):
        """Report streams whose group country and EPG identifier disagree.

        Opens NO provider connection and changes nothing: it reads two columns
        that are already loaded for matching. That is the whole appeal. The only
        alternative way to verify a provider's country claim is to open the
        stream and look at the picture, which costs one of a small number of
        provider connections and can interrupt a viewer.
        """
        try:
            streams = self._get_all_streams(logger)
        except Exception as e:
            logger.error(f"[Stream-Mapparr] Could not load streams: {_exc_label(e)}")
            return {"status": "error",
                    "error": f"Could not load the stream list ({_exc_label(e)})."}

        both = agree = 0
        disagreements = []
        for stream in streams:
            group_code, tvg_code = self._country_label_disagreement(stream)
            if not group_code or not tvg_code:
                continue
            both += 1
            if group_code == tvg_code:
                agree += 1
            else:
                disagreements.append((stream.get("name") or "",
                                      stream.get("channel_group__name") or "",
                                      group_code, tvg_code))

        rate = (100.0 * agree / both) if both else 0.0
        lines = [
            "Stream-Mapparr: stream country label check",
            "==========================================",
            "",
            "Two independent signals are compared for every stream that has both:",
            "  the country prefix on its GROUP name, which the country restriction",
            "  trusts, and the two-letter suffix on its EPG identifier.",
            "",
            "A disagreement is not automatically a fault. A channel carried in one",
            "country and made in another is ordinary. This reports; it never filters.",
            "",
            f"Streams loaded               : {len(streams)}",
            f"Streams carrying both signals: {both}",
            f"They agree                   : {agree}",
            f"They disagree                : {len(disagreements)}",
            f"Agreement rate               : {rate:.1f}%",
            "",
        ]
        if disagreements:
            lines.append("Disagreements, grouped by direction:")
            counts = {}
            for _, _, group_code, tvg_code in disagreements:
                counts[(group_code, tvg_code)] = counts.get((group_code, tvg_code), 0) + 1
            for (group_code, tvg_code), n in sorted(counts.items(), key=lambda kv: -kv[1]):
                lines.append(f"  group says {group_code}, EPG identifier says {tvg_code}: {n}")
            lines.append("")
            lines.append("Every disagreeing stream:")
            for name, group, group_code, tvg_code in sorted(disagreements):
                lines.append(f"  {group_code} vs {tvg_code}  {name}   [group: {group}]")
        else:
            lines.append("No disagreements found.")

        path = None
        try:
            path = os.path.join(self._readout_dir(), "stream-country-check.txt")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("\n".join(lines) + "\n")
        except Exception as e:
            # The readout still has to reach the operator, and a toast cannot
            # carry it, so say plainly that the file is missing.
            logger.warning(f"[Stream-Mapparr] Could not write the country check: {_exc_label(e)}")
            path = None

        if both == 0:
            message = ("No stream carries both a group country and an EPG identifier "
                       "suffix, so there was nothing to compare.")
        else:
            message = (f"{agree} of {both} streams agree ({rate:.1f}%). "
                       f"{len(disagreements)} disagree. A disagreement usually means "
                       f"the channel is carried in one country and made in another.")
        result = {"status": "success", "message": message}
        if path:
            result["file"] = path
        return result

    @staticmethod
    def _placeholder_scan():
        """The pure grouping module behind the placeholder family scan."""
        try:
            from . import placeholder_scan
        except ImportError:
            import placeholder_scan
        return placeholder_scan

    def scan_placeholder_names_action(self, settings, logger, context=None):
        """Report numbered stream-name families no placeholder pattern covers.

        GitHub issue #43. The Placeholder Name Patterns setting only helps with
        the naming schemes the operator already thought of, and nothing in the
        interface tells apart "this installation has no placeholder families"
        from "the patterns written here match none of them". The reporter found
        two whole uncovered families, one of them their largest, only by pulling
        every stream name through the API by hand.

        Reads one database column that matching already loads, opens no
        provider connection, changes no setting and writes no channel data.

        The patterns are resolved WITHOUT the feature toggle gating them, unlike
        _resolve_epg_matching_settings, because a pattern list is worth checking
        for coverage whether or not the feature happens to be switched on. The
        readout says plainly when it is off, since a list that is never
        consulted covers nothing in practice.
        """
        scan = self._placeholder_scan()
        try:
            streams = self._get_all_streams(logger)
        except Exception as e:
            logger.error(f"[Stream-Mapparr] Could not load streams: {_exc_label(e)}")
            return {"status": "error",
                    "error": f"Could not load the stream list ({_exc_label(e)})."}

        settings = settings if isinstance(settings, dict) else {}
        patterns = self._resolve_epg_placeholder_patterns(settings)
        enabled = self._get_bool_setting(
            settings, 'epg_placeholder_matching_enabled',
            PluginConfig.DEFAULT_EPG_PLACEHOLDER_MATCHING_ENABLED)

        # RUNTIME CONTAINMENT, the same three limits the regex pre-processing
        # path uses, for the same reason. This action is dispatched
        # synchronously, so it runs inside the request in a uWSGI worker
        # running gevent, where a loop that never yields freezes the whole
        # worker and every other request on it (bug-117). The pattern safety
        # gate deliberately admits patterns that can backtrack polynomially on
        # the stated promise that the runtime bounds the input, and up to
        # REGEX_RULES_MAX of them are applied to each of about 25,000 names.
        stats = {}
        cfg = PluginConfig
        families = scan.scan_families(
            streams, patterns,
            on_yield=lambda _index: self._cooperative_yield(),
            yield_every=cfg.REGEX_YIELD_EVERY,
            max_name_len=cfg.REGEX_NAME_MAX_LEN,
            budget_seconds=cfg.REGEX_PASS_BUDGET_S,
            stats=stats)
        text = scan.render_report(families, total_streams=len(streams),
                                  pattern_count=len(patterns),
                                  feature_enabled=enabled, stats=stats)
        uncovered = [f for f in families if f["uncovered"] > 0]

        path = None
        try:
            path = os.path.join(self._readout_dir(), "placeholder-name-scan.txt")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(text)
        except Exception as e:
            # A toast cannot carry the readout, so say plainly that the file is
            # missing rather than reporting a success the operator cannot read.
            logger.warning(f"[Stream-Mapparr] Could not write the placeholder scan: {_exc_label(e)}")
            path = None

        if not families:
            parts = [f"No numbered stream-name families were found across "
                     f"{len(streams)} streams, so there is nothing to cover."]
        elif not uncovered:
            parts = [f"{len(families)} numbered families found, and your "
                     f"{len(patterns)} pattern(s) cover them all."]
        else:
            # The headline leads with the LARGEST uncovered family, not with the
            # one carrying the most EPG identifiers. Ranking by identifiers was
            # tried and reversed: MEASURED on this installation it put 16
            # families ahead of the other 115, of which one held a stream whose
            # identifier matched a guide row and none could resolve a programme,
            # while the largest family at 273 streams was reduced to one line.
            top = uncovered[0]
            word = "family" if len(uncovered) == 1 else "families"
            parts = [
                f"{len(uncovered)} numbered {word} that no pattern of yours covers.",
                f"Largest: {scan.ascii_safe(top['template'])} ({top['count']} streams, "
                f"{top['with_epg_id']} carrying an EPG id).",
                f"Pattern to paste: {top['suggested']}",
            ]
            if scan._mostly_carries_epg(top):
                parts.append("CAUTION: most of its streams carry an EPG id, so a "
                             "pattern here replaces a working name.")
        if not enabled:
            parts.append("EPG-Based Placeholder Matching is currently off.")
        if stats.get("budget_tripped"):
            parts.append("The scan stopped at its time limit, so this is partial.")
        if path is None:
            # FIRST, not appended. The readout exists only in that file, so a run
            # that could not write it has produced nothing the operator can read.
            # _fit_toast drops whole lines from the END, so appending this put the
            # one line that must survive in the position most likely to be cut,
            # which a test caught.
            parts.insert(0, "The full readout could NOT be written to disk, so only "
                            "this summary exists.")

        result = {"status": "success", "message": self._fit_toast(parts)}
        if path:
            result["file"] = path
        return result

    def _own_csv_exports(self):
        """Full paths of the CSV exports THIS plugin wrote, newest first not implied.

        /data/exports is shared: measured 2026-09-05 it held 126 files belonging
        to seven plugins, and the newest was not ours. Every place that reaches
        into that directory has to say which files are its own, so the rule lives
        here once rather than being spelled out at each call site.
        """
        try:
            names = os.listdir(PluginConfig.EXPORTS_DIR)
        except OSError:
            return []
        return [os.path.join(PluginConfig.EXPORTS_DIR, name) for name in names
                if name.startswith(PluginConfig.CSV_EXPORT_PREFIX)
                and name.endswith(PluginConfig.CSV_EXPORT_SUFFIX)]

    def _build_sanitised_bug_csv(self, logger):
        """Copy the newest CSV export with every M3U account name removed.

        Returns a path, or None when there is nothing to copy or the copy fails.
        Never raises: a bug report must still be produced when this cannot be.

        WHY A COPY AND NOT THE EXPORT ITSELF. Every file in /data/exports has the
        M3U account name appended to each stream name, and an account name is the
        provider's hostname. Newsflasharr transmits an attachment byte for byte,
        so attaching an export would email the provider identity. The same
        sanitiser the emailed reports already use is applied here instead: it
        strips an exact account name wherever it appears, plus IPv4 and IPv6
        addresses, and leaves other bracketed text alone because that holds the
        market rather than a source label.

        The preamble of an export names the selected M3U sources outright, and
        that is covered too, because the sanitiser matches the account name
        anywhere in the text rather than only in a stream-name column.
        """
        try:
            # OUR OWN exports only. /data/exports is shared: measured on the
            # live installation the NEWEST csv in it belonged to another plugin,
            # so this attached and emailed that plugin's file, sanitised only
            # against this plugin's M3U account names, which say nothing about
            # what another plugin wrote in its own report.
            newest = sorted(
                self._own_csv_exports(),
                key=os.path.getmtime, reverse=True)
        except Exception as e:
            logger.warning(f"[Stream-Mapparr] Could not list CSV exports: {_exc_label(e)}")
            return None
        if not newest:
            return None

        try:
            accounts = [a.get("name") for a in self._get_all_m3u_accounts(logger)]
        except Exception as e:
            # FAIL CLOSED. Without the account names the sanitiser cannot remove
            # them, and shipping the export unsanitised is the exact outcome this
            # exists to prevent. No attachment is the safe answer.
            logger.warning(
                f"[Stream-Mapparr] Not attaching a CSV: the M3U account names "
                f"could not be read, so they could not be removed ({_exc_label(e)})")
            return None

        try:
            reports = self._reports()
            with open(newest[0], "r", encoding="utf-8", errors="replace") as fh:
                raw = fh.read()
            cleaned = "\n".join(reports.sanitise_stream_label(line, accounts)
                                for line in raw.splitlines())
            out = os.path.join(self._readout_dir(), "report-a-bug-data.csv")
            with open(out, "w", encoding="utf-8", newline="") as fh:
                fh.write(cleaned + "\n")
            return out
        except Exception as e:
            logger.warning(f"[Stream-Mapparr] Could not build the sanitised CSV: {_exc_label(e)}")
            return None

    def _email_bug_report(self, settings, logger, text, csv_path):
        """Send the bug report through Newsflasharr. Returns (sent, reason).

        The report TEXT rides in the body rather than as an attachment, because
        Newsflasharr accepts only .html, .htm and .csv attachments and a bug
        report is a .txt file. The body cap is 64 KB and the report is a few
        kilobytes, so nothing is lost. The single attachment slot is spent on the
        sanitised CSV, which is the part that cannot be pasted into a body.
        """
        try:
            bridge = self._notify_bridge()
            if not bridge.is_enabled(settings):
                return False, "notifications to Newsflasharr are switched off"
            # The operator chose to have this respect the report trigger, so a
            # setting of never means never, including for a button press.
            if bridge.resolve_report_trigger(settings) == "never":
                return False, "Email A Report After is set to never"
            kwargs = {
                "source": bridge.SOURCE,
                "title": "Stream-Mapparr bug report",
                "body": text,
                "event": bridge.EVENT,
                "severity": "info",
                "kind": "event",
                "dedup_key": None,
                "url": None,
            }
            if csv_path and os.path.isfile(csv_path):
                kwargs["attachment"] = csv_path
            if self._notify_client().notify(**kwargs):
                return True, None
            return False, "Newsflasharr declined the event, the spool may be full"
        except Exception as e:
            # Contained: a failure to email must never stop the file being
            # written, which is the part the operator can always fall back on.
            return False, f"the emit path raised and was contained: {type(e).__name__}"

    def report_a_bug_action(self, settings, logger, context=None):
        """Write a ready-to-paste bug report, and email it when configured.

        The toast clips at roughly 280 characters and closes after a few seconds,
        so it carries only the headline; everything the maintainer actually needs
        goes in a file under /config, which is a normal folder on the host.
        """
        try:
            path = os.path.join(self._readout_dir(), "report-a-bug.txt")

            exports = []
            try:
                # Our own exports only, for the same reason as the attachment.
                exports = sorted(
                    self._own_csv_exports(),
                    key=os.path.getmtime, reverse=True
                )[:3]
            except Exception:
                pass

            lines = [
                "Stream-Mapparr bug report",
                "=========================",
                "",
                f"Open an issue at: {self.ISSUES_URL}",
                "Paste everything below this line into the issue, then describe what you",
                "expected to happen and what happened instead.",
                "",
                "-" * 70,
                "",
                f"Plugin version : {self.version}",
                f"Report written : {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
                "",
                "Latest CSV reports (attach the relevant one, it lists every channel, the",
                "streams matched to it and the settings used):",
            ]
            lines += [f"  {p}" for p in exports] or ["  (none found in /data/exports)"]
            lines += [
                "",
                "Those exports label every stream with its M3U source, and a source name is",
                "usually your provider's hostname. Do NOT attach one to a public issue.",
                "",
                "Settings (secrets and M3U source names masked):",
                json.dumps(self._redact_settings_for_report(settings), indent=2, ensure_ascii=False),
                "",
                "Which action did you run? ..........................................",
                "What did you expect? ...............................................",
                "What happened instead? .............................................",
            ]
            text = "\n".join(lines) + "\n"
            with open(path, "w", encoding="utf-8") as f:
                f.write(text)

            logger.info(f"[Stream-Mapparr] Bug report template written to {path}")

            # Email it when Newsflasharr is on. The sanitised CSV is built only
            # when there is somewhere for it to go, because building it costs a
            # full read and rewrite of the newest export.
            csv_path = None
            sent, reason = False, None
            try:
                bridge = self._notify_bridge()
                wanted = (bridge.is_enabled(settings)
                          and bridge.resolve_report_trigger(settings) != "never")
            except Exception:
                wanted = False
            if wanted:
                csv_path = self._build_sanitised_bug_csv(logger)
                sent, reason = self._email_bug_report(settings, logger, text, csv_path)

            if sent:
                extra = ("with a sanitised copy of your latest CSV attached"
                         if csv_path else "with no CSV attached, none was available")
                message = (f"Emailed to your Newsflasharr address, {extra}. "
                           f"A copy was written to the file below. "
                           f"Issues: {self.ISSUES_URL}")
                logger.info("[Stream-Mapparr] Bug report emailed via Newsflasharr")
            elif reason:
                message = (f"Written to the file below, NOT emailed: {reason}. "
                           f"Open an issue at {self.ISSUES_URL}")
                logger.info(f"[Stream-Mapparr] Bug report not emailed: {reason}")
            else:
                message = (f"Open an issue at {self.ISSUES_URL} . A ready-to-paste "
                           f"report with your version and settings was written to the "
                           f"file below.")
            return {"status": "success", "message": message, "file": path}
        except Exception as e:
            logger.error(f"[Stream-Mapparr] Could not write the bug report template: {_exc_label(e)}")
            return {
                "status": "error",
                "error": (
                    f"Could not write the bug report file ({_exc_label(e)}). You can still open an "
                    f"issue at {self.ISSUES_URL} ; please include the version {self.version}, "
                    f"which action you ran, and your latest CSV from /data/exports."
                ),
            }

    def _get_channel_databases(self):
        """Scan for channel database files and return metadata for each."""
        plugin_dir = os.path.dirname(__file__)
        databases = []
        try:
            from glob import glob
            pattern = os.path.join(plugin_dir, '*_channels.json')
            channel_files = sorted(glob(pattern))
            for channel_file in channel_files:
                try:
                    filename = os.path.basename(channel_file)
                    country_code = filename.split('_')[0].upper()
                    with open(channel_file, 'r', encoding='utf-8') as f:
                        file_data = json.load(f)
                    if isinstance(file_data, dict) and 'country_code' in file_data:
                        country_name = file_data.get('country_name', filename)
                        version = file_data.get('version', '')
                        label = f"{country_name} (v{version})" if version else country_name
                    else:
                        label = filename
                    default = (country_code == 'US')
                    databases.append({'id': country_code, 'label': label, 'default': default, 'file_path': channel_file, 'filename': filename})
                except Exception as e:
                    LOGGER.warning(f"[Stream-Mapparr] Error reading database file {channel_file}: {_exc_label(e)}")
                    continue
            if len(databases) == 1:
                databases[0]['default'] = True
        except Exception as e:
            LOGGER.error(f"[Stream-Mapparr] Error scanning for channel databases: {_exc_label(e)}")
        return databases

    @staticmethod
    def _log_exception(logger, what, exc):
        """Log an exception by its label, then the stack frames.

        format_tb gives the frames without the exception's own message, which
        the usual full traceback ends with.
        """
        logger.error(f"[Stream-Mapparr] {what}: {_exc_label(exc)}")
        logger.error("[Stream-Mapparr] Traceback:\n" + "".join(traceback.format_tb(exc.__traceback__)))

    def _get_bool_setting(self, settings, key, default=False):
        """Coerce a setting that may be a bool or a string ('true'/'yes'/'1', case-insensitive)."""
        return _coerce_bool(settings.get(key, default), default)

    def _should_auto_match_on_refresh(self, settings):
        """Pure gate for the m3u_refresh auto-match: enabled AND a profile is selected.

        Profile check is a STRING check only (no ORM) so this stays side-effect free
        and unit-testable. A real-but-stale profile name still proceeds; the reused
        add_streams pipeline validates it and returns an error status before mutating.
        """
        if not self._get_bool_setting(settings, "auto_match_on_m3u_refresh",
                                      PluginConfig.DEFAULT_AUTO_MATCH_ON_M3U_REFRESH):
            return False
        profile = settings.get("profile_name")
        if not isinstance(profile, str):
            return False
        profile = profile.strip()
        return bool(profile) and profile.lower() not in ("none", "_none")

    def _set_m3u_refresh_pending(self, logger):
        """Mark that another account finished while an auto-match was in flight."""
        for path in self._state_paths("M3U_REFRESH_PENDING_FILE"):
            try:
                self._ensure_state_dir(path)
                open(path, "a").close()
            except OSError as e:
                logger.warning(f"[Stream-Mapparr] could not set m3u-refresh pending marker: {_exc_label(e)}")

    def _clear_m3u_refresh_pending(self, logger):
        for path in self._state_paths("M3U_REFRESH_PENDING_FILE"):
            try:
                os.remove(path)
            except FileNotFoundError:
                pass
            except OSError as e:
                logger.warning(f"[Stream-Mapparr] could not clear m3u-refresh pending marker: {_exc_label(e)}")

    def _m3u_refresh_pending_set(self, logger=None):
        return any(os.path.exists(path) for path in self._state_paths("M3U_REFRESH_PENDING_FILE"))

    def _resolve_match_threshold(self, settings):
        """Resolve match threshold from new match_sensitivity select or legacy fuzzy_match_threshold."""
        sensitivity = settings.get("match_sensitivity", "")
        threshold = PluginConfig.SENSITIVITY_MAP.get(sensitivity)
        if threshold is not None:
            return threshold
        # Fallback: legacy numeric field
        threshold = settings.get("fuzzy_match_threshold", PluginConfig.DEFAULT_FUZZY_MATCH_THRESHOLD)
        try:
            return max(0, min(100, int(threshold)))
        except (ValueError, TypeError):
            return PluginConfig.DEFAULT_FUZZY_MATCH_THRESHOLD

    def _resolve_ignore_flags(self, settings):
        """Resolve ignore flags from new tag_handling select or legacy individual booleans.
        Returns (ignore_quality, ignore_regional, ignore_geographic, ignore_misc) tuple."""
        tag_handling = settings.get("tag_handling", "")
        if tag_handling == "strip_all":
            return True, True, True, True
        elif tag_handling == "keep_regional":
            return True, False, True, True
        elif tag_handling == "keep_all":
            return False, False, False, False
        # Fallback: legacy individual booleans
        iq = settings.get("ignore_quality_tags", PluginConfig.DEFAULT_IGNORE_QUALITY_TAGS)
        ir = settings.get("ignore_regional_tags", PluginConfig.DEFAULT_IGNORE_REGIONAL_TAGS)
        ig = settings.get("ignore_geographic_tags", PluginConfig.DEFAULT_IGNORE_GEOGRAPHIC_TAGS)
        im = settings.get("ignore_misc_tags", PluginConfig.DEFAULT_IGNORE_MISC_TAGS)
        if isinstance(iq, str): iq = iq.lower() in ('true', 'yes', '1')
        if isinstance(ir, str): ir = ir.lower() in ('true', 'yes', '1')
        if isinstance(ig, str): ig = ig.lower() in ('true', 'yes', '1')
        if isinstance(im, str): im = im.lower() in ('true', 'yes', '1')
        return bool(iq), bool(ir), bool(ig), bool(im)

    def _resolve_prioritize_quality(self, settings):
        """Resolve the 'prioritize_quality' toggle from the LIVE settings dict.

        bug-139: this used to be resolved only inside load_process_channels_action,
        so sort_streams_action (which never calls it) always fell through the
        `getattr(self, '_prioritize_quality', False)` default in the comparator and
        ordered by source first. Resolve from the `settings` argument Dispatcharr
        passes to run() — NOT from self.saved_settings, which is hydrated from the
        settings.json snapshot and is documented to drift from the DB.
        """
        value = settings.get('prioritize_quality', PluginConfig.DEFAULT_PRIORITIZE_QUALITY)
        if isinstance(value, str):
            value = value.lower() in ('true', 'yes', '1')
        return bool(value)

    # An M3U Sources entry meaning "every source not named in this list".
    M3U_WILDCARD = "*"
    # Priority for a stream whose source is neither named nor covered by a
    # wildcard. Sort keeps such streams and ranks them last.
    M3U_UNLISTED_PRIORITY = 999

    @classmethod
    def _resolve_m3u_priorities(cls, selected_m3us_str, m3u_name_to_id):
        """Resolve the M3U Sources list into priorities. The one reader of it.

        Returns a dict:
          names          entries that took a position, in order, the wildcard
                         included and unknown names left out
          priority_map   {account id: priority} for each named source, 0 first
          other_priority the priority of every source NOT named, which is the
                         position of the wildcard, or None when there is none
          missing        names that match no M3U account

        Requested 2026-09-24: a user wanted one free provider first and any
        other provider after it without naming them all. Without a wildcard the
        list filters Match and Assign and Preview, so naming only the free
        provider dropped every other one. A wildcard keeps every source and
        places the unnamed ones where it stands: "Free, *" ranks Free first,
        "*, Backup" ranks Backup last. A repeated entry counts once, at its
        first position.
        """
        names, priority_map, missing = [], {}, []
        other_priority = None
        for token in str(selected_m3us_str or "").split(","):
            token = token.strip()
            if not token:
                continue
            if token == cls.M3U_WILDCARD:
                if other_priority is None:
                    other_priority = len(names)
                    names.append(token)
                continue
            if token not in m3u_name_to_id:
                missing.append(token)
                continue
            account_id = m3u_name_to_id[token]
            if account_id in priority_map:
                continue
            priority_map[account_id] = len(names)
            names.append(token)
        return {"names": names, "priority_map": priority_map,
                "other_priority": other_priority, "missing": missing}

    @classmethod
    def _m3u_priority_for(cls, account_id, priorities):
        """Priority of one source. Unnamed sources take the wildcard position,
        or M3U_UNLISTED_PRIORITY when the list has no wildcard."""
        if account_id in priorities["priority_map"]:
            return priorities["priority_map"][account_id]
        if priorities["other_priority"] is not None:
            return priorities["other_priority"]
        return cls.M3U_UNLISTED_PRIORITY

    @classmethod
    def _apply_m3u_priorities(cls, streams, priorities):
        """Stamp _m3u_priority on each stream the list admits and return those.

        Without a wildcard only named sources are admitted, which is the
        long-standing filter. With one, every stream is admitted.
        """
        admitted = []
        for stream in streams:
            account_id = stream.get("m3u_account")
            if (priorities["other_priority"] is None
                    and account_id not in priorities["priority_map"]):
                continue
            stream["_m3u_priority"] = cls._m3u_priority_for(account_id, priorities)
            admitted.append(stream)
        return admitted

    def _resolve_allow_same_name_streams(self, settings):
        """Resolve the opt-in 'allow_same_name_streams' toggle (bug-140)."""
        value = settings.get('allow_same_name_streams', PluginConfig.DEFAULT_ALLOW_SAME_NAME_STREAMS)
        if isinstance(value, str):
            value = value.lower() in ('true', 'yes', '1')
        return bool(value)

    def _resolve_restrict_matching_to_country(self, settings):
        """Resolve the 'restrict_matching_to_country' toggle from LIVE settings.

        bug-158: this was the only boolean in processed_data read raw, while every
        sibling coerces strings — so a stored "false" engaged the filter. Same
        shape as _resolve_prioritize_quality (bug-139): never cache on self.
        """
        value = settings.get('restrict_matching_to_country',
                             PluginConfig.DEFAULT_RESTRICT_MATCHING_TO_COUNTRY)
        if isinstance(value, str):
            value = value.lower() in ('true', 'yes', '1')
        return bool(value)

    def _resolve_group_filter_mode(self, settings, key="group_filter_mode"):
        """Resolve whether a group list names the groups to PROCESS or to SKIP.

        Returns "include" or "exclude", never anything else. Resolve from the LIVE
        settings dict passed to run(), never from self.saved_settings and never
        cached on the instance: that is the bug-139 shape, where a value primed on
        one entry path is read back with getattr on another and silently defaults.

        Anything unrecognized resolves to "include" rather than raising or
        guessing. Include is the pre-existing behavior, so a stored value this
        build does not understand keeps a list of WANTED groups meaning wanted
        instead of inverting it into a list of skipped ones. A key present with the
        value None is the same case: dict.get cannot tell absent from
        present-but-None, and Dispatcharr never prunes a stored setting.
        """
        value = (settings or {}).get(key, PluginConfig.DEFAULT_GROUP_FILTER_MODE)
        if not isinstance(value, str):
            return PluginConfig.DEFAULT_GROUP_FILTER_MODE
        value = value.strip().lower()
        if value not in PluginConfig.GROUP_FILTER_MODES:
            return PluginConfig.DEFAULT_GROUP_FILTER_MODE
        return value

    def _resolve_stream_group_filter_mode(self, settings):
        """Resolve the STREAM-group list's mode. Separate from the channel-group
        mode so excluding a channel group does not also invert the stream-group
        list the user typed."""
        return self._resolve_group_filter_mode(settings, key="stream_group_filter_mode")

    @staticmethod
    def _filter_by_group_ids(items, group_ids, mode, id_key):
        """Keep the items whose `id_key` is in `group_ids` (include mode) or the
        items whose `id_key` is NOT in it (exclude mode). Input order is preserved.

        `id_key` differs by item type: channels carry 'channel_group_id', streams
        carry 'channel_group'.

        An item with no group survives exclude mode and is dropped by include mode,
        which is what each mode means: it is not one of the named groups either way.
        An unrecognized mode filters as include, matching _resolve_group_filter_mode.
        """
        wanted = set(group_ids or ())
        if mode == "exclude":
            return [item for item in items if item.get(id_key) not in wanted]
        return [item for item in items if item.get(id_key) in wanted]

    def _resolve_enabled_databases(self, settings):
        """Resolve which channel databases are enabled from new channel_database select or legacy db_enabled_XX booleans.
        Returns set of enabled country codes (e.g., {'US', 'UK'}) or None for all."""
        db_setting = settings.get("channel_database", "")
        # One value from the 0.33 select, or a comma list written back from the
        # 0.34 pick list (sm_fields.database_text_from_list).
        codes = [c.strip() for c in str(db_setting or "").split(",") if c.strip()]
        if "_all" in codes:
            return None  # None means all enabled
        named = {c.upper() for c in codes if c != "_none"}
        if named:
            return named
        if codes:
            return set()  # only _none: empty set means none enabled
        # Fallback: legacy per-database booleans
        databases = self._get_channel_databases()
        enabled = set()
        for db_info in databases:
            setting_key = f"db_enabled_{db_info['id']}"
            val = settings.get(setting_key, db_info['default'])
            if isinstance(val, str):
                val = val.lower() in ('true', 'yes', '1')
            if val:
                enabled.add(db_info['id'])
        return enabled if enabled else None

    def _resolve_stream_regex_rules(self, settings, setting_key="stream_name_regex_rules"):
        """Parse + gate a [find, replace] regex-rules JSON setting (spec §3/§4).
        `setting_key` defaults to stream_name_regex_rules but any setting using the
        same JSON shape can reuse this parser (e.g. epg_title_cleanup_rules).
        Returns (rules, report): rules = [(compiled, replacement)] that passed
        every gate; report = per-rule {index, pattern, status, detail}.
        Degrade-don't-fail: never raises. Empty/absent setting -> ([], [])."""
        cfg = PluginConfig
        settings = settings if isinstance(settings, dict) else {}
        raw = (settings.get(setting_key) or "").strip()
        if not raw:
            return [], []
        try:
            data = json.loads(raw)
            if not isinstance(data, list):
                raise TypeError("top level must be a JSON array")
        except Exception as e:
            LOGGER.warning(f"[Stream-Mapparr] {setting_key}: invalid JSON - "
                           f"feature disabled: {_exc_label(e)}")
            return [], [{"index": 0, "pattern": raw[:80], "status": "invalid_json_shape",
                         "detail": _exc_label(e)}]

        rules, report = [], []
        for i, entry in enumerate(data):
            def _reject(status, detail, pattern="", i=i):
                report.append({"index": i, "pattern": str(pattern)[:80],
                               "status": status, "detail": detail})
                LOGGER.warning(f"[Stream-Mapparr] regex rule {i + 1} skipped "
                               f"({status}): {detail}")
            if not (isinstance(entry, list) and len(entry) == 2
                    and all(isinstance(x, str) for x in entry)):
                _reject("invalid_json_shape", "each rule must be [\"pattern\", \"replacement\"]")
                continue
            pattern, replacement = entry
            if len(rules) + 1 > cfg.REGEX_RULES_MAX:
                _reject("too_long", f"over the {cfg.REGEX_RULES_MAX}-rule cap", pattern)
                continue
            if len(pattern) > cfg.REGEX_PATTERN_MAX_LEN or len(replacement) > cfg.REGEX_PATTERN_MAX_LEN:
                _reject("too_long", f"pattern/replacement over {cfg.REGEX_PATTERN_MAX_LEN} chars", pattern)
                continue
            if not pattern:
                _reject("empty_pattern", "empty find pattern matches everywhere - rejected")
                continue
            try:
                compiled = re.compile(pattern)
            except re.error as e:
                _reject("compile_error", _exc_label(e), pattern)
                continue
            if _pattern_is_unsafe(pattern):
                _reject("unsafe_pattern",
                        "nested unbounded quantifier or alternation inside +/* can "
                        "backtrack exponentially; rewrite without nesting +/* "
                        "(Python 3.11+: atomic groups (?>...) / possessive a*+)", pattern)
                continue
            report.append({"index": i, "pattern": pattern[:80], "status": "ok", "detail": ""})
            rules.append((compiled, replacement))
        return rules, report

    def _validate_regex_rules_setting(self, settings):
        """Check-list lines for _validate_plugin_settings. Empty setting -> no lines
        (no noise for non-users). Full per-rule detail goes to the log via the
        resolver; the UI toast carries only these summary lines (spec §7)."""
        raw = ((settings or {}).get("stream_name_regex_rules") or "").strip()
        if not raw:
            return []
        rules, report = self._resolve_stream_regex_rules(settings)
        rejected = [r for r in report if r["status"] != "ok"]
        if rejected:
            return [f"❌ Regex rules: {len(rules)} ok, {len(rejected)} rejected (see logs)"]
        return [f"✅ Regex rules: {len(rules)} ok"]

    # ── Newsflasharr notifications ─────────────────────────────────────────
    # All three helper modules are imported lazily. A module-scope import would
    # break Dispatcharr's loader the same way a top-level Django import does.
    # Each is resolved through one accessor so a test can replace it in a single
    # place. The relative import wins inside Dispatcharr; the plain import is
    # the path the test suite takes, which puts the inner folder on sys.path.

    @staticmethod
    def _notify_client():
        """The vendored Newsflasharr caller client."""
        try:
            from . import notify_client
        except ImportError:
            import notify_client
        return notify_client

    @staticmethod
    def _notify_bridge():
        """Stream-Mapparr's emit layer."""
        try:
            from . import notify_bridge
        except ImportError:
            import notify_bridge
        return notify_bridge

    @staticmethod
    def _reports():
        """The report model and renderers."""
        try:
            from . import reports
        except ImportError:
            import reports
        return reports

    def email_report_now_action(self, settings, logger, context=None):
        """Build the report now and queue both files for email, on demand.

        Two deliberate properties:

        It NEVER writes the scheduled-run timestamp. That signal answers whether
        the SCHEDULE is alive, and Newsflasharr's own absence detector cannot
        tell a button press from a scheduled run, so a button able to set it
        would mask a dead scheduler indefinitely.

        It refuses BEFORE doing any work when the mail could not arrive.
        Building a report costs a full matching pass, and a missing routing rule
        is otherwise invisible: the queue write succeeds and the mail is simply
        delivered somewhere else.

        The work runs in a background thread. The plugin runs under gevent,
        where a matching pass inside the request would freeze the whole worker
        rather than just this request.
        """
        try:
            bridge = self._notify_bridge()
            if not bridge.is_enabled(settings):
                return {"status": "error",
                        "error": "Send notifications to Newsflasharr is switched off, "
                                 "so there is nothing to email with."}

            problems = self._newsflasharr_readiness()
            if problems:
                return {"status": "error",
                        "error": "Report not queued. " + " ".join(problems)}

            # Force a send regardless of the Email A Report After setting:
            # pressing the button IS the request. dry_run_mode is forced on so
            # the button reports on the current state without changing any
            # stream assignment. is_scheduled stays False throughout, so the
            # scheduled-run timestamp is never touched.
            forced = dict(settings)
            forced["dry_run_mode"] = True
            forced["notify_report_on"] = "every_run"

            def _runner():
                lock_acquired = False
                try:
                    # Take the same operation lock the dispatcher would, so this
                    # cannot run alongside a Match and Assign pass.
                    if not self._acquire_operation_lock("email_report_now", logger):
                        logger.error("[Stream-Mapparr] Email Report Now: another "
                                     "operation is already running")
                        return
                    lock_acquired = True
                    self.add_streams_to_channels_action(forced, logger)
                except Exception as e:
                    logger.error(f"[Stream-Mapparr] Email Report Now failed: {_exc_label(e)}")
                finally:
                    if lock_acquired:
                        self._release_operation_lock(logger)

            threading.Thread(target=_runner, name="stream-mapparr-email-report",
                             daemon=True).start()
            return {"status": "success",
                    "message": "Building the report now. Both files will be queued "
                               "for email when it finishes. Queued means written to "
                               "Newsflasharr's queue, not yet in your inbox. Watch "
                               "the Docker logs for the result."}
        except Exception as e:
            logger.error(f"[Stream-Mapparr] Email Report Now failed: {_exc_label(e)}")
            return {"status": "error", "error": f"Email Report Now failed: {_exc_label(e)}"}

    def _report_delivery_gap(self, settings):
        """Return a plain warning when the report settings cannot produce a report.

        Measured on this installation on 2026-09-05: notifications were on and
        the report trigger was set to every run, and no report had been produced
        since 10 August. Nothing was broken. The emailed report is built at
        exactly ONE place, inside add_streams_to_channels_action, and the
        schedule here runs Sort Alternate Streams only, so the setting could
        never do anything and nothing said so.

        _newsflasharr_readiness made that worse rather than catching it: it
        checks DELIVERY, found it healthy, and reported that reports route to
        email. True, and misleading, because no report was ever going to be
        handed over to be delivered.

        Reported as a warning, never an error. Running Sort on a schedule while
        keeping notifications on for manual runs is a legitimate choice, and
        Validate Settings must not call a deliberate configuration a failure.
        """
        bridge = self._notify_bridge()
        if not bridge.is_enabled(settings):
            return None
        trigger = bridge.resolve_report_trigger(settings)
        if trigger == "never":
            return None

        # Absent means the scheduled run WOULD match: the scheduler itself
        # defaults this to True, so the default has to agree with it or this
        # warns about a schedule that is in fact fine.
        if self._get_bool_setting(settings, "scheduled_match_streams", True):
            return None

        if trigger == "scheduled":
            return ("Email A Report After is set to scheduled runs, but the schedule does "
                    "not run Match and Assign, and only Match and Assign builds the report. "
                    "No report will be sent.")

        # Trigger is every run. A manual Match and Assign still sends one, so the
        # wording must not claim nothing will ever arrive.
        if str(settings.get("scheduled_times") or "").strip():
            return ("The schedule runs Sort Alternate Streams only, and only Match and "
                    "Assign builds the report, so a scheduled run sends nothing. Running "
                    "Match and Assign by hand still sends one.")
        return None

    def _newsflasharr_readiness(self):
        """Everything that must be true for an emailed report to actually arrive.

        Read-only on another plugin's configuration row, which is allowed;
        nothing here writes. Returns a list of blocking problems, empty when the
        path is clear.

        This exists because every one of these failures is otherwise invisible
        from this side. A missing routing rule in particular: the spool write
        succeeds, Newsflasharr records a delivery, and the mail is simply sent
        somewhere other than the inbox.

        Never echo a settings VALUE here. smtp_password is one of the keys being
        checked and only its presence is ever reported.
        """
        bridge = self._notify_bridge()
        try:
            from apps.plugins.models import PluginConfig as StoredPluginConfig
        except Exception:
            return ["Cannot reach Dispatcharr's plugin registry to check Newsflasharr."]
        try:
            row = StoredPluginConfig.objects.filter(key="newsflasharr").first()
        except Exception as e:
            return [f"Could not read Newsflasharr's configuration: {_exc_label(e)}"]
        if row is None:
            return ["Newsflasharr is not installed, and it is what actually sends the mail."]

        problems = []
        if not getattr(row, "enabled", False):
            problems.append("Newsflasharr is installed but not enabled.")
        nf_settings = row.settings if isinstance(getattr(row, "settings", None), dict) else {}
        missing = [k for k in bridge.SMTP_REQUIRED
                   if not str(nf_settings.get(k) or "").strip()]
        if missing:
            problems.append("Newsflasharr's SMTP is not fully configured (missing: "
                            + ", ".join(missing) + ").")
        elif not bridge.routes_to_smtp(nf_settings):
            problems.append(
                f"Newsflasharr has no routing rule sending {bridge.SOURCE}'s "
                f"{bridge.EVENT} to smtp, and smtp is not among its default "
                "channels, so the report would be delivered somewhere else.")
        return problems

    def _build_and_emit_reports(self, settings, logger, report_channels,
                                account_names, *, is_scheduled):
        """Build both report files and emit one notification per file.

        Never raises. Reporting is not the plugin's real work, and a failure
        here must not be thrown into the run that produced the data. Returns the
        emit result dict so a caller can surface it.

        The report is emitted only after the files are confirmed written: a
        green task result does not prove an artifact exists on disk.
        """
        try:
            bridge = self._notify_bridge()
            allowed, reason = bridge.should_emit(settings, is_scheduled)
            if not allowed:
                # Do not pay for building a report nobody will receive.
                return {"sent": 0, "skipped_reason": reason}
            reports = self._reports()
            now = time.time()
            written = reports.write_report(
                reports.build_model(report_channels, account_names, settings, now,
                                    version=PluginConfig.PLUGIN_VERSION,
                                    plugin_dir=os.path.dirname(__file__)),
                PluginConfig.REPORT_DIR, now)
            if written.get("error"):
                logger.warning(f"[Stream-Mapparr] Report not written: {written['error']}")
                return {"sent": 0, "skipped_reason": written["error"]}
            outcome = bridge.emit_reports(
                self._notify_client().notify, settings, written,
                is_scheduled=is_scheduled)
            logger.info(f"[Stream-Mapparr] Report: {outcome['sent']} notification(s) "
                        f"queued for delivery")
            return outcome
        except Exception as e:
            logger.warning(f"[Stream-Mapparr] Report emit suppressed: {_exc_label(e)}")
            return {"sent": 0,
                    "skipped_reason": f"the report path raised and was contained: {_exc_label(e)}"}

    # ── EPG-aware placeholder matching ─────────────────────────────────────
    # Some providers give PPV/event slots generic placeholder names (channel AND
    # raw stream) while the real event title only ever lives in EPG programme
    # data. These helpers resolve a placeholder name to its currently-airing EPG
    # title for MATCHING PURPOSES ONLY — Channel.name/Stream.name are never
    # written to.

    def _resolve_epg_placeholder_patterns(self, settings):
        """Parse + compile the epg_placeholder_name_patterns setting (one regex
        per line or comma-separated, blank entries ignored). Same safety gate as
        _resolve_stream_regex_rules — a bare re.compile() here would let a
        catastrophic-backtracking pattern through a second door, and this one
        runs .fullmatch() against every stream name in the pass, in a
        non-yielding uWSGI/gevent worker (review finding: ^(a+)+$ measured at
        3s against a single 27-char name). Degrade-don't-fail: an invalid,
        unsafe, or over-length pattern is logged and skipped rather than
        raising or being silently accepted. Empty or absent setting -> []."""
        cfg = PluginConfig
        settings = settings if isinstance(settings, dict) else {}
        raw = (settings.get("epg_placeholder_name_patterns") or "").strip()
        if not raw:
            return []
        compiled = []
        for pattern in raw.replace(",", "\n").splitlines():
            pattern = pattern.strip()
            if not pattern:
                continue
            if len(compiled) + 1 > cfg.REGEX_RULES_MAX:
                LOGGER.warning(f"[Stream-Mapparr] epg_placeholder_name_patterns: "
                               f"over the {cfg.REGEX_RULES_MAX}-pattern cap, skipping {pattern!r}")
                continue
            if len(pattern) > cfg.REGEX_PATTERN_MAX_LEN:
                LOGGER.warning(f"[Stream-Mapparr] epg_placeholder_name_patterns: "
                               f"pattern over {cfg.REGEX_PATTERN_MAX_LEN} chars, skipping {pattern!r}")
                continue
            try:
                candidate = re.compile(pattern, re.IGNORECASE)
            except re.error as e:
                LOGGER.warning(f"[Stream-Mapparr] epg_placeholder_name_patterns: "
                               f"skipping invalid pattern {pattern!r}: {_exc_label(e)}")
                continue
            if _pattern_is_unsafe(pattern):
                LOGGER.warning(f"[Stream-Mapparr] epg_placeholder_name_patterns: "
                               f"skipping unsafe pattern {pattern!r} — nested unbounded "
                               f"quantifier or alternation inside +/* can backtrack "
                               f"exponentially; rewrite without nesting +/* "
                               f"(Python 3.11+: atomic groups (?>...) / possessive a*+)")
                continue
            compiled.append(candidate)
        return compiled

    def _is_epg_placeholder_name(self, name, patterns):
        """True if `name` fully matches one of the configured placeholder
        patterns — i.e. it's a generic provider slot name eligible for EPG
        substitution. fullmatch (not search): this setting decides eligibility
        for the WHOLE name, so an unanchored user pattern shouldn't match a
        mere substring anywhere in it. All shipped defaults are already
        ^...$-anchored, so this is a no-op against them."""
        if not name or not patterns:
            return False
        return any(p.fullmatch(name) for p in patterns)

    # Matches the trailing "at HH:MMAM/PM on Mon D" clause a provider appends to a
    # still-WAITING placeholder title ("Next Event: X at 05:00PM on Aug 5") -- see
    # _epg_next_event_date_is_today. Deliberately does NOT require a "Next Event:"
    # prefix: the date clause itself is the signal, regardless of wrapper wording.
    _EPG_NEXT_EVENT_DATE_RE = re.compile(
        r'\bat\s+\d{1,2}:\d{2}\s*[AP]M\s+on\s+([A-Za-z]{3,9}\s+\d{1,2})\s*$', re.IGNORECASE)

    # Recognized month-name formats for the captured "Mon D" / "Month D" clause.
    # Tried in order; both accept 1- or 2-digit days (CPython strptime is
    # lenient on %d input, unlike strftime's always-zero-padded output), so
    # "Aug 5", "Aug 05", "August 5" and "August 05" all parse to the same date.
    _EPG_NEXT_EVENT_DATE_FORMATS = ("%b %d %Y", "%B %d %Y")

    def _epg_local_now(self):
        """Current time in Dispatcharr's user-configured timezone (General
        Settings -> Time Zone), NOT Django's active timezone. Django's active
        timezone is settings.TIME_ZONE (UTC in Dispatcharr) — a plugin never
        sees the per-request timezone activation Django applies in the normal
        request path, so timezone.localtime() silently returns UTC regardless
        of what the user configured. Same pytz.timezone(...) + datetime.now(tz)
        idiom the scheduler already uses (_start_background_scheduler_locked).
        Falls back to UTC on any error, matching _dispatcharr_timezone's own
        fail-safe."""
        try:
            return datetime.now(pytz.timezone(self._dispatcharr_timezone()))
        except Exception:
            return datetime.now(pytz.utc)

    def _epg_next_event_date_is_today(self, title):
        """A "Next Event: X at TIME on DATE" placeholder can stay the CURRENTLY
        ACTIVE ProgramData row for days -- the guide's own "what's coming up"
        block just keeps pointing at whatever is next, however far off (live data:
        84 such rows active at once, most dated a week or more out). Stripping the
        "at TIME on DATE" clause and returning the bare title (the existing
        cleanup-rules behavior) would report that future event as though it were
        happening today. True when `title` carries no such date clause at all
        (nothing to validate -- a live, unwrapped title like "WWE MONDAY NIGHT RAW
        ᴺᵉʷ" is exactly what a real live event looks like once the
        provider flips it from the waiting placeholder) or when the embedded date
        is today's date (compared as an actual (month, day) pair, not a string —
        "August 5" and "Aug 05" both mean the same day as "Aug 5"); False only
        when a date IS embedded, parses, and is not today. An embedded date that
        doesn't parse against either recognized format is logged (so a provider
        using an unrecognized month convention shows up instead of silently
        losing every match) and treated permissively, same as no date at all.
        """
        m = self._EPG_NEXT_EVENT_DATE_RE.search(title or '')
        if not m:
            return True
        today = self._epg_local_now()
        captured = m.group(1).strip()
        for fmt in self._EPG_NEXT_EVENT_DATE_FORMATS:
            try:
                parsed = datetime.strptime(f"{captured} {today.year}", fmt)
            except ValueError:
                continue
            return (parsed.month, parsed.day) == (today.month, today.day)
        LOGGER.debug(f"[Stream-Mapparr] Next Event date clause {captured!r} did not "
                     f"match a recognized month format — treating as today")
        return True

    def _resolve_current_epg_title_for_epg_data_id(self, epg_data_id, cleanup_rules, skip_titles,
                                                    epg_title_cache=None):
        """Shared primitive: look up the programme currently airing on the given
        EPGData id (start_time <= now < end_time), clean its title, and return it
        — or None if there's no current programme, the cleaned title is empty, it
        matches a configured skip title (idle/no-signal placeholder), or it's a
        "Next Event: X at TIME on DATE" placeholder whose date isn't today (bug:
        such placeholders can stay "current" for days -- see
        _epg_next_event_date_is_today).

        `epg_title_cache`, when provided, is a dict the caller keeps for the
        duration of one matching pass, keyed by epg_data_id — a cache HIT
        (including a cached None) returns immediately, before this function
        does anything else, since a cached entry already reflects every gate
        below. Without this, the same currently-airing ProgramData row gets
        re-queried once per channel group that considers it, however many
        times that is in a pass (review finding: ~8600 synchronous ORM
        queries in one run on a 1440-channel instance, inside a
        non-yielding greenlet). Default None preserves the exact old
        per-call behavior for any caller that doesn't pass one."""
        if not epg_data_id:
            return None
        if epg_title_cache is not None and epg_data_id in epg_title_cache:
            return epg_title_cache[epg_data_id]
        try:
            from apps.epg.models import ProgramData
            now = timezone.now()
            title = (ProgramData.objects
                     .filter(epg_id=epg_data_id, start_time__lte=now, end_time__gt=now)
                     .order_by('start_time')
                     .values_list('title', flat=True)
                     .first())
        except Exception as e:
            LOGGER.debug(f"[Stream-Mapparr] EPG lookup failed for epg_data_id={epg_data_id}: {_exc_label(e)}")
            if epg_title_cache is not None:
                epg_title_cache[epg_data_id] = None
            return None
        result = None
        if title and self._epg_next_event_date_is_today(title):
            cleaned = title
            for compiled, replacement in cleanup_rules:
                try:
                    cleaned = compiled.sub(replacement, cleaned)
                except Exception:
                    continue
            cleaned = cleaned.strip()
            if cleaned and not (skip_titles and cleaned.lower() in skip_titles):
                result = cleaned
        if epg_title_cache is not None:
            epg_title_cache[epg_data_id] = result
        return result

    def _resolve_current_epg_title_for_channel(self, channel, cleanup_rules, skip_titles,
                                                epg_title_cache=None):
        """Channel-side case: a Channel has a direct epg_data FK."""
        return self._resolve_current_epg_title_for_epg_data_id(
            channel.get('epg_data_id'), cleanup_rules, skip_titles, epg_title_cache)

    def _resolve_current_epg_title_for_stream(self, stream, cleanup_rules, skip_titles, epg_data_id_cache,
                                               epg_title_cache=None):
        """Stream-side case — the concrete scenario this feature exists for: a
        Stream has no direct epg_data FK, only a tvg_id string that has to be
        joined against EPGData.tvg_id. `epg_data_id_cache` is a dict the caller
        keeps for the duration of one matching pass so repeated/blank tvg_ids
        don't re-query. `epg_title_cache` — see
        _resolve_current_epg_title_for_epg_data_id — separately memoizes the
        currently-airing title per epg_data_id, once that's resolved."""
        tvg_id = (stream.get('tvg_id') or '').strip()
        if not tvg_id:
            return None
        if tvg_id in epg_data_id_cache:
            epg_data_id = epg_data_id_cache[tvg_id]
        else:
            try:
                from apps.epg.models import EPGData
                epg_data_id = EPGData.objects.filter(tvg_id=tvg_id).values_list('id', flat=True).first()
            except Exception as e:
                LOGGER.debug(f"[Stream-Mapparr] EPGData lookup failed for tvg_id={tvg_id}: {_exc_label(e)}")
                epg_data_id = None
            epg_data_id_cache[tvg_id] = epg_data_id
        if not epg_data_id:
            return None
        return self._resolve_current_epg_title_for_epg_data_id(
            epg_data_id, cleanup_rules, skip_titles, epg_title_cache)

    def _resolve_epg_matching_settings(self, settings):
        """Resolve the epg_* settings once per pass into the dict consumed by both
        _apply_epg_resolution_to_streams (stream side) and _match_streams_to_channel
        (channel side, via its epg_settings= param) — same pre-resolve-once-before-
        the-loop convention as ignore_tags/current_threshold/etc."""
        settings = settings if isinstance(settings, dict) else {}
        enabled = self._get_bool_setting(settings, 'epg_placeholder_matching_enabled',
                                          PluginConfig.DEFAULT_EPG_PLACEHOLDER_MATCHING_ENABLED)
        patterns = self._resolve_epg_placeholder_patterns(settings) if enabled else []
        cleanup_rules, _ = self._resolve_stream_regex_rules(settings, setting_key="epg_title_cleanup_rules")
        # is-None guards on these three (not just a .get(key, DEFAULT) default): the
        # DEFAULT only applies when the key is ABSENT. If Dispatcharr ever persists
        # the key with an explicit None value, .get() returns None (not the
        # default) and .split(",") on it raises -- review note (previously only
        # epg_channel_schedule_cleanup_rules had this guard; now all three match).
        raw_skip_titles = settings.get("epg_skip_titles")
        if raw_skip_titles is None:
            raw_skip_titles = PluginConfig.DEFAULT_EPG_SKIP_TITLES
        skip_titles = {t.strip().lower() for t in raw_skip_titles.split(",") if t.strip()}
        raw_channel_cleanup = settings.get("epg_channel_schedule_cleanup_rules")
        if raw_channel_cleanup is None:
            raw_channel_cleanup = PluginConfig.DEFAULT_EPG_CHANNEL_SCHEDULE_CLEANUP_RULES
        channel_schedule_cleanup_rules, _ = self._resolve_stream_regex_rules(
            {"epg_channel_schedule_cleanup_rules": raw_channel_cleanup},
            setting_key="epg_channel_schedule_cleanup_rules")
        raw_watch_source_streams = settings.get("epg_watch_source_streams")
        if raw_watch_source_streams is None:
            raw_watch_source_streams = PluginConfig.DEFAULT_EPG_WATCH_SOURCE_STREAMS
        watch_source_stream_names = {
            n.strip().lower() for n in raw_watch_source_streams.split(",") if n.strip()
        }
        return {
            "enabled": enabled and bool(patterns),
            "patterns": patterns,
            "cleanup_rules": cleanup_rules,
            "skip_titles": skip_titles,
            "channel_schedule_cleanup_rules": channel_schedule_cleanup_rules,
            "watch_source_stream_names": watch_source_stream_names,
        }

    def _apply_epg_resolution_to_streams(self, streams, settings, logger=None, epg_title_cache=None):
        """Stamp stream['match_name'] with the currently-airing EPG programme
        title for any stream whose raw name matches a configured placeholder
        pattern. Runs AFTER _apply_regex_rules_to_streams in the same pass and
        overrides its result for placeholder streams only — regex cleanup and EPG
        resolution are complementary: EPG is the stronger signal when a
        placeholder slot actually has one. Never mutates stream['name']; every
        other consumer (ordering, quality sort, CSV/display) keeps reading the
        literal name. Degrade-don't-fail throughout — a lookup failure just
        leaves that stream on whatever match_name it already had.

        Same runtime containment as _apply_regex_rules_to_streams (review
        finding: this loop calls _is_epg_placeholder_name — a regex fullmatch —
        against every stream name, with none of that containment, inside a
        uWSGI/gevent worker that never yields mid-match): an input length cap,
        a cumulative wall-clock budget that disables further matching for the
        rest of the pass, and cooperative time.sleep(0) yields. No output-
        growth cap here since this loop only matches, it never substitutes."""
        cfg = PluginConfig
        epg_settings = self._resolve_epg_matching_settings(settings)
        if not epg_settings["enabled"]:
            return {"resolved": 0, "checked": 0}
        patterns = epg_settings["patterns"]
        cleanup_rules = epg_settings["cleanup_rules"]
        skip_titles = epg_settings["skip_titles"]
        epg_data_id_cache = {}
        resolved = 0
        checked = 0
        skipped_long = 0
        budget_tripped = False
        deadline = time.monotonic() + cfg.REGEX_PASS_BUDGET_S
        for i, s in enumerate(streams):
            if i and i % cfg.REGEX_YIELD_EVERY == 0:
                time.sleep(0)  # gevent: yield the worker between batches
            if budget_tripped:
                continue
            if time.monotonic() >= deadline:
                budget_tripped = True
                continue
            raw_name = s.get("name") or ""
            if len(raw_name) > cfg.REGEX_NAME_MAX_LEN:
                skipped_long += 1
                continue
            if not self._is_epg_placeholder_name(raw_name, patterns):
                continue
            checked += 1
            title = self._resolve_current_epg_title_for_stream(
                s, cleanup_rules, skip_titles, epg_data_id_cache, epg_title_cache)
            if title:
                s["match_name"] = title
                resolved += 1
        if logger and (checked or skipped_long or budget_tripped):
            logger.info(f"[Stream-Mapparr] EPG placeholder matching: {resolved}/{checked} "
                        f"placeholder stream(s) resolved to a current EPG title"
                        + (f", {skipped_long} name(s) over {cfg.REGEX_NAME_MAX_LEN} chars skipped"
                           if skipped_long else "")
                        + (", TIME BUDGET EXCEEDED - matching disabled for the rest of this run"
                           if budget_tripped else ""))
        return {"resolved": resolved, "checked": checked}

    def _initialize_fuzzy_matcher(self, match_threshold=85):
        """Initialize the fuzzy matcher with configured threshold."""
        if self.fuzzy_matcher is None:
            try:
                plugin_dir = os.path.dirname(__file__)
                self.fuzzy_matcher = FuzzyMatcher(
                    plugin_dir=plugin_dir,
                    match_threshold=match_threshold,
                    logger=LOGGER
                )
                LOGGER.debug(f"[Stream-Mapparr] Initialized FuzzyMatcher with threshold: {match_threshold}")
            except Exception as e:
                LOGGER.warning(f"[Stream-Mapparr] Failed to initialize FuzzyMatcher: {_exc_label(e)}")
                self.fuzzy_matcher = None

    def _build_alias_map(self, settings, country):
        """Merge built-in US aliases + ALIAS_COUNTRY_OVERRIDES[country] + custom_aliases.

        Custom user aliases (JSON object; a bare string is accepted as a single
        alias) are merged last and win. Malformed/invalid input is logged and
        ignored — never raised into the match loop.

        Note: ALIAS_COUNTRY_OVERRIDES is the alias-matching country scaffold from
        aliases.py — distinct from country.py's country-code detection helpers
        (_channel_country_code / _stream_country_code, bug-158).
        """
        alias_map = {k: list(v) for k, v in CHANNEL_ALIASES.items()}

        # `country` is the channel_database setting: one code, "_all", "_none",
        # or a comma list from the 0.34 pick list; every listed code is merged.
        for code in str(country or "").split(","):
            code = code.strip().upper()
            if not code:
                continue
            for k, v in ALIAS_COUNTRY_OVERRIDES.get(code, {}).items():
                alias_map[k] = list(dict.fromkeys(alias_map.get(k, []) + list(v)))

        custom_str = (settings.get("custom_aliases") or "").strip()
        if custom_str:
            usable, problem, skipped = self._parse_custom_aliases(custom_str)
            if problem:
                LOGGER.warning(f"[Stream-Mapparr] custom_aliases ignored: {problem}")
            for k, reason in skipped:
                LOGGER.warning(f"[Stream-Mapparr] custom_aliases: ignoring '{k}' - {reason}")
            for k, clean in usable.items():
                if k in alias_map:
                    alias_map[k] = list(dict.fromkeys(alias_map[k] + clean))
                else:
                    alias_map[k] = clean
            if not problem:
                LOGGER.info(f"[Stream-Mapparr] Merged {len(usable)} custom alias entries")

        return alias_map

    @staticmethod
    def _parse_custom_aliases(custom_str):
        """Parse the Custom Aliases box. Returns (usable, problem, skipped).

        usable maps each channel name to its cleaned alias list. problem is None,
        or one sentence saying why NOTHING in the box can be used. skipped lists
        (channel name, reason) for entries dropped from an otherwise valid object.

        _build_alias_map and Validate Settings both read the box through this one
        function, so the count Validate Settings reports is the count the matcher
        merges. A user on 2026-09-25 wrote a list of one-key objects instead of
        one object; the matcher dropped all of it and only the container log said
        so.
        """
        try:
            custom = json.loads(custom_str)
        except (json.JSONDecodeError, ValueError) as e:
            detail = (f"{e.msg} at line {e.lineno} column {e.colno}"
                      if isinstance(e, json.JSONDecodeError) else _exc_label(e))
            return {}, f"not valid JSON ({detail})", []
        if isinstance(custom, list):
            return {}, ("the box holds a list. Put every channel in one object, "
                        'like {"Channel A": ["alias"], "Channel B": ["alias"]}'), []
        if not isinstance(custom, dict):
            return {}, "the box must hold a JSON object", []

        usable, skipped = {}, []
        for k, v in custom.items():
            if isinstance(v, str):
                aliases = [v]
            elif isinstance(v, list):
                aliases = v
            else:
                skipped.append((k, "value must be a string or list"))
                continue
            clean = [a.strip() for a in aliases if isinstance(a, str) and a.strip()]
            if not clean:
                skipped.append((k, "no alias listed"))
                continue
            usable[k] = clean
        return usable, None, skipped

    def _validate_custom_aliases_setting(self, settings):
        """Check-list lines for _validate_plugin_settings. Empty setting -> no lines.

        Every problem is a warning, never an error: the matcher carries on with
        the built-in aliases when the box is unusable, and an error here would
        make Match and Assign refuse to load channels over a formatting mistake.
        """
        raw = ((settings or {}).get("custom_aliases") or "").strip()
        if not raw:
            return []
        usable, problem, skipped = self._parse_custom_aliases(raw)
        if problem:
            return [f"⚠ Custom Aliases: none are used, {problem}"]
        if not skipped:
            return [f"✅ Custom Aliases ({len(usable)} channel(s))"]
        shown = [f"'{k}' ({reason})" for k, reason in skipped[:3]]
        more = len(skipped) - len(shown)
        tail = f", and {more} more" if more else ""
        total = len(usable) + len(skipped)
        return [f"⚠ Custom Aliases: {len(usable)} of {total} used, ignored "
                f"{', '.join(shown)}{tail}"]

    def _collect_alias_streams(self, channel_name, working_streams, ignore_tags,
                               ignore_quality, ignore_regional, ignore_geographic, ignore_misc):
        """Return stream dicts whose name exact-normalizes to an alias variant of
        channel_name. Empty when the matcher or alias map is unavailable."""
        alias_map = getattr(self, "_alias_map", None)
        if not self.fuzzy_matcher or not alias_map:
            return []
        stream_names = [_mname(s) for s in working_streams]
        hit_names = set(self.fuzzy_matcher.alias_lookup(
            channel_name, stream_names, alias_map, ignore_tags,
            ignore_quality=ignore_quality, ignore_regional=ignore_regional,
            ignore_geographic=ignore_geographic, ignore_misc=ignore_misc))
        if not hit_names:
            return []
        return [s for s in working_streams if _mname(s) in hit_names]

    # A channel name that cleans down to fewer tokens than this is too generic
    # to safely force-include a watched stream on ("Max", "Live", "News" would
    # each swallow a large fraction of any watched stream's daily programming)
    # -- the same shape of over-match this file already hit once (bug: 130
    # streams over-matched on a shared idle EPG title) arriving from a
    # different angle. Cheap insurance; review note.
    _EPG_WATCH_MIN_CHANNEL_TOKENS = 2

    def _collect_epg_watch_streams(self, channel_name, working_streams, epg_settings,
                                    ignore_tags, ignore_quality, ignore_regional,
                                    ignore_geographic, ignore_misc, epg_title_cache=None):
        """Force-include streams from `epg_settings['watch_source_stream_names']` whose
        CURRENT EPG programme title contains the full target channel name — the
        "ESPN airs a WWE SummerSlam pre-show" case, where the real event never gets
        its own dedicated placeholder stream and only ever shows up as time-boxed
        programming on a real, permanently-named channel.

        Deliberately NOT handled via _apply_epg_resolution_to_streams / match_name:
        that would overwrite the watched stream's own identity (ESPN's match_name
        would stop being "ESPN"), breaking its own literal-name matching for
        whatever channel is actually named "ESPN". This instead works exactly like
        _collect_alias_streams -- an independent force-include list the caller
        merges in -- so a watched stream keeps matching its own channel by name AND
        can additionally surface here, without either use touching the other.

        Full string similarity (calculate_similarity) is deliberately NOT the gate
        here: a real programme title is typically the target name plus extra
        promotional wrapping ("WWE SummerSlam Special", "Countdown to SummerSlam
        Saturday 2026"), which dilutes a whole-string ratio below any reasonable
        threshold even for a correct hit (measured as low as 63% against a 70%
        threshold for a real, current match). Token CONTAINMENT -- every cleaned
        channel-name token must appear in the cleaned programme title -- is the
        right signal for "is this target's event airing on this real channel right
        now": it correctly accepted "WWE SummerSlam Special" and rejected weaker
        variants that dropped the "WWE" token, using the exact same cleaning path
        (_clean_channel_name) as every other comparison in this file so tag/quality
        handling stays consistent.

        Below `_EPG_WATCH_MIN_CHANNEL_TOKENS` cleaned tokens, a channel name is
        too generic to safely gate on containment alone (review note: "Max",
        "Live", "News" would each force-include on a large fraction of a
        watched stream's daily programming) — the same shape of over-match
        this file already hit once from a different angle (bug-140-adjacent:
        a shared idle EPG title over-matched 130 streams).

        `epg_title_cache`, when provided by the caller, memoizes the resolved
        current title per EPG record id across the whole run (see
        _resolve_current_epg_title_for_epg_data_id) — this function is called
        once per channel group, so without it every watched stream's current
        title is re-queried once per group.
        """
        watch_names = epg_settings.get('watch_source_stream_names') if epg_settings else None
        if not watch_names:
            return []
        channel_tokens = set(self._clean_channel_name(
            channel_name, ignore_tags, ignore_quality, ignore_regional,
            ignore_geographic, ignore_misc).lower().split())
        if len(channel_tokens) < self._EPG_WATCH_MIN_CHANNEL_TOKENS:
            return []
        cleanup_rules = epg_settings.get('cleanup_rules', [])
        skip_titles = epg_settings.get('skip_titles', set())
        epg_data_id_cache = {}
        hits = []
        for stream in working_streams:
            if (stream.get('name') or '').strip().lower() not in watch_names:
                continue
            title = self._resolve_current_epg_title_for_stream(
                stream, cleanup_rules, skip_titles, epg_data_id_cache, epg_title_cache)
            if not title:
                continue
            title_tokens = set(self._clean_channel_name(
                title, ignore_tags, ignore_quality, ignore_regional,
                ignore_geographic, ignore_misc).lower().split())
            if channel_tokens.issubset(title_tokens):
                hits.append(stream)
        return hits

    def _ensure_matcher_and_aliases(self, settings):
        """Make the fuzzy matcher and alias map available regardless of entry path.

        run() initializes both before dispatching actions, but the background
        scheduler calls the matching actions DIRECTLY (bypassing run()), so a
        cold scheduled run would otherwise have no matcher and no aliases.
        Idempotent: only initializes what is missing, never clobbers existing state.
        """
        if self.fuzzy_matcher is None:
            self._initialize_fuzzy_matcher(self._resolve_match_threshold(settings))
        if getattr(self, "_alias_map", None) is None:
            self._alias_map = self._build_alias_map(settings, settings.get("channel_database"))

    # =========================================================================
    # ORM HELPER METHODS - Direct database access (replaces HTTP API methods)
    # =========================================================================

    def _get_all_profiles(self, logger):
        """Fetch all channel profiles via Django ORM."""
        return list(ChannelProfile.objects.all().values('id', 'name'))

    def _get_all_groups(self, logger):
        """Fetch all channel groups via Django ORM."""
        return list(ChannelGroup.objects.all().values('id', 'name'))

    def _get_all_channels(self, logger):
        """Fetch all channels via Django ORM."""
        # 'epg_data_id' is fetched for EPG-aware placeholder matching (resolves a
        # placeholder-named channel's currently airing programme title).
        fields = ['id', 'name', 'channel_number', 'channel_group_id', 'channel_group__name',
                  'epg_data_id']
        # Include attached_channel_id if the model has it (used by visibility management)
        try:
            Channel._meta.get_field('attached_channel')
            fields.append('attached_channel_id')
        except Exception:
            pass
        return list(Channel.objects.select_related('channel_group').all().values(*fields))

    def _get_all_streams(self, logger):
        """Fetch all streams via Django ORM, returning dicts compatible with existing processing logic."""
        # 'url' is fetched for the allow_same_name_streams dedup key (bug-140).
        # 'tvg_id' is fetched for EPG-aware placeholder matching (a Stream has no direct
        # epg_data FK like Channel does, so its EPG data is looked up via tvg_id).
        return list(Stream.objects.all().values(
            'id', 'name', 'm3u_account', 'url', 'channel_group', 'channel_group__name', 'tvg_id'
        ))

    def _get_all_m3u_accounts(self, logger):
        """Fetch all M3U accounts via Django ORM."""
        from apps.m3u.models import M3UAccount
        return list(M3UAccount.objects.all().values('id', 'name'))

    # An M3U source name is often the provider's host name, and users paste the
    # log into support threads, so log lines give the account id instead.
    def _m3u_label_for_log(self, name, logger):
        try:
            for account in self._get_all_m3u_accounts(logger):
                if account["name"] == name:
                    return f"source {account['id']}"
        except Exception as e:
            logger.debug(f"[Stream-Mapparr] Could not look up the M3U source id: {_exc_label(e)}")
        return "an unknown source"

    @classmethod
    def _m3u_order_for_log(cls, names, name_to_id):
        return ", ".join(
            ("every other source" if name == cls.M3U_WILDCARD else f"source {name_to_id[name]}")
            + f" (priority {idx})" for idx, name in enumerate(names))

    @staticmethod
    def _m3u_missing_positions(selected_m3us_str, missing):
        """Positions, from 1, of the typed entries that match no source."""
        return ", ".join(str(i) for i, token in enumerate(selected_m3us_str.split(","), 1)
                         if token.strip() in missing)

    def _get_stream_groups(self, logger):
        """Fetch distinct stream group titles via Django ORM."""
        group_titles = Stream.objects.values_list('channel_group__name', flat=True).distinct()
        return [g for g in group_titles if g]

    def _trigger_frontend_refresh(self, settings, logger):
        """Trigger frontend channel list refresh via WebSocket"""
        try:
            send_websocket_update('updates', 'update', {
                "type": "plugin",
                "plugin": self.name,
                "message": "Channels updated"
            })
            logger.info("[Stream-Mapparr] Frontend refresh triggered via WebSocket")
            return True
        except Exception as e:
            logger.warning(f"[Stream-Mapparr] Could not trigger frontend refresh: {_exc_label(e)}")
        return False

    @staticmethod
    def _parse_tags(tags_str):
        """Parse comma-separated tags with support for quoted strings."""
        if not tags_str or not tags_str.strip():
            return []

        tags = []
        current_tag = []
        in_quote = None  # None, '"', or "'"
        i = 0

        while i < len(tags_str):
            char = tags_str[i]

            # Handle quote start/end
            if char in ('"', "'") and (in_quote is None or in_quote == char):
                if in_quote is None:
                    in_quote = char  # Start quote
                else:
                    in_quote = None  # End quote
                i += 1
                continue

            # Handle comma (separator) outside of quotes
            if char == ',' and in_quote is None:
                tag = ''.join(current_tag)
                tag = tag.strip()
                if tag:
                    tags.append(tag)
                current_tag = []
                i += 1
                continue

            # Regular character
            current_tag.append(char)
            i += 1

        # Add final tag
        if current_tag or in_quote is not None:
            tag = ''.join(current_tag)
            if in_quote is None:
                tag = tag.strip()
            if tag:
                tags.append(tag)

        return tags

    def _zone_routed_map(self, channels, ignore_tags, ignore_quality, ignore_regional,
                         ignore_geographic, ignore_misc):
        """Return {channel_id: zone} for channels whose streams should be zone-ordered.

        A channel qualifies when EITHER:
          * it shares a zone-stripped base name with a sibling of a DIFFERENT feed
            zone (e.g. "Starz Encore" [DEFAULT] and "STARZ Encore (W)" [WEST]) — the
            original bug-068 case; OR
          * it is itself unmarked/DEFAULT — so a lone unmarked channel (e.g. "Cinemax")
            leads with its East/national feed instead of any West alternates it picked
            up, honoring "not west/pacific => east" (bug-126 follow-up). This is a
            stable no-op for the common single-feed case (all streams same zone).

        A LONE channel that is itself MARKED (WEST/EAST) is deliberately left out, which
        keeps the accepted brand-word false positives harmless (a lone "Key West" is
        WEST but has no East sibling, so it is never reordered). Base name is the cleaned
        (regional-stripped) name, case-folded, so E/W siblings collapse onto one base
        even though their grouping keys differ by case.
        """
        if not self.fuzzy_matcher:
            return {}
        base_zones = {}
        per_channel = {}
        for ch in channels:
            name = ch.get('name', '')
            base = self._clean_channel_name(name, ignore_tags, ignore_quality, ignore_regional,
                                            ignore_geographic, ignore_misc).strip().lower()
            zone = self.fuzzy_matcher.extract_zone(name)
            per_channel[ch['id']] = (base, zone)
            base_zones.setdefault(base, set()).add(zone)
        # A lone EAST channel is routed like a lone DEFAULT one, so it drops West
        # feeds: "HBO Drama HD East" has no West sibling here and a run on
        # 2026-11-22 would have added "US HBO Drama (West) (H)" to it. A lone
        # WEST channel stays out, which keeps the brand-word false positive
        # ("Key West") harmless.
        return {cid: zone for cid, (base, zone) in per_channel.items()
                if len(base_zones[base]) >= 2 or zone in ('DEFAULT', 'EAST')}

    def _channels_to_update_for_group(self, sorted_channels, visible_channel_limit, zone_routed):
        """Channels in a group that receive streams: the top `visible_channel_limit`,
        plus the top channel of any zone-routed sibling whose feed zone isn't yet
        represented (bug-068 — zone siblings like East/West are distinct feeds, not
        the duplicates the limit is meant to cap; only relevant when same-case
        siblings collapse into one group)."""
        channels = sorted_channels[:visible_channel_limit]
        if zone_routed:
            covered = {zone_routed.get(c['id']) for c in channels}
            for ch in sorted_channels[visible_channel_limit:]:
                z = zone_routed.get(ch['id'])
                if z and z not in covered:
                    channels.append(ch)
                    covered.add(z)
        return channels

    def _order_streams_for_zone(self, matched_streams, channel_zone, same_country_ids=None,
                                keep_all_if_empty=True):
        """Stable re-sort of a channel's matched streams by zone affinity, own zone
        first, preserving the existing quality/throughput order within each tier
        (bug-068). Streams of the other zone are dropped, see below.

        bug-158: when the country filter engaged, the country tier is the OUTER key
        and zone affinity the inner one. Without this a DEFAULT-zone channel (which
        since bug-132 is most of the lineup) ranks an unmarked generic stream at 0
        and a proven same-country WEST feed at 2, handing order 0 to the unproven one.

        keep_all_if_empty: when dropping leaves nothing, True returns every
        matched stream (with a warning) and False returns an empty list, so a
        caller that can leave the channel's existing streams alone decides
        for itself (issue 55).
        """
        if not self.fuzzy_matcher or not matched_streams:
            return matched_streams

        # Drop the other zone outright rather than ranking it last. A plain
        # named channel is its East or national feed, and a West feed on it is
        # three hours behind: if every East feed fails, Dispatcharr walks down
        # the list and plays a different programme rather than showing a glitch.
        # An UNMARKED feed is the East feed in a US lineup (extract_zone says so,
        # and the channel side already routes an unmarked channel as East), so a
        # West channel keeps only West streams. Issue 55: "INVESTIGATION CHANNEL"
        # was dropped from a West channel when written "(EAST)" and kept when
        # written without the marker, although it is the same feed.
        if channel_zone == 'WEST':
            kept = [s for s in matched_streams
                    if self.fuzzy_matcher.extract_zone(s.get('name', '')) == 'WEST']
        else:
            kept = [s for s in matched_streams
                    if self.fuzzy_matcher.extract_zone(s.get('name', '')) != 'WEST']
        if not kept:
            if not keep_all_if_empty:
                return []
            # A caller that REPLACES a channel's whole stream list (Sort, and
            # Match and Assign for a channel holding no streams) would take the
            # channel off the air by applying an empty list. Keeping the
            # wrong-zone feed is the lesser harm here, and it is said out loud
            # rather than done quietly.
            LOGGER.warning(
                f"[Stream-Mapparr] No matched stream is marked for this {channel_zone} "
                f"channel's zone; keeping the other-zone streams rather than leaving "
                f"the channel with none")
            kept = list(matched_streams)

        ids = same_country_ids or set()
        return sorted(
            kept,
            key=lambda s: (
                0 if id(s) in ids else 1,
                _zone_affinity_rank(channel_zone, self.fuzzy_matcher.extract_zone(s.get('name', ''))),
            ),
        )

    def _streams_for_channel(self, streams, channel_id, zone_routed, same_country_ids=None,
                             keep_all_if_empty=True):
        """A single channel's stream list, country-partitioned and zone-reordered
        as applicable. Returns the input list unchanged when neither applies.
        Shared by Match & Assign, Sort, and Preview so all three agree on the
        per-channel order.

        bug-161 (residual 3): a zone-routed channel gets the combined
        country-then-zone reorder from _order_streams_for_zone (bug-068/bug-158).
        A NON-zone-routed channel used to fall straight through with no
        same-country partition at all -- harmless for Match & Assign/Preview,
        whose input already arrived country-partitioned from _finalize_streams,
        but Sort builds its stream dicts straight from the ORM and never calls
        _finalize_streams, so a lone marked-zone channel with no opposite-zone
        sibling (not present in `zone_routed`) reverted to quality-only order on
        every scheduled Sort. Applying the same stable country-first partition
        here too closes that gap for every caller; it is idempotent when the
        input is already partitioned, so this is a no-op for Match & Assign/
        Preview's zone-routed and non-zone-routed channels alike.
        """
        if channel_id in zone_routed:
            return self._order_streams_for_zone(streams, zone_routed[channel_id], same_country_ids,
                                                keep_all_if_empty=keep_all_if_empty)
        if same_country_ids:
            return (
                [s for s in streams if id(s) in same_country_ids]
                + [s for s in streams if id(s) not in same_country_ids]
            )
        return streams

    @staticmethod
    def _channel_has_streams(channel_id):
        """Does the channel hold at least one stream row right now?"""
        return ChannelStream.objects.filter(channel_id=channel_id).exists()

    def _streams_to_assign(self, matched_streams, channel_id, zone_routed, same_country_ids=None):
        """The streams Match and Assign (and Preview) give one channel, as
        (streams, keep_existing).

        Issue 55: when zone filtering leaves a channel NO stream of its own zone
        (a West channel whose provider carries only the unmarked East feed), the
        wrong-zone streams are assigned ONLY to a channel holding no streams at
        all, where the choice is a wrong-zone feed or nothing. A channel that
        already holds streams is left untouched, in both Overwrite modes:
        appending would add the wrong feed, and replacing with an empty list
        would take the channel off the air (the bug-063 rule, Overwrite only
        replaces when there is something to replace with). keep_existing True
        means "write nothing for this channel".
        """
        streams = self._streams_for_channel(matched_streams, channel_id, zone_routed,
                                            same_country_ids, keep_all_if_empty=False)
        if streams or not matched_streams:
            return streams, False
        if self._channel_has_streams(channel_id):
            return [], True
        return self._streams_for_channel(matched_streams, channel_id, zone_routed,
                                         same_country_ids), False

    def _same_country_ids_for(self, channel, streams, channels_data, logger,
                              restrict_matching_to_country,
                              stream_country_memo=None, channel_info_cache=None,
                              ignore_tags=None):
        """Identity set of `streams` proven to share `channel`'s country, or None.

        Recomputed at assignment time because the matcher does not return it: adding
        a sixth element to _match_streams_to_channel's return tuple would break the
        test doubles that unpack it (the bug-140 trap). Cheap — one dict lookup and
        one anchored regex per stream (or a memo hit — see `stream_country_memo`).

        bug-160/bug-158: must resolve the channel country through the SAME path
        _match_streams_to_channel's filter uses -- _get_all_channel_info_matches plus
        the channel_info_matches-aware _channel_country_code -- or the two can
        disagree. With channel_database=All, CNN matches BR/CA/ES/NL/UK/US; the
        two-argument _channel_country_code form takes the first alphabetical match
        (BR) with no ambiguity check, which would promote Brazilian CNN streams to
        order 0 on a US channel even though the filter correctly refused that signal
        and kept everything. When the ambiguity guard yields no usable code (disputed
        database entries AND no group/name signal), this returns None -- no
        reordering -- rather than falling through to a first-match code.

        `stream_country_memo` / `channel_info_cache` (bug-158 review I3): optional
        memo dicts built once per action (`_build_stream_country_memo` /
        a plain `{}`) and threaded through so this does not re-classify every
        stream or re-scan channels_data for a channel already resolved by
        `_match_streams_to_channel` in the same run. Both default to None,
        which reproduces the exact prior per-call computation.

        bug-161: returns None for an OTA channel (exempt from the filter, see
        _match_streams_to_channel), so a same-name-collision stream is never
        promoted to order 0 by a country code that is not even being enforced.
        Uses `_channel_ota_callsign`, NOT `_is_ota_channel(channel_info)` alone
        (review D1) -- that predicate is False for every channel in the
        shipped databases, which made the original guard dead code; the real
        runtime OTA signal is the bug-063 paren-callsign fallback.
        """
        if not restrict_matching_to_country:
            return None
        channel_info, channel_info_matches = self._get_channel_info_and_matches(
            channel, channels_data, logger, True, channel_info_cache)
        if self._channel_ota_callsign(channel, channel_info, ignore_tags=ignore_tags):
            return None
        channel_country_code = self._channel_country_code(channel, channel_info, channel_info_matches)
        if not channel_country_code:
            return None
        return {
            id(s) for s in streams
            if country_detect.classify(
                channel_country_code,
                self._resolve_stream_country(s, stream_country_memo)) is country_detect.SAME
        }

    def _clean_channel_name(self, name, ignore_tags=None, ignore_quality=True, ignore_regional=True,
                           ignore_geographic=True, ignore_misc=True, remove_cinemax=False, remove_country_prefix=False):
        """Remove brackets and their contents from channel name for matching, and remove ignore tags."""
        if self.fuzzy_matcher:
            return self.fuzzy_matcher.normalize_name(
                name, ignore_tags,
                ignore_quality=ignore_quality,
                ignore_regional=ignore_regional,
                ignore_geographic=ignore_geographic,
                ignore_misc=ignore_misc,
                remove_cinemax=remove_cinemax,
                remove_country_prefix=remove_country_prefix
            )

        # Fallback to basic cleaning
        if ignore_tags is None:
            ignore_tags = []

        cleaned = name

        # Remove country code prefix if requested
        if remove_country_prefix:
            quality_tags = {'HD', 'SD', 'FD', 'UHD', 'FHD'}
            prefix_match = re.match(r'^([A-Z]{2,3})[:\s]\s*', cleaned)
            if prefix_match:
                prefix = prefix_match.group(1).upper()
                if prefix not in quality_tags:
                    cleaned = cleaned[len(prefix_match.group(0)):]

        # Remove anything in square brackets or parentheses at the end
        cleaned = re.sub(r'\s*[\[\(][^\[\]\(\)]*[\]\)]\s*$', '', cleaned)
        while True:
            new_cleaned = re.sub(r'\s*[\[\(][^\[\]\(\)]*[\]\)]\s*$', '', cleaned)
            if new_cleaned == cleaned:
                break
            cleaned = new_cleaned

        # Remove ignore tags
        for tag in ignore_tags:
            if '[' in tag or ']' in tag or '(' in tag or ')' in tag:
                escaped_tag = re.escape(tag)
                cleaned = re.sub(r'\s*' + escaped_tag + r'\s*', ' ', cleaned, flags=re.IGNORECASE)
            else:
                cleaned = re.sub(r'\b' + re.escape(tag) + r'\b', '', cleaned, flags=re.IGNORECASE)

        return cleaned.strip()

    def _extract_quality(self, stream_name):
        """Extract quality indicator from stream name."""
        for quality in self.STREAM_QUALITY_ORDER:
            if quality in ["(H)", "(F)", "(D)"]:
                if quality in stream_name:
                    return quality
            else:
                quality_clean = quality.strip('[]()').strip()
                patterns = [
                    rf'\[{re.escape(quality_clean)}\]',
                    rf'\({re.escape(quality_clean)}\)',
                    rf'\b{re.escape(quality_clean)}\b'
                ]
                for pattern in patterns:
                    if re.search(pattern, stream_name, re.IGNORECASE):
                        return quality
        return None

    def _channel_country_code(self, channel, channel_info=None, channel_info_matches=None):
        """Resolve a channel's country (bug-158, bug-160).

        The channel-DATABASE entry is the primary signal: it is per-channel and
        independent of naming, which is why it fixes channels like CNN / TNT /
        USA Network whose own name and group carry no usable marker. Group
        label second, channel name last.

        bug-160: with channel_database=All the same channel_name can appear in
        several *_channels.json files with disagreeing _country_code values
        (verified against the shipped data: CNN matches BR/CA/ES/NL/UK/US, so
        _get_channel_info_from_json's "first match wins" would silently
        classify a US channel as Brazilian and drop the real US streams as
        FOREIGN). So the database signal is trusted only when UNAMBIGUOUS:

        channel_info_matches, when supplied, is EVERY channels_data entry whose
        name matched (see _get_all_channel_info_matches) and takes priority
        over a single channel_info:
        - All matching entries agree on one _country_code (including the
          single-match case) -> that code wins.
        - They disagree -> fall back to the group/name-derived code (which may
          be None, i.e. fail open). The database signal is never trusted while
          ambiguous, regardless of whether the group/name code happens to
          match one of the disputed candidates.

        Callers with only a single channel_info (no ambiguity information)
        keep the old direct behaviour.
        """
        if not channel:
            return None

        group_name_code = (
            country_detect.country_from_group(channel.get('channel_group__name'))
            or country_detect.country_from_name(channel.get('name'))
        )

        if channel_info_matches is not None:
            candidate_codes = {
                str(m['_country_code']).upper()
                for m in channel_info_matches if m.get('_country_code')
            }
            if len(candidate_codes) == 1:
                return next(iter(candidate_codes))
            return group_name_code

        if channel_info:
            db_code = channel_info.get('_country_code')
            if db_code:
                return str(db_code).upper()

        return group_name_code

    def _resolve_prefix_country_overrides(self, settings):
        """The operator's PREFIX=COUNTRY map, resolved from the LIVE settings.

        Resolved per call rather than stored, in line with every other setting
        here: self.saved_settings is a snapshot that drifts from the database,
        and state primed on one entry path is silently missing on another.
        Returns {} when the setting is empty, absent or unparseable, which makes
        the whole feature a no-op rather than a failure.
        """
        settings = settings if isinstance(settings, dict) else {}
        raw = settings.get("stream_prefix_countries")
        if raw is None:
            raw = PluginConfig.DEFAULT_STREAM_PREFIX_COUNTRIES
        return country_detect.parse_prefix_country_overrides(raw)

    def _stream_country_code(self, stream, prefix_overrides=None):
        """Resolve a stream's country from its group label, then its RAW name.

        Reads stream['name'], never _mname(stream): the issue #36 consumer split
        keeps identity/ordering consumers on the raw name so a matching-only regex
        rule cannot blind this.

        `prefix_overrides` is the operator's own PREFIX=COUNTRY map. It is
        consulted LAST, so it fills a gap rather than overruling a country the
        provider stated. Threaded as a parameter, never cached on self: a value
        primed on one entry path is silently absent on another (bug-139).
        """
        if not stream:
            return None
        return (
            # A "(PLUTO Brazil)" tag states the feed's own country and beats a
            # catch-all provider group ("United States" for every Pluto feed).
            country_detect.country_from_platform_tag(stream.get('name'))
            or country_detect.country_from_group(stream.get('channel_group__name'))
            or country_detect.country_from_name(stream.get('name'))
            or country_detect.country_from_prefix_overrides(
                stream.get('name'), prefix_overrides)
            or country_detect.country_from_prefix_overrides(
                stream.get('channel_group__name'), prefix_overrides)
        )

    def _build_stream_country_memo(self, streams, prefix_overrides=None):
        """One `_stream_country_code()` call per stream, reused for the rest of
        one action run (bug-158 review finding I3).

        Without this, every group's country filter re-classified the ENTIRE
        stream list from scratch (O(groups x streams): ~800 groups x 19,000
        streams measured at ~176us/call is ~2,675s of added CPU on a real box,
        and Preview pays it twice via `_get_matches_at_thresholds`). A stream's
        country never changes mid-run, so classifying it once and reusing the
        result for every group is safe.

        Keyed by `id(stream)` -- the same identity key `_finalize_streams` /
        `_same_country_ids_for` already use for `same_country_ids` -- rather
        than `stream['id']`, and returned as a plain dict never written back
        onto the stream objects themselves: the same dict instances are shared
        across every group's candidate pool, so mutating them would leak state
        across groups. Explicit optional parameter threaded by the calling
        action, exactly like `country_stats` -- never cached on `self`.
        """
        return {id(s): self._stream_country_code(s, prefix_overrides)
                for s in streams}

    def _resolve_stream_country(self, stream, stream_country_memo=None,
                                prefix_overrides=None):
        """`_stream_country_code(stream)`, served from `stream_country_memo`
        when the caller supplied one (see `_build_stream_country_memo`).
        Falls back to a direct (uncached) computation when no memo is given,
        so every existing call site that omits the parameter is unaffected."""
        if stream_country_memo is not None:
            key = id(stream)
            if key in stream_country_memo:
                return stream_country_memo[key]
            code = self._stream_country_code(stream, prefix_overrides)
            stream_country_memo[key] = code
            return code
        return self._stream_country_code(stream, prefix_overrides)

    def _get_channel_info_and_matches(self, channel, channels_data, logger, need_matches,
                                       channel_info_cache=None):
        """`(channel_info, channel_info_matches)` for one channel, memoized per
        channel id when `channel_info_cache` is supplied (bug-158 review I3).

        Without this, `_get_channel_info_from_json` and
        `_get_all_channel_info_matches` each re-scan `channels_data` once while
        building the channel group (grouping loop), again for the group leader
        in `_match_streams_to_channel`, and again per member channel in
        `_same_country_ids_for` -- three linear scans of the same country
        database for the same channel. Explicit optional parameter, never
        cached on `self`; a cache miss (or no cache at all) computes exactly
        as before, so every existing call site that omits it is unaffected.
        """
        if channel_info_cache is not None:
            cached = channel_info_cache.get(channel['id'])
            if cached is not None and (not need_matches or cached[1] is not None):
                return cached
        channel_info = self._get_channel_info_from_json(channel['name'], channels_data, logger)
        channel_info_matches = (
            self._get_all_channel_info_matches(channel['name'], channels_data)
            if need_matches else None
        )
        if channel_info_cache is not None:
            channel_info_cache[channel['id']] = (channel_info, channel_info_matches)
        return channel_info, channel_info_matches

    def _extract_channel_quality_tag(self, channel_name):
        """Extract quality tag from channel name for prioritization."""
        for tag in self.CHANNEL_QUALITY_TAG_ORDER:
            if tag == "":
                has_tag = False
                for check_tag in self.CHANNEL_QUALITY_TAG_ORDER[:-1]:  # Exclude blank
                    if check_tag in channel_name:
                        has_tag = True
                        break
                if not has_tag:
                    return ""
            elif tag in channel_name:
                return tag
        return ""

    def _prime_throughput_state(self, settings):
        """Refresh throughput-sort flags + cache from a settings dict (idempotent)."""
        if settings is None:
            settings = {}
        flag = settings.get('enable_throughput_sorting', PluginConfig.DEFAULT_ENABLE_THROUGHPUT_SORTING)
        if isinstance(flag, str):
            flag = flag.strip().lower() in ('true', 'yes', '1', 'on')
        self._throughput_sorting_enabled = bool(flag)
        try:
            self._bitrate_safety_margin = float(
                settings.get('bitrate_safety_margin', PluginConfig.DEFAULT_BITRATE_SAFETY_MARGIN)
            )
        except (TypeError, ValueError):
            self._bitrate_safety_margin = PluginConfig.DEFAULT_BITRATE_SAFETY_MARGIN
        try:
            self._probe_cache_ttl_minutes = int(
                settings.get('probe_cache_ttl_minutes', PluginConfig.DEFAULT_PROBE_CACHE_TTL_MINUTES)
            )
        except (TypeError, ValueError):
            self._probe_cache_ttl_minutes = PluginConfig.DEFAULT_PROBE_CACHE_TTL_MINUTES
        # Issue 40. Primed here rather than read straight off the instance at
        # sort time, because an attribute set on only one entry path fails
        # silently on every other one: no crash, no log, just a different sort
        # order (bug-139).
        self._content_starved_enabled = self._resolve_demote_content_starved(settings)
        self._content_starved_floor_kbps = self._resolve_content_starved_floor(settings)
        # Primed here for the same reason: the sort read these two from
        # saved_settings, so a change on the settings page did not reach it.
        self._audio_channels_priority = self._parse_priority_list(
            settings.get('audio_channels_priority'))
        self._audio_codec_priority = self._parse_priority_list(
            settings.get('audio_codec_priority'))
        self._load_throughput_cache()
        self._throughput_state_primed = True

    @staticmethod
    def _parse_priority_list(raw):
        """Parse a comma-separated priority string into a lowercased token list.

        Delegates to _parse_tags so quoting rules stay consistent with the
        other comma-separated settings.
        """
        return [t.lower() for t in Plugin._parse_tags(str(raw) if raw else "")]

    @staticmethod
    def _audio_rank(value, priority_list):
        """Rank an audio stat value against an ordered priority list.

        Lower is preferred. Empty list -> 0 (no-op for every stream).
        First case-insensitive substring match -> its index.
        No match / missing / empty value -> len(priority_list) (sorts last).
        """
        if not priority_list:
            return 0
        val = ("" if value is None else str(value)).strip().lower()
        if val:
            for idx, token in enumerate(priority_list):
                if token and token in val:
                    return idx
        return len(priority_list)

    def _sort_streams_by_quality(self, streams):
        """Sort streams by M3U priority + resolution/FPS tier, optionally prefixed by
        a measured-throughput tier (healthy < marginal < unknown < insufficient)
        when 'enable_throughput_sorting' is set.

        Throughput tier ranks (lower is better): 0=healthy, 1=marginal, 2=unknown, 3=insufficient.
        Unprobed streams stay 'unknown' and rank between healthy and insufficient — i.e.
        if all streams are unknown the prepended dimension collapses and the existing
        resolution/FPS ordering is preserved.
        """
        if not getattr(self, '_throughput_state_primed', False):
            self._prime_throughput_state(getattr(self, 'saved_settings', {}) or {})
        throughput_enabled = bool(getattr(self, '_throughput_sorting_enabled', False))
        cache = getattr(self, '_throughput_cache', None) if throughput_enabled else None
        margin = float(getattr(self, '_bitrate_safety_margin', PluginConfig.DEFAULT_BITRATE_SAFETY_MARGIN))
        channels_priority = getattr(self, '_audio_channels_priority', [])
        codec_priority = getattr(self, '_audio_codec_priority', [])
        # Issue 40. Prefixed ahead of every other dimension so a stream proven
        # to carry almost no video ranks behind everything not proven starved,
        # including unprobed streams carrying no evidence either way. Demotion
        # and never removal: Match and Assign replaces a channel's whole stream
        # list, so dropping a stream can take the channel off air, which is the
        # same reasoning the opposite-zone rule uses.
        starved_enabled = bool(getattr(self, '_content_starved_enabled',
                                       PluginConfig.DEFAULT_DEMOTE_CONTENT_STARVED))
        starved_floor = getattr(self, '_content_starved_floor_kbps',
                                PluginConfig.DEFAULT_CONTENT_BITRATE_FLOOR_KBPS)
        bitrate_step = getattr(self, '_bitrate_sort_step_kbps',
                               PluginConfig.DEFAULT_BITRATE_SORT_STEP_KBPS)
        bitrate_tolerance = getattr(self, '_bitrate_sort_tolerance_pct',
                                    PluginConfig.DEFAULT_BITRATE_SORT_TOLERANCE_PCT)
        # The bitrate is not part of the sort key. Streams equal on every other
        # dimension are ordered afterwards by _order_by_bitrate_band, which
        # needs their current order, and a key function cannot see it.
        bitrate_pair = (0, 0)

        def get_stream_quality_score(stream):
            m3u_priority = stream.get('_m3u_priority', 999)

            stats = stream.get('stats', {}) or {}
            width, height = self._stats_dimensions(stats)
            fps = stats.get('source_fps', 0) or 0
            audio_pair = (
                self._audio_rank(stats.get('audio_channels'), channels_priority),
                self._audio_rank(stats.get('audio_codec'), codec_priority),
            )

            if width == 0 or height == 0:
                if getattr(self, '_prioritize_quality', False):
                    base = (3, m3u_priority) + audio_pair + (0, 0) + bitrate_pair
                else:
                    base = (m3u_priority, 3) + audio_pair + (0, 0) + bitrate_pair
                throughput_tier = self._classify_stream_throughput(stream, cache, margin) if cache is not None else 2
                return (throughput_tier,) + base + (0.0,) if throughput_enabled else base

            resolution_pixels = width * height
            is_hd = width >= 1280 and height >= 720
            is_good_fps = fps >= 30
            if is_hd and is_good_fps:
                tier = 0
            elif is_hd or is_good_fps:
                tier = 1
            else:
                tier = 2

            if getattr(self, '_prioritize_quality', False):
                base = (tier, m3u_priority) + audio_pair + (-resolution_pixels, -fps) + bitrate_pair
            else:
                base = (m3u_priority, tier) + audio_pair + (-resolution_pixels, -fps) + bitrate_pair

            if not throughput_enabled:
                return base

            throughput_tier = self._classify_stream_throughput(stream, cache, margin)
            # Append -mbps so within a tier, faster streams rank above slower ones
            entry = cache.get(str(stream.get('id'))) if cache else None
            mbps = float(entry.get('throughput_mbps') or 0.0) if entry else 0.0
            return (throughput_tier,) + base + (-mbps,)

        def scored(stream):
            starved = 0
            if starved_enabled and self._is_content_starved(stream, starved_floor):
                starved = 1
            score = get_stream_quality_score(stream)
            if not isinstance(score, tuple):
                score = (score,)
            return (starved,) + score

        keyed = [(scored(stream), stream) for stream in streams]
        keyed.sort(key=lambda pair: pair[0])
        if not self._bitrate_step_is_on(bitrate_step):
            return [stream for _key, stream in keyed]

        # Bitrate ranks after every dimension above and ahead of the measured
        # throughput speed, which is the last key element when throughput
        # sorting is on. Streams equal on everything before the speed form one
        # group; within a group the list is already in speed order, then the
        # current channel order, and the bitrate band is applied on top.
        def group_of(key):
            return key[:-1] if throughput_enabled else key

        result = []
        i = 0
        while i < len(keyed):
            j = i + 1
            group = group_of(keyed[i][0])
            while j < len(keyed) and group_of(keyed[j][0]) == group:
                j += 1
            result.extend(self._order_by_bitrate_band(
                [stream for _key, stream in keyed[i:j]], bitrate_step, bitrate_tolerance))
            i = j
        return result

    @staticmethod
    def _bitrate_step_is_on(step_kbps):
        """False when the bitrate tie-breaker is turned off (a step of 0)."""
        try:
            step = float(step_kbps)
        except (TypeError, ValueError):
            step = PluginConfig.DEFAULT_BITRATE_SORT_STEP_KBPS
        return step > 0

    @staticmethod
    def _order_by_bitrate_band(streams, step_kbps, tolerance_pct):
        """Order streams that tie on every other dimension by measured bitrate.

        Streams with a measured bitrate come first, then the unmeasured ones,
        each part keeping its input order. Within the measured part, a stream
        moves ahead of the one before it only when its bitrate is in a higher
        step AND more than tolerance_pct percent higher. Otherwise the two keep
        the order they arrived in, which is the channel's current order on a
        Sort. A strict, transitive rule, so the passes always finish, and a
        second Sort of the result changes nothing.
        """
        try:
            step = float(step_kbps)
        except (TypeError, ValueError):
            step = PluginConfig.DEFAULT_BITRATE_SORT_STEP_KBPS
        try:
            tolerance = float(tolerance_pct)
        except (TypeError, ValueError):
            tolerance = PluginConfig.DEFAULT_BITRATE_SORT_TOLERANCE_PCT
        if not 0 <= tolerance < float('inf'):
            tolerance = PluginConfig.DEFAULT_BITRATE_SORT_TOLERANCE_PCT
        if not step > 0:
            return list(streams)
        factor = 1.0 + tolerance / 100.0

        measured, unmeasured = [], []
        for stream in streams:
            rate = Plugin._stats_bitrate_kbps(stream.get('stats') or {})
            if rate is None:
                unmeasured.append(stream)
            else:
                measured.append((rate, stream))

        swapped = True
        while swapped:
            swapped = False
            for k in range(len(measured) - 1):
                earlier, later = measured[k][0], measured[k + 1][0]
                if int(later // step) > int(earlier // step) and later > earlier * factor:
                    measured[k], measured[k + 1] = measured[k + 1], measured[k]
                    swapped = True
        return [stream for _rate, stream in measured] + unmeasured

    @staticmethod
    def _resolve_content_starved_floor(settings):
        """Content bitrate floor in kbps, from the LIVE settings dict.

        Anything unusable, absent, blank, non-numeric or not positive, falls
        back to the default rather than disabling the rule. Returning zero here
        would silently switch the whole check off, which is the failure mode
        where a setting looks configured and does nothing.
        """
        raw = (settings or {}).get('content_bitrate_floor_kbps')
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return PluginConfig.DEFAULT_CONTENT_BITRATE_FLOOR_KBPS
        if value <= 0:
            return PluginConfig.DEFAULT_CONTENT_BITRATE_FLOOR_KBPS
        return value

    @staticmethod
    def _resolve_bitrate_sort_step(settings):
        """Bitrate sort step in kbps, from the LIVE settings dict.

        Zero is kept, because the help text offers it as the way to turn the
        tie-breaker off. Anything else unusable (absent, blank, non-numeric or
        negative) falls back to the default.
        """
        raw = (settings or {}).get('bitrate_sort_step_kbps')
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return PluginConfig.DEFAULT_BITRATE_SORT_STEP_KBPS
        # False for not-a-number, negative and infinite values alike.
        if not 0 <= value < float('inf'):
            return PluginConfig.DEFAULT_BITRATE_SORT_STEP_KBPS
        return value

    @staticmethod
    def _resolve_bitrate_sort_tolerance(settings):
        """Bitrate sort tolerance in percent, from the LIVE settings dict.

        Zero is kept, because the help text offers it as the way to compare
        the steps only. Anything else unusable (absent, blank, non-numeric,
        negative or not finite) falls back to the default.
        """
        raw = (settings or {}).get('bitrate_sort_tolerance_pct')
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return PluginConfig.DEFAULT_BITRATE_SORT_TOLERANCE_PCT
        if not 0 <= value < float('inf'):
            return PluginConfig.DEFAULT_BITRATE_SORT_TOLERANCE_PCT
        return value

    @staticmethod
    def _stats_bitrate_kbps(stats):
        """The higher of the two recorded video bitrates in kbps, or None.

        Zero or an unparseable value means "not measured". Not-a-number and
        infinity are skipped too, because int() of either raises inside the
        sort key and would fail the whole sort. The higher field is used
        because the two were measured disagreeing on real streams.
        """
        if not isinstance(stats, dict):
            return None
        best = None
        for key in ('video_bitrate', 'ffmpeg_output_bitrate'):
            try:
                value = float(stats.get(key))
            except (TypeError, ValueError):
                continue
            if not 0 < value < float('inf'):
                continue
            best = value if best is None else max(best, value)
        return best

    @staticmethod
    def _bitrate_sort_key(stats, step_kbps):
        """Sort key fragment: higher bitrate step first, unmeasured last.

        Returns (0, 0) for every stream when the step is 0, so the tie-breaker
        is off and the existing order is kept.
        """
        try:
            step = float(step_kbps)
        except (TypeError, ValueError):
            step = PluginConfig.DEFAULT_BITRATE_SORT_STEP_KBPS
        if not step > 0:
            return (0, 0)
        bitrate = Plugin._stats_bitrate_kbps(stats)
        if bitrate is None:
            return (1, 0)
        return (0, -int(bitrate // step))

    @staticmethod
    def _resolve_demote_content_starved(settings):
        """Whether to demote content starved streams, from the LIVE settings dict."""
        return _coerce_bool((settings or {}).get('demote_content_starved'),
                            PluginConfig.DEFAULT_DEMOTE_CONTENT_STARVED)

    @staticmethod
    def _is_content_starved(stream, floor_kbps):
        """True only when a stream PROVABLY carries too little video for the
        resolution it claims.

        The evidence has to be positive. A stream with no stats, no height or
        no measured bitrate returns False, because absence of data is not
        evidence of a slate and this is a ranking backstop rather than a
        primary input. Fail-open is the required direction.

        Two bitrate fields are recorded and they were measured disagreeing on
        real streams, for example 124 against 389 kbps on one. The HIGHER of
        the two is used, so a disagreement resolves in favour of keeping the
        stream rather than demoting it. The one exception is a video_bitrate
        left over from before the stream became a placeholder, which
        _has_placeholder_old_bitrate proves from the audio format as well.

        Both fields are in kbps, matching what Dispatcharr writes into
        stream_stats.
        """
        stats = stream.get('stats') or {}
        if not isinstance(stats, dict):
            return False
        height = Plugin._stats_dimensions(stats)[1]
        if height < PluginConfig.CONTENT_STARVED_MIN_HEIGHT:
            return False

        # Zero means "not measured", not "carries no video".
        best = Plugin._stats_bitrate_kbps(stats)
        if best is None:
            return False
        if best < float(floor_kbps):
            return True
        return Plugin._has_placeholder_old_bitrate(stats, floor_kbps)

    @staticmethod
    def _has_placeholder_old_bitrate(stats, floor_kbps):
        """True when the stats prove a placeholder beside an old video_bitrate.

        Dispatcharr leaves video_bitrate in place when a source does not report
        one, so a channel that turned into the provider's placeholder keeps the
        bitrate of the real broadcast. All of these must hold, because a large
        ratio alone also describes a working stream whose OUTPUT value is the
        old one: output below the floor, video far above output, and the
        placeholder's audio format. Any missing or unreadable value is False.
        """
        try:
            video = float(stats.get('video_bitrate'))
            output = float(stats.get('ffmpeg_output_bitrate'))
            sample_rate = float(stats.get('sample_rate'))
            audio = float(stats.get('audio_bitrate'))
        except (TypeError, ValueError):
            return False
        if not 0 < output < float(floor_kbps):
            return False
        if not video > output * PluginConfig.PLACEHOLDER_OLD_BITRATE_RATIO:
            return False
        if sample_rate != PluginConfig.PLACEHOLDER_SAMPLE_RATE_HZ:
            return False
        return (abs(audio - PluginConfig.PLACEHOLDER_AUDIO_KBPS)
                <= PluginConfig.PLACEHOLDER_AUDIO_TOLERANCE_KBPS)

    def _stream_tier_label(self, stream, cache, margin, facts=None):
        """The per-stream label written into the CSV export's `tiers` column.

        A stream proven to carry too little video for the resolution it claims
        reports as a placeholder rather than as a throughput tier, because that
        is the reason it was moved and the throughput tier would say nothing
        useful about it. Everything else reports its throughput tier exactly as
        before.

        The placeholder label is only ever shown when the demotion setting is
        on. With the setting off nothing was moved, so describing a stream as a
        placeholder in the export would be reporting an action that did not
        happen. The dead label follows the same rule: `facts` is what
        _rank_facts returned, and it is only used with Rank Dead Streams Last on.
        """
        if facts and facts['dead_last'] and stream.get('id') in facts['dead']:
            return PluginConfig.DEAD_LABEL
        if getattr(self, '_content_starved_enabled',
                   PluginConfig.DEFAULT_DEMOTE_CONTENT_STARVED):
            floor = getattr(self, '_content_starved_floor_kbps',
                            PluginConfig.DEFAULT_CONTENT_BITRATE_FLOOR_KBPS)
            if self._is_content_starved(stream, floor):
                return PluginConfig.CONTENT_STARVED_LABEL
        rank = self._classify_stream_throughput(stream, cache, margin)
        return {0: 'healthy', 1: 'marginal', 2: 'unknown',
                3: 'insufficient'}.get(rank, 'unknown')

    def _classify_stream_throughput(self, stream, cache, margin):
        """Return tier rank: 0=healthy, 1=marginal, 2=unknown, 3=insufficient.

        Stale cache entries (older than the configured TTL) are treated as 'unknown'
        so an outdated probe never silently keeps influencing sort order — users
        must run the probe action again to refresh.
        """
        if not cache:
            return 2
        entry = cache.get(str(stream.get('id')))
        if not entry:
            return 2
        ttl = getattr(self, '_probe_cache_ttl_minutes', PluginConfig.DEFAULT_PROBE_CACHE_TTL_MINUTES)
        if not self._is_probe_fresh(entry, ttl):
            return 2
        mbps = entry.get('throughput_mbps')
        if mbps is None:
            return 2
        nominal = entry.get('nominal_bitrate_mbps')
        if not nominal or nominal <= 0:
            stats = stream.get('stats', {}) or {}
            nominal = self._estimate_nominal_bitrate(
                *self._stats_dimensions(stats), stats.get('source_fps', 0)
            )
        try:
            mbps = float(mbps)
            nominal = float(nominal)
        except (TypeError, ValueError):
            return 2
        if mbps < nominal * margin:
            return 3
        if mbps < nominal * PluginConfig.PROBE_HEALTHY_MARGIN_MULTIPLIER:
            return 1
        return 0

    _RESOLUTION_RE = re.compile(r'^\s*(\d+)\s*[xX]\s*(\d+)')

    @staticmethod
    def _stats_dimensions(stats):
        """Return (width, height) from a stream_stats dict, or (0, 0).

        Dispatcharr's own preview writes only `resolution` ("1920x1080") and
        never `width`/`height`; IPTV Checker writes all three. Reading only
        width/height ranked every Dispatcharr-previewed stream as having no
        stats. Integer width/height win when both are positive, then
        `resolution` is parsed. When neither gives a full pair, whatever
        width/height were read are returned as they are (a height-only record
        still feeds placeholder detection), and unusable values read as 0.
        """
        if not isinstance(stats, dict):
            return (0, 0)
        try:
            width = int(stats.get('width') or 0)
        except (TypeError, ValueError):
            width = 0
        try:
            height = int(stats.get('height') or 0)
        except (TypeError, ValueError):
            height = 0
        if width > 0 and height > 0:
            return (width, height)
        resolution = stats.get('resolution')
        if isinstance(resolution, str):
            match = Plugin._RESOLUTION_RE.match(resolution)
            if match:
                return (int(match.group(1)), int(match.group(2)))
        return (max(width, 0), max(height, 0))

    @staticmethod
    def _estimate_nominal_bitrate(width, height, fps):
        """Map resolution/fps to a nominal Mbps value via PluginConfig.NOMINAL_BITRATE_TABLE."""
        try:
            height = int(height or 0)
            fps = float(fps or 0)
        except (TypeError, ValueError):
            return PluginConfig.NOMINAL_BITRATE_FALLBACK_MBPS
        if height <= 0:
            return PluginConfig.NOMINAL_BITRATE_FALLBACK_MBPS
        # Floor to nearest known bucket
        for bucket in (2160, 1080, 720, 480, 360):
            if height >= bucket:
                band = "high" if fps >= 35 else "low"
                return PluginConfig.NOMINAL_BITRATE_TABLE.get((bucket, band),
                                                              PluginConfig.NOMINAL_BITRATE_FALLBACK_MBPS)
        return PluginConfig.NOMINAL_BITRATE_FALLBACK_MBPS

    def _load_throughput_cache(self):
        """Load throughput cache from disk into self._throughput_cache (dict keyed by str(stream_id))."""
        path = PluginConfig.THROUGHPUT_CACHE_FILE
        try:
            if os.path.exists(path):
                with open(path, 'r') as f:
                    data = json.load(f)
                    if isinstance(data, dict):
                        self._throughput_cache = data
                        return
        except Exception as e:
            LOGGER.warning(f"[Stream-Mapparr] Could not load throughput cache: {_exc_label(e)}")
        self._throughput_cache = {}

    def _save_throughput_cache(self):
        """Persist self._throughput_cache to disk."""
        path = PluginConfig.THROUGHPUT_CACHE_FILE
        try:
            with open(path, 'w') as f:
                json.dump(self._throughput_cache or {}, f, indent=2)
        except Exception as e:
            LOGGER.warning(f"[Stream-Mapparr] Could not save throughput cache: {_exc_label(e)}")

    def _is_probe_fresh(self, entry, ttl_minutes):
        """True if the cached probe is within TTL AND has a measured value.

        Failed probes (throughput_mbps is None) are never fresh — otherwise a
        run that errors on every URL would lock out re-probing for a full TTL
        window. Without this guard, the v1.26.1171547 probe-failure run made
        the entire STL group un-re-probable for 30 minutes.
        """
        if not entry:
            return False
        if entry.get('throughput_mbps') is None:
            return False
        ts = entry.get('throughput_measured_at')
        if not ts:
            return False
        try:
            measured = datetime.fromisoformat(ts.replace('Z', '+00:00'))
        except Exception:
            return False
        if measured.tzinfo is None:
            measured = measured.replace(tzinfo=dt_timezone.utc)
        now = timezone.now()
        return (now - measured).total_seconds() < ttl_minutes * 60

    def _probe_stream_throughput(self, url, duration_s, user_agent, logger, stream_id=None):
        """Open URL, read bytes for `duration_s` seconds, return (mbps, edge_ip).

        Returns (None, None) on failure. edge_ip is the host of the final URL after
        redirects — useful for diagnostics and dedup. We don't resolve it to an IP
        here to avoid an extra DNS round-trip; the host string is enough to spot
        per-edge throttling patterns when the same hostname resolves to one IP.
        The log lines name the stream id, never the URL: it holds the provider login.
        """
        try:
            req = urllib.request.Request(url, headers={'User-Agent': user_agent or PluginConfig.DEFAULT_PROBE_USER_AGENT})
            # Open with a short connect timeout; the read loop enforces total duration.
            resp = urllib.request.urlopen(req, timeout=10)
        except Exception as e:
            # Surface at WARNING so an "all probes failed" run is visible in normal logs.
            logger.warning(f"[Stream-Mapparr] Probe open failed for stream {stream_id}: {_exc_label(e)}")
            return None, None

        edge_host = None
        try:
            from urllib.parse import urlparse
            # netloc can start with user:password@; keep the host and port only.
            edge_host = urlparse(resp.geturl()).netloc.rpartition("@")[2] or None
        except Exception:
            pass

        bytes_read = 0
        start = time.time()
        deadline = start + max(1.0, float(duration_s))
        try:
            while True:
                remaining = deadline - time.time()
                if remaining <= 0:
                    break
                chunk = resp.read(64 * 1024)
                if not chunk:
                    break
                bytes_read += len(chunk)
        except Exception as e:
            logger.warning(f"[Stream-Mapparr] Probe read interrupted for stream {stream_id}: {_exc_label(e)}")
        finally:
            try:
                resp.close()
            except Exception:
                pass

        elapsed = max(0.001, time.time() - start)
        # If the server closed the connection almost immediately with very little
        # data (typical of small HLS playlists or a redirect to a 0-byte endpoint),
        # flag it as a failure rather than report ~0 Mbps — 0 mbps would falsely
        # rank the source as "insufficient" against any nominal bitrate.
        if bytes_read < 64 * 1024 and elapsed < 1.0:
            logger.warning(
                f"[Stream-Mapparr] Probe yielded only {bytes_read} bytes in {elapsed:.2f}s for stream {stream_id} "
                f"(likely HLS playlist or redirect — not a sustained TS read)"
            )
            return None, edge_host
        mbps = (bytes_read * 8) / (elapsed * 1_000_000.0)
        return mbps, edge_host

    def _get_m3u_user_agent(self, m3u_account_id):
        """Best-effort lookup of an M3U account's user agent string. Falls back to default.

        In Dispatcharr, `M3UAccount.user_agent` is a ForeignKey to a `UserAgent`
        model — accessing it returns the related instance, not the UA string.
        We must dig into the related instance's own string field.
        """
        if not m3u_account_id:
            return PluginConfig.DEFAULT_PROBE_USER_AGENT

        def _coerce(val):
            if val is None:
                return None
            if isinstance(val, (str, bytes)):
                return val if isinstance(val, str) else val.decode('utf-8', 'replace')
            # Related UserAgent instance — try its known string fields.
            for attr in ('user_agent', 'value', 'string', 'name'):
                inner = getattr(val, attr, None)
                if isinstance(inner, str) and inner.strip():
                    return inner
            return None

        try:
            from apps.m3u.models import M3UAccount
            acct = M3UAccount.objects.filter(id=m3u_account_id).first()
            if acct is None:
                return PluginConfig.DEFAULT_PROBE_USER_AGENT
            for attr in ('user_agent', 'http_user_agent', 'useragent'):
                val = getattr(acct, attr, None)
                ua = _coerce(val)
                if ua:
                    return ua
        except Exception:
            pass
        return PluginConfig.DEFAULT_PROBE_USER_AGENT

    @staticmethod
    def _stream_stats_says_dead(stats):
        """True only on positive evidence that a stream is dead.

        `stats` is the Dispatcharr Stream.stream_stats JSON value. Evidence of death:
        - an empty dict: IPTV Checker writes exactly {} for a stream it found dead;
        - a zero width or height, from width/height when both are usable integers,
          otherwise from a 'WxH' resolution string.
        Everything else, including None, non-dict values, audio-only stats and
        unparseable resolutions, is NOT dead (fail open).
        """
        if not isinstance(stats, dict):
            return False
        if not stats:
            return True

        def _as_int(value):
            if isinstance(value, bool):
                return None
            try:
                return int(value)
            except (TypeError, ValueError):
                return None

        width = _as_int(stats.get('width'))
        height = _as_int(stats.get('height'))
        if width is not None and height is not None:
            return width == 0 or height == 0

        resolution = stats.get('resolution')
        if isinstance(resolution, str):
            parts = resolution.lower().split('x')
            if len(parts) == 2:
                res_w = _as_int(parts[0].strip())
                res_h = _as_int(parts[1].strip())
                if res_w is not None and res_h is not None:
                    return res_w == 0 or res_h == 0

        return False

    def _rank_facts(self, streams, settings, logger):
        """What Rank Dead Streams Last and Prefer Catch-up Streams need to know.

        Read from the database because matching loads no stats, and Sort's own
        dicts turn an untested stream (None) into the same {} a dead one has.
        Returns None, meaning change nothing, when both settings are off, when
        there is nothing to rank, or when a read fails. A dead or placeholder
        stream is left out of 'catchup', so it is never moved to the front.
        """
        settings = settings or {}
        dead_last = self._get_bool_setting(
            settings, 'rank_dead_streams_last', PluginConfig.DEFAULT_RANK_DEAD_STREAMS_LAST)
        prefer_catchup = self._get_bool_setting(
            settings, 'prefer_catchup_streams', PluginConfig.DEFAULT_PREFER_CATCHUP_STREAMS)
        if not (dead_last or prefer_catchup) or not streams:
            return None
        if prefer_catchup and not hasattr(Stream, 'is_catchup'):
            logger.warning("[Stream-Mapparr] This Dispatcharr does not record catch-up on streams, "
                           "so Prefer Catch-up Streams has no effect")
            prefer_catchup = False

        fields = ('id', 'stream_stats') + (('is_catchup',) if prefer_catchup else ())
        demote = self._resolve_demote_content_starved(settings)
        floor = self._resolve_content_starved_floor(settings)
        dead, catchup = set(), set()
        ids = list(dict.fromkeys(s['id'] for s in streams))
        chunk = PluginConfig.DEAD_FILTER_QUERY_CHUNK
        try:
            for start in range(0, len(ids), chunk):
                for row in Stream.objects.filter(id__in=ids[start:start + chunk]).values_list(*fields):
                    stream_id, stats = row[0], row[1]
                    if self._stream_stats_says_dead(stats):
                        dead.add(stream_id)
                    elif prefer_catchup and row[2] and not (
                            demote and self._is_content_starved({'stats': stats or {}}, floor)):
                        catchup.add(stream_id)
                self._cooperative_yield()
        except Exception as e:
            logger.warning("[Stream-Mapparr] Could not read stream health and catch-up "
                           f"({type(e).__name__}); the stream order does not use them in this run")
            return None
        return {'dead_last': dead_last, 'prefer_catchup': prefer_catchup,
                'dead': dead, 'catchup': catchup}

    @staticmethod
    def _catchup_first(streams, facts):
        """Streams with catch-up first, each half in its old order. Same dict objects."""
        if not facts or not facts['prefer_catchup']:
            return streams
        return sorted(streams, key=lambda s: s['id'] not in facts['catchup'])

    @staticmethod
    def _dead_last(streams, facts):
        """Dead streams last, each half in its old order. Same dict objects."""
        if not facts or not facts['dead_last']:
            return streams
        return sorted(streams, key=lambda s: s['id'] in facts['dead'])

    def _filter_working_streams(self, streams, logger):
        """
        Filter out dead streams based on IPTV Checker metadata in Stream.stream_stats.

        Stats are loaded in chunks of PluginConfig.DEAD_FILTER_QUERY_CHUNK ids, so a
        large library stays under PostgreSQL's bound-parameter limit. A stream with no
        stats row, or no evidence either way, is kept. If every stream given is
        classified dead, the original list is returned unchanged and a warning is
        logged. A channel whose matches are all dead receives no write at all: both
        assigning paths skip a channel with no matched streams before deleting
        anything, so this filter cannot empty a channel.

        Args:
            streams: List of stream dictionaries to filter
            logger: Logger instance for output

        Returns:
            List of working streams (excluding dead ones)
        """
        try:
            ids = [s['id'] for s in streams]
            chunk = PluginConfig.DEAD_FILTER_QUERY_CHUNK
            stats_by_id = {}
            for start in range(0, len(ids), chunk):
                stats_by_id.update(
                    Stream.objects.filter(id__in=ids[start:start + chunk])
                    .values_list('id', 'stream_stats')
                )
        except Exception as e:
            logger.warning(f"[Stream-Mapparr] Error loading stream health metadata: {_exc_label(e)}, including all streams")
            return streams

        working_streams = []
        dead_count = 0
        no_metadata_count = 0

        for stream in streams:
            stream_id = stream['id']
            stream_name = stream.get('name', 'Unknown')
            stats = stats_by_id.get(stream_id)

            if stats is None:
                # Not in the database, or never checked/played: no evidence, keep it
                working_streams.append(stream)
                no_metadata_count += 1
                continue

            if self._stream_stats_says_dead(stats):
                dead_count += 1
                logger.debug(f"[Stream-Mapparr] Filtered dead stream: '{stream_name}' (ID: {stream_id})")
                continue

            working_streams.append(stream)
            logger.debug(f"[Stream-Mapparr] Working stream: '{stream_name}' (ID: {stream_id})")

        if streams and not working_streams:
            logger.warning(
                f"[Stream-Mapparr] Dead stream filter skipped: all {len(streams)} candidate streams "
                f"are marked dead, and removing them would leave no streams to match"
            )
            return streams

        # Log summary
        if dead_count > 0:
            logger.info(f"[Stream-Mapparr] Filtered out {dead_count} dead streams")

        if no_metadata_count > 0:
            logger.info(f"[Stream-Mapparr] {no_metadata_count} streams have no IPTV Checker metadata (included by default)")

        logger.info(f"[Stream-Mapparr] {len(working_streams)} working streams available for matching")

        return working_streams

    def _wait_for_iptv_checker_completion(self, settings, logger, max_wait_hours=None):
        """
        Wait for IPTV Checker to complete if enabled and currently running.
        
        This method monitors the IPTV Checker progress file to determine when it has finished.
        Used by the scheduler to coordinate stream assignment after stream health checks.
        
        Args:
            settings: Plugin settings dictionary
            logger: Logger instance for output
            max_wait_hours: Maximum hours to wait (defaults to setting value)
            
        Returns:
            bool: True if IPTV Checker completed or not running, False if timed out
        """
        wait_enabled = settings.get('wait_for_iptv_checker', PluginConfig.DEFAULT_WAIT_FOR_IPTV_CHECKER)
        if isinstance(wait_enabled, str):
            wait_enabled = wait_enabled.lower() in ('true', 'yes', '1')
        
        if not wait_enabled:
            logger.debug("[Stream-Mapparr] Wait for IPTV Checker disabled, proceeding immediately")
            return True
        
        # Get max wait time from settings or parameter
        if max_wait_hours is None:
            max_wait_hours = settings.get('iptv_checker_max_wait_hours', PluginConfig.DEFAULT_IPTV_CHECKER_MAX_WAIT_HOURS)
            try:
                max_wait_hours = float(max_wait_hours)
            except (ValueError, TypeError):
                max_wait_hours = PluginConfig.DEFAULT_IPTV_CHECKER_MAX_WAIT_HOURS
        
        max_wait_seconds = max_wait_hours * 3600
        check_interval = PluginConfig.IPTV_CHECKER_CHECK_INTERVAL

        logger.info(f"[Stream-Mapparr] Checking if IPTV Checker is running (max wait: {max_wait_hours} hours)...")
        
        start_time = time.time()
        last_log_time = start_time
        log_interval = 300  # Log status every 5 minutes
        
        while True:
            try:
                # Check if IPTV Checker progress file exists (newest of its candidate paths)
                progress_file = _iptv_checker_progress_path()
                if not os.path.exists(progress_file):
                    logger.info("[Stream-Mapparr] IPTV Checker progress file not found - assuming not running")
                    return True
                
                # Read IPTV Checker progress
                with open(progress_file, 'r') as f:
                    progress_data = json.load(f)
                
                status = progress_data.get('status', 'idle')
                
                if status != 'running':
                    logger.info(f"[Stream-Mapparr] IPTV Checker status: '{status}' - proceeding with stream assignment")
                    return True
                
                # IPTV Checker is still running
                current_time = time.time()
                elapsed_seconds = current_time - start_time
                elapsed_minutes = elapsed_seconds / 60
                
                # Check if we have exceeded max wait time
                if elapsed_seconds >= max_wait_seconds:
                    logger.warning(f"[Stream-Mapparr] IPTV Checker still running after {max_wait_hours} hours - proceeding anyway")
                    return False
                
                # Log status periodically (every 5 minutes)
                if current_time - last_log_time >= log_interval:
                    current = progress_data.get('current', 0)
                    total = progress_data.get('total', 0)
                    percent = (current / total * 100) if total > 0 else 0
                    
                    logger.info(f"[Stream-Mapparr] Waiting for IPTV Checker to complete... "
                               f"({elapsed_minutes:.0f} minutes elapsed, {percent:.0f}% complete)")
                    last_log_time = current_time
                
                # Wait before checking again
                time.sleep(check_interval)
                
            except json.JSONDecodeError as e:
                logger.warning(f"[Stream-Mapparr] Failed to parse IPTV Checker progress file: {_exc_label(e)} - proceeding anyway")
                return True
            except Exception as e:
                logger.error(f"[Stream-Mapparr] Error checking IPTV Checker status: {_exc_label(e)} - proceeding anyway")
                return True

    def _deduplicate_streams(self, streams, allow_same_name_streams=False):
        """Remove duplicate streams based on (stream name, M3U account).

        Keeps the first occurrence of each unique (name, M3U account) pair.
        Identically-named streams from DIFFERENT sources are preserved so each
        channel can hold one stream per provider (multi-source failover, see
        issue #28). This covers both Standard M3U and Xtream Codes accounts,
        since Dispatcharr stores both as M3UAccount rows referenced by
        Stream.m3u_account. Only true duplicates within the same provider
        collapse.

        bug-140: some providers publish several genuinely DIFFERENT feeds under
        one identical name in one account (a reporter's four "DAZN F1" FORMULA 1
        streams), and the (name, account) key discarded all but the first. With
        `allow_same_name_streams` the URL joins the key, so those survive as
        failover alternates while a true duplicate (same name, account AND url)
        still collapses. Opt-in, because widening the key increases how many
        streams get assigned per channel for everyone otherwise.

        Streams whose dict carries no 'url' (not every caller builds them from
        _get_all_streams) fall back to the legacy key rather than being treated
        as all-distinct on missing data.

        Args:
            streams: List of stream dictionaries
            allow_same_name_streams: Include the URL in the key so distinct
                same-named streams from one source are all kept.

        Returns:
            List of deduplicated stream dictionaries
        """
        seen_keys = set()
        deduplicated = []

        for stream in streams:
            stream_name = stream.get('name', '')
            # Key on (name, M3U account) so the same name from two different
            # sources both survive. Streams without an account share the key
            # (name, None), which is fine for non-M3U streams.
            dedup_key = (stream_name, stream.get('m3u_account'))
            if allow_same_name_streams:
                # Missing/blank url degrades to the legacy key (None), so a dict
                # without a url cannot masquerade as a distinct feed.
                dedup_key = dedup_key + (stream.get('url') or None,)
            if stream_name and dedup_key not in seen_keys:
                seen_keys.add(dedup_key)
                deduplicated.append(stream)

        return deduplicated

    def _finalize_streams(self, streams, allow_same_name_streams, same_country_ids=None):
        """Quality-sort, country-partition, then deduplicate a channel's matches.

        Folded from six byte-identical sort+dedup pairs so the country step cannot
        be forgotten at one of them.

        MUST dispatch through self._sort_streams_by_quality / self._deduplicate_streams:
        several tests stub those as instance attributes to isolate the matcher, and
        inlining the equivalents would leave the stubs silently unused.

        Partition BEFORE dedup: _deduplicate_streams keys on (name, m3u_account) and
        keeps the first occurrence, so a same-country and an unknown stream sharing a
        key must be ordered before they collapse.

        same_country_ids=None means the filter did not engage; the partition is then
        a no-op and ordering is byte-identical to the pre-bug-158 behaviour.
        """
        sorted_streams = self._sort_streams_by_quality(streams)
        if same_country_ids:
            sorted_streams = (
                [s for s in sorted_streams if id(s) in same_country_ids]
                + [s for s in sorted_streams if id(s) not in same_country_ids]
            )
        return self._deduplicate_streams(sorted_streams, allow_same_name_streams)

    def _load_channels_data(self, logger, settings=None):
        """Load channel data from enabled *_channels.json files."""
        plugin_dir = os.path.dirname(__file__)
        channels_data = []

        try:
            databases = self._get_channel_databases()

            if not databases:
                logger.warning(f"[Stream-Mapparr] No *_channels.json files found in {plugin_dir}")
                return channels_data

            enabled_set = self._resolve_enabled_databases(settings) if settings else None
            enabled_databases = []
            for db_info in databases:
                if enabled_set is None or db_info['id'] in enabled_set:
                    enabled_databases.append(db_info)

            if not enabled_databases:
                logger.warning("[Stream-Mapparr] No channel databases are enabled. Please enable at least one database in settings.")
                return channels_data

            for db_info in enabled_databases:
                channel_file = db_info['file_path']
                db_label = db_info['label']
                country_code = db_info['id']

                try:
                    with open(channel_file, 'r', encoding='utf-8') as f:
                        file_data = json.load(f)

                    if isinstance(file_data, dict) and 'channels' in file_data:
                        channels_list = file_data['channels']
                        for channel in channels_list:
                            channel['_country_code'] = country_code
                    elif isinstance(file_data, list):
                        channels_list = file_data
                        for channel in channels_list:
                            channel['_country_code'] = country_code
                    else:
                        logger.error(f"[Stream-Mapparr] Invalid format in {channel_file}")
                        continue

                    channels_data.extend(channels_list)
                    logger.debug(f"[Stream-Mapparr] Loaded {len(channels_list)} channels from {db_label}")

                except Exception as e:
                    logger.error(f"[Stream-Mapparr] Error loading {channel_file}: {_exc_label(e)}")

            db_names = [db_info['label'] for db_info in enabled_databases]
            logger.info(f"[Stream-Mapparr] Loaded total of {len(channels_data)} channels from {len(enabled_databases)} enabled database(s): {', '.join(db_names)}")

        except Exception as e:
            logger.error(f"[Stream-Mapparr] Error loading channel data files: {_exc_label(e)}")

        return channels_data

    def _is_ota_channel(self, channel_info):
        """Check if a channel has callsign (indicating it's an OTA broadcast channel)."""
        if not channel_info:
            return False
        if isinstance(channel_info, str): # Handle string input for backwards compatibility if needed
            return False
        return 'callsign' in channel_info and channel_info['callsign']

    def _extract_ota_info(self, channel_name):
        """Helper to extract OTA callsign if not using the full channel object (deprecated/fallback)"""
        # This is mostly a placeholder if needed for string-based checks
        return None

    def _extract_paren_callsign(self, channel_name):
        """Extract a US TV callsign carried in PARENTHESES in the channel name,
        e.g. 'ABC - AL Montgomery (WNCF)' -> 'WNCF', '... (WWL)' -> 'WWL',
        '... (WFAA-TV)' -> 'WFAA'. Returns the base callsign (suffix stripped),
        uppercased, or None.

        Parenthesized callsigns are the reliable OTA signal baked into
        Dispatcharr affiliate channel names; looser callsign positions are
        intentionally ignored here to avoid misclassifying premium channels.
        This lets OTA callsign matching work even when US_channels.json has no
        broadcast/callsign entry for the channel. bug-063.
        """
        if not channel_name:
            return None
        m = re.search(r'\(([KW][A-Z]{2,3})(?:-(?:TV|CD|LP|DT|LD))?\)',
                      channel_name, re.IGNORECASE)
        if not m:
            return None
        callsign = m.group(1).upper()
        if callsign in ('WEST', 'EAST', 'KIDS', 'WILD'):
            return None
        return callsign

    @staticmethod
    def _remove_ignore_tags(name, ignore_tags):
        """Remove the user's Ignore Tags from `name`, with the same rules
        normalize_name uses: a bracketed or punctuated tag is removed as a
        literal, a plain word only as a whole word. Case-insensitive."""
        for tag in ignore_tags or ():
            escaped = re.escape(tag)
            if re.match(r'^\w+$', tag):
                name = re.sub(r'\b' + escaped + r'\b', '', name, flags=re.IGNORECASE)
            else:
                name = re.sub(escaped + r'\s*', '', name, flags=re.IGNORECASE)
        return name

    def _fcc_rejects_callsign(self, callsign):
        """True when `callsign` is a three-letter word the loaded FCC station
        table does not list (issue #62: "(WEB)" read as station WEB). Every real
        three-letter callsign is grandfathered and present in networks.json.
        False when the table is not loaded, since nothing can be checked then;
        four-letter callsigns are never rejected here (bug-063 fallback)."""
        if not callsign or len(callsign) != 3 or not self.fuzzy_matcher:
            return False
        if not getattr(self.fuzzy_matcher, 'broadcast_channels', None):
            return False
        station = self.fuzzy_matcher.channel_lookup.get(callsign)
        return not (isinstance(station, dict) and station.get('callsign'))

    def _resolve_ota_callsign(self, channel_name, ignore_tags=None):
        """Resolve an OTA callsign for a Dispatcharr channel name.

        Prefers a callsign validated against the FCC station table
        (networks.json, via fuzzy_matcher.match_broadcast_channel) — that is the
        authoritative signal and rejects spurious callsign-shaped words in
        premium channel names. Falls back to a parenthesized callsign in the
        name for legitimate stations that are absent from the FCC table. Returns
        the callsign (uppercase) or None. bug-063.

        A common-word callsign (KING/WHO/WILL...) is only accepted when it is a
        HIGH-confidence extraction in the channel name (parenthesized "(KING)",
        suffixed, or end-of-name) — otherwise a non-station channel like
        "24/7 KING OF THE HILL" would resolve to the KING-TV affiliate and grab
        its streams. bug-098.

        Issue #62: the user's Ignore Tags are removed first, so a declared tag
        such as "(WEB)" is never a station, and a three-letter parenthesized
        word the FCC table does not list is refused (_fcc_rejects_callsign).
        """
        if channel_name and ignore_tags:
            channel_name = self._remove_ignore_tags(channel_name, ignore_tags)
        if self.fuzzy_matcher:
            callsign, high_conf = self.fuzzy_matcher._extract_callsign_with_confidence(channel_name)
            if callsign:
                _cs, station = self.fuzzy_matcher.match_broadcast_channel(channel_name)
                if station is not None:
                    if self._callsign_needs_corroboration(callsign) and not high_conf:
                        return None
                    return callsign
        callsign = self._extract_paren_callsign(channel_name)
        if self._fcc_rejects_callsign(callsign):
            return None
        return callsign

    def _channel_ota_callsign(self, channel, channel_info, ignore_tags=None):
        """The callsign that will actually gate OTA matching for `channel` at
        runtime, or None for a non-OTA channel (bug-161 review D1).

        `_is_ota_channel(channel_info)` is true ONLY when the channel-DATABASE
        entry itself carries a `callsign` field. None of the twelve shipped
        `*_channels.json` files carry one (verified: zero `callsign` keys, zero
        `type` values containing "broadcast" across all twelve) -- production
        OTA matching runs entirely through the bug-063 fallback
        (`_resolve_ota_callsign`, a parenthesized callsign in the Dispatcharr
        channel name itself, e.g. "CW - Chicago (WGN)"). A country-filter
        exemption keyed on `_is_ota_channel` alone is therefore dead code
        against real data: `channel_info` is None on the fallback path, so
        "not OTA" wins and the filter prunes streams before the callsign
        matcher ever sees them.

        Every site that decides whether the country filter applies to a
        channel must go through this one function (never `_is_ota_channel`
        alone), or the filter's notion of "is this channel OTA" can drift from
        the callsign matcher's. `_resolve_ota_callsign` runs once per CHANNEL,
        never per stream, so this stays cheap even though several call sites
        each invoke it once for the same channel within one action run.
        """
        if self._is_ota_channel(channel_info):
            return channel_info['callsign']
        return self._resolve_ota_callsign(channel.get('name'), ignore_tags) if channel else None

    def _callsign_needs_corroboration(self, callsign):
        """True when an OTA callsign is also a common English word (KING/WHO/
        WOLF/WAVE/WOOD/WEEK...). These live in the matcher's callsign denylist
        but are rescued into channel_lookup when a real station carries them, so
        a bare word-boundary search for the callsign would vacuum up unrelated
        streams ("KING OF THE HILL" -> KING-TV). bug-098."""
        if not callsign or not self.fuzzy_matcher:
            return False
        deny = getattr(self.fuzzy_matcher, '_CALLSIGN_DENYLIST', frozenset())
        base = self.fuzzy_matcher.normalize_callsign(callsign) or callsign
        return callsign.upper() in deny or base.upper() in deny

    def _callsign_corroborated(self, stream_name, callsign):
        """Whether a stream name corroborates a common-word OTA callsign beyond
        merely containing the word. Accepts a parenthesized "(KING)" or suffixed
        "KING-TV" form of THIS callsign, or the station's network affiliation
        ("NBC") or community-served city ("SEATTLE") appearing in the name.
        Real OTA streams always carry one of these; false positives ("DOCTOR
        WHO", "TEEN WOLF") carry none. bug-098."""
        if not stream_name:
            return False
        upper = stream_name.upper()
        cs = re.escape(callsign.upper())
        # Parenthesized or broadcast-suffixed form of this exact callsign.
        if re.search(r'\(' + cs + r'\)', upper):
            return True
        if re.search(r'\b' + cs + r'-(?:TV|DT|CD|LP|LD)\b', upper):
            return True
        # Network affiliation / community city from the FCC station record.
        station = None
        if self.fuzzy_matcher:
            lookup = getattr(self.fuzzy_matcher, 'channel_lookup', {})
            station = lookup.get(callsign.upper()) or lookup.get(
                (self.fuzzy_matcher.normalize_callsign(callsign) or callsign).upper())
        if station:
            net = (station.get('network_affiliation') or '').strip().upper()
            if net and re.search(r'\b' + re.escape(net) + r'\b', upper):
                return True
            city = (station.get('community_served_city') or '').strip().upper()
            if city and city in upper:
                return True
        return False

    def _parse_callsign(self, callsign):
        """Extract clean callsign, removing suffixes after dash."""
        if not callsign:
            return None
        if '-' in callsign:
            callsign = callsign.split('-')[0].strip()
        return callsign.upper()

    def _build_us_callsign_database(self, logger):
        """Build lookup dictionary of US OTA callsigns from the FCC station
        table (networks.json).

        The per-country US_channels.json carries only premium (National/
        Regional) entries with no callsigns, so the OTA callsign authority is
        networks.json (callsign -> network_affiliation / city / state). bug-063.

        Returns:
            dict: base callsign -> {base_name, category, type}
                  Example: {"WKRG": {"base_name": "WKRG (CBS) Mobile AL", ...}}
        """
        callsign_db = {}

        plugin_dir = os.path.dirname(__file__)
        stations_path = os.path.join(plugin_dir, 'networks.json')
        if not os.path.exists(stations_path):
            logger.warning(f"[Stream-Mapparr] networks.json not found at {stations_path}")
            return callsign_db

        try:
            with open(stations_path, 'r', encoding='utf-8') as f:
                stations = json.load(f)

            logger.info(f"[Stream-Mapparr] Parsing {len(stations)} stations from networks.json")

            for station in stations:
                callsign = (station.get('callsign') or '').strip()
                if not callsign:
                    continue

                # Normalize to base callsign (remove suffixes like -TV, -DT)
                base_callsign = self._normalize_us_callsign(callsign)
                if not base_callsign:
                    continue

                # First occurrence wins (primary station for the callsign).
                if base_callsign not in callsign_db:
                    network = (station.get('network_affiliation') or '').strip()
                    city = (station.get('community_served_city') or '').title()
                    state = (station.get('community_served_state') or '').upper()
                    callsign_db[base_callsign] = {
                        'base_name': f"{callsign} ({network}) {city} {state}".strip(),
                        'category': network,
                        'type': 'broadcast (OTA)',
                    }

            logger.info(f"[Stream-Mapparr] Built US callsign database with {len(callsign_db)} unique callsigns")
            return callsign_db

        except Exception as e:
            self._log_exception(logger, "Error building US callsign database", e)
            return {}

    def _extract_us_callsign(self, channel_name):
        """Extract US callsign from channel name in US_channels.json.
        
        Handles formats:
        - WKRG (CBS) -> WKRG
        - WKRG-DT (CBS) -> WKRG-DT
        - WKRG-DT2 (ION) -> WKRG-DT2
        
        Args:
            channel_name: Channel name from US_channels.json
            
        Returns:
            str: Extracted callsign or None if not found
        """
        if not channel_name:
            return None
        
        # Pattern: Match K/W followed by 3-4 letters, optional suffix
        # Examples: WKRG, WKRG-DT, WKRG-DT2, WABC-TV
        match = re.match(r'^([KW][A-Z]{3,4}(?:-[A-Z]{2}\d?)?)', channel_name, re.IGNORECASE)
        if match:
            callsign = match.group(1).upper()
            # Filter false positives
            if callsign not in ['WEST', 'EAST', 'KIDS', 'WOMEN', 'WILD', 'WORLD']:
                return callsign
        
        return None

    def _normalize_us_callsign(self, callsign):
        """Normalize callsign to base form (remove suffixes and parentheses).
        
        Examples:
        - WKRG-DT -> WKRG
        - WKRG-DT2 -> WKRG
        - WABC-TV -> WABC
        - WKRG -> WKRG
        
        Args:
            callsign: Full callsign with potential suffix
            
        Returns:
            str: Base callsign without suffix
        """
        if not callsign:
            return None
        
        # Remove everything in parentheses
        callsign = re.sub(r'\s*\([^)]*\)', '', callsign)
        
        # Remove common suffixes: -TV, -CD, -LP, -DT, -DT2, -DT3, etc., -LD
        base = re.sub(r'-(?:TV|CD|LP|DT\d?|LD)$', '', callsign, flags=re.IGNORECASE)
        
        return base.upper().strip()

    def _match_streams_to_channel(self, channel, all_streams, logger, ignore_tags=None,
                                  ignore_quality=True, ignore_regional=True, ignore_geographic=True,
                                  ignore_misc=True, channels_data=None, filter_dead=False,
                                  restrict_matching_to_country=False,
                                  allow_same_name_streams=False, country_stats=None,
                                  stream_country_memo=None, channel_info_cache=None,
                                  epg_settings=None, epg_title_cache=None):
        """Find matching streams for a channel using fuzzy matching when available.

        `stream_country_memo` / `channel_info_cache` (bug-158 review I3): optional
        memo dicts a caller may build once per action run and thread through every
        group's call, instead of every group re-classifying the full stream list
        and re-scanning channels_data from scratch. Both default to None, which
        reproduces the exact prior per-call computation -- see
        `_build_stream_country_memo` / `_get_channel_info_and_matches`.

        `epg_settings`, when provided as {'enabled', 'patterns', 'cleanup_rules',
        'skip_titles'} (see _resolve_epg_matching_settings), lets a placeholder-named
        channel (e.g. still literally 'PPV EVENT 04') be matched using its currently
        airing EPG programme title instead — the stream side of the same feature is
        handled upstream via stream['match_name'] (_apply_epg_resolution_to_streams),
        so `all_streams`/_mname() already reflect it by the time this runs.

        `epg_title_cache`, same convention as `channel_info_cache` — an optional
        dict a caller builds once per run and threads through every group's call,
        memoizing the currently-airing title per EPG record id so it isn't
        re-queried once per channel group (see
        _resolve_current_epg_title_for_epg_data_id).
        """
        if ignore_tags is None:
            ignore_tags = []
        if channels_data is None:
            channels_data = []

        # Filter dead streams if enabled (0x0 resolution from IPTV Checker)
        if filter_dead:
            working_streams = self._filter_working_streams(all_streams, logger)
        else:
            working_streams = all_streams

        channel_name = channel['name']
        if epg_settings and epg_settings.get('enabled'):
            # Without provider-assigned channel numbers, a natural convention is to
            # name event channels with an inline schedule (e.g. "WWE Monday Night
            # Raw | Monday @ 5"). Left alone, that trailing annotation dilutes the
            # fuzzy-match score against a resolved EPG title ("WWE MONDAY NIGHT
            # RAW") enough to drop below threshold, and its stray digit ("5")
            # trips the channel-has-numbers-so-stream-must-too guard further
            # below. Stripping it here (matching only -- channel_name is a local,
            # channel['name'] itself is never touched) fixes both at once.
            for compiled, replacement in epg_settings.get('channel_schedule_cleanup_rules', []):
                try:
                    channel_name = compiled.sub(replacement, channel_name)
                except Exception:
                    continue
        if epg_settings and epg_settings.get('enabled') and self._is_epg_placeholder_name(
                channel_name, epg_settings.get('patterns')):
            epg_title = self._resolve_current_epg_title_for_channel(
                channel, epg_settings.get('cleanup_rules', []), epg_settings.get('skip_titles', set()),
                epg_title_cache)
            if epg_title:
                logger.debug(f"[Stream-Mapparr] Channel '{channel_name}' is a placeholder name — "
                             f"matching against current EPG title '{epg_title}' instead")
                channel_name = epg_title
        channel_info, channel_info_matches = self._get_channel_info_and_matches(
            channel, channels_data, logger, restrict_matching_to_country, channel_info_cache)
        database_used = channel_info.get('_country_code', 'N/A') if channel_info else 'N/A'

        # Determine the OTA callsign for this channel EARLY (bug-161 review
        # D1): the country-filter exemption below and the callsign matcher
        # further down must agree on OTA-ness, and resolving it once here
        # (instead of once for the exemption check and again for matching)
        # keeps this a single per-CHANNEL call, not per-stream. Prefer the
        # database entry, but fall back to a callsign carried in parentheses
        # in the Dispatcharr channel name (e.g. "ABC - AL Montgomery (WNCF)")
        # via _channel_ota_callsign -- see its docstring: NONE of the shipped
        # channel databases carry a `callsign` entry, so this fallback is the
        # ONLY path that ever resolves a callsign in production. bug-063.
        callsign = self._channel_ota_callsign(channel, channel_info, ignore_tags=ignore_tags)

        # bug-158: country restriction. The filter only REMOVES proven-foreign
        # streams — it must never REORDER working_streams, because that list feeds
        # fuzzy_matcher.fuzzy_match() whose single winning name gates the whole
        # result set. Ordering happens in _finalize_streams.
        #
        # bug-161 (owner decision): OTA channels are EXEMPT. Several US state
        # codes are also ISO-2 country codes (CA/IN/AL/AR/CO/IL), so a US locals
        # group labelled "IL: CHICAGO WGN" or "AR: LITTLE ROCK" reads as a foreign
        # marker against a US OTA channel and would drop its own streams. OTA
        # channels are matched by FCC callsign, not by name/group, so the
        # country filter contributes nothing for them and only creates this
        # collision. A blanket US-state denylist was rejected: "CA:" is one of
        # the reporter's genuine foreign markers this branch exists to catch.
        # Gated on `callsign` (the resolved runtime signal), NOT
        # `_is_ota_channel(channel_info)` alone -- that predicate is False for
        # every real OTA channel (see _channel_ota_callsign), which made the
        # original guard dead code against the shipped databases.
        same_country_ids = None
        if restrict_matching_to_country and not callsign:
            channel_country_code = self._channel_country_code(channel, channel_info, channel_info_matches)
            if channel_country_code:
                kept, same_ids = [], set()
                for stream in working_streams:
                    verdict = country_detect.classify(
                        channel_country_code, self._resolve_stream_country(stream, stream_country_memo))
                    if verdict is country_detect.FOREIGN:
                        continue
                    kept.append(stream)
                    if verdict is country_detect.SAME:
                        same_ids.add(id(stream))
                if country_stats is not None:
                    country_stats["engaged"] += 1
                    country_stats["foreign_dropped"] += len(working_streams) - len(kept)
                    country_stats["unknown_kept"] += len(kept) - len(same_ids)
                logger.debug(
                    f"[Stream-Mapparr] Country filter for '{channel_name}': "
                    f"{len(kept)}/{len(working_streams)} streams kept for "
                    f"{channel_country_code} ({len(same_ids)} same-country)"
                )
                working_streams = kept
                same_country_ids = same_ids
            elif country_stats is not None:
                country_stats["skipped_unknown_channel"] += 1

        channel_has_max = 'max' in channel_name.lower()

        cleaned_channel_name = self._clean_channel_name(
            channel_name, ignore_tags, ignore_quality, ignore_regional,
            ignore_geographic, ignore_misc
        )

        if "24/7" in channel_name.lower():
            logger.debug(f"[Stream-Mapparr] Cleaned channel name for matching: {cleaned_channel_name}")

        # `callsign` was already resolved above (bug-063 database-or-paren-
        # fallback via _channel_ota_callsign) so the country-filter exemption
        # and this callsign match agree on OTA-ness without a second lookup.
        if callsign:
            logger.debug(f"[Stream-Mapparr] Matching OTA channel: {channel_name} using callsign: {callsign}")

            matching_streams = []
            callsign_pattern = r'\b' + re.escape(callsign) + r'\b'
            needs_corroboration = self._callsign_needs_corroboration(callsign)

            for stream in working_streams:
                if re.search(callsign_pattern, _mname(stream), re.IGNORECASE):
                    if needs_corroboration and not self._callsign_corroborated(_mname(stream), callsign):
                        logger.debug(
                            f"[Stream-Mapparr] Dropping uncorroborated common-word "
                            f"callsign match: {stream['name']!r} for {callsign}")
                        continue
                    matching_streams.append(stream)

            had_call_letter_matches = bool(matching_streams)
            matching_streams = self._drop_network_conflicts(channel_name, matching_streams, logger)

            if matching_streams:
                sorted_streams = self._finalize_streams(
                    matching_streams, allow_same_name_streams, same_country_ids)
                cleaned_stream_names = [self._clean_channel_name(
                    _mname(s), ignore_tags, ignore_quality, ignore_regional,
                    ignore_geographic, ignore_misc, remove_cinemax=channel_has_max
                ) for s in sorted_streams]
                return sorted_streams, cleaned_channel_name, cleaned_stream_names, "Callsign match", database_used
            if had_call_letter_matches:
                # Every stream with these call letters is another network's
                # service. Stop here: the name search below must not pick a
                # stream for this station from its name alone.
                return [], cleaned_channel_name, [], "Call-letter streams name another network", database_used

        # Use fuzzy matching if available
        if self.fuzzy_matcher:
            stream_names = [_mname(stream) for stream in working_streams]
            matched_stream_name, score, match_type = self.fuzzy_matcher.fuzzy_match(
                channel_name, stream_names, ignore_tags, remove_cinemax=channel_has_max,
                ignore_quality=ignore_quality, ignore_regional=ignore_regional,
                ignore_geographic=ignore_geographic, ignore_misc=ignore_misc
            )

            # Alias force-include: exact-normalized alias hits bypass the
            # channel-name re-match filter below (an alias-only stream has low
            # name similarity by design). Collected independently of the fuzzy
            # result so alias-only channels still resolve.
            alias_streams = self._collect_alias_streams(
                channel_name, working_streams, ignore_tags, ignore_quality,
                ignore_regional, ignore_geographic, ignore_misc)

            # EPG event watch: a real, permanently-named channel (e.g. "ESPN") whose
            # CURRENT programme title contains the full target channel name -- for
            # events that never get their own dedicated placeholder stream. Same
            # force-include role as alias_streams; never touches the watched
            # stream's own match_name/identity. See _collect_epg_watch_streams.
            epg_watch_streams = (
                self._collect_epg_watch_streams(
                    channel_name, working_streams, epg_settings, ignore_tags,
                    ignore_quality, ignore_regional, ignore_geographic, ignore_misc,
                    epg_title_cache)
                if epg_settings and epg_settings.get('enabled') else []
            )
            alias_ids = {id(s) for s in alias_streams} | {id(s) for s in epg_watch_streams}

            if matched_stream_name or alias_streams or epg_watch_streams:
                matching_streams = list(alias_streams) + list(epg_watch_streams)

                # Clean the channel name for comparison
                cleaned_channel_for_matching = self._clean_channel_name(
                    channel_name, ignore_tags, ignore_quality, ignore_regional,
                    ignore_geographic, ignore_misc, remove_cinemax=channel_has_max
                )

                # Match streams against the CHANNEL name, not just the best-matched stream
                # This allows collecting all streams that are similar to the channel
                for stream in working_streams:
                    if id(stream) in alias_ids:
                        continue  # already force-included via alias
                    cleaned_stream = self._clean_channel_name(
                        _mname(stream), ignore_tags, ignore_quality, ignore_regional,
                        ignore_geographic, ignore_misc, remove_cinemax=channel_has_max
                    )

                    if not cleaned_stream or len(cleaned_stream) < 2: continue
                    if not cleaned_channel_for_matching or len(cleaned_channel_for_matching) < 2: continue

                    # Check if stream is similar enough to channel using fuzzy matcher's logic
                    stream_lower = cleaned_stream.lower()
                    channel_lower = cleaned_channel_for_matching.lower()
                    
                    # Exact match
                    if stream_lower == channel_lower:
                        matching_streams.append(stream)
                        continue
                    
                    # Substring match: stream contains channel OR channel contains stream
                    if stream_lower in channel_lower or channel_lower in stream_lower:
                        # Issue #62: "nebula one event 1" is contained in "nebula one
                        # event 12", so this branch must apply the same number rule as
                        # the token path below, or Event 1 collects Events 10 to 19
                        # at any threshold under 95.
                        containment_channel_numbers = {t for t in channel_lower.split() if t.isdigit()}
                        if containment_channel_numbers and not (
                                containment_channel_numbers
                                & {t for t in stream_lower.split() if t.isdigit()}):
                            continue
                        # CRITICAL FIX: Add length ratio requirement to prevent false positives
                        # like "story" matching "history" (story is 5 chars, history is 7 chars)
                        # Require strings to be within 75% of same length for substring match
                        # This ensures substring matches are semantically meaningful
                        length_ratio = min(len(stream_lower), len(channel_lower)) / max(len(stream_lower), len(channel_lower))
                        if length_ratio >= 0.75:
                            # Calculate similarity to ensure it meets threshold
                            similarity = self.fuzzy_matcher.calculate_similarity(
                                stream_lower, channel_lower,
                                min_ratio=self.fuzzy_matcher.match_threshold / 100.0)
                            # A name spelled the same but broken into words
                            # differently is the SAME name, not a near miss, so
                            # it is not put through the threshold at all.
                            if (int(similarity * 100) >= self.fuzzy_matcher.match_threshold
                                    or _same_but_for_word_breaks(stream_lower, channel_lower)):
                                matching_streams.append(stream)
                        continue

                    # Token-based matching: check if significant tokens overlap
                    # This catches cases like "ca al jazeera" vs "al jazeera english"
                    # Split into tokens (words)
                    stream_tokens = set(stream_lower.split())
                    channel_tokens = set(channel_lower.split())
                    
                    # CRITICAL FIX: For channels with numeric suffixes (like "Premier Sports 1", "Sky Sports 1"),
                    # we must keep single-digit tokens to prevent false matches between numbered channels.
                    # Detect if channel contains any numbers
                    channel_has_numbers = bool(re.search(r'\d', channel_lower))
                    
                    # Extract numeric tokens from channel name for strict matching
                    channel_number_tokens = {t for t in channel_tokens if t.isdigit()}
                    stream_number_tokens = {t for t in stream_tokens if t.isdigit()}
                    
                    # PREVENT FALSE POSITIVES: If channel contains numbers, stream must also contain matching numbers
                    # This prevents "BBC1" from matching "CBBC", "BBC4" from matching "CBBC", etc.
                    if channel_number_tokens:
                        # Channel has numbers - stream must have at least one matching number
                        if not stream_number_tokens:
                            # Stream has no numbers but channel does - likely false positive, skip
                            continue
                        if not channel_number_tokens & stream_number_tokens:
                            # Stream has numbers but none match channel numbers - skip this stream
                            continue
                    
                    if channel_has_numbers:
                        # Keep ALL tokens including single digits (1, 2, 3, etc.) for numbered channels
                        # This ensures "Premier Sports 1" requires token "1" to match
                        stream_tokens = {t for t in stream_tokens if len(t) >= 1}
                        channel_tokens = {t for t in channel_tokens if len(t) >= 1}
                    else:
                        # For non-numbered channels, remove single-char tokens but keep 2-char tokens like "al"
                        # This prevents matching on noise like single letters
                        stream_tokens = {t for t in stream_tokens if len(t) > 1}
                        channel_tokens = {t for t in channel_tokens if len(t) > 1}
                    
                    # Check if there's significant overlap
                    if stream_tokens and channel_tokens:
                        common_tokens = stream_tokens & channel_tokens
                        overlap_ratio = len(common_tokens) / min(len(stream_tokens), len(channel_tokens))
                        
                        # HYBRID APPROACH: Adjust matching strictness based on threshold
                        # At high thresholds (90%+): Use strict matching (only all channel tokens present)
                        # At lower thresholds (<90%): Use permissive matching (sufficient overlap OR all channel tokens)
                        # This prevents false matches like "Premier Sports 1" matching "Premier Sports 2" at 85%
                        # while still allowing flexibility at lower thresholds
                        # The second test admits a name whose words are broken
                        # differently. It compares the NORMALISED STRINGS, not the
                        # token sets: an earlier version joined the tokens in
                        # SORTED order, which only worked when alphabetical order
                        # happened to match word order. IndiePlex and MoviePlex
                        # passed by that coincidence and RetroPlex did not, because
                        # "plex" sorts before "retro".
                        all_channel_tokens_present = (
                            channel_tokens.issubset(stream_tokens)
                            or _same_but_for_word_breaks(stream_lower, channel_lower))
                        
                        if self.fuzzy_matcher.match_threshold >= 90:
                            # Strict mode: Only match if ALL channel tokens are present in stream
                            # This ensures "Premier Sports 1" only matches streams containing "premier", "sports", AND "1"
                            should_check_similarity = all_channel_tokens_present
                        else:
                            # Permissive mode: Match if sufficient overlap OR all channel tokens present
                            min_tokens_needed = min(len(stream_tokens), len(channel_tokens))
                            has_sufficient_overlap = len(common_tokens) >= min_tokens_needed or overlap_ratio >= 0.75
                            should_check_similarity = has_sufficient_overlap or all_channel_tokens_present
                        
                        if should_check_similarity:
                            # Calculate full string similarity
                            similarity = self.fuzzy_matcher.calculate_similarity(
                                stream_lower, channel_lower,
                                min_ratio=self.fuzzy_matcher.match_threshold / 100.0)
                            # A name spelled the same but broken into words
                            # differently is the SAME name, not a near miss, so
                            # it is not put through the threshold at all.
                            if (int(similarity * 100) >= self.fuzzy_matcher.match_threshold
                                    or _same_but_for_word_breaks(stream_lower, channel_lower)):
                                matching_streams.append(stream)

                if matching_streams:
                    sorted_streams = self._finalize_streams(
                        matching_streams, allow_same_name_streams, same_country_ids)
                    cleaned_stream_names = [self._clean_channel_name(
                        _mname(s), ignore_tags, ignore_quality, ignore_regional,
                        ignore_geographic, ignore_misc, remove_cinemax=channel_has_max
                    ) for s in sorted_streams]
                    reason = ("Alias match" if (alias_streams and not matched_stream_name)
                              else f"Fuzzy match ({match_type}, score: {score})")
                    return sorted_streams, cleaned_channel_name, cleaned_stream_names, reason, database_used

            return [], cleaned_channel_name, [], "No fuzzy match", database_used

        # Fallback to basic substring matching if fuzzy matcher unavailable
        matching_streams = []

        if not working_streams:
            return [], cleaned_channel_name, [], "No streams available", database_used

        # Try exact channel name matching from JSON first
        if channel_info and channel_info.get('channel_name'):
            for stream in working_streams:
                cleaned_stream_name = self._clean_channel_name(
                    _mname(stream), ignore_tags, ignore_quality, ignore_regional,
                    ignore_geographic, ignore_misc, remove_cinemax=channel_has_max
                )
                if not cleaned_stream_name or len(cleaned_stream_name) < 2: continue
                if not cleaned_channel_name or len(cleaned_channel_name) < 2: continue

                if cleaned_stream_name.lower() == cleaned_channel_name.lower():
                    matching_streams.append(stream)

            if matching_streams:
                sorted_streams = self._finalize_streams(
                    matching_streams, allow_same_name_streams, same_country_ids)
                cleaned_stream_names = [self._clean_channel_name(
                    _mname(s), ignore_tags, ignore_quality, ignore_regional,
                    ignore_geographic, ignore_misc, remove_cinemax=channel_has_max
                ) for s in sorted_streams]
                return sorted_streams, cleaned_channel_name, cleaned_stream_names, "Exact match (channels.json)", database_used

        # Fallback to basic substring matching
        for stream in working_streams:
            cleaned_stream_name = self._clean_channel_name(
                _mname(stream), ignore_tags, ignore_quality, ignore_regional,
                ignore_geographic, ignore_misc, remove_cinemax=channel_has_max
            )
            if not cleaned_stream_name or len(cleaned_stream_name) < 2: continue
            if not cleaned_channel_name or len(cleaned_channel_name) < 2: continue

            if cleaned_channel_name.lower() in cleaned_stream_name.lower() or cleaned_stream_name.lower() in cleaned_channel_name.lower():
                matching_streams.append(stream)

        if matching_streams:
            sorted_streams = self._finalize_streams(
                matching_streams, allow_same_name_streams, same_country_ids)
            cleaned_stream_names = [self._clean_channel_name(
                _mname(s), ignore_tags, ignore_quality, ignore_regional,
                ignore_geographic, ignore_misc, remove_cinemax=channel_has_max
            ) for s in sorted_streams]
            return sorted_streams, cleaned_channel_name, cleaned_stream_names, "Basic substring match", database_used

        return [], cleaned_channel_name, [], "No match", database_used

    @staticmethod
    def _drop_network_conflicts(channel_name, streams, logger):
        """Remove call-letter matches whose name names a different network.

        Reads the raw stream name, as zone and country detection do. When every
        stream conflicts the result is empty. It used to keep them all, and on
        2026-11-22 that put 13 CBS streams on FOX - ID Twin Falls (KMVT), whose
        FOX service is a subchannel no provider stream names. The caller
        reports the channel as matched by call letters with nothing to add,
        so a channel with Overwrite off keeps the streams it has.
        """
        kept = [s for s in streams if not network_conflicts(channel_name, s.get('name', ''))]
        dropped = len(streams) - len(kept)
        if not dropped:
            return streams
        if not kept:
            logger.info(f"[Stream-Mapparr] Every call-letter match for {channel_name!r} names another "
                        f"network; adding none of the {len(streams)}")
        else:
            logger.debug(f"[Stream-Mapparr] Dropped {dropped} call-letter match(es) naming another "
                         f"network for {channel_name!r}")
        return kept

    def _get_matches_at_thresholds(self, channel, all_streams, logger, ignore_tags, ignore_quality,
                                   ignore_regional, ignore_geographic, ignore_misc, channels_data,
                                   current_threshold, restrict_matching_to_country=False,
                                   allow_same_name_streams=False,
                                   stream_country_memo=None, channel_info_cache=None,
                                   clean_name_memo=None):
        """Get streams that match at different threshold levels.

        Returns a dict with threshold levels as keys and matched streams as values.

        `stream_country_memo` / `channel_info_cache` (bug-158 review I3): see
        `_match_streams_to_channel` -- Preview calls this once per channel-to-update
        IN ADDITION to `_match_streams_to_channel`, so it is the second scan of the
        full stream list per channel; threading the same memo here is what actually
        eliminates the double-count the review flagged.
        """
        results = {}
        thresholds_to_test = []

        # Generate threshold steps going down from current
        test_threshold = current_threshold
        while test_threshold >= 65:
            thresholds_to_test.append(test_threshold)
            test_threshold -= 5

        # Ensure we test at least down to 70 if current is higher
        if 70 not in thresholds_to_test and current_threshold > 70:
            thresholds_to_test.append(70)
            thresholds_to_test.sort(reverse=True)

        channel_name = channel['name']
        channel_info, channel_info_matches = self._get_channel_info_and_matches(
            channel, channels_data, logger, restrict_matching_to_country, channel_info_cache)
        channel_has_max = 'max' in channel_name.lower()

        # bug-161 review D1: the exemption below must use the SAME runtime
        # OTA signal _match_streams_to_channel uses (_channel_ota_callsign),
        # not `_is_ota_channel(channel_info)` alone -- that predicate is False
        # for every channel in the shipped databases (none carry a `callsign`
        # entry), which made the original guard dead code. This is a
        # per-CHANNEL call, not per-stream, and the `restrict_matching_to_country
        # and` short-circuit keeps it from running at all on the setting-OFF
        # path (byte-identical cost).
        #
        # NOTE (pre-existing, not fixed here): the callsign-MATCHING branch a
        # few lines down still gates on `_is_ota_channel(channel_info)` only,
        # so it never actually fires against the shipped databases either --
        # Preview's threshold scan has no bug-063 paren-callsign fallback of
        # its own and falls through to fuzzy threshold matching for every real
        # OTA channel, unlike _match_streams_to_channel. This fix only makes
        # the two AGREE on which channels are OTA for the country filter; it
        # does not change which one actually callsign-matches.
        candidate_streams = all_streams
        same_country_ids = None
        if restrict_matching_to_country and not self._channel_ota_callsign(
                channel, channel_info, ignore_tags=ignore_tags):
            channel_country_code = self._channel_country_code(channel, channel_info, channel_info_matches)
            if channel_country_code:
                kept, same_ids = [], set()
                for stream in candidate_streams:
                    verdict = country_detect.classify(
                        channel_country_code, self._resolve_stream_country(stream, stream_country_memo))
                    if verdict is country_detect.FOREIGN:
                        continue
                    kept.append(stream)
                    if verdict is country_detect.SAME:
                        same_ids.add(id(stream))
                candidate_streams = kept
                same_country_ids = same_ids

        # For OTA channels, callsign matching doesn't use threshold
        # The same call-letter test _match_streams_to_channel uses. This read
        # _is_ota_channel(channel_info), which is always False in production
        # (bug-161), so every station took the fuzzy loop below: 7 thresholds
        # x every stream, and about 10 seconds per channel in the container
        # (measured 2026-11-22, a 166-channel Preview estimated 30 minutes).
        callsign = self._channel_ota_callsign(channel, channel_info, ignore_tags=ignore_tags)
        if callsign:
            callsign_pattern = r'\b' + re.escape(callsign) + r'\b'
            needs_corroboration = self._callsign_needs_corroboration(callsign)
            matching_streams = []

            for stream in candidate_streams:
                if re.search(callsign_pattern, _mname(stream), re.IGNORECASE):
                    if needs_corroboration and not self._callsign_corroborated(_mname(stream), callsign):
                        continue
                    matching_streams.append(stream)
            had_call_letter_matches = bool(matching_streams)
            matching_streams = self._drop_network_conflicts(channel['name'], matching_streams, logger)

            if matching_streams:
                sorted_streams = self._finalize_streams(
                    matching_streams, allow_same_name_streams, same_country_ids)
                results[f"callsign_{current_threshold}"] = {
                    'streams': sorted_streams,
                    'match_type': 'Callsign match'
                }
                return results
            if had_call_letter_matches:
                return results  # every call-letter stream names another network
            # No stream carries the call letters: fall through to the name
            # search, as _match_streams_to_channel does.

        # For non-OTA channels, test each threshold.
        # Alias hits are threshold-independent — collect once, before the loop.
        alias_streams = self._collect_alias_streams(
            channel_name, candidate_streams, ignore_tags, ignore_quality,
            ignore_regional, ignore_geographic, ignore_misc)
        alias_ids = {id(s) for s in alias_streams}

        # Cleaning a stream name is the expensive step (97% of the time,
        # measured 2026-11-22), and the result depends only on the stream and
        # on whether the channel is a Cinemax channel, never on the threshold
        # or the channel. So each name is cleaned once per run: `clean_name_memo`
        # is one dict for the whole Preview, keyed by (stream id, max flag).
        if clean_name_memo is None:
            clean_name_memo = {}

        def _cleaned_lower(stream):
            key = (stream.get('id', id(stream)), channel_has_max)
            if key not in clean_name_memo:
                cleaned = self._clean_channel_name(
                    _mname(stream), ignore_tags, ignore_quality, ignore_regional,
                    ignore_geographic, ignore_misc, remove_cinemax=channel_has_max)
                clean_name_memo[key] = cleaned.lower() if cleaned and len(cleaned) >= 2 else None
            return clean_name_memo[key]

        stream_names = [_mname(stream) for stream in candidate_streams]

        for threshold in thresholds_to_test:
            if not self.fuzzy_matcher:
                continue

            # Temporarily set the threshold
            original_threshold = self.fuzzy_matcher.match_threshold
            self.fuzzy_matcher.match_threshold = threshold

            try:
                matched_stream_name, score, match_type = self.fuzzy_matcher.fuzzy_match(
                    channel_name, stream_names, ignore_tags, remove_cinemax=channel_has_max,
                    ignore_quality=ignore_quality, ignore_regional=ignore_regional,
                    ignore_geographic=ignore_geographic, ignore_misc=ignore_misc
                )

                if matched_stream_name or alias_streams:
                    cleaned_matched = self._clean_channel_name(
                        matched_stream_name, ignore_tags, ignore_quality, ignore_regional,
                        ignore_geographic, ignore_misc, remove_cinemax=channel_has_max
                    ) if matched_stream_name else ""

                    matching_streams = list(alias_streams)
                    if cleaned_matched and len(cleaned_matched) >= 2:
                        target = cleaned_matched.lower()
                        for stream in candidate_streams:
                            if id(stream) in alias_ids:
                                continue  # already force-included via alias
                            if _cleaned_lower(stream) == target:
                                matching_streams.append(stream)

                    if matching_streams:
                        sorted_streams = self._finalize_streams(
                            matching_streams, allow_same_name_streams, same_country_ids)
                        results[threshold] = {
                            'streams': sorted_streams,
                            'match_type': match_type if matched_stream_name else "alias",
                            'score': score
                        }
            finally:
                # Restore original threshold
                self.fuzzy_matcher.match_threshold = original_threshold
        
        return results

    def _send_progress_update(self, action_id, status, progress, message, context=None, details=None):
        """Send WebSocket progress update to frontend as a notification.

        Sends completion notifications via WebSocket. Uses a notification pattern
        that works with Dispatcharr's frontend notification system.

        Only sends for completion (100% or success/error) to avoid spam.

        When `details` is provided (e.g. {"channels": 4, "streams": 37,
        "duration_sec": 1.2, "csv": "..."}), the fields are merged into the
        WebSocket payload so richer UI consumers can render counts, and are
        also used as the body of the completion notification.
        """
        try:
            from core.utils import send_websocket_update

            # Persist live progress + emit start/periodic toasts so the separate
            # View Check Progress action (possibly a different Plugin instance)
            # can read accurate state. Never let this break the primary path.
            try:
                _persisted_state = self._persist_progress(action_id, status, progress, message)
            except Exception as e:
                _persisted_state = None
                LOGGER.debug(f"[Stream-Mapparr] progress persist failed: {_exc_label(e)}")

            self._report_task_progress(context, action_id, progress, message)

            is_complete = progress >= 100 or status in ('success', 'completed', 'error')
            if not is_complete:
                LOGGER.debug(f"[Stream-Mapparr] Progress: {action_id} - {progress}% - {message}")
                return

            is_success = status in ('success', 'completed')

            # Persist last-results summary for the View Last Results action
            # (skip internal sub-steps so the parent op's summary is preserved).
            if action_id not in self._INTERNAL_PROGRESS_ACTIONS:
                try:
                    duration = None
                    st = _persisted_state if _persisted_state is not None else self._load_progress_state()
                    if st.get('start_time') and st.get('end_time'):
                        duration = round(st['end_time'] - st['start_time'], 1)
                    self._save_last_results(action_id, 'success' if is_success else 'error',
                                            message, details, duration)
                except Exception as e:
                    LOGGER.debug(f"[Stream-Mapparr] last-results persist failed: {_exc_label(e)}")

            notification_data = {
                'type': 'notification',
                'level': 'success' if is_success else 'error',
                'message': message,
                'title': f'Stream-Mapparr: {action_id.replace("_", " ").title()}',
                'plugin': 'stream-mapparr',
                'action': action_id,
            }
            if details:
                notification_data['details'] = details

            log_level = LOGGER.info if is_success else LOGGER.error
            log_level(f"[Stream-Mapparr] ✅ {action_id.replace('_', ' ').upper()} COMPLETED: {message}")

            LOGGER.debug(f"[Stream-Mapparr] Sending WebSocket notification: {notification_data}")
            send_websocket_update('updates', 'update', notification_data)
        except Exception as e:
            LOGGER.warning(f"[Stream-Mapparr] Failed to send notification: {_exc_label(e)}")

    # Internal sub-steps that must NOT surface as their own "operation" in the
    # progress/last-results state (e.g. load_process_channels is called inside
    # preview/add actions — tracking it would double-fire the started toast and
    # overwrite the parent op's last-results summary).
    _INTERNAL_PROGRESS_ACTIONS = frozenset({'load_process_channels'})

    # ----- Persisted progress + last-results state (View Check Progress / View Last Results) -----
    def _write_json_atomic(self, path, data):
        """Atomically write JSON via temp file + os.replace (never leaves a half file)."""
        tmp = path + '.tmp'
        try:
            with open(tmp, 'w') as f:
                json.dump(data, f, default=str)
            os.replace(tmp, path)
        except Exception as e:
            LOGGER.warning(f"[Stream-Mapparr] Failed to write {path}: {_exc_label(e)}")
            try:
                os.remove(tmp)
            except OSError:
                pass

    def _read_json_file(self, path):
        """Read a JSON file, returning None if missing or corrupt."""
        try:
            with open(path, 'r') as f:
                return json.load(f)
        except FileNotFoundError:
            return None
        except (json.JSONDecodeError, ValueError) as e:
            LOGGER.warning(f"[Stream-Mapparr] Corrupt JSON {path}: {_exc_label(e)}")
            return None

    def _save_progress_state(self, state):
        self._write_json_atomic(PluginConfig.PROGRESS_STATE_FILE, state)

    def _load_progress_state(self):
        data = self._read_json_file(PluginConfig.PROGRESS_STATE_FILE)
        return data if isinstance(data, dict) else {"status": "idle"}

    def _save_last_results(self, action_id, status, message, details, duration_seconds=None):
        from datetime import datetime, timezone
        self._write_json_atomic(PluginConfig.LAST_RESULTS_FILE, {
            "action": action_id,
            "status": status,
            "message": message,
            "details": details or {},
            "duration_seconds": duration_seconds,
            "completed_at": datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z'),
        })

    def _emit_plugin_toast(self, message):
        """Push a lightweight live toast to the frontend (IPTV-Checker 'plugin' shape)."""
        try:
            from core.utils import send_websocket_update
            send_websocket_update('updates', 'update', {
                "type": "plugin", "plugin": self.name, "message": message,
            })
        except Exception as e:
            LOGGER.debug(f"[Stream-Mapparr] live toast failed: {_exc_label(e)}")

    def _persist_progress(self, action_id, status, progress, message):
        """Record the running/completed state to disk and emit a rate-limited live
        toast. Called for every _send_progress_update so 'View Check Progress'
        (a separate action invocation, possibly a different Plugin instance) can
        read accurate live state."""
        if action_id in self._INTERNAL_PROGRESS_ACTIONS:
            return None
        now = time.time()
        norm = 'running' if status == 'running' else ('complete' if status in ('success', 'completed') else 'error')
        prev = self._load_progress_state()
        # Start a fresh clock when a new running operation begins.
        is_new_op = norm == 'running' and not (prev.get('action') == action_id and prev.get('status') == 'running')
        start_time = now if is_new_op else prev.get('start_time', now)
        state = {
            "action": action_id, "status": norm, "progress": int(progress),
            "message": message, "start_time": start_time, "updated_at": now,
        }
        if norm != 'running':
            state["end_time"] = now
        self._save_progress_state(state)

        label = action_id.replace('_', ' ').title()
        if is_new_op:
            # "Started" toast — point the user at the progress action. The item
            # count is not known yet here (the action builds its ProgressTracker
            # later), so don't claim one — that count belongs to the % toasts.
            self._last_progress_toast = now
            self._emit_plugin_toast(f"🔄 {label}: started. Use 📊 View Status to monitor")
        elif norm == 'running' and progress > 0:
            interval = _progress_toast_interval_for(getattr(self, '_op_total_items', None))
            if now - getattr(self, '_last_progress_toast', 0.0) >= interval:
                self._last_progress_toast = now
                eta = _eta_from_progress(now - start_time, progress)
                self._emit_plugin_toast(f"🔄 {label}: {int(progress)}% · ETA {format_eta(eta)}")
        return state

    def _format_last_results(self, data):
        """Human-readable summary block for the View Last Results toast."""
        action = (data.get('action') or 'operation').replace('_', ' ').title()
        lines = [f"📋 Last Results — {action}"]
        if data.get('completed_at'):
            lines.append(f"🕐 {self._completed_at_label(data['completed_at'])}")
        if data.get('duration_seconds') is not None:
            lines.append(f"⏱️ Took {format_eta(data['duration_seconds'])}")
        lines.append("")
        if data.get('message'):
            lines.append(data['message'])
        details = data.get('details') or {}
        printable = {k: v for k, v in details.items() if v is not None}
        if printable:
            lines.append("")
            for k, v in printable.items():
                lines.append(f"  • {k.replace('_', ' ')}: {v}")
        return "\n".join(lines)

    def _completed_at_label(self, completed_at, now=None):
        """A stored UTC completion time shown in Dispatcharr's timezone with its age.

        The last-results file stores UTC ISO text ("2026-11-22T17:52:50Z"). Shown
        raw, a run that ended three minutes ago read as a time five hours away
        and looked like an old run (2026-11-22). Returns e.g.
        "2026-11-22 11:52:50 CST (3m 5s ago)". Falls back to the stored text on
        any error.
        """
        try:
            ended = datetime.fromisoformat(str(completed_at).replace('Z', '+00:00'))
            if ended.tzinfo is None:
                ended = ended.replace(tzinfo=pytz.utc)
            local = ended.astimezone(pytz.timezone(self._dispatcharr_timezone()))
            now = now if now is not None else datetime.now(pytz.utc)
            age = format_eta((now - ended).total_seconds())
            return f"{local.strftime('%Y-%m-%d %H:%M:%S %Z')} ({age} ago)"
        except Exception:
            return str(completed_at)

    def view_status_action(self, settings, logger):
        """📊 View Status: the running operation's progress, or the last result.

        Replaces the View Check Progress and View Last Results buttons
        (2026-11-22). On Dispatcharr 0.34 the task banner and Tasks list show a
        run started from a button, but the scheduled run starts in the plugin's
        own timer thread and appears only here, as does every run on 0.33.
        A run whose progress has not moved for PROGRESS_STALE_SECONDS also
        shows the last finished result, because it may have ended without
        writing a final state.
        """
        st = self._load_progress_state()
        last = self._read_json_file(PluginConfig.LAST_RESULTS_FILE)
        if st.get('status') == 'running':
            msg = self.view_check_progress_action(settings, logger)["message"]
            stale = (time.time() - st.get('updated_at', 0)) > PluginConfig.PROGRESS_STALE_SECONDS
            if stale and last:
                msg += "\n\n" + self._format_last_results(last)
            return {"status": "success", "message": msg}
        if not last:
            return {"status": "success", "message":
                    "No operation is running and none has finished yet.\n\nRun Preview, Match & Assign, "
                    "Sort or Probe Throughput, then check back here."}
        return {"status": "success", "message":
                "No operation is currently running.\n\n" + self._format_last_results(last)}

    def view_check_progress_action(self, settings, logger):
        """📊 Show live progress + ETA of the currently running operation.
        No longer a button (View Status shows this); kept so a caller that
        still sends the old action id gets an answer."""
        st = self._load_progress_state()
        if st.get('status') == 'running':
            label = (st.get('action') or 'operation').replace('_', ' ').title()
            progress = st.get('progress', 0)
            start = st.get('start_time')
            now = time.time()
            updated = st.get('updated_at', start or now)
            if start and progress > 0:
                eta_str = format_eta(_eta_from_progress(now - start, progress))
            else:
                eta_str = "calculating..."
            msg = f"🔄 {label}: {progress}% · ETA {eta_str}"
            if (now - updated) > PluginConfig.PROGRESS_STALE_SECONDS:
                msg += ("\n\n⚠️ No progress update in 3+ minutes. The run may have "
                        "stalled or already finished.")
            return {"status": "success", "message": msg}

        last = self._read_json_file(PluginConfig.LAST_RESULTS_FILE)
        if last:
            label = (last.get('action') or 'operation').replace('_', ' ').title()
            ended = (f" (finished {self._completed_at_label(last['completed_at'])})"
                     if last.get('completed_at') else "")
            return {"status": "success", "message":
                    f"No operation is currently running.\n\nLast run — {label}{ended}: {last.get('message', '')}"}
        return {"status": "success", "message":
                "No operation is currently running.\n\nStart Match & Assign, Sort, or Probe "
                "Throughput, then check back here for live progress and ETA."}

    def view_last_results_action(self, settings, logger):
        """📋 Show a summary of the last completed operation."""
        st = self._load_progress_state()
        # Only defer to the progress view for a FRESH running op. A crashed or
        # container-restarted run leaves a stale 'running' flag that must not
        # wedge this view forever (QA M3).
        if st.get('status') == 'running' and (time.time() - st.get('updated_at', 0)) <= PluginConfig.PROGRESS_STALE_SECONDS:
            return {"status": "success", "message":
                    "An operation is currently running.\n\nUse 📊 View Status to see live status."}
        last = self._read_json_file(PluginConfig.LAST_RESULTS_FILE)
        if not last:
            return {"status": "success", "message":
                    "No results yet.\n\nRun Match & Assign, Sort, or Probe Throughput, then check back here."}
        return {"status": "success", "message": self._format_last_results(last)}

    def test_regex_rules_action(self, settings, logger):
        """Immediate action: preview what stream_name_regex_rules would do, against
        ALL streams (unscoped). Read-only; spec §6."""
        try:
            rules, report = self._resolve_stream_regex_rules(settings)
            rejected = [r for r in report if r["status"] != "ok"]
            rule_lines = [f"rule {r['index'] + 1}: {r['status']}"
                          + (f" — {r['detail']}" if r["detail"] else "")
                          for r in report]
            if not rules:
                if not report:
                    return {"status": "error",
                            "message": "No rules configured — set Stream Name Regex Rules first."}
                return {"status": "error",
                        "message": self._fit_toast(["No valid rules."] + rule_lines)}

            streams = self._get_all_streams(logger)
            if not streams:
                return {"status": "error",
                        "message": "No streams loaded from Dispatcharr — nothing to test against."}

            counters = _apply_regex_rules_to_streams(streams, rules, logger)
            changed = [s for s in streams if s["match_name"] != (s.get("name") or "")]
            samples = []
            for s in changed[:PluginConfig.REGEX_TEST_SAMPLES]:
                before = _escape_invisibles((s.get("name") or "")[:80])
                after = s["match_name"][:80]
                after = ("(empty — stream becomes unmatchable)"
                         if not after.strip() else _escape_invisibles(after))
                samples.append(f"{before} -> {after}")

            rejected_lines = [f"rule {r['index'] + 1}: {r['status']}"
                              + (f" — {r['detail']}" if r["detail"] else "")
                              for r in rejected]
            msg_parts = [
                f"{len(rules)} rule(s) ok" + (f", {len(rejected)} rejected" if rejected else ""),
                *rejected_lines,
                f"{len(changed):,} of {len(streams):,} stream names would change "
                "(tested against ALL streams — ignores M3U/group scoping).",
            ]
            if counters["emptied"]:
                msg_parts.append(f"⚠ {counters['emptied']} name(s) become empty (unmatchable).")
            if counters["skipped_long"] or counters["growth_reverted"] or counters["budget_tripped"]:
                msg_parts.append(f"⚠ containment: {counters['skipped_long']} skipped (too long), "
                                 f"{counters['growth_reverted']} growth-capped"
                                 + (", time budget exceeded" if counters["budget_tripped"] else ""))
            msg_parts.append("Note: normalization and ignore tags apply AFTER these rules — "
                             "remaining quality tags etc. are cleaned downstream.")
            if samples:
                msg_parts.append("Samples (non-printing chars escaped):")
                msg_parts.extend(samples)

            # The samples are the reason to run this action, and there can be
            # twenty of them at up to about 165 characters each, so the readout
            # does not fit a toast and never did. Write the whole thing to a file
            # and let the toast carry the headline, the same way the country
            # check and the bug report do. A failed write is reported rather than
            # hidden: the readout still has to reach the operator somehow.
            path = None
            try:
                path = os.path.join(self._readout_dir(), "test-regex-rules.txt")
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write("\n".join(msg_parts) + "\n")
            except Exception as write_error:
                logger.warning(
                    f"[Stream-Mapparr] Could not write the regex rule test: {_exc_label(write_error)}")
                path = None

            result = {"status": "success", "message": self._fit_toast(msg_parts)}
            if path:
                result["file"] = path
            return result
        except Exception as e:
            logger.error(f"[Stream-Mapparr] test_regex_rules failed: {_exc_label(e)}")
            return {"status": "error", "message": f"Test failed: {_exc_label(e)}"}

    def _check_operation_lock(self, logger):
        """
        Check if an operation is currently running.
        Returns (is_locked, lock_info) where lock_info contains action name and start time.
        Auto-expires locks older than configured timeout.
        Verifies process is actually running to handle container restarts.
        Held when either the data-dir file or (during the rollout) the old /data file says so.
        """
        for lock_file in self._state_paths("OPERATION_LOCK_FILE"):
            is_locked, lock_info = self._check_operation_lock_file(lock_file, logger)
            if is_locked:
                return True, lock_info
        return False, None

    def _check_operation_lock_file(self, lock_file, logger):
        """_check_operation_lock for one lock file: stale and orphaned files are removed."""
        if not os.path.exists(lock_file):
            return False, None

        try:
            with open(lock_file, 'r') as f:
                lock_data = json.load(f)

            action_name = lock_data.get('action', 'unknown')
            lock_time_str = lock_data.get('start_time')
            lock_pid = lock_data.get('pid')

            if lock_time_str:
                lock_time = datetime.fromisoformat(lock_time_str)
                age_minutes = (datetime.now() - lock_time).total_seconds() / 60

                # Auto-expire stale locks
                if age_minutes > PluginConfig.OPERATION_LOCK_TIMEOUT_MINUTES:
                    logger.warning(f"[Stream-Mapparr] Found stale lock from {action_name} ({age_minutes:.1f} min old), auto-removing")
                    os.remove(lock_file)
                    return False, None

                # Check if the process is actually still running (handles container restarts)
                if lock_pid:
                    try:
                        # Check if process exists by sending signal 0 (doesn't actually kill)
                        os.kill(lock_pid, 0)
                        # Process exists, lock is valid
                    except (OSError, ProcessLookupError):
                        # Process doesn't exist - lock is orphaned
                        logger.warning(f"[Stream-Mapparr] Found orphaned lock from {action_name} (process {lock_pid} no longer running), removing")
                        os.remove(lock_file)
                        return False, None

                return True, {
                    'action': action_name,
                    'start_time': lock_time,
                    'age_minutes': age_minutes
                }
        except Exception as e:
            logger.error(f"[Stream-Mapparr] Error reading lock file: {_exc_label(e)}")
            # If lock file is corrupt, remove it
            try:
                os.remove(lock_file)
            except:
                pass
            return False, None

        return False, None

    def _acquire_operation_lock(self, action_name, logger):
        """
        Acquire operation lock. Returns True if acquired, False if already locked.
        """
        is_locked, lock_info = self._check_operation_lock(logger)

        if is_locked:
            logger.warning(f"[Stream-Mapparr] Cannot start {action_name} - {lock_info['action']} is already running ({lock_info['age_minutes']:.1f} min)")
            return False

        try:
            lock_data = {
                'action': action_name,
                'start_time': datetime.now().isoformat(),
                'pid': os.getpid()
            }
            written = []
            try:
                for path in self._state_paths("OPERATION_LOCK_FILE"):
                    self._ensure_state_dir(path)
                    with open(path, 'w') as f:
                        json.dump(lock_data, f, indent=2)
                    written.append(path)
            except Exception:
                # A lock held in one file only would block every run until it expires.
                for path in written:
                    try:
                        os.remove(path)
                    except OSError:
                        pass
                raise

            logger.info(f"[Stream-Mapparr] Lock acquired for {action_name}")
            return True
        except Exception as e:
            logger.error(f"[Stream-Mapparr] Failed to acquire lock: {_exc_label(e)}")
            return False

    def _release_operation_lock(self, logger):
        """Release operation lock."""
        for path in self._state_paths("OPERATION_LOCK_FILE"):
            try:
                if os.path.exists(path):
                    os.remove(path)
                    logger.debug("[Stream-Mapparr] Lock released")
            except Exception as e:
                logger.warning(f"[Stream-Mapparr] Failed to release lock: {_exc_label(e)}")

    def _get_channel_info_from_json(self, channel_name, channels_data, logger):
        """Find channel info from channels.json by matching channel name."""
        for entry in channels_data:
            if entry.get('channel_name', '') == channel_name:
                return entry

        channel_name_lower = channel_name.lower()
        for entry in channels_data:
            if entry.get('channel_name', '').lower() == channel_name_lower:
                return entry
        return None

    def _get_all_channel_info_matches(self, channel_name, channels_data):
        """Return every channels_data entry whose name matches `channel_name`.

        Returns every entry whose name matches case-insensitively (bug-160:
        channel_database=All can load the same channel_name from several
        *_channels.json files with disagreeing _country_code values). This list
        feeds only the country decision in _channel_country_code. It does NOT
        stop at an exact-case tier the way _get_channel_info_from_json does:
        NO lists "Canal+ 1" and PL lists "CANAL+ 1", and an exact-case tier
        would let the PL entry decide alone, classing a Norwegian channel named
        "CANAL+ 1" as Polish and refusing its Norwegian streams. Added as a
        separate lookup rather than changing _get_channel_info_from_json's
        existing single-match contract, which other callers rely on.
        """
        channel_name_lower = channel_name.lower()
        return [e for e in channels_data if e.get('channel_name', '').lower() == channel_name_lower]

    def _group_key_for_channel(self, base_key, channel, channel_info, restrict_to_country,
                               channel_info_matches=None, ignore_tags=None):
        """Group key for a channel, country-qualified when the country filter is on.

        bug-158: matching runs once per group on the leader channel and the result is
        assigned to every member, but country is a per-channel property. Since
        PROVIDER_PREFIX_PATTERNS strips country prefixes during normalization, a
        "UK: CNN" and a "US CNN" channel collapse into one group and the leader's
        country would govern both. Splitting the key keeps each country's channels
        matched against their own country. Key is unchanged when the setting is off,
        so non-users see no behaviour change at all.

        bug-160: `channel_info_matches` -- every channels_data entry whose name
        matched (see _get_all_channel_info_matches) -- is threaded through so this
        resolves a channel's country through the SAME ambiguity-aware path
        _match_streams_to_channel's filter and _same_country_ids_for use, rather
        than the plain two-argument _channel_country_code form. Without it, a
        channel_database=All box could group a channel under a country the filter
        itself refuses to trust: CNN matches BR/CA/ES/NL/UK/US, and the two-argument
        form takes the first alphabetical match (BR) with no ambiguity check, which
        would group a US channel under Brazil even though the filter correctly
        stayed hands-off.

        bug-161: OTA channels are never qualified, even when the setting is on.
        `base_key` is already `OTA_<callsign>` for them when the channel-database
        entry itself supplies a callsign (see _build_channel_groups) -- callsign
        is a stronger, per-channel identity than a country code, and since OTA
        is now exempt from the filter itself (_match_streams_to_channel,
        _get_matches_at_thresholds, _same_country_ids_for), qualifying its group
        key with a country would be inconsistent: it would still split e.g. two
        same-callsign channels loaded from different country databases even
        though nothing downstream ever enforces that split for OTA.

        Uses `_channel_ota_callsign`, NOT `_is_ota_channel(channel_info)` alone
        (review D1): that predicate is False for every channel in the shipped
        databases (none carry a `callsign` entry), so gating on it alone left
        `_build_channel_groups`' bug-063-fallback OTA channels (cleaned-name
        base_key, not `OTA_<callsign>` -- see the note in _build_channel_groups)
        still eligible for country-qualification. `restrict_to_country` is
        checked FIRST so `_channel_ota_callsign` never runs on the setting-OFF
        path (byte-identical cost).
        """
        if not restrict_to_country or self._channel_ota_callsign(
                channel, channel_info, ignore_tags=ignore_tags):
            return base_key
        code = self._channel_country_code(channel, channel_info, channel_info_matches)
        return f"{base_key}@@{code}" if code else base_key

    def _build_channel_groups(self, channels, channels_data, logger, ignore_tags, ignore_quality,
                              ignore_regional, ignore_geographic, ignore_misc,
                              restrict_matching_to_country=False, channel_info_cache=None):
        """Group `channels` by normalized name (OTA channels by callsign),
        country-qualified via `_group_key_for_channel` when the country filter
        is on. Key is unchanged when the setting is off.

        bug-158 review finding I1: this is the SINGLE grouping implementation
        shared by Match & Assign, Preview, and Manage Channel Visibility.
        Manage Channel Visibility previously carried its own copy of this loop
        that never called `_group_key_for_channel`, so with the setting on it
        re-collapsed the country-split groups Match & Assign had just created
        (e.g. `cnn@@US` + `cnn@@UK` back into one `cnn`) and its "enable one
        channel per group" latch then enabled only one of the two countries --
        silently undoing the fix this branch shipped. All three call sites
        must build groups through this one function or they can disagree again.

        NOTE (bug-161 review D1, pre-existing, NOT fixed here): the
        `OTA_<callsign>` grouping branch below is gated on
        `_is_ota_channel(channel_info)` alone, which is False for every
        channel in the shipped databases (none carry a `callsign` entry -- see
        `_channel_ota_callsign`'s docstring). So in production every OTA
        channel groups by its cleaned NAME here, never by callsign, even
        though `_match_streams_to_channel` matches it by callsign via the
        bug-063 paren-callsign fallback. This is unrelated to the country
        filter (grouping happens whether or not `restrict_matching_to_country`
        is set) and predates this branch; flagged for a future fix, not
        addressed as part of bug-161's scope.
        """
        channel_groups = {}
        for channel in channels:
            channel_info, channel_info_matches = self._get_channel_info_and_matches(
                channel, channels_data, logger, restrict_matching_to_country, channel_info_cache)
            if self._is_ota_channel(channel_info):
                callsign = channel_info.get('callsign', '')
                group_key = f"OTA_{callsign}" if callsign else self._clean_channel_name(channel['name'], ignore_tags)
            else:
                group_key = self._clean_channel_name(
                    channel['name'], ignore_tags, ignore_quality, ignore_regional, ignore_geographic, ignore_misc)

            group_key = self._group_key_for_channel(
                group_key, channel, channel_info, restrict_matching_to_country, channel_info_matches,
                ignore_tags=ignore_tags)

            channel_groups.setdefault(group_key, []).append(channel)
        return channel_groups

    def save_settings(self, settings, context):
        """Save settings. Schedule changes are applied via the Update Schedule action."""
        try:
            LOGGER.debug(f"[Stream-Mapparr] Saving settings with keys: {list(settings.keys())}")
            return {
                "success": True,
                "message": "Settings saved! Use 'Update Schedule' to apply schedule changes."
            }
        except Exception as e:
            self._log_exception(LOGGER, "Error saving settings", e)
            return {
                "success": False,
                "message": f"Error: {_exc_label(e)}"
            }

    @staticmethod
    def _fit_toast(parts, budget=None):
        """Join `parts` into a message a toast can show, and admit what was cut.

        Dispatcharr clips a toast at roughly TOAST_BUDGET_CHARS, takes the cut
        from the MIDDLE rather than the end, adds no ellipsis and collapses
        newlines. An over-long message therefore loses its middle silently, and
        the operator reads a beginning and an end that were never next to each
        other with nothing on screen to say so.

        Lines are dropped from the END, keeping the order the caller chose, so
        put the summary first and the detail last. The count of dropped lines is
        appended, because a truncation the reader can see is a different thing
        from one they cannot.
        """
        budget = PluginConfig.TOAST_BUDGET_CHARS if budget is None else budget
        lines = [str(part) for part in parts]
        if not lines:
            return ""
        joined = "\n".join(lines)
        if len(joined) <= budget:
            return joined
        kept = []
        used = 0
        for index, line in enumerate(lines):
            note = f"\n(+{len(lines) - index} more line(s) not shown)"
            if used + len(line) + len(note) > budget:
                break
            kept.append(line)
            used += len(line) + 1
        dropped = len(lines) - len(kept)
        if not kept:
            # One line on its own is longer than the whole budget, so there is
            # nothing to drop and the only honest option is a hard cut.
            return lines[0][:budget]
        return "\n".join(kept) + f"\n(+{dropped} more line(s) not shown)"

    @staticmethod
    def _cooperative_yield():
        """Hand the worker back between units of matching work.

        Dispatcharr's uWSGI runs gevent with early monkey-patching, so a thread
        here is a greenlet: it holds the whole worker until it yields, and a
        greenlet doing arithmetic yields nowhere on its own. The consequence is
        not that the run is slow, it is that every OTHER request served by that
        worker waits for the run to finish (bug-117). Choosing the background
        path does not help, because the background thread is a greenlet too.

        Once monkey-patching has run, time.sleep is gevent.sleep, and sleeping
        for zero returns to the hub and comes straight back, so any other
        greenlet that is ready gets a turn. Where nothing has patched it, as in
        the tests and in any plain Python import of this module, the call does
        nothing and cannot fail. The regex pre-processing pass already uses this
        and is the shape copied here.
        """
        time.sleep(0)

    def _should_run_sync(self, action, eta_seconds, lockable_actions):
        """Decide whether `action` may run inline in the HTTP request.

        Running inline blocks a whole uWSGI gevent worker for the duration (the
        matcher is CPU-bound and greenlets only switch on I/O), so we say yes only
        for jobs we are confident are trivial. `eta_seconds` is optimistic and can
        be sized off a stale channel set, hence ETA_SAFETY_FACTOR (bug-117).

        An unknown ETA (no cached processed_data yet) means we cannot size the job
        at all — that backgrounds too.
        """
        if action not in lockable_actions or eta_seconds is None:
            return False
        padded_eta = eta_seconds * PluginConfig.ETA_SAFETY_FACTOR
        return padded_eta < PluginConfig.SYNC_THRESHOLD_SECONDS

    # ── Run timing, so the estimate calibrates itself ──────────────────────
    # The shipped rate was fitted on one installation. The matcher's speed
    # depends on the machine and on the shape of the channel names, so a rate
    # measured HERE beats one fitted elsewhere as soon as one run has finished.

    def _record_run_timing(self, path, groups, streams, duration):
        """Record what a completed run actually cost. Never raises: timing is
        diagnostics and must not break the run it measures."""
        tmp = f"{path}.tmp-{os.getpid()}"
        try:
            groups, streams, duration = int(groups), int(streams), float(duration)
            if groups <= 0 or streams <= 0 or duration <= 0:
                return  # nothing to learn from
            rate = duration / (groups * (streams / 1000.0))
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"groups": groups, "streams": streams,
                           "duration_seconds": round(duration, 1),
                           "seconds_per_group_per_1k_streams": round(rate, 6),
                           "recorded_at": time.time()}, f)
            os.replace(tmp, path)
        except Exception:
            try:
                os.unlink(tmp)
            except Exception:
                pass

    def _observed_rate(self, path):
        """Return the rate measured on this installation, or None.

        None means "use the shipped fallback". Returning zero instead would make
        every estimate zero, which would send a long job down the synchronous
        path and freeze a worker.

        THE LOWER BOUND USED TO REJECT REAL MEASUREMENTS. It was 0.01, and a
        live installation measured 0.008: 117 groups over 19,493 streams in 18.2
        seconds. Its own correct timing was thrown away on every run, the shipped
        fallback of 1.61 was used instead, and the opening estimate read 1 hour 1
        minute for a job that took 18 seconds, permanently, because the machine
        was simply faster than the bracket allowed for.

        The bound exists to stop a run that was cut short, or that sat behind a
        lock, from poisoning future estimates. That is worth keeping, so the
        floor moves rather than disappears: it is now low enough to believe a
        fast machine and still high enough to reject a rate that would predict
        an instantaneous run and send a long job down the synchronous path.
        MEASURED_MIN_RATE is a hundredth of the slowest plausible real reading,
        so a genuine measurement has three orders of magnitude of headroom.
        """
        try:
            with open(path, encoding="utf-8") as f:
                rate = float(json.load(f).get("seconds_per_group_per_1k_streams"))
            if rate != rate:  # not-a-number compares unequal to itself
                return None
            return (rate if PluginConfig.MEASURED_MIN_RATE <= rate
                    <= PluginConfig.MEASURED_MAX_RATE else None)
        except Exception:
            return None

    @staticmethod
    def _dispatch_rate(measured):
        """The rate the SYNCHRONOUS-versus-background decision should use.

        Returns None when nothing was measured, which means "use the shipped
        fallback" downstream.

        A measured rate describes the job that produced it, and two jobs on one
        machine differ enormously: measured on a live installation, 0.008
        seconds per group per 1000 streams against the 1,899-entry UK channel
        database and 0.4849 against the 31,823-entry US one, sixty times apart.
        The model has no term for the database size, so the stored rate is
        simply whatever ran last.

        Under-estimating is the dangerous direction here. This number decides
        whether a job runs inline, and a CPU-bound matching loop on the
        synchronous path freezes the whole uWSGI worker rather than one request
        (bug-117). A rate carried over from a cheap run would send an expensive
        one inline. So this takes the SLOWER of the two.

        The progress display deliberately does NOT clamp: there, being accurate
        is the entire point and being wrong costs nothing.
        """
        if measured is None:
            return None
        return max(measured, PluginConfig.ESTIMATED_SECONDS_PER_GROUP_PER_1K_STREAMS)

    @staticmethod
    def _in_celery_task():
        """True when this code runs inside a Celery task.

        Dispatcharr 0.34 runs every plugin action through the
        run_plugin_action task on the plugins queue; 0.33 and earlier run them
        in the uWSGI request. Never raises; False when Celery is absent.
        """
        try:
            from celery import current_task
            return bool(current_task is not None and getattr(current_task.request, "id", None))
        except Exception:
            return False

    def _report_task_progress(self, context, action_id, progress, message):
        """Pass a progress update to Dispatcharr 0.34's task progress reporter.

        0.34 puts a throttled report_progress(percent, message) callable in
        the action context; it updates the plugin page's Tasks list. It is
        absent on 0.33 and is a no-op outside a task. Internal sub-steps are
        skipped so their own 0 to 100 does not move the parent's percent
        backwards. Never raises.
        """
        if action_id in self._INTERNAL_PROGRESS_ACTIONS:
            return
        reporter = context.get("report_progress") if isinstance(context, dict) else None
        if not callable(reporter):
            return
        try:
            reporter(max(0, min(100, int(progress or 0))), message)
        except Exception as exc:
            LOGGER.debug(f"[Stream-Mapparr] task progress report failed: {_exc_label(exc)}")

    def _display_eta_seconds(self, dispatch_eta):
        """The estimate to SHOW the operator, from the one that gated dispatch.

        `dispatch_eta` was priced with _dispatch_rate, the slower of the measured
        rate and the shipped fallback. That is right for deciding synchronous
        versus background and wrong for a message: on 2026-11-22 it told the
        operator 47 minutes for a run that took 5.6 seconds. The estimate is
        linear in the rate, so it is rescaled to the measured rate here without
        sizing the job a second time. Returns None when `dispatch_eta` is None.
        """
        if dispatch_eta is None:
            return None
        fallback = PluginConfig.ESTIMATED_SECONDS_PER_GROUP_PER_1K_STREAMS
        measured = self._observed_rate(PluginConfig.RUN_TIMING_FILE)
        priced_with = self._dispatch_rate(measured) or fallback
        shown_rate = measured if measured is not None else fallback
        try:
            return float(dispatch_eta) * shown_rate / priced_with
        except (TypeError, ValueError, ZeroDivisionError):
            return dispatch_eta

    def _estimate_scope_channels(self, channels, settings):
        """Narrow a CACHED channel list to what the CURRENT settings would process.

        The cache is whatever the previous load wrote, so an estimate taken
        straight from it describes the job that ran last time. Changing the
        Channel Groups setting and starting a run therefore sized the old
        selection, and that number decides synchronous versus background
        dispatch, so it is not a display-only error.

        Filtering is by group NAME, not by id: the setting stores names and the
        cached rows already carry them, so no database query is needed and this
        stays cheap enough to run on the way into an action.

        Returns None when the cache cannot answer the question, which happens
        when the operator has named a group the previous load never saw. The
        caller turns that into an unknown estimate, and an unknown estimate goes
        to the background path. That is the safe direction: guessing low would
        run a large job inside a request and make the worker unresponsive.
        """
        raw = settings.get("selected_groups") or ""
        selected = [name.strip() for name in raw.split(',') if name.strip()]
        if not selected:
            return channels
        mode = self._resolve_group_filter_mode(settings)
        if mode != "exclude":
            present = {channel.get('channel_group__name') for channel in channels}
            if any(name not in present for name in selected):
                return None
        return self._filter_by_group_ids(channels, selected, mode, 'channel_group__name')

    def _estimate_eta_seconds(self, settings, logger):
        """Estimate runtime of a matching action in seconds.

        Counts the distinct channel groups the CURRENT settings would process,
        out of the cached channel list, then prices them with the measured rate.
        Returns None if the estimate cannot be computed, which covers a first run
        before any load has happened and a group selection the cache predates.
        """
        try:
            if not os.path.exists(self.processed_data_file):
                return None
            with open(self.processed_data_file, 'r') as f:
                processed_data = json.load(f)
            channels = processed_data.get('channels', [])
            if not channels:
                return None
            channels = self._estimate_scope_channels(channels, settings)
            if not channels:
                return None
            ignore_tags = processed_data.get('ignore_tags', [])
            channels_data = self._load_channels_data(logger, settings)
            seen = set()
            for channel in channels:
                channel_info = self._get_channel_info_from_json(channel['name'], channels_data, logger)
                if self._is_ota_channel(channel_info):
                    callsign = channel_info.get('callsign', '')
                    key = f"OTA_{callsign}" if callsign else channel['name']
                else:
                    key = self._clean_channel_name(
                        channel['name'], ignore_tags,
                        processed_data.get('ignore_quality', True),
                        processed_data.get('ignore_regional', True),
                        processed_data.get('ignore_geographic', True),
                        processed_data.get('ignore_misc', True),
                    )
                seen.add(key)
            streams = len(processed_data.get('streams', []))
            # THE DISPATCH DECISION TAKES THE PESSIMISTIC RATE, NOT THE LAST ONE.
            #
            # A measured rate describes the job that produced it, and two jobs on
            # the same machine differ enormously: measured here, 0.008 for a run
            # against the 1,899-entry UK channel database and 0.4849 for one
            # against the 31,823-entry US database, sixty times apart. The model
            # does not know the database size, so the stored rate is whatever the
            # last run happened to be.
            #
            # Under-estimating is the dangerous direction. This value decides
            # SYNCHRONOUS versus background, and a CPU-bound matching loop on the
            # synchronous path freezes the entire uWSGI worker (bug-117). A rate
            # carried over from a cheap run would send an expensive one inline.
            #
            # So the estimate that gates dispatch uses the SLOWER of the measured
            # rate and the shipped fallback, while the progress display keeps
            # using the measured one, where being accurate is the whole point and
            # being wrong costs nothing.
            rate = self._dispatch_rate(
                self._observed_rate(PluginConfig.RUN_TIMING_FILE))
            return estimate_run_seconds(len(seen), streams, rate=rate)
        except Exception as e:
            logger.debug(f"[Stream-Mapparr] Could not estimate ETA: {_exc_label(e)}")
            return None

    def run(self, action, settings, context=None):
        """Execute plugin action."""
        try:
            # First, so every action, event and cross-plugin call is checked. Never raises.
            try:
                storage.check_context(PluginConfig.STORAGE_LAYOUT, context, LOGGER)
            except Exception:
                pass
            logger = LOGGER

            if action == "on_m3u_refresh":
                result = self.on_m3u_refresh_action(settings, logger, context)
                return self._with_pick_list_reload(result, logger)
            if action == "on_iptv_checker_scan":
                return self.on_iptv_checker_scan_action(settings, logger, context)

            # If settings is empty but context has settings, use context settings
            if context and isinstance(context, dict) and not settings:
                if 'settings' in context:
                    settings = context['settings']

            # Dispatcharr 0.34's form stores ten settings as pick lists and
            # tables under new ids; write them back into the text settings
            # every parser below reads (sm_fields.legacy_settings).
            settings = self._legacy_settings(settings)

            # Force throughput sort state to re-prime from current settings on the
            # next sort call. Without this, a long-lived plugin instance would
            # carry stale flags/cache between action runs.
            self._throughput_state_primed = False

            # Initialize fuzzy matcher with configured threshold
            match_threshold = self._resolve_match_threshold(settings)

            self._initialize_fuzzy_matcher(match_threshold)
            self._alias_map = self._build_alias_map(settings, settings.get("channel_database"))

            # Actions that should run in background to avoid timeout
            # Note: load_process_channels is internal-only (called by preview/add actions)
            background_actions = {
                "load_process_channels": self.load_process_channels_action,
                "preview_changes": self.preview_changes_action,
                "add_streams_to_channels": self.add_streams_to_channels_action,
                "sort_streams": self.sort_streams_action,
                "fill_mirror_backups": self.fill_mirror_backups_action,
                "manage_channel_visibility": self.manage_channel_visibility_action,
                "match_us_ota_only": self.match_us_ota_only_action,
                "probe_throughput": self.probe_throughput_action,
            }
            
            # Actions that run immediately (synchronous)
            immediate_actions = {
                "validate_settings": self.validate_settings_action,
                "update_schedule": self.update_schedule_action,
                "cleanup_periodic_tasks": self.cleanup_periodic_tasks_action,
                "email_report_now": self.email_report_now_action,
                "clear_csv_exports": self.clear_csv_exports_action,
                "report_a_bug": self.report_a_bug_action,
                "clear_operation_lock": self.clear_operation_lock_action,
                "view_status": self.view_status_action,
                # The two buttons View Status replaced; kept for old callers.
                "view_check_progress": self.view_check_progress_action,
                "view_last_results": self.view_last_results_action,
                "test_regex_rules": self.test_regex_rules_action,
                "check_stream_countries": self.check_stream_countries_action,
                "scan_placeholder_names": self.scan_placeholder_names_action,
            }

            if action in background_actions:
                lockable_actions = {
                    'preview_changes', 'add_streams_to_channels', 'sort_streams',
                    'fill_mirror_backups',
                    'match_us_ota_only', 'manage_channel_visibility',
                    'probe_throughput',
                }

                # Refuse if another long-running op is already in flight.
                if action in lockable_actions:
                    is_locked, lock_info = self._check_operation_lock(logger)
                    if is_locked:
                        action_label = action.replace("_", " ").title()
                        running_action = lock_info['action'].replace("_", " ").title()
                        age_min = lock_info['age_minutes']
                        return {
                            'status': 'error',
                            'message': (
                                f'Cannot start {action_label}: {running_action} has been '
                                f'running for {age_min:.1f}m. Wait for it to finish.'
                            ),
                        }

                # Estimate runtime and decide sync vs background. Only trivial jobs
                # run synchronously (so the Mantine completion toast fires with the
                # real result); anything else backgrounds and returns a "started"
                # placeholder. See _should_run_sync for why the bar is this low.
                #
                # Inside a Celery task (Dispatcharr 0.34 runs every action in
                # one) the job always runs inline. A Celery worker is not a
                # gevent uWSGI worker, so bug-117 does not apply there, and an
                # inline run is what lets Dispatcharr's task banner and the
                # Tasks list show the real result when the task finishes
                # (plugin.json marks these actions "async"). A daemon thread
                # would end the task at once, and the autoscaled pool can reap
                # the idle child it runs in.
                in_task = self._in_celery_task()
                eta_seconds = None if in_task else self._estimate_eta_seconds(settings, logger)
                run_sync = in_task or self._should_run_sync(action, eta_seconds, lockable_actions)

                def _execute_with_progress():
                    # Reset per-op item count so progress-toast cadence doesn't
                    # inherit a stale value from a previous operation (QA M2).
                    self._op_total_items = None
                    self._send_progress_update(action, 'running', 0, 'Starting operation...', context)
                    # Use keyword so `context` binds correctly even for actions
                    # whose signature has an `is_scheduled` parameter in third
                    # position (e.g. add_streams_to_channels_action).
                    result = background_actions[action](settings, logger, context=context)
                    if result.get('status') == 'success':
                        self._send_progress_update(action, 'completed', 100,
                                                   result.get('message', 'Operation completed successfully'), context)
                    else:
                        self._send_progress_update(action, 'error', 0,
                                                   result.get('message', 'Operation failed'), context)
                    return result

                if run_sync:
                    lock_acquired = False
                    try:
                        if action in lockable_actions:
                            if not self._acquire_operation_lock(action, logger):
                                return {"status": "error", "message": "Failed to acquire operation lock."}
                            lock_acquired = True
                        return _execute_with_progress()
                    except Exception as e:
                        self._log_exception(logger, "Operation failed", e)
                        msg = f'Error: {_exc_label(e)}'
                        self._send_progress_update(action, 'error', 0, msg, context)
                        return {'status': 'error', 'message': msg}
                    finally:
                        if lock_acquired:
                            self._release_operation_lock(logger)

                # Background path: long job, return "started" placeholder so
                # the HTTP request does not time out. The WebSocket update
                # carries the completion signal.
                def background_runner():
                    lock_acquired = False
                    try:
                        if action in lockable_actions:
                            if not self._acquire_operation_lock(action, logger):
                                logger.error(f"[Stream-Mapparr] Failed to acquire lock for {action}")
                                return
                            lock_acquired = True
                        _execute_with_progress()
                    except Exception as e:
                        self._log_exception(logger, "Operation failed", e)
                        self._send_progress_update(action, 'error', 0, f'Error: {_exc_label(e)}', context)
                    finally:
                        if lock_acquired:
                            self._release_operation_lock(logger)

                threading.Thread(target=background_runner, name=f"stream-mapparr-{action}", daemon=True).start()

                shown_eta = self._display_eta_seconds(eta_seconds)
                eta_msg = f" Estimated ~{format_eta(shown_eta)}." if shown_eta is not None else ""
                action_label = action.replace("_", " ").title()
                return {
                    'status': 'success',
                    'message': (f'{action_label} started in background.{eta_msg} '
                                'Use View Status to follow it.'),
                    'background': True,
                }
            
            elif action in immediate_actions:
                # Immediate actions run synchronously and return result
                return immediate_actions[action](settings, logger)
            
            else:
                return {"status": "error", "message": f"Unknown action: {action}"}

        except Exception as e:
            self._log_exception(LOGGER, "Error in plugin run", e)
            return {"status": "error", "message": _exc_label(e)}

    def _validate_plugin_settings(self, settings, logger):
        """Helper method to validate plugin settings."""
        validation_results = []
        has_errors = False

        try:
            # 1. Test database connectivity directly
            logger.debug("[Stream-Mapparr] Validating database connectivity...")
            try:
                channel_count = Channel.objects.count()
                group_count = ChannelGroup.objects.count()
                stream_count = Stream.objects.count()
                profile_count = ChannelProfile.objects.count()
                validation_results.append(
                    f"✅ DB OK ({channel_count} channels, {group_count} groups, "
                    f"{stream_count} streams, {profile_count} profiles)"
                )
            except Exception as e:
                self._log_exception(logger, "Database check failed", e)
                validation_results.append(f"❌ DB error: {_exc_label(e)}")
                has_errors = True
                return has_errors, validation_results

            # 2. Validate profile name exists
            logger.debug("[Stream-Mapparr] Validating profile names...")
            profile_names_str = settings.get("profile_name") or ""
            profile_names_str = profile_names_str.strip() if profile_names_str else ""
            if profile_names_str == "_none":
                profile_names_str = ""
            if not profile_names_str:
                validation_results.append("❌ Profile Name: Not configured")
                has_errors = True
            else:
                profile_names = [name.strip() for name in profile_names_str.split(',') if name.strip()]
                profiles = self._get_all_profiles(logger)

                missing_profiles = []
                found_profiles = []
                for profile_name in profile_names:
                    found = False
                    for profile in profiles:
                        if profile.get('name', '').lower() == profile_name.lower():
                            found = True
                            found_profiles.append(profile_name)
                            break
                    if not found:
                        missing_profiles.append(profile_name)

                if missing_profiles:
                    validation_results.append(f"❌ Profile Name: '{', '.join(missing_profiles)}' not found")
                    has_errors = True
                else:
                    validation_results.append(f"✅ Profile Name ({len(found_profiles)})")

            # 3. Validate channel groups (if specified)
            logger.debug("[Stream-Mapparr] Validating channel groups...")
            selected_groups_str = settings.get("selected_groups") or ""
            selected_groups_str = selected_groups_str.strip() if selected_groups_str else ""

            if selected_groups_str:
                selected_groups = [g.strip() for g in selected_groups_str.split(',') if g.strip()]
                all_groups = self._get_all_groups(logger)
                available_group_names = [g.get('name') for g in all_groups if 'name' in g]

                missing_groups = []
                found_groups = []
                for group_name in selected_groups:
                    if group_name in available_group_names:
                        found_groups.append(group_name)
                    else:
                        missing_groups.append(group_name)

                # A misspelled name stays a hard error in BOTH modes, and it matters
                # more in exclude mode: the group the operator meant to skip would
                # be processed instead, silently. Match and Assign replaces a
                # channel's entire stream list rather than appending to it, so that
                # rewrites assignments that were meant to be left alone.
                group_mode = self._resolve_group_filter_mode(settings)
                mode_label = "only" if group_mode == "include" else "all except"
                if missing_groups:
                    validation_results.append(f"❌ Channel Groups: '{', '.join(missing_groups)}' not found")
                    has_errors = True
                else:
                    validation_results.append(
                        f"✅ Channel Groups ({mode_label} {len(found_groups)})")
            else:
                validation_results.append("✅ Channel Groups (all)")

            # Newsflasharr notification health. Two lines, both of which exist
            # because nothing else answers the question they answer.
            try:
                bridge = self._notify_bridge()

                # "Is the schedule actually running?" Newsflasharr's own absence
                # detector cannot answer it: that timestamp is stamped by ANY
                # attachment send, including a press of Email Report Now, so a
                # button press would mask a dead schedule indefinitely.
                last_run = bridge.read_scheduled_run_ts(PluginConfig.SCHEDULED_RUN_FILE)
                if last_run is None:
                    validation_results.append("⚠️ Scheduled run: never recorded")
                else:
                    age_hours = (time.time() - last_run) / 3600.0
                    validation_results.append(
                        f"✅ Scheduled run: {age_hours:.1f} hours ago")

                # An unknown stored value for a filter setting must reach a
                # surface the operator actually reads. A promise in help text is
                # not a surface.
                raw_trigger = (settings.get("notify_report_on") or "").strip()
                resolved_trigger = bridge.resolve_report_trigger(settings)
                if raw_trigger and raw_trigger.lower() != resolved_trigger:
                    validation_results.append(
                        f"❌ Email A Report After: '{raw_trigger}' is not a known "
                        f"value, using '{resolved_trigger}'")
                    has_errors = True

                # Would an emailed report actually arrive? Only worth saying
                # when the operator has switched notifications on: these are
                # not problems for someone who does not use the feature.
                if bridge.is_enabled(settings) and resolved_trigger != "never":
                    problems = self._newsflasharr_readiness()
                    if problems:
                        for problem in problems:
                            validation_results.append(f"❌ Email delivery: {problem}")
                        has_errors = True
                    else:
                        validation_results.append("✅ Email delivery: reports route to email")

                    # Delivery being healthy says nothing about whether a report
                    # will ever be BUILT. Checked second and reported as a
                    # warning, because the two answer different questions and a
                    # healthy delivery path with nothing to deliver reads as
                    # success without this.
                    gap = self._report_delivery_gap(settings)
                    if gap:
                        validation_results.append(f"⚠ Email report: {gap}")
            except Exception as notify_err:
                logger.debug(f"[Stream-Mapparr] Could not read notification health: {_exc_label(notify_err)}")

            # 4. Validate timezone is not empty (sourced from Dispatcharr's global setting)
            logger.debug("[Stream-Mapparr] Validating timezone...")
            timezone_str = self._get_system_timezone(settings)
            if not timezone_str:
                validation_results.append("❌ Timezone: Not configured")
                has_errors = True
            else:
                # Validate timezone is valid
                try:
                    import pytz
                    pytz.timezone(timezone_str)
                    validation_results.append("✅ Timezone")
                except pytz.exceptions.UnknownTimeZoneError:
                    validation_results.append(f"❌ Timezone: Invalid '{timezone_str}'")
                    has_errors = True

            # 5. Validate at least one channel database is checked
            logger.debug("[Stream-Mapparr] Validating channel databases...")
            databases = self._get_channel_databases()

            if not databases:
                validation_results.append("❌ Channel Databases: No files found")
                has_errors = True
            else:
                enabled_set = self._resolve_enabled_databases(settings)
                enabled_databases = []
                for db_info in databases:
                    if enabled_set is None or db_info['id'] in enabled_set:
                        enabled_databases.append(db_info['label'])

                if not enabled_databases:
                    validation_results.append("❌ Channel Databases: None enabled")
                    has_errors = True
                else:
                    validation_results.append(f"✅ Channel Databases ({len(enabled_databases)})")

            # 6. Validate stream name regex rules (if configured)
            logger.debug("[Stream-Mapparr] Validating stream name regex rules...")
            rules_lines = self._validate_regex_rules_setting(settings)
            validation_results.extend(rules_lines)
            if any(line.startswith("❌") for line in rules_lines):
                has_errors = True

            # 7. Custom aliases (if configured). Warnings only, never has_errors.
            logger.debug("[Stream-Mapparr] Validating custom aliases...")
            validation_results.extend(self._validate_custom_aliases_setting(settings))

            return has_errors, validation_results

        except Exception as e:
            self._log_exception(logger, "Error validating settings", e)
            validation_results.append(f"❌ Validation error: {_exc_label(e)}")
            has_errors = True
            return has_errors, validation_results

    def validate_settings_action(self, settings, logger):
        """Validate all plugin settings including profiles, groups, and API connection."""
        has_errors, validation_results = self._validate_plugin_settings(settings, logger)

        # Notification message is kept to a single line; full validation
        # detail is written to logs and can be viewed via Dispatcharr logs.
        for line in validation_results:
            logger.info(f"[Stream-Mapparr] {line}")
        if has_errors:
            errors = [item for item in validation_results if item.startswith("❌")]
            message = f"Validation failed with {len(errors)} error(s). See logs for details."
            return {"status": "error", "message": message}

        # A warning that stays in validation_results reaches the container log
        # and nothing else, which is barely more visible than the silence it
        # replaced. The returned message is the only part the operator actually
        # reads, so warnings go in it. _fit_toast keeps whole lines and says how
        # many it dropped, because a toast is clipped from the MIDDLE with no
        # ellipsis.
        warnings = [item for item in validation_results if item.startswith("⚠")]
        headline = f"All settings valid ({len(validation_results)} check(s) passed)."
        if not warnings:
            return {"status": "success", "message": headline}
        return {"status": "success", "message": self._fit_toast([headline] + warnings)}

    def load_process_channels_action(self, settings, logger, context=None):
        """Load and process channels from specified profile and groups."""
        try:
            # Self-initialize matcher + alias map for entry paths that bypass run()
            # (the background scheduler calls this action directly). Idempotent.
            self._ensure_matcher_and_aliases(settings)
            self._send_progress_update("load_process_channels", 'running', 5, 'Validating settings...', context)
            logger.debug("[Stream-Mapparr] Validating settings before loading channels...")
            has_errors, validation_results = self._validate_plugin_settings(settings, logger)

            if has_errors:
                errors = [item for item in validation_results if item.startswith("❌")]
                detail = "; ".join(e.lstrip("❌ ").strip() for e in errors)
                message = f"Cannot load channels - {detail}" if detail else "Cannot load channels - validation failed."
                return {"status": "error", "message": message}

            self._send_progress_update("load_process_channels", 'running', 10, 'Settings validated, loading data...', context)
            logger.info("[Stream-Mapparr] Settings validated successfully, proceeding with channel load...")

            profile_names_str = settings.get("profile_name") or ""
            profile_names_str = profile_names_str.strip() if profile_names_str else ""
            if profile_names_str == "_none":
                profile_names_str = ""
            selected_groups_str = settings.get("selected_groups") or ""
            selected_groups_str = selected_groups_str.strip() if selected_groups_str else ""
            selected_stream_groups_str = settings.get("selected_stream_groups") or ""
            selected_stream_groups_str = selected_stream_groups_str.strip() if selected_stream_groups_str else ""
            selected_m3us_str = settings.get("selected_m3us") or ""
            selected_m3us_str = selected_m3us_str.strip() if selected_m3us_str else ""
            ignore_tags_str = settings.get("ignore_tags") or ""
            ignore_tags_str = ignore_tags_str.strip() if ignore_tags_str else ""
            visible_channel_limit_str = settings.get("visible_channel_limit", str(PluginConfig.DEFAULT_VISIBLE_CHANNEL_LIMIT))
            visible_channel_limit = int(visible_channel_limit_str) if visible_channel_limit_str else PluginConfig.DEFAULT_VISIBLE_CHANNEL_LIMIT

            # New option: prioritize quality before M3U source priority when sorting alternates
            self._prioritize_quality = self._resolve_prioritize_quality(settings)
            # Prime the sort state from the LIVE settings. Left unprimed, the sort
            # primes it from saved_settings, a copy only Update Schedule rewrites,
            # so Preview and Match and Assign ignored a changed Demote Placeholder
            # Streams or throughput setting (bug-139 shape).
            self._prime_throughput_state(settings)
            self._bitrate_sort_step_kbps = self._resolve_bitrate_sort_step(settings)
            self._bitrate_sort_tolerance_pct = self._resolve_bitrate_sort_tolerance(settings)

            ignore_quality, ignore_regional, ignore_geographic, ignore_misc = self._resolve_ignore_flags(settings)

            profile_names = [name.strip() for name in profile_names_str.split(',') if name.strip()]
            ignore_tags = self._parse_tags(ignore_tags_str) if ignore_tags_str else []

            # Fetch profiles via ORM
            self._send_progress_update("load_process_channels", 'running', 20, 'Fetching profiles...', context)
            profiles = self._get_all_profiles(logger)

            target_profiles = []
            profile_ids = []
            for profile_name in profile_names:
                found_profile = None
                for profile in profiles:
                    if profile.get('name', '').lower() == profile_name.lower():
                        found_profile = profile
                        break
                if not found_profile:
                    return {"status": "error", "message": f"Profile '{profile_name}' not found."}
                target_profiles.append(found_profile)
                profile_ids.append(found_profile['id'])

            profile_id = profile_ids[0]

            # Fetch groups via ORM
            self._send_progress_update("load_process_channels", 'running', 30, 'Fetching channel groups...', context)
            all_groups = self._get_all_groups(logger)
            group_name_to_id = {g['name']: g['id'] for g in all_groups if 'name' in g and 'id' in g}

            # Fetch stream groups via ORM
            self._send_progress_update("load_process_channels", 'running', 35, 'Fetching stream groups...', context)
            all_stream_groups = self._get_stream_groups(logger)
            logger.info(f"[Stream-Mapparr] Found {len(all_stream_groups)} stream groups")

            # Fetch M3U sources via ORM
            self._send_progress_update("load_process_channels", 'running', 37, 'Fetching M3U sources...', context)
            all_m3us = self._get_all_m3u_accounts(logger)
            logger.info(f"[Stream-Mapparr] Found {len(all_m3us)} M3U sources")

            m3u_name_to_id = {m['name']: m['id'] for m in all_m3us if 'name' in m and 'id' in m}

            # Fetch channels via ORM
            self._send_progress_update("load_process_channels", 'running', 40, 'Fetching channels...', context)
            all_channels = self._get_all_channels(logger)

            # Filter channels by profile membership (single bulk query)
            profile_channel_ids = set(ChannelProfileMembership.objects.filter(
                channel_profile_id__in=profile_ids,
                enabled=True
            ).values_list('channel_id', flat=True))
            channels_in_profile = [ch for ch in all_channels if ch['id'] in profile_channel_ids]

            if selected_groups_str:
                selected_groups = [g.strip() for g in selected_groups_str.split(',') if g.strip()]
                valid_group_ids = [group_name_to_id[name] for name in selected_groups if name in group_name_to_id]
                if not valid_group_ids:
                    return {"status": "error", "message": "None of the specified groups were found."}

                group_mode = self._resolve_group_filter_mode(settings)
                channels_in_profile = self._filter_by_group_ids(
                    channels_in_profile, valid_group_ids, group_mode, 'channel_group_id')
                logger.info(f"[Stream-Mapparr] Channel group filter mode: {group_mode} "
                            f"({len(channels_in_profile)} channel(s) in scope) "
                            f"for groups: {', '.join(selected_groups)}")
            else:
                selected_groups = []

            if not channels_in_profile:
                return {"status": "error", "message": "No channels found in profile."}

            channels_to_process = channels_in_profile

            # Fetch all streams via ORM
            self._send_progress_update("load_process_channels", 'running', 60, 'Fetching streams...', context)
            logger.info("[Stream-Mapparr] Fetching all streams via ORM...")
            all_streams_data = self._get_all_streams(logger)

            # Filter streams by selected stream groups (uses channel_group field)
            if selected_stream_groups_str:
                selected_stream_groups = [g.strip() for g in selected_stream_groups_str.split(',') if g.strip()]
                valid_stream_group_ids = [group_name_to_id[name] for name in selected_stream_groups if name in group_name_to_id]
                if not valid_stream_group_ids:
                    logger.warning("[Stream-Mapparr] None of the specified stream groups were found. Using all streams.")
                    selected_stream_groups = []
                else:
                    # Streams carry their group id under 'channel_group', not
                    # 'channel_group_id' as channels do. The stream-group list has
                    # its own mode so excluding a CHANNEL group does not also
                    # invert the stream-group list the operator typed.
                    stream_group_mode = self._resolve_stream_group_filter_mode(settings)
                    filtered_streams = self._filter_by_group_ids(
                        all_streams_data, valid_stream_group_ids, stream_group_mode, 'channel_group')
                    logger.info(f"[Stream-Mapparr] Filtered streams from {len(all_streams_data)} to "
                                f"{len(filtered_streams)} ({stream_group_mode} mode) based on stream "
                                f"groups: {', '.join(selected_stream_groups)}")
                    all_streams_data = filtered_streams
            else:
                selected_stream_groups = []

            # Filter streams by selected M3U sources and add priority metadata
            if selected_m3us_str:
                m3u_priorities = self._resolve_m3u_priorities(selected_m3us_str, m3u_name_to_id)
                selected_m3us = m3u_priorities["names"]
                if m3u_priorities["missing"]:
                    positions = self._m3u_missing_positions(selected_m3us_str, m3u_priorities["missing"])
                    logger.warning(f"[Stream-Mapparr] M3U Sources entries that match no source, ignored: number {positions} in the list")
                if not m3u_priorities["priority_map"] and m3u_priorities["other_priority"] is None:
                    logger.warning("[Stream-Mapparr] None of the specified M3U sources were found. Using all streams.")
                    selected_m3us = []
                    # Add default priority to all streams (no prioritization)
                    for stream in all_streams_data:
                        stream['_m3u_priority'] = self.M3U_UNLISTED_PRIORITY
                else:
                    # Without a wildcard this filters to the named sources; with
                    # one it keeps every source and only sets the priority.
                    filtered_streams = self._apply_m3u_priorities(all_streams_data, m3u_priorities)
                    logger.info(f"[Stream-Mapparr] Filtered streams from {len(all_streams_data)} to {len(filtered_streams)} based on M3U sources")
                    logger.info(f"[Stream-Mapparr] M3U priority order: {self._m3u_order_for_log(selected_m3us, m3u_name_to_id)}")
                    all_streams_data = filtered_streams
            else:
                selected_m3us = []
                # Add default priority to all streams (no prioritization when no M3U filter)
                for stream in all_streams_data:
                    stream['_m3u_priority'] = 999  # Low priority for unspecified M3Us

            self.loaded_channels = channels_to_process
            self.loaded_streams = all_streams_data

            processed_data = {
                "loaded_at": datetime.now().isoformat(),
                "profile_name": profile_names_str,
                "profile_names": profile_names,
                "profile_id": profile_id,
                "profile_ids": profile_ids,
                "selected_groups": selected_groups,
                "selected_stream_groups": selected_stream_groups,
                "selected_m3us": selected_m3us,
                "ignore_tags": ignore_tags,
                "visible_channel_limit": visible_channel_limit,
                "ignore_quality": ignore_quality,
                "ignore_regional": ignore_regional,
                "ignore_geographic": ignore_geographic,
                "ignore_misc": ignore_misc,
                "filter_dead_streams": settings.get('filter_dead_streams', PluginConfig.DEFAULT_FILTER_DEAD_STREAMS),
                "restrict_matching_to_country": self._resolve_restrict_matching_to_country(settings),
                "allow_same_name_streams": self._resolve_allow_same_name_streams(settings),
                "channels": channels_to_process,
                "streams": all_streams_data
            }

            self._send_progress_update("load_process_channels", 'running', 90, 'Saving processed data...', context)
            with open(self.processed_data_file, 'w') as f:
                json.dump(processed_data, f, indent=2)

            logger.info("[Stream-Mapparr] Channel and stream data loaded and saved successfully")
            
            # Send final completion notification
            success_msg = f"Successfully loaded {len(channels_to_process)} channels and {len(all_streams_data)} streams."
            self._send_progress_update("load_process_channels", 'success', 100, success_msg, context)
            
            return {"status": "success", "message": success_msg}

        except Exception as e:
            self._log_exception(logger, "Error loading channels", e)
            return {"status": "error", "message": f"Error loading channels: {_exc_label(e)}"}

    def _m3u_name_map(self, logger):
        """Map m3u_account id -> source name, for tagging CSV stream names.

        Lets the CSV distinguish multi-source copies of a channel (same stream
        name from different providers, kept since the (name, m3u_account) dedup).
        Returns {} on any failure (the labels then fall back to the bare name).
        """
        name_map = {}
        try:
            for acct in self._get_all_m3u_accounts(logger):
                aid = acct.get('id')
                if aid is not None:
                    name_map[aid] = acct.get('name') or f"m3u-{aid}"
        except Exception as e:
            LOGGER.debug(f"[Stream-Mapparr] Could not build M3U name map: {_exc_label(e)}")
        return name_map

    @staticmethod
    def _labeled_stream_names(streams, name_map):
        """['<name> [<source>]', ...] — tag each stream with its M3U source.

        Streams whose account is unknown or missing are left as the bare name.
        """
        labeled = []
        for s in streams:
            src = name_map.get(s.get('m3u_account'))
            labeled.append(f"{s['name']} [{src}]" if src else s['name'])
        return labeled

    def _label_streams(self, streams, logger):
        """Tag stream names with their M3U source for CSV output.

        Builds the id->name map once per instance and caches it (account names
        rarely change within a session; a deploy restarts the plugin anyway).
        """
        if getattr(self, "_m3u_name_cache", None) is None:
            self._m3u_name_cache = self._m3u_name_map(logger)
        return self._labeled_stream_names(streams, self._m3u_name_cache)

    def _country_filter_details(self, restrict_matching_to_country, country_stats):
        """bug-158: country-filter counters for the `details` dict (View Last
        Results + the notification body), gated exactly like the CSV header's
        sub-lines. Suppressed entirely (returns {}) when the setting is off,
        so a user who never enabled restrict_matching_to_country sees no new
        keys anywhere -- byte-for-byte unaffected, per the plan's Global
        Constraints (which outrank a task step showing the keys added
        unconditionally)."""
        if not restrict_matching_to_country:
            return {}
        return {
            'country_filter_skipped': country_stats["skipped_unknown_channel"],
            'country_foreign_dropped': country_stats["foreign_dropped"],
        }

    @staticmethod
    def _csv_exports_to_delete(entries, retention_days, now, protect=None):
        """Which of this plugin's CSV exports are old enough to remove.

        entries is a sequence of (filename, modification time) pairs, normally
        the whole export directory. Returns the names to delete, sorted.

        Pure on purpose: no filesystem, no clock, no settings. Every rule below
        is testable here, which matters because the cost of getting selection
        wrong is another project's reports.

        SELECTION IS THE WHOLE RISK. /data/exports is shared: measured on this
        installation it held 130 files belonging to at least seven plugins, so a
        match on the suffix alone would delete over a hundred files that are not
        ours. The name must START with this plugin's prefix AND end with .csv.

        Nothing is deleted unless a positive number of days is configured, so an
        installation that never asked for this keeps every file. The file just
        written is never deleted. At least one of this plugin's files always
        survives, so a small number cannot empty the directory.

        The modification time is used rather than the timestamp in the filename,
        which can be malformed or absent. A time that is not a number is skipped
        rather than kept: every comparison against a not-a-number value is false,
        so keeping it would make it win the "which is newest" test, become the one
        file preserved, and let every real file be deleted instead.
        """
        try:
            days = int(retention_days)
        except (TypeError, ValueError):
            return []
        if days <= 0:
            return []

        mine = []
        for name, mtime in entries:
            if not (name.startswith(PluginConfig.CSV_EXPORT_PREFIX)
                    and name.endswith(PluginConfig.CSV_EXPORT_SUFFIX)):
                continue
            try:
                stamp = float(mtime)
            except (TypeError, ValueError):
                continue
            if stamp != stamp:      # not a number, so its age is unknown
                continue
            mine.append((name, stamp))
        if not mine:
            return []

        # One file is guaranteed to survive. The file just written is the natural
        # choice when it is here, otherwise the most recent one.
        survivor = protect if any(name == protect for name, _ in mine) else None
        if survivor is None:
            survivor = max(mine, key=lambda pair: (pair[1], pair[0]))[0]

        # Strictly older. Exactly N days old is not OLDER than N days.
        cutoff = float(now) - days * PluginConfig.SECONDS_PER_DAY
        return sorted(name for name, stamp in mine
                      if stamp < cutoff and name != survivor)

    def _prune_exports_after_write(self, settings, filepath):
        """Prune old exports after writing `filepath`, which is never deleted.

        The settings lookup and the protected name were repeated at all four
        export sites. Four copies is four chances for one to drift to a
        different default, or to forget `protect`, which is the argument that
        guarantees the file just written survives.
        """
        return self._prune_csv_exports(
            settings.get('csv_export_retention_days',
                         PluginConfig.DEFAULT_CSV_EXPORT_RETENTION_DAYS),
            protect=os.path.basename(filepath))

    def _prune_csv_exports(self, retention_days, protect=None):
        """Delete this plugin's CSV exports older than retention_days.

        Returns how many were removed. NEVER raises: this runs immediately after
        a successful export, and a failure to tidy up must not turn a successful
        export into a reported error.

        Called at each point an export is written rather than on a schedule.
        Files only accumulate when one is written, so pruning there keeps the
        directory bounded at all times, and a separate schedule would need its
        own cross-worker election and duplicate-fire handling for no benefit.
        """
        # Off is the default, and the shared export directory held 126 files.
        # Listing it and stat-ing every entry only to throw the result away is
        # work on every export for nothing, and os.stat is not gevent-patched,
        # so it blocks the worker rather than yielding.
        try:
            if int(retention_days) <= 0:
                return 0
        except (TypeError, ValueError):
            return 0

        directory = PluginConfig.EXPORTS_DIR
        try:
            names = os.listdir(directory)
        except OSError:
            return 0

        entries = []
        for name in names:
            # Only our own files can ever be selected, so only our own are worth
            # a stat. The selector checks this again; it is pure and must not
            # rely on its caller having filtered.
            if not (name.startswith(PluginConfig.CSV_EXPORT_PREFIX)
                    and name.endswith(PluginConfig.CSV_EXPORT_SUFFIX)):
                continue
            try:
                entries.append((name, os.path.getmtime(os.path.join(directory, name))))
            except OSError:
                # It vanished between listing and asking, so there is nothing
                # left to delete.
                continue

        removed = 0
        for name in self._csv_exports_to_delete(entries, retention_days,
                                                time.time(), protect):
            try:
                os.remove(os.path.join(directory, name))
                removed += 1
                LOGGER.info(f"[Stream-Mapparr] Deleted CSV export older than "
                            f"{retention_days} day(s): {name}")
            except OSError as exc:
                LOGGER.warning(f"[Stream-Mapparr] Could not delete old CSV export {name}: {_exc_label(exc)}")
        return removed

    def _generate_csv_header_comment(self, settings, processed_data, action_name="Unknown", is_scheduled=False, total_visible_channels=None, total_matched_streams=None, low_match_channels=None, threshold_data=None, trigger=None):
        """Generate CSV comment header with plugin version and settings info."""
        # Debug: Log all settings keys to see what's available
        LOGGER.debug(f"[Stream-Mapparr] CSV generation - All settings keys: {list(settings.keys())}")
        
        profile_name = processed_data.get('profile_name', 'N/A')
        selected_groups = processed_data.get('selected_groups', [])
        selected_stream_groups = processed_data.get('selected_stream_groups', [])
        selected_m3us = processed_data.get('selected_m3us', [])
        current_threshold = self._resolve_match_threshold(settings)

        # A triggered run is scheduled work started by another plugin; say so,
        # because a report that calls itself Scheduled when the timer did not
        # fire is the same lie this header told before 2026-09-05.
        execution_mode = 'Scheduled' if is_scheduled else 'Manual'
        if is_scheduled and trigger:
            execution_mode = f"Scheduled (after {trigger})"

        # Build header with all settings except login credentials
        header_lines = [
            f"# Stream-Mapparr Export v{self.version}",
            f"# FuzzyMatcher Version: {fuzzy_matcher.__version__}",
            f"# Export Date: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
            "#",
            "# WHAT THIS FILE IS",
            "# A report from the Stream-Mapparr plugin for Dispatcharr. Every line that",
            "# starts with a hash is explanation rather than data. The table begins at the",
            "# first line without one, so tell your spreadsheet to skip comment lines when",
            "# importing, or delete them first.",
            "#",
            "# The settings listed below are the ones THIS run used, not the ones saved",
            "# now. That is the point of recording them: two reports that disagree can be",
            "# compared by reading these lines.",
            "#",
            "# === Action Performed ===",
            f"# Action: {action_name}",
            f"# Execution Mode: {execution_mode}",
            f"# Dry Run Mode: {_yes_no(settings.get('dry_run_mode'))} (Yes means nothing was written to the database)",
            "#",
        ]
        # Only stated when the caller actually knows. Two of the four callers do
        # not: match_us_ota_only_action writes its CSV BEFORE the loop that
        # assigns the streams, so the numbers do not exist yet. Printing 0 under
        # a heading that reads "What This Run Did" states a measured fact that is
        # false, and a live OTA run shipped a report claiming it changed nothing
        # directly above a table listing every change it made. A default of 0
        # cannot tell absent from zero, so the default is None.
        if total_visible_channels is not None and total_matched_streams is not None:
            header_lines += [
                "# === What This Run Did ===",
                f"# Channels changed: {total_visible_channels}",
                f"# Streams matched and assigned: {total_matched_streams}",
                "#   Sorting alternate streams reorders the streams a channel already has,",
                "#   so it changes channels while assigning none.",
                "#",
            ]
        header_lines += [
            "# === Profile & Group Settings ===",
            f"# Profile Name(s): {profile_name}",
            f"# Selected Channel Groups: {', '.join(selected_groups) if selected_groups else '(all groups)'}",
            f"# Selected Stream Groups: {', '.join(selected_stream_groups) if selected_stream_groups else '(all stream groups)'}",
            f"# Selected M3U Sources: {', '.join('* (every other source)' if m == self.M3U_WILDCARD else m for m in selected_m3us) if selected_m3us else '(all M3U sources)'}",
            "#",
            "# === Matching Settings ===",
            f"# Name Match Threshold: {current_threshold} out of 100, set by Match Sensitivity (higher is stricter; a stream must score at least this to count as a match)",
            f"# Overwrite Streams: {_yes_no(settings.get('overwrite_streams'), PluginConfig.DEFAULT_OVERWRITE_STREAMS)} (Yes replaces a channel's whole stream list; No only adds)",
            f"# Keep Custom Streams Last: {_yes_no(settings.get('keep_custom_streams'), PluginConfig.DEFAULT_KEEP_CUSTOM_STREAMS)} (Yes keeps custom streams, such as a fallback stream, after the streams written)",
            f"# Prioritize Quality Before Source: {_yes_no(settings.get('prioritize_quality'), PluginConfig.DEFAULT_PRIORITIZE_QUALITY)}",
            f"# Rank Dead Streams Last: {_yes_no(settings.get('rank_dead_streams_last'), PluginConfig.DEFAULT_RANK_DEAD_STREAMS_LAST)}",
            f"# Prefer Catch-up Streams: {_yes_no(settings.get('prefer_catchup_streams'), PluginConfig.DEFAULT_PREFER_CATCHUP_STREAMS)}",
            f"# Bitrate Sort Step: {self._resolve_bitrate_sort_step(settings):.0f} kbps (0 means off)",
            f"# Bitrate Sort Tolerance: {self._resolve_bitrate_sort_tolerance(settings):.0f} percent (streams in different steps swap only when more than this far apart)",
            f"# Restrict Matching To Same Country: {_yes_no(processed_data.get('restrict_matching_to_country'), PluginConfig.DEFAULT_RESTRICT_MATCHING_TO_COUNTRY)}",
        ]
        if processed_data.get('restrict_matching_to_country'):
            cs = processed_data.get('country_stats') or {}
            header_lines.append(
                f"#   - filter engaged on {cs.get('engaged', 0)} channel group(s); "
                f"skipped on {cs.get('skipped_unknown_channel', 0)} (no country detected)")
            header_lines.append(
                f"#   - {cs.get('foreign_dropped', 0)} foreign stream match(es) excluded; "
                f"{cs.get('unknown_kept', 0)} unmarked kept as alternates")
            # The operator's own prefix map belongs here for the same reason as
            # every other line: this preamble is the record of what produced the
            # result below it. An entry here can decide a stream's country, so a
            # reader comparing two exports must be able to see it changed. Only
            # printed when the country filter is on, because that is the only
            # thing that consumes it, and the COUNT is printed alongside so an
            # entry silently dropped for naming an unknown country is visible.
            overrides = self._resolve_prefix_country_overrides(settings)
            raw_overrides = str(settings.get('stream_prefix_countries') or '').strip()
            if raw_overrides or overrides:
                header_lines.append(
                    f"#   - stream prefix countries: {raw_overrides or '(none)'} "
                    f"({len(overrides)} accepted)")
        header_lines += [
            f"# Visible Channel Limit: {processed_data.get('visible_channel_limit', PluginConfig.DEFAULT_VISIBLE_CHANNEL_LIMIT)}",
            "#",
            "# === Tag Filter Settings ===",
            f"# Ignore Quality Tags: {_yes_no(processed_data.get('ignore_quality'), True)}",
            f"# Ignore Regional Tags: {_yes_no(processed_data.get('ignore_regional'), True)}",
            f"# Ignore Geographic Tags: {_yes_no(processed_data.get('ignore_geographic'), True)}",
            f"# Ignore Misc Tags: {_yes_no(processed_data.get('ignore_misc'), True)}",
            f"# Custom Ignore Tags: {', '.join(processed_data.get('ignore_tags', [])) if processed_data.get('ignore_tags') else '(none)'}",
            "#",
            "# === Database Settings ===",
        ]
        
        # Add enabled database settings
        # Note: Database settings are not passed in the settings dict, so we check the files directly
        enabled_dbs = []
        try:
            databases = self._get_channel_databases()
            enabled_set = self._resolve_enabled_databases(settings)
            for db_info in databases:
                if enabled_set is None or db_info['id'] in enabled_set:
                    enabled_dbs.append(db_info['label'])
        except Exception as e:
            LOGGER.warning(f"[Stream-Mapparr] Could not determine enabled databases: {_exc_label(e)}")
        
        header_lines.append(f"# Enabled Databases: {', '.join(enabled_dbs) if enabled_dbs else '(none)'}")
        
        header_lines.extend([
            "#",
            "# === IPTV Checker Integration ===",
            f"# Filter Dead Streams: {_yes_no(processed_data.get('filter_dead_streams'))}",
            f"# Wait for IPTV Checker: {_yes_no(settings.get('wait_for_iptv_checker'), PluginConfig.DEFAULT_WAIT_FOR_IPTV_CHECKER)}",
            f"# IPTV Checker Max Wait (hours): {settings.get('iptv_checker_max_wait_hours', PluginConfig.DEFAULT_IPTV_CHECKER_MAX_WAIT_HOURS)}",
            "#",
            "# === Scheduling Settings ===",
            f"# Timezone (Dispatcharr): {self._get_system_timezone(settings)}",
            f"# Scheduled Times: {(settings.get('scheduled_times') or '').strip() or '(none)'}",
            f"# Schedule: Sort Streams: {_yes_no(settings.get('scheduled_sort_streams'))}",
            f"# Schedule: Match & Assign Streams: {_yes_no(settings.get('scheduled_match_streams'), True)}",
            f"# Schedule: Fill Mirror Backups: {_yes_no(settings.get('scheduled_fill_mirror_backups'))}",
            f"# Enable CSV Export: {_yes_no(settings.get('enable_scheduled_csv_export'), PluginConfig.DEFAULT_ENABLE_CSV_EXPORT)}",
            "#",
            "# === API Settings ===",
            f"# Rate Limiting: {settings.get('rate_limiting', PluginConfig.DEFAULT_RATE_LIMITING)}",
            "#",
        ])
        
        # Analyze threshold data and token mismatches for recommendations
        recommendations_added = False
        
        if threshold_data:
            # Find lowest threshold with matches
            lowest_threshold_with_matches = None
            threshold_summary = {}
            token_mismatch_examples = []
            
            for channel_name, thresholds in threshold_data.items():
                for threshold, data in thresholds.items():
                    if isinstance(threshold, int) and data.get('streams'):
                        if lowest_threshold_with_matches is None or threshold < lowest_threshold_with_matches:
                            lowest_threshold_with_matches = threshold
                        
                        if threshold not in threshold_summary:
                            threshold_summary[threshold] = 0
                        threshold_summary[threshold] += len(data['streams'])
                        
                        # Analyze token mismatches
                        if threshold < current_threshold:
                            for stream in data['streams'][:2]:  # Check first 2 streams
                                mismatch_info = self._analyze_token_mismatch(channel_name, _mname(stream))
                                if mismatch_info and len(token_mismatch_examples) < 3:
                                    token_mismatch_examples.append({
                                        'channel': channel_name,
                                        'stream': stream['name'],
                                        'mismatch': mismatch_info
                                    })
            
            # Add threshold recommendation if lower thresholds have matches
            if lowest_threshold_with_matches and lowest_threshold_with_matches < current_threshold:
                if not recommendations_added:
                    header_lines.append("# === RECOMMENDATIONS ===")
                    recommendations_added = True
                
                # Count additional streams at lower thresholds
                additional_at_lower = sum(count for thresh, count in threshold_summary.items() 
                                         if thresh < current_threshold)
                
                header_lines.extend([
                    f"# {additional_at_lower} additional stream(s) available at lower thresholds.",
                    f"# Consider lowering Fuzzy Match Threshold from {current_threshold} to {lowest_threshold_with_matches} for more results.",
                    "#"
                ])
            
            # Add token mismatch recommendations
            if token_mismatch_examples:
                if not recommendations_added:
                    header_lines.append("# === RECOMMENDATIONS ===")
                    recommendations_added = True
                
                # Collect unique mismatched tokens
                first_token_mismatches = set()
                last_token_mismatches = set()
                
                for example in token_mismatch_examples:
                    mismatch = example['mismatch']
                    if mismatch['position'] == 'first':
                        first_token_mismatches.update(mismatch['tokens'])
                    elif mismatch['position'] == 'last':
                        last_token_mismatches.update(mismatch['tokens'])
                
                if first_token_mismatches or last_token_mismatches:
                    header_lines.append("# Some channels have mismatched prefix/suffix tokens that prevent matching.")
                    header_lines.append("# Consider adding these to 'Custom Ignore Tags' setting:")
                    
                    if first_token_mismatches:
                        # Use comma-space separation for readability
                        tags_list = ', '.join(sorted(first_token_mismatches)[:5])
                        header_lines.append(f"#   Prefix tokens: {tags_list}")
                    
                    if last_token_mismatches:
                        # Use comma-space separation for readability
                        tags_list = ', '.join(sorted(last_token_mismatches)[:5])
                        header_lines.append(f"#   Suffix tokens: {tags_list}")
                    
                    header_lines.append("#")
                    header_lines.append("# Examples of mismatched channels:")
                    for example in token_mismatch_examples[:3]:
                        mismatch = example['mismatch']
                        tokens_str = ', '.join(mismatch['tokens'])
                        header_lines.append(f"#   {example['channel']} vs {example['stream']}")
                        header_lines.append(f"#     -> Mismatched {mismatch['position']} token(s): {tokens_str}")
                    
                    header_lines.append("#")
        
        # Add low match channels recommendation (legacy from previous implementation)
        if low_match_channels and len(low_match_channels) > 0 and not recommendations_added:
            header_lines.extend([
                "# === RECOMMENDATIONS ===",
                f"# {len(low_match_channels)} channel(s) have 3 or fewer matches.",
                "# Consider lowering Fuzzy Match Threshold for more results.",
                "#"
            ])
            
            # Show up to 5 examples
            examples_to_show = min(5, len(low_match_channels))
            header_lines.append("# Examples of channels with few matches:")
            for i, ch in enumerate(low_match_channels[:examples_to_show]):
                stream_list = ', '.join(ch['streams'][:3])
                header_lines.append(f"#   - {ch['name']} ({ch['count']} match{'es' if ch['count'] != 1 else ''}): {stream_list}")
            
            if len(low_match_channels) > 5:
                header_lines.append(f"#   ... and {len(low_match_channels) - 5} more channel(s)")
            
            header_lines.append("#")
        
        return '\n'.join(header_lines) + '\n'

    def _analyze_token_mismatch(self, channel_name, stream_name):
        """Analyze if channel and stream names have mismatched first or last tokens.
        
        Returns dict with mismatch info or None if tokens match well.
        """
        # Clean names for comparison
        channel_clean = re.sub(r'[^\w\s]', ' ', channel_name.lower())
        stream_clean = re.sub(r'[^\w\s]', ' ', stream_name.lower())
        
        channel_tokens = [t for t in channel_clean.split() if len(t) > 1]
        stream_tokens = [t for t in stream_clean.split() if len(t) > 1]
        
        if not channel_tokens or not stream_tokens:
            return None
        
        mismatched_tokens = []
        position = None
        
        # Check first token mismatch
        if len(channel_tokens) >= 2 and len(stream_tokens) >= 2:
            if channel_tokens[0] != stream_tokens[0]:
                # Check if second tokens match (indicating first token is the issue)
                if channel_tokens[1] == stream_tokens[1] or (len(channel_tokens) >= 3 and len(stream_tokens) >= 3 and channel_tokens[1] == stream_tokens[1]):
                    # First token mismatch
                    if channel_tokens[0] not in stream_tokens:
                        mismatched_tokens.append(channel_tokens[0])
                    if stream_tokens[0] not in channel_tokens:
                        mismatched_tokens.append(stream_tokens[0])
                    position = 'first'
        
        # Check last token mismatch
        if len(channel_tokens) >= 2 and len(stream_tokens) >= 2:
            if channel_tokens[-1] != stream_tokens[-1]:
                # Check if second-to-last tokens match (indicating last token is the issue)
                if channel_tokens[-2] == stream_tokens[-2] or (len(channel_tokens) >= 3 and len(stream_tokens) >= 3 and channel_tokens[-2] == stream_tokens[-2]):
                    # Last token mismatch
                    if channel_tokens[-1] not in stream_tokens:
                        if channel_tokens[-1] not in mismatched_tokens:
                            mismatched_tokens.append(channel_tokens[-1])
                    if stream_tokens[-1] not in channel_tokens:
                        if stream_tokens[-1] not in mismatched_tokens:
                            mismatched_tokens.append(stream_tokens[-1])
                    if not position:  # Don't override first token position
                        position = 'last'
        
        if mismatched_tokens and position:
            return {
                'tokens': mismatched_tokens,
                'position': position
            }
        
        return None

    def _sort_channels_by_priority(self, channels):
        """Sort channels by quality tag priority, then by channel number."""
        def get_priority_key(channel):
            quality_tag = self._extract_channel_quality_tag(channel['name'])
            try:
                quality_index = self.CHANNEL_QUALITY_TAG_ORDER.index(quality_tag)
            except ValueError:
                quality_index = len(self.CHANNEL_QUALITY_TAG_ORDER)

            channel_number = channel.get('channel_number', 999999)
            if channel_number is None: channel_number = 999999
            return (quality_index, channel_number)

        return sorted(channels, key=get_priority_key)

    def preview_changes_action(self, settings, logger, context=None):
        """Preview which streams will be added to channels without making changes."""
        # Always reload channels to ensure fresh data
        logger.info("[Stream-Mapparr] Loading fresh channel and stream data...")
        self._send_progress_update("preview_changes", 'running', 0, 'Loading channels and streams...', context)
        load_result = self.load_process_channels_action(settings, logger, context)
        if load_result.get('status') != 'success':
            return load_result

        try:
            self._send_progress_update("preview_changes", 'running', 5, 'Initializing preview...', context)

            self._send_progress_update("preview_changes", 'running', 10, 'Validating settings...', context)
            has_errors, validation_results = self._validate_plugin_settings(settings, logger)
            if has_errors: return {"status": "error", "message": "Validation failed."}

            channels_data = self._load_channels_data(logger, settings)
            with open(self.processed_data_file, 'r') as f:
                processed_data = json.load(f)

            channels = processed_data.get('channels', [])
            streams = processed_data.get('streams', [])
            regex_rules, regex_report = self._resolve_stream_regex_rules(settings)
            regex_rejected = sum(1 for r in regex_report if r["status"] != "ok")
            _apply_regex_rules_to_streams(streams, regex_rules, logger)
            epg_settings = self._resolve_epg_matching_settings(settings)
            # Per-run cache: memoizes the currently-airing title per EPG record id
            # across the whole pass (review finding: without this, the placeholder-
            # matching stream pass AND every channel group's EPG event watch check
            # each re-query ProgramData independently). Same convention as
            # channel_info_cache below.
            epg_title_cache = {}
            self._apply_epg_resolution_to_streams(streams, settings, logger, epg_title_cache)
            # Ordered before matching too: matching keeps the first stream of a
            # name and source, and that must be the working or catch-up copy.
            rank_facts = self._rank_facts(streams, settings, logger)
            streams = self._dead_last(self._catchup_first(streams, rank_facts), rank_facts)
            visible_channel_limit = processed_data.get('visible_channel_limit', 1)
            ignore_tags = processed_data.get('ignore_tags', [])

            ignore_quality = processed_data.get('ignore_quality', True)
            ignore_regional = processed_data.get('ignore_regional', True)
            ignore_geographic = processed_data.get('ignore_geographic', True)
            ignore_misc = processed_data.get('ignore_misc', True)
            filter_dead = processed_data.get('filter_dead_streams', PluginConfig.DEFAULT_FILTER_DEAD_STREAMS)
            # bug-158/M1: apply the same string-coercion the resolver applies at write
            # time -- reading raw here meant a processed_data.json from a PREVIOUS
            # release (or written before this feature) could carry the string "false",
            # which is truthy, engaging the filter far more aggressively than shown.
            restrict_matching_to_country = self._resolve_restrict_matching_to_country(processed_data)
            allow_same_name_streams = bool(processed_data.get(
                'allow_same_name_streams', PluginConfig.DEFAULT_ALLOW_SAME_NAME_STREAMS
            ))

            # Pre-normalize stream names for matching performance
            if self.fuzzy_matcher and streams:
                stream_names = list(set(_mname(s) for s in streams))
                self.fuzzy_matcher.precompute_normalizations(
                    stream_names, ignore_tags,
                    ignore_quality=ignore_quality, ignore_regional=ignore_regional,
                    ignore_geographic=ignore_geographic, ignore_misc=ignore_misc)

            # bug-158 review I3: classify every stream's country ONCE for this whole
            # run instead of once per channel group, and memoize the per-channel
            # channels_data lookups too. Both stay None/empty (= exact prior
            # per-call computation) when the setting is off.
            stream_country_memo = (
                self._build_stream_country_memo(
                    streams, self._resolve_prefix_country_overrides(settings))
                if restrict_matching_to_country else None
            )
            channel_info_cache = {}
            # One cleaned-name cache for the whole Preview, read by
            # _get_matches_at_thresholds (measured 2026-11-22: cleaning names
            # was 97% of a Preview's time).
            clean_name_memo = {}

            channel_groups = self._build_channel_groups(
                channels, channels_data, logger, ignore_tags, ignore_quality, ignore_regional,
                ignore_geographic, ignore_misc, restrict_matching_to_country, channel_info_cache)

            # bug-068: same zone-aware routing as Match & Assign, so the preview
            # reflects the per-channel order the real run will apply.
            zone_routed = self._zone_routed_map(
                [ch for chans in channel_groups.values() for ch in chans],
                ignore_tags, ignore_quality, ignore_regional, ignore_geographic, ignore_misc)

            all_matches = []
            total_channels_to_update = 0
            low_match_channels = []  # Track channels with few matches for recommendations
            threshold_data = {}  # Track threshold analysis for recommendations
            current_threshold = self._resolve_match_threshold(settings)

            self._send_progress_update("preview_changes", 'running', 30, f'Analyzing {len(channel_groups)} channel groups...', context)

            # Initialize progress tracker for channel group processing
            progress_tracker = ProgressTracker(
                total_items=len(channel_groups),
                stream_count=len(streams),
                action_id="preview_changes",
                logger=logger,
                context=context,
                send_progress_callback=self._send_progress_update,
                plugin=self,
            )
            progress_tracker.set_progress_range(30, 80)  # This phase handles 30-80% of progress
            
            group_stats = {}  # Track stats for each group
            country_stats = {"engaged": 0, "skipped_unknown_channel": 0,
                             "foreign_dropped": 0, "unknown_kept": 0}

            for group_key, group_channels in channel_groups.items():
                self._cooperative_yield()
                # Update progress tracker (automatically sends updates every minute)
                progress_tracker.update(items_processed=1)

                sorted_channels = self._sort_channels_by_priority(group_channels)

                # Get matches at current threshold for the primary channel
                matched_streams, cleaned_channel_name, cleaned_stream_names, match_reason, database_used = self._match_streams_to_channel(
                    sorted_channels[0], streams, logger, ignore_tags, ignore_quality, ignore_regional,
                    ignore_geographic, ignore_misc, channels_data, filter_dead, restrict_matching_to_country,
                    allow_same_name_streams, country_stats=country_stats,
                    stream_country_memo=stream_country_memo, channel_info_cache=channel_info_cache,
                    epg_settings=epg_settings, epg_title_cache=epg_title_cache
                )

                matched_streams = self._catchup_first(matched_streams, rank_facts)

                # Track group stats
                group_stats[group_key] = {
                    'channel_count': len(group_channels),
                    'stream_count': len(matched_streams)
                }

                channels_to_update = self._channels_to_update_for_group(sorted_channels, visible_channel_limit, zone_routed)
                _updated_ids = {c['id'] for c in channels_to_update}
                channels_not_updated = [c for c in sorted_channels if c['id'] not in _updated_ids]

                for channel in channels_to_update:
                    streams_for_channel, keep_existing = self._streams_to_assign(
                        matched_streams, channel['id'], zone_routed,
                        self._same_country_ids_for(channel, matched_streams, channels_data,
                                                   logger, restrict_matching_to_country,
                                                   stream_country_memo=stream_country_memo,
                                                   channel_info_cache=channel_info_cache,
                                                   ignore_tags=ignore_tags))
                    streams_for_channel = self._dead_last(streams_for_channel, rank_facts)
                    if keep_existing:
                        # Issue 55: Match and Assign leaves this channel alone,
                        # so the preview says so instead of listing streams.
                        all_matches.append({
                            "channel_id": channel['id'],
                            "channel_name": channel['name'],
                            "threshold": current_threshold,
                            "matched_streams": 0,
                            "stream_names": [f"(no matched stream is marked for the "
                                             f"{zone_routed.get(channel['id'])} zone; "
                                             f"existing streams kept)"],
                            "will_update": False,
                            "is_current": True
                        })
                        continue

                    # This channel's own count after zone routing, not the
                    # group's (the group lists East and West for HBO and HBO West).
                    match_count = len(streams_for_channel)

                    # Get detailed threshold analysis
                    threshold_matches = self._get_matches_at_thresholds(
                        channel, streams, logger, ignore_tags, ignore_quality,
                        ignore_regional, ignore_geographic, ignore_misc, channels_data,
                        current_threshold, restrict_matching_to_country,
                        allow_same_name_streams,
                        stream_country_memo=stream_country_memo, channel_info_cache=channel_info_cache,
                        clean_name_memo=clean_name_memo
                    )

                    # Store threshold analysis for recommendations
                    threshold_data[channel['name']] = threshold_matches
                    
                    # Add row for current threshold matches
                    all_matches.append({
                        "channel_id": channel['id'],
                        "channel_name": channel['name'],
                        "threshold": current_threshold,
                        "matched_streams": match_count,
                        "stream_names": self._label_streams(streams_for_channel, logger),
                        "will_update": True,
                        "is_current": True
                    })
                    total_channels_to_update += 1
                    
                    # Check if channel might benefit from lower threshold
                    if match_count > 0 and match_count <= 3:
                        low_match_channels.append({
                            'name': channel['name'],
                            'count': match_count,
                            'streams': self._label_streams(streams_for_channel[:3], logger)
                        })
                    
                    # Add rows for additional matches at lower thresholds
                    for threshold in sorted([t for t in threshold_matches.keys() if isinstance(t, int) and t < current_threshold], reverse=True):
                        threshold_info = threshold_matches[threshold]
                        threshold_streams = threshold_info['streams']
                        
                        # Find streams that are NEW at this threshold (not in current matches)
                        current_stream_ids = {s['id'] for s in matched_streams}
                        new_streams = [s for s in threshold_streams if s['id'] not in current_stream_ids]
                        
                        if new_streams:
                            all_matches.append({
                                "channel_id": channel['id'],
                                "channel_name": f"  └─ (at threshold {threshold})",
                                "threshold": threshold,
                                "matched_streams": len(new_streams),
                                "stream_names": self._label_streams(new_streams, logger),
                                "will_update": False,
                                "is_current": False
                            })

                for channel in channels_not_updated:
                    all_matches.append({
                        "channel_id": channel['id'],
                        "channel_name": channel['name'],
                        "threshold": current_threshold,
                        "matched_streams": len(matched_streams),
                        "stream_names": [],
                        "will_update": False,
                        "is_current": True
                    })

            # Report the run's real cost, so the next estimate is calibrated
            # on this installation rather than on a shipped constant.
            progress_tracker.record_timing()
            # Log channel group statistics
            logger.info(f"[Stream-Mapparr] Processed {len(channel_groups)} channel groups with {len(channels)} total channels")
            for group_key, stats in list(group_stats.items())[:10]:  # Log first 10 groups
                logger.info(f"[Stream-Mapparr]   - Group '{group_key}': {stats['channel_count']} channel(s), {stats['stream_count']} matched stream(s)")
            if len(channel_groups) > 10:
                logger.info(f"[Stream-Mapparr]   ... and {len(channel_groups) - 10} more groups")

            # bug-158: one aggregated log line for the country restriction filter,
            # so an over-eager skip (channel country undetected) is diagnosable
            # from the logs alone rather than only visible in the CSV.
            if country_stats["skipped_unknown_channel"]:
                logger.warning(
                    f"[Stream-Mapparr] Country restriction engaged on {country_stats['engaged']} "
                    f"group(s) but SKIPPED on {country_stats['skipped_unknown_channel']} "
                    f"(no country detected) — check channel group names / channel database.")
            elif restrict_matching_to_country:
                logger.info(
                    f"[Stream-Mapparr] Country restriction engaged on {country_stats['engaged']} "
                    f"group(s); {country_stats['foreign_dropped']} foreign match(es) excluded.")
            # bug-158/M3: gate this write like every other country-filter surface --
            # it is otherwise the one unconditional new write in a change whose
            # single global constraint is "setting OFF -> byte-for-byte unaffected".
            if restrict_matching_to_country:
                processed_data['country_stats'] = country_stats

            self._send_progress_update("preview_changes", 'running', 85, 'Generating CSV report...', context)
            timestamp = self._epg_local_now().strftime("%Y%m%d_%H%M%S")
            filename = f"stream_mapparr_preview_{timestamp}.csv"
            filepath = os.path.join(PluginConfig.EXPORTS_DIR, filename)
            os.makedirs(PluginConfig.EXPORTS_DIR, exist_ok=True)

            with open(filepath, 'w', newline='', encoding='utf-8') as csvfile:
                header_comment = self._generate_csv_header_comment(settings, processed_data,
                                                                   action_name="Preview Changes (Dry Run)",
                                                                   is_scheduled=False,
                                                                   low_match_channels=low_match_channels,
                                                                   threshold_data=threshold_data)
                csvfile.write(header_comment)
                fieldnames = ['will_update', 'threshold', 'channel_id', 'channel_name', 'matched_streams', 'stream_names']
                writer = csv.DictWriter(csvfile, fieldnames=fieldnames)
                writer.writeheader()
                for match in all_matches:
                    writer.writerow({
                        'will_update': 'Yes' if match['will_update'] else 'No',
                        'threshold': match.get('threshold', current_threshold),
                        'channel_id': match['channel_id'],
                        'channel_name': match['channel_name'],
                        'matched_streams': match['matched_streams'],
                        'stream_names': '; '.join(match.get('stream_names', []))
                    })

            # Log CSV creation prominently
            logger.info(f"[Stream-Mapparr] 📄 CSV PREVIEW REPORT CREATED: {filepath}")
            logger.info(f"[Stream-Mapparr] Preview shows {total_channels_to_update} channels will be updated")
            self._prune_exports_after_write(settings, filepath)

            message = f"Preview complete. {total_channels_to_update} channels will be updated. Report saved to {filepath}"
            if regex_rejected > 0:
                message += f" ⚠ {regex_rejected} regex rule(s) rejected — see logs."
            if country_stats["skipped_unknown_channel"]:
                message += (f" ⚠ country filter skipped on "
                            f"{country_stats['skipped_unknown_channel']} group(s) — no country detected.")
            # bug-158/M2, corrected by bug-161 residual 2: Preview previously sent
            # no `details` at all. M2's fix added channels_to_update and
            # regex_rules_rejected UNCONDITIONALLY to make the country counters
            # symmetric with add_streams_to_channels_action, which meant a user
            # with restrict_matching_to_country OFF gained two new keys in View
            # Last Results that never existed pre-bug-158 -- the same
            # "setting off -> byte-for-byte unaffected" violation this branch
            # keeps having to re-fix. The country counters are the only thing
            # that needed symmetry, so `details` is now built (and sent) at all
            # only when the setting is on; off keeps the pre-bug-158 no-details
            # call exactly.
            details = None
            if restrict_matching_to_country:
                details = {
                    'channels_to_update': total_channels_to_update,
                    'regex_rules_rejected': regex_rejected,
                }
                details.update(self._country_filter_details(restrict_matching_to_country, country_stats))
            self._send_progress_update("preview_changes", 'success', 100, message, context, details)
            return {"status": "success", "message": message}

        except Exception as e:
            self._log_exception(logger, "Error previewing changes", e)
            return {"status": "error", "message": f"Error previewing changes: {_exc_label(e)}"}

    def on_m3u_refresh_action(self, settings_arg, logger, context):
        """Dispatcharr m3u_refresh connect-event handler (opt-in auto Match & Assign).

        Wired via the on_m3u_refresh action's "events": ["m3u_refresh"]. Dispatcharr
        calls run() with the 2nd arg = {"event": "m3u_refresh", "payload": {...}} (NO
        form fields), so real config is read from context["settings"]. Runs Match &
        Assign SYNCHRONOUSLY (the event fires inside a Celery worker; a daemon thread
        could be reaped mid-run) under a cross-worker flock. Concurrent per-account
        events that lose the flock set a dirty flag; the holder reruns once so late
        accounts are not dropped. Returns None when disabled/skipped to avoid
        per-refresh toast noise.
        """
        real_settings = self._legacy_settings(
            context.get("settings", {}) if isinstance(context, dict) else {})

        if not self._should_auto_match_on_refresh(real_settings):
            return None

        payload = settings_arg.get("payload") if isinstance(settings_arg, dict) else {}
        payload = payload or {}
        account = self._m3u_label_for_log(
            payload.get("account_name") or payload.get("account"), logger)

        # run() resets this in _execute_with_progress, which this direct path bypasses.
        self._op_total_items = None

        lock_fd = self._acquire_m3u_refresh_flock(logger)
        if lock_fd is None:
            self._set_m3u_refresh_pending(logger)
            logger.info(f"[Stream-Mapparr] [m3u_refresh] auto-match busy; queued rerun ({account})")
            return None

        result = None
        try:
            logger.info(f"[Stream-Mapparr] [m3u_refresh] auto-match triggered by {account}")
            while True:
                self._clear_m3u_refresh_pending(logger)

                is_locked, _info = self._check_operation_lock(logger)
                if is_locked:
                    logger.info("[Stream-Mapparr] [m3u_refresh] a manual/scheduled operation is running; skipping auto-match")
                    break

                if not self._acquire_operation_lock("add_streams_to_channels", logger):
                    break
                try:
                    result = self.add_streams_to_channels_action(real_settings, logger, context=context)
                finally:
                    self._release_operation_lock(logger)

                if not self._m3u_refresh_pending_set(logger):
                    break
                logger.info("[Stream-Mapparr] [m3u_refresh] a later account finished during the run; matching once more")
        finally:
            self._release_m3u_refresh_flock(lock_fd, logger)

        return result

    def _run_scheduled_sequence(self, settings, logger, trigger=None):
        """Load channels, then Sort and Match and Assign as the schedule toggles say.

        Shared by the timer loop and the IPTV Checker trigger so the two paths
        cannot drift. `trigger` is None for the timer and a label otherwise; it
        is threaded as a parameter, never stored on the instance (bug-139).
        The wait for IPTV Checker and the scheduled-run timestamp belong to the
        timer path only: a triggered run starts because the scan just finished,
        and the timestamp means "the timer fired".
        """
        if trigger is None:
            # Measured 2026-09-14: with the trigger on, a timer run that waited
            # for the checker and the run the checker then triggered sorted the
            # same channels concurrently, one second apart, in two workers.
            # When the trigger will cover the day, the timer stands aside. The
            # slot is already claimed, so nothing re-runs; the scheduled-run
            # timestamp is not written, because no run happened here.
            if (self._should_run_after_iptv_checker_scan(settings)
                    and self._iptv_checker_is_running(logger)):
                logger.info("[Stream-Mapparr] IPTV Checker is running and 'Run After IPTV Checker Scan' "
                            "is on, so this scheduled run stands aside; the scan will trigger the steps when it finishes")
                return {"status": "skipped",
                        "message": "Left to the IPTV Checker trigger, because a scan is in progress"}
            if not self._wait_for_iptv_checker_completion(settings, logger):
                logger.warning("[Stream-Mapparr] IPTV Checker wait timed out, proceeding anyway")
        else:
            logger.info(f"[Stream-Mapparr] Scheduled steps triggered by {trigger}")

        logger.info("[Stream-Mapparr] Step 1/2: Loading and processing channels...")
        load_result = self.load_process_channels_action(settings, logger)
        if load_result.get("status") != "success":
            logger.error(f"[Stream-Mapparr] Failed to load channels: {load_result.get('message', 'Unknown error')}")
            logger.error("[Stream-Mapparr] Scheduled run aborted - cannot proceed without channel data")
            self._notify_scheduled_failure(settings, logger,
                                           load_result.get('message', 'Unknown error'), trigger)
            return load_result
        logger.info(f"[Stream-Mapparr] {load_result.get('message', 'Channels loaded successfully')}")

        do_mirror = self._get_bool_setting(settings, 'scheduled_fill_mirror_backups', False)
        do_sort = self._get_bool_setting(settings, 'scheduled_sort_streams', False)
        do_match = self._get_bool_setting(settings, 'scheduled_match_streams', True)

        step = 2
        total_steps = 1 + int(do_mirror) + int(do_sort) + int(do_match)

        # Mirrors go in before Sort so the same run ranks them with the rest.
        if do_mirror:
            logger.info(f"[Stream-Mapparr] Step {step}/{total_steps}: Filling mirror backups...")
            mirror_result = self.fill_mirror_backups_action(settings, logger, is_scheduled=True, trigger=trigger)
            if mirror_result.get("status") == "success":
                logger.info(f"[Stream-Mapparr] {mirror_result.get('message', 'Mirror backups filled')}")
            else:
                logger.error(f"[Stream-Mapparr] Failed to fill mirror backups: {mirror_result.get('message', 'Unknown error')}")
            step += 1

        if do_sort:
            logger.info(f"[Stream-Mapparr] Step {step}/{total_steps}: Sorting alternate streams...")
            sort_result = self.sort_streams_action(settings, logger, is_scheduled=True, trigger=trigger)
            if sort_result.get("status") == "success":
                logger.info(f"[Stream-Mapparr] {sort_result.get('message', 'Streams sorted successfully')}")
            else:
                logger.error(f"[Stream-Mapparr] Failed to sort streams: {sort_result.get('message', 'Unknown error')}")
            step += 1

        if do_match:
            logger.info(f"[Stream-Mapparr] Step {step}/{total_steps}: Matching and assigning streams...")
            add_result = self.add_streams_to_channels_action(settings, logger, is_scheduled=True, trigger=trigger)
            if add_result.get("status") == "success":
                logger.info(f"[Stream-Mapparr] {add_result.get('message', 'Streams added successfully')}")
            else:
                logger.error(f"[Stream-Mapparr] Failed to add streams: {add_result.get('message', 'Unknown error')}")

        if trigger is None:
            # Record that the SCHEDULED path completed a run. Placed after both
            # sub-steps and outside either branch, because do_sort and do_match
            # are independent: a Sort-only schedule is a healthy schedule and
            # must not report "never recorded" forever. Never written by an
            # action, the button or a triggered run, which is the whole point
            # of the signal.
            try:
                bridge = self._notify_bridge()
                bridge.write_scheduled_run_ts(PluginConfig.SCHEDULED_RUN_FILE, time.time())
            except Exception as stamp_err:
                logger.debug(f"[Stream-Mapparr] Could not record the scheduled run timestamp: {_exc_label(stamp_err)}")

        logger.info("[Stream-Mapparr] Scheduled run completed successfully")
        return {"status": "success"}

    def _notify_scheduled_failure(self, settings, logger, message, trigger):
        """Send the scheduled-run failure event through Newsflasharr. Never raises.

        Contained here because the run has already failed and its result must
        reach the caller unchanged whatever the notification path does.
        """
        try:
            bridge = self._notify_bridge()
            if bridge.emit_scheduled_failure(self._notify_client().notify, settings,
                                             message, trigger=trigger):
                logger.info("[Stream-Mapparr] Sent the scheduled-run failure notification to Newsflasharr")
        except Exception as e:
            logger.debug(f"[Stream-Mapparr] Could not send the scheduled-run failure notification: {_exc_label(e)}")

    def _iptv_checker_is_running(self, logger):
        """True only when the IPTV Checker progress file says a check is running.

        Fails open to False: a missing, unreadable or unparseable file means the
        timer run proceeds as it always did, so a checker that is not installed
        can never silence the schedule.
        """
        try:
            with open(_iptv_checker_progress_path(), 'r') as fh:
                return json.load(fh).get('status') == 'running'
        except (OSError, ValueError, AttributeError):
            return False

    def _should_run_after_iptv_checker_scan(self, settings):
        """Pure gate for the IPTV Checker trigger: the setting alone, no ORM."""
        return self._get_bool_setting(settings, "run_after_iptv_checker_scan",
                                      PluginConfig.DEFAULT_RUN_AFTER_IPTV_CHECKER_SCAN)

    def on_iptv_checker_scan_action(self, settings_arg, logger, context):
        """Handler the IPTV Checker plugin calls when a scheduled scan finishes.

        Reached through PluginManager.run_action, so the 2nd argument is the
        event dict and the real settings are in context["settings"], as for the
        M3U refresh handler. Runs the scheduled steps SYNCHRONOUSLY in the
        caller's thread. A run already holding the operation lock is left alone
        and nothing is queued: the next scan fires again. Returns None when
        nothing ran so the caller gets no toast noise.
        """
        real_settings = self._legacy_settings(
            context.get("settings", {}) if isinstance(context, dict) else {})
        if not self._should_run_after_iptv_checker_scan(real_settings):
            return None

        payload = settings_arg.get("payload") if isinstance(settings_arg, dict) else {}
        payload = payload or {}
        checked = payload.get("streams_checked")
        trigger = PluginConfig.IPTV_CHECKER_TRIGGER_LABEL

        # run() resets this in _execute_with_progress, which this direct path bypasses.
        self._op_total_items = None

        is_locked, _info = self._check_operation_lock(logger)
        if is_locked:
            logger.info(f"[Stream-Mapparr] [{trigger}] a manual or scheduled operation is running; skipping this run")
            return None
        if not self._acquire_operation_lock("sort_streams", logger):
            return None
        try:
            logger.info(f"[Stream-Mapparr] [{trigger}] scan finished (streams checked: {checked}); running the scheduled steps")
            return self._run_scheduled_sequence(real_settings, logger, trigger=trigger)
        except Exception as exc:
            self._log_exception(logger, f"[{trigger}] run failed", exc)
            return None
        finally:
            self._release_operation_lock(logger)

    def add_streams_to_channels_action(self, settings, logger, is_scheduled=False, context=None, trigger=None):
        """Add matching streams to channels and replace existing stream assignments."""
        # Check dry run mode
        dry_run = settings.get('dry_run_mode', False)
        if isinstance(dry_run, str):
            dry_run = dry_run.lower() in ('true', 'yes', '1')
        
        mode_label = "DRY RUN (Preview)" if dry_run else "LIVE MODE"
        logger.info(f"[Stream-Mapparr] === MATCH & ASSIGN STREAMS ACTION STARTED ({mode_label}) ===")
        
        # Always reload channels to ensure fresh data
        logger.info("[Stream-Mapparr] Loading fresh channel and stream data...")
        self._send_progress_update("add_streams_to_channels", 'running', 0, 'Loading channels and streams...', context)
        load_result = self.load_process_channels_action(settings, logger, context)
        if load_result.get('status') != 'success':
            return load_result

        # Pre-initialised so the finally below can record what a run actually
        # assigned even when it fails part way. A tally that records only the
        # runs that finished cleanly understates the published number, and does
        # so silently, which is the shape that makes a public number wrong.
        channels_updated = 0
        total_streams_added = 0

        try:
            self._send_progress_update("add_streams_to_channels", 'running', 5, 'Initializing stream assignment...', context)
            limiter = SmartRateLimiter(settings.get("rate_limiting", "none"), logger)
            
            channels_data = self._load_channels_data(logger, settings)
            with open(self.processed_data_file, 'r') as f:
                processed_data = json.load(f)

            channels = processed_data.get('channels', [])
            streams = processed_data.get('streams', [])
            regex_rules, regex_report = self._resolve_stream_regex_rules(settings)
            regex_rejected = sum(1 for r in regex_report if r["status"] != "ok")
            _apply_regex_rules_to_streams(streams, regex_rules, logger)
            epg_settings = self._resolve_epg_matching_settings(settings)
            # Per-run cache: see preview_changes_action for why this is needed.
            epg_title_cache = {}
            self._apply_epg_resolution_to_streams(streams, settings, logger, epg_title_cache)
            # Ordered before matching too: matching keeps the first stream of a
            # name and source, and that must be the working or catch-up copy.
            rank_facts = self._rank_facts(streams, settings, logger)
            streams = self._dead_last(self._catchup_first(streams, rank_facts), rank_facts)
            ignore_tags = processed_data.get('ignore_tags', [])
            visible_channel_limit = processed_data.get('visible_channel_limit', PluginConfig.DEFAULT_VISIBLE_CHANNEL_LIMIT)
            overwrite_streams = settings.get('overwrite_streams', PluginConfig.DEFAULT_OVERWRITE_STREAMS)
            if isinstance(overwrite_streams, str): overwrite_streams = overwrite_streams.lower() in ('true', 'yes', '1')
            keep_custom_streams = self._resolve_keep_custom_streams(settings)
            total_custom_kept = 0

            ignore_quality = processed_data.get('ignore_quality', True)
            ignore_regional = processed_data.get('ignore_regional', True)
            ignore_geographic = processed_data.get('ignore_geographic', True)
            ignore_misc = processed_data.get('ignore_misc', True)
            filter_dead = processed_data.get('filter_dead_streams', PluginConfig.DEFAULT_FILTER_DEAD_STREAMS)
            # bug-158/M1: apply the same string-coercion the resolver applies at write
            # time -- reading raw here meant a processed_data.json from a PREVIOUS
            # release (or written before this feature) could carry the string "false",
            # which is truthy, engaging the filter far more aggressively than shown.
            restrict_matching_to_country = self._resolve_restrict_matching_to_country(processed_data)
            allow_same_name_streams = bool(processed_data.get(
                'allow_same_name_streams', PluginConfig.DEFAULT_ALLOW_SAME_NAME_STREAMS
            ))

            # Pre-normalize stream names for matching performance
            if self.fuzzy_matcher and streams:
                stream_names = list(set(_mname(s) for s in streams))
                self.fuzzy_matcher.precompute_normalizations(
                    stream_names, ignore_tags,
                    ignore_quality=ignore_quality, ignore_regional=ignore_regional,
                    ignore_geographic=ignore_geographic, ignore_misc=ignore_misc)

            # bug-158 review I3: classify every stream's country ONCE for this whole
            # run instead of once per channel group, and memoize the per-channel
            # channels_data lookups too. Both stay None/empty (= exact prior
            # per-call computation) when the setting is off.
            stream_country_memo = (
                self._build_stream_country_memo(
                    streams, self._resolve_prefix_country_overrides(settings))
                if restrict_matching_to_country else None
            )
            channel_info_cache = {}

            channel_groups = self._build_channel_groups(
                channels, channels_data, logger, ignore_tags, ignore_quality, ignore_regional,
                ignore_geographic, ignore_misc, restrict_matching_to_country, channel_info_cache)

            # bug-068: zone-aware routing. Map channels that share a zone-stripped
            # base name with a different-zone sibling (e.g. "Starz Encore" +
            # "STARZ Encore (W)") to their feed zone so West feeds prefer the West
            # channel. Lone channels are omitted -> the common case is unchanged.
            zone_routed = self._zone_routed_map(
                [ch for chans in channel_groups.values() for ch in chans],
                ignore_tags, ignore_quality, ignore_regional, ignore_geographic, ignore_misc)
            if zone_routed:
                logger.info(f"[Stream-Mapparr] Zone-aware routing active for {len(zone_routed)} channel(s) with East/West siblings")

            channels_updated = 0
            total_streams_added = 0
            channels_skipped = 0
            country_stats = {"engaged": 0, "skipped_unknown_channel": 0,
                             "foreign_dropped": 0, "unknown_kept": 0}

            self._send_progress_update("add_streams_to_channels", 'running', 20,
                                      f'Processing {len(channel_groups)} channel groups...', context)

            # Initialize progress tracker for channel group processing
            progress_tracker = ProgressTracker(
                total_items=len(channel_groups),
                stream_count=len(streams),
                action_id="add_streams_to_channels",
                logger=logger,
                context=context,
                send_progress_callback=self._send_progress_update,
                plugin=self,
            )
            progress_tracker.set_progress_range(20, 80)  # This phase handles 20-80% of progress

            group_stats = {}  # Track stats for each group
            # Cache matched streams per group so the CSV export phase can reuse
            # them instead of re-running the fuzzy-match pipeline.
            group_match_cache = {}
            # Each channel's own list after zone routing and the country tier,
            # keyed by channel id, for the CSV. The group's list is the same for
            # "HBO" and "HBO West", so a report built from it listed East and
            # West streams for both (2026-11-22) while the write was correct.
            channel_streams_for_report = {}

            for group_key, group_channels in channel_groups.items():
                self._cooperative_yield()
                limiter.wait() # Rate limit processing
                sorted_channels = self._sort_channels_by_priority(group_channels)
                matched_streams, _, _, _, _ = self._match_streams_to_channel(
                    sorted_channels[0], streams, logger, ignore_tags, ignore_quality, ignore_regional,
                    ignore_geographic, ignore_misc, channels_data, filter_dead, restrict_matching_to_country,
                    allow_same_name_streams, country_stats=country_stats,
                    stream_country_memo=stream_country_memo, channel_info_cache=channel_info_cache,
                    epg_settings=epg_settings, epg_title_cache=epg_title_cache
                )

                matched_streams = self._catchup_first(matched_streams, rank_facts)

                # Track group stats
                group_stats[group_key] = {
                    'channel_count': len(group_channels),
                    'stream_count': len(matched_streams)
                }

                channels_to_update = self._channels_to_update_for_group(
                    sorted_channels, visible_channel_limit, zone_routed)
                group_match_cache[group_key] = {
                    'matched_streams': matched_streams,
                    'channels_to_update': channels_to_update,
                }

                for channel in channels_to_update:
                    channel_id = channel['id']

                    # Validate that channel exists in database before attempting operations
                    if not Channel.objects.filter(id=channel_id).exists():
                        logger.warning(f"[Stream-Mapparr] Skipping channel '{channel['name']}' (ID: {channel_id}) - channel no longer exists in database. Consider reloading channels.")
                        channels_skipped += 1
                        continue

                    # bug-068: zone-route this channel's streams (West feeds ->
                    # "STARZ Encore (W)"); non-routed channels keep quality order.
                    # bug-158: country tier outranks zone affinity within that reorder.
                    streams_for_channel, keep_existing = self._streams_to_assign(
                        matched_streams, channel_id, zone_routed,
                        self._same_country_ids_for(channel, matched_streams, channels_data,
                                                   logger, restrict_matching_to_country,
                                                   stream_country_memo=stream_country_memo,
                                                   channel_info_cache=channel_info_cache,
                                                   ignore_tags=ignore_tags))
                    streams_for_channel = self._dead_last(streams_for_channel, rank_facts)
                    channel_streams_for_report[channel_id] = [] if keep_existing else streams_for_channel
                    if keep_existing:
                        # Issue 55: no matched stream belongs to this channel's
                        # zone and the channel already holds streams, so nothing
                        # is added and nothing is removed.
                        logger.info(
                            f"[Stream-Mapparr] No matched stream is marked for the "
                            f"{zone_routed.get(channel_id)} zone of '{channel['name']}' "
                            f"(ID: {channel_id}); leaving its existing streams untouched.")
                        continue

                    try:
                        if matched_streams:
                            # Only apply changes if not in dry run mode
                            if not dry_run:
                                # The list is quality-sorted (see _sort_streams_by_quality),
                                # optionally zone-reordered above, so its order is the
                                # `order` value written for each row. Custom streams
                                # already on the channel go after it (issue 70).
                                streams_added, custom_kept = self._write_channel_streams(
                                    channel_id, [stream['id'] for stream in streams_for_channel],
                                    overwrite_streams, keep_custom_streams, logger)
                                total_streams_added += streams_added
                                total_custom_kept += custom_kept
                            else:
                                # Dry run: count this channel's own list, as
                                # the write would use it.
                                streams_added = len(streams_for_channel)
                                total_streams_added += streams_added

                            channels_updated += 1
                        else:
                            # bug-063: NEVER clear a channel's existing streams when
                            # nothing matched. A zero-match result (wrong threshold,
                            # a database/callsign gap, etc.) combined with
                            # overwrite_streams=True previously deleted every
                            # channel's streams and assigned nothing in their place,
                            # wiping working assignments. "Overwrite" only replaces
                            # when there are actual replacement streams to apply.
                            logger.debug(
                                f"[Stream-Mapparr] No streams matched '{channel['name']}' "
                                f"(ID: {channel_id}); leaving existing streams untouched."
                            )
                    except Exception as e:
                        logger.error(f"[Stream-Mapparr] Failed to update channel '{channel['name']}': {_exc_label(e)}")
                
                # Update progress tracker (automatically sends updates every minute with ETA)
                progress_tracker.update(items_processed=1)

            # Report the run's real cost, so the next estimate is calibrated
            # on this installation rather than on a shipped constant.
            progress_tracker.record_timing()
            if total_custom_kept:
                logger.info(f"[Stream-Mapparr] Kept {total_custom_kept} custom stream(s) at the end of their channels (Keep Custom Streams Last)")
            # Log channel group statistics
            logger.info(f"[Stream-Mapparr] Processed {len(channel_groups)} channel groups with {len(channels)} total channels")
            for group_key, stats in list(group_stats.items())[:10]:  # Log first 10 groups
                logger.info(f"[Stream-Mapparr]   - Group '{group_key}': {stats['channel_count']} channel(s), {stats['stream_count']} matched stream(s)")
            if len(channel_groups) > 10:
                logger.info(f"[Stream-Mapparr]   ... and {len(channel_groups) - 10} more groups")

            # bug-158: one aggregated log line for the country restriction filter,
            # so an over-eager skip (channel country undetected) is diagnosable
            # from the logs alone rather than only visible in the CSV.
            if country_stats["skipped_unknown_channel"]:
                logger.warning(
                    f"[Stream-Mapparr] Country restriction engaged on {country_stats['engaged']} "
                    f"group(s) but SKIPPED on {country_stats['skipped_unknown_channel']} "
                    f"(no country detected) — check channel group names / channel database.")
            elif restrict_matching_to_country:
                logger.info(
                    f"[Stream-Mapparr] Country restriction engaged on {country_stats['engaged']} "
                    f"group(s); {country_stats['foreign_dropped']} foreign match(es) excluded.")
            # bug-158/M3: gate this write like every other country-filter surface --
            # it is otherwise the one unconditional new write in a change whose
            # single global constraint is "setting OFF -> byte-for-byte unaffected".
            if restrict_matching_to_country:
                processed_data['country_stats'] = country_stats

            # Newsflasharr report. Built from the cached match results and
            # deliberately NOT from csv_data below: that variable exists only
            # inside the CSV-export branch, so on an ordinary live run with the
            # export switched off it is never defined, and its stream_names is
            # one joined string rather than a list.
            #
            # RAW stream names are used on purpose. _label_streams is what
            # appends the M3U account name, and on a real installation those
            # account names are the provider's hostnames. The emailed files must
            # never carry one, and Newsflasharr sends an attachment unredacted.
            try:
                # Check the gates BEFORE building anything. Collecting the input
                # costs a second ORM query for the M3U accounts plus a loop over
                # every matched channel, and an operator who does not use
                # notifications should pay neither. An earlier version ran both
                # unconditionally while a comment claimed otherwise.
                _bridge = self._notify_bridge()
                _allowed, _skip_reason = _bridge.should_emit(settings, is_scheduled)
                if _allowed:
                    # issue 40: resolved from the LIVE settings dict rather than
                    # read off the instance, because this action does not
                    # necessarily prime that state and a getattr default would
                    # decide silently (bug-139).
                    _starve_on = self._resolve_demote_content_starved(settings)
                    _starve_floor = self._resolve_content_starved_floor(settings)
                    report_channels = []
                    for _group_key, _cache_entry in group_match_cache.items():
                        _matched = _cache_entry['matched_streams']
                        _flagged = ([s['name'] for s in _matched
                                     if self._is_content_starved(s, _starve_floor)]
                                    if _starve_on else [])
                        for _channel in _cache_entry['channels_to_update']:
                            report_channels.append({
                                'channel_name': _channel['name'],
                                'matched': len(_matched),
                                'stream_names': [s['name'] for s in _matched],
                                'placeholder_streams': _flagged,
                            })
                    account_names = [m['name'] for m in self._get_all_m3u_accounts(logger)
                                     if m.get('name')]
                    self._build_and_emit_reports(
                        settings, logger, report_channels, account_names,
                        is_scheduled=is_scheduled)
            except Exception as report_err:
                logger.warning(f"[Stream-Mapparr] Report step suppressed: {_exc_label(report_err)}")

            # CSV Export - create if dry run OR if setting is enabled
            create_csv = settings.get('enable_scheduled_csv_export', PluginConfig.DEFAULT_ENABLE_CSV_EXPORT)
            if isinstance(create_csv, str):
                create_csv = create_csv.lower() in ('true', 'yes', '1')
            
            # Always create CSV in dry run mode
            if dry_run or create_csv:
                self._send_progress_update("add_streams_to_channels", 'running', 85, 'Generating CSV export...', context)
                try:
                    timestamp = self._epg_local_now().strftime("%Y%m%d_%H%M%S")
                    filename = f"stream_mapparr_{timestamp}.csv"
                    filepath = os.path.join(PluginConfig.EXPORTS_DIR, filename)
                    os.makedirs(PluginConfig.EXPORTS_DIR, exist_ok=True)

                    # Build CSV rows from the cached match results — no re-matching.
                    # Threshold analysis is intentionally skipped here; it belongs in
                    # Preview Changes. This loop was previously the wall-clock bottleneck
                    # (a full re-match plus 5 threshold variants per channel).
                    csv_data = []
                    low_match_channels = []
                    threshold_data = {}
                    current_threshold = self._resolve_match_threshold(settings)

                    for group_key, cache_entry in group_match_cache.items():
                        group_streams = cache_entry['matched_streams']
                        for channel in cache_entry['channels_to_update']:
                            own = channel_streams_for_report.get(channel['id'], group_streams)
                            match_count = len(own)
                            csv_data.append({
                                'channel_id': channel['id'],
                                'channel_name': channel['name'],
                                'threshold': current_threshold,
                                'matched_streams': match_count,
                                'stream_names': '; '.join(self._label_streams(own, logger)),
                            })
                            if 0 < match_count <= 3:
                                low_match_channels.append({
                                    'name': channel['name'],
                                    'count': match_count,
                                    'streams': self._label_streams(own[:3], logger),
                                })

                    with open(filepath, 'w', newline='', encoding='utf-8') as csvfile:
                        header_comment = self._generate_csv_header_comment(settings, processed_data,
                                                                          action_name="Match & Assign Streams",
                                                                          is_scheduled=is_scheduled,
                                                                          trigger=trigger,
                                                                          total_visible_channels=channels_updated,
                                                                          total_matched_streams=total_streams_added,
                                                                          low_match_channels=low_match_channels,
                                                                          threshold_data=threshold_data)
                        csvfile.write(header_comment)
                        fieldnames = ['threshold', 'channel_id', 'channel_name', 'matched_streams', 'stream_names']
                        writer = csv.DictWriter(csvfile, fieldnames=fieldnames)
                        writer.writeheader()
                        for row in csv_data:
                            writer.writerow(row)

                    # Log CSV creation prominently
                    logger.info(f"[Stream-Mapparr] 📄 CSV EXPORT CREATED: {filepath}")
                    logger.info(f"[Stream-Mapparr] Export contains {len(csv_data)} channel updates")
                    csv_created = filepath
                    self._prune_exports_after_write(settings, filepath)
                except Exception as e:
                    logger.error(f"[Stream-Mapparr] Failed to create CSV export: {_exc_label(e)}")
                    csv_created = None
            else:
                csv_created = None

            # Only trigger frontend refresh if not dry run
            if not dry_run:
                self._trigger_frontend_refresh(settings, logger)

            # Completion message — kept terse for the Mantine notification.
            # Frontend renders green-for-success with plugin name as title, so
            # header banners and multi-line formatting add noise. Details land
            # in logs and the CSV report.
            if dry_run:
                success_msg = f"Dry run complete. Would update {channels_updated} channels with {total_streams_added} streams."
            elif total_streams_added == 0 and channels_updated > 0:
                # Matched normally, wrote nothing. With Overwrite Existing
                # Streams OFF only streams a channel does not already have are
                # added, so a second run over an unchanged library adds none.
                # Reporting "assigned 0 streams" for that reads as a failure and
                # sent an operator looking for a fault that was not there.
                success_msg = (
                    f"Matched {channels_updated} channels. Nothing new to add: "
                    f"every matched stream was already assigned. Turn on "
                    f"Overwrite Existing Streams to replace a channel's list "
                    f"instead of adding to it.")
            else:
                success_msg = f"Matched and assigned {total_streams_added} streams across {channels_updated} channels."
            if channels_skipped > 0:
                success_msg += f" Skipped {channels_skipped} deleted channel(s)."
            if csv_created:
                success_msg += f" Report: {os.path.basename(csv_created)}"
            if regex_rejected > 0:
                success_msg += f" ⚠ {regex_rejected} regex rule(s) rejected — see logs."
            if country_stats["skipped_unknown_channel"]:
                success_msg += (f" ⚠ country filter skipped on "
                                f"{country_stats['skipped_unknown_channel']} group(s) — no country detected.")

            logger.info(f"[Stream-Mapparr] {success_msg}")
            details = {
                'dry_run': bool(dry_run),
                'channels_updated': channels_updated,
                'streams_assigned': total_streams_added,
                'channels_skipped': channels_skipped,
                'csv': os.path.basename(csv_created) if csv_created else None,
                'regex_rules_rejected': regex_rejected,
            }
            details.update(self._country_filter_details(restrict_matching_to_country, country_stats))
            self._send_progress_update("add_streams_to_channels", 'success', 100, success_msg, context, details)

            return {"status": "success", "message": success_msg}

        except Exception as e:
            self._log_exception(logger, "Error adding streams", e)
            return {"status": "error", "message": f"Error adding streams: {_exc_label(e)}"}
        finally:
            self._record_streams_matched(
                "add_streams_to_channels", channels_updated,
                total_streams_added, dry_run=dry_run)

    def match_us_ota_only_action(self, settings, logger, context=None):
        """Match and assign streams to US OTA channels using callsign matching only.
        
        This action:
        1. Builds US callsign database from US_channels.json
        2. Loads channels from Dispatcharr (filtered by profile/groups)
        3. For each channel, extracts callsign and matches against US database
        4. Searches streams for uppercase callsign occurrences only
        5. Assigns matched streams (or previews if dry run enabled)
        """
        # Pre-initialised so the finally below can record what a run actually
        # assigned even when it fails part way. A tally that records only the
        # runs that finished cleanly understates the published number, and does
        # so silently, which is the shape that makes a public number wrong.
        dry_run = False
        success_count = 0
        ota_streams_assigned = 0

        try:
            allow_same_name_streams = self._resolve_allow_same_name_streams(settings)
            # This action never calls load_process_channels_action, so it primes
            # the sort state from its own live settings.
            self._prime_throughput_state(settings)
            self._bitrate_sort_step_kbps = self._resolve_bitrate_sort_step(settings)
            self._bitrate_sort_tolerance_pct = self._resolve_bitrate_sort_tolerance(settings)
            # Check dry run mode
            dry_run = settings.get('dry_run_mode', False)
            if isinstance(dry_run, str):
                dry_run = dry_run.lower() in ('true', 'yes', '1')
            
            mode_label = "PREVIEW" if dry_run else "LIVE"
            logger.info(f"[Stream-Mapparr] ========== US OTA MATCHING STARTED ({mode_label} MODE) ==========")
            
            # Build US callsign database
            logger.info("[Stream-Mapparr] Building US callsign database from US_channels.json...")
            us_callsign_db = self._build_us_callsign_database(logger)
            
            if not us_callsign_db:
                error_msg = "Failed to build US callsign database. Check that US_channels.json exists and is valid."
                logger.error(f"[Stream-Mapparr] {error_msg}")
                return {"status": "error", "message": error_msg}
            
            logger.info(f"[Stream-Mapparr] Loaded {len(us_callsign_db)} unique US callsigns")
            
            # Validate settings
            validation_result = self.validate_settings_action(settings, logger)
            if validation_result.get('status') != 'success':
                return validation_result
            
            # Load channels via ORM
            logger.info("[Stream-Mapparr] Loading channels via ORM...")

            profile_names_str = settings.get("profile_name") or ""
            profile_names_str = profile_names_str.strip() if profile_names_str else ""
            if profile_names_str == "_none":
                profile_names_str = ""
            selected_groups_str = settings.get("selected_groups") or ""
            selected_groups_str = selected_groups_str.strip() if selected_groups_str else ""

            profile_names = [name.strip() for name in profile_names_str.split(',') if name.strip()]

            # Fetch profiles via ORM
            profiles = self._get_all_profiles(logger)

            target_profiles = []
            profile_ids = []
            for profile_name in profile_names:
                found_profile = None
                for profile in profiles:
                    if profile.get('name', '').lower() == profile_name.lower():
                        found_profile = profile
                        break
                if not found_profile:
                    return {"status": "error", "message": f"Profile '{profile_name}' not found."}
                target_profiles.append(found_profile)
                profile_ids.append(found_profile['id'])

            # Fetch groups via ORM if group filtering is specified
            group_name_to_id = {}
            if selected_groups_str:
                all_groups = self._get_all_groups(logger)
                group_name_to_id = {g['name']: g['id'] for g in all_groups if 'name' in g and 'id' in g}

            # Fetch all channels via ORM
            all_channels = self._get_all_channels(logger)

            # Filter channels by profile (single bulk query)
            profile_channel_ids = set(ChannelProfileMembership.objects.filter(
                channel_profile_id__in=profile_ids,
                enabled=True
            ).values_list('channel_id', flat=True))
            channels_in_profile = [ch for ch in all_channels if ch['id'] in profile_channel_ids]

            # Filter by groups if specified
            if selected_groups_str:
                selected_groups = [g.strip() for g in selected_groups_str.split(',') if g.strip()]
                valid_group_ids = [group_name_to_id[name] for name in selected_groups if name in group_name_to_id]
                if not valid_group_ids:
                    return {"status": "error", "message": "None of the specified groups were found."}

                group_mode = self._resolve_group_filter_mode(settings)
                channels = self._filter_by_group_ids(
                    channels_in_profile, valid_group_ids, group_mode, 'channel_group_id')
                scope_word = "excluding" if group_mode == "exclude" else "in"
                logger.info(f"[Stream-Mapparr] Filtered to {len(channels)} channels "
                            f"{scope_word} groups: {', '.join(selected_groups)}")
            else:
                channels = channels_in_profile
                logger.info("[Stream-Mapparr] Using all channels from profile (no group filter)")

            if not channels:
                error_msg = "No channels found. Check profile and group filters."
                logger.error(f"[Stream-Mapparr] {error_msg}")
                return {"status": "error", "message": error_msg}

            logger.info(f"[Stream-Mapparr] Loaded {len(channels)} channels")

            # Load all streams via ORM
            logger.info("[Stream-Mapparr] Loading all streams via ORM...")
            all_streams = self._get_all_streams(logger)
            regex_rules, regex_report = self._resolve_stream_regex_rules(settings)
            regex_rejected = sum(1 for r in regex_report if r["status"] != "ok")
            _apply_regex_rules_to_streams(all_streams, regex_rules, logger)
            self._apply_epg_resolution_to_streams(all_streams, settings, logger)

            if not all_streams:
                error_msg = "No streams found in Dispatcharr"
                logger.error(f"[Stream-Mapparr] {error_msg}")
                return {"status": "error", "message": error_msg}
            
            logger.info(f"[Stream-Mapparr] Loaded {len(all_streams)} streams")
            
            # Filter dead streams if enabled
            filter_dead = settings.get('filter_dead_streams', False)
            if isinstance(filter_dead, str):
                filter_dead = filter_dead.lower() in ('true', 'yes', '1')
            
            working_streams = all_streams
            if filter_dead:
                logger.info("[Stream-Mapparr] Filtering dead streams (0x0 resolution)...")
                working_streams = self._filter_working_streams(all_streams, logger)
                logger.info(f"[Stream-Mapparr] {len(working_streams)} working streams (filtered out {len(all_streams) - len(working_streams)} dead)")
            
            rank_facts = self._rank_facts(working_streams, settings, logger)
            working_streams = self._dead_last(
                self._catchup_first(working_streams, rank_facts), rank_facts)

            # Initialize fuzzy matcher (for callsign extraction) + alias map
            self._ensure_matcher_and_aliases(settings)

            # Match channels using US OTA callsign database
            logger.info("[Stream-Mapparr] Matching channels using US OTA callsign database...")
            logger.info("[Stream-Mapparr] Note: Only channels with valid US callsigns will be matched")
            
            matched_channels = []
            skipped_no_callsign = 0
            skipped_not_in_db = 0
            skipped_no_streams = 0
            
            for idx, channel in enumerate(channels, 1):
                self._cooperative_yield()
                channel_name = channel.get('name', '')
                channel_id = channel.get('id')
                
                if idx % 100 == 0:
                    logger.info(f"[Stream-Mapparr] Processing channel {idx}/{len(channels)}...")
                
                # Extract callsign from Dispatcharr channel name using fuzzy_matcher
                callsign = self.fuzzy_matcher.extract_callsign(channel_name)
                
                if not callsign:
                    logger.debug(f"[Stream-Mapparr] Skipping '{channel_name}' - no US callsign found")
                    skipped_no_callsign += 1
                    continue
                
                # Normalize to base callsign (remove suffixes like -TV, -DT)
                base_callsign = self.fuzzy_matcher.normalize_callsign(callsign)
                
                # Check if callsign exists in US database
                if base_callsign not in us_callsign_db:
                    logger.debug(f"[Stream-Mapparr] Skipping '{channel_name}' - callsign '{base_callsign}' not in US database")
                    skipped_not_in_db += 1
                    continue
                
                # Search streams for callsign (uppercase only)
                matching_streams = []
                
                # Create regex pattern for base callsign + variations
                # Matches: WKRG, WKRG-DT, WKRG-DT2, etc. (case-sensitive)
                callsign_pattern = r'\b' + re.escape(base_callsign) + r'(?:-[A-Z]{2}\d?)?\b'
                needs_corroboration = self._callsign_needs_corroboration(base_callsign)

                for stream in working_streams:
                    stream_name = _mname(stream)

                    # Search for uppercase callsign occurrences only
                    if re.search(callsign_pattern, stream_name):
                        if needs_corroboration and not self._callsign_corroborated(stream_name, base_callsign):
                            continue
                        matching_streams.append(stream)
                matching_streams = self._drop_network_conflicts(channel_name, matching_streams, logger)

                if not matching_streams:
                    logger.debug(f"[Stream-Mapparr] No streams found for '{channel_name}' (callsign: {base_callsign})")
                    skipped_no_streams += 1
                    continue
                
                # Sort streams by quality
                sorted_streams = self._sort_streams_by_quality(matching_streams)
                sorted_streams = self._deduplicate_streams(sorted_streams, allow_same_name_streams)
                sorted_streams = self._dead_last(
                    self._catchup_first(sorted_streams, rank_facts), rank_facts)
                
                # Add to matched channels list
                matched_channels.append({
                    'channel_id': channel_id,
                    'channel_name': channel_name,
                    'callsign': base_callsign,
                    'stream_ids': [s['id'] for s in sorted_streams],
                    'stream_names': self._label_streams(sorted_streams, logger),
                    'match_type': f'US OTA callsign: {base_callsign}'
                })
                
                logger.debug(f"[Stream-Mapparr] Matched '{channel_name}' ({base_callsign}) with {len(sorted_streams)} stream(s)")
            
            # Log summary
            logger.info("[Stream-Mapparr] ===== US OTA Matching Summary =====")
            logger.info(f"[Stream-Mapparr] Total channels processed: {len(channels)}")
            logger.info(f"[Stream-Mapparr] Channels matched: {len(matched_channels)}")
            logger.info(f"[Stream-Mapparr] Skipped (no callsign): {skipped_no_callsign}")
            logger.info(f"[Stream-Mapparr] Skipped (not in US database): {skipped_not_in_db}")
            logger.info(f"[Stream-Mapparr] Skipped (no matching streams): {skipped_no_streams}")
            
            if not matched_channels:
                error_msg = "No channels matched. All channels were skipped (no callsigns or not in US database)."
                logger.warning(f"[Stream-Mapparr] {error_msg}")
                return {"status": "error", "message": error_msg}
            
            # Generate CSV export
            timestamp = self._epg_local_now().strftime("%Y%m%d_%H%M%S")
            csv_filename = f"stream_mapparr_us_ota_{timestamp}.csv"
            csv_filepath = os.path.join(PluginConfig.EXPORTS_DIR, csv_filename)
            
            logger.info(f"[Stream-Mapparr] Generating CSV export: {csv_filename}")
            
            try:
                os.makedirs(PluginConfig.EXPORTS_DIR, exist_ok=True)
                
                # Create processed_data for CSV header
                processed_data = {
                    'profile_name': profile_names_str,
                    'selected_groups': [selected_groups_str] if selected_groups_str else [],
                    'selected_stream_groups': [],
                    'selected_m3us': []
                }
                
                with open(csv_filepath, 'w', newline='', encoding='utf-8') as csvfile:
                    # Write header comment
                    csvfile.write(self._generate_csv_header_comment(
                        settings=settings,
                        processed_data=processed_data,
                        action_name="Match US OTA Only",
                        is_scheduled=False
                    ))
                    
                    # Write CSV data
                    writer = csv.writer(csvfile)
                    writer.writerow(['will_update', 'channel_id', 'channel_name', 'callsign', 'matched_streams', 'stream_names'])
                    
                    for channel_data in matched_channels:
                        will_update = "yes" if not dry_run else "preview"
                        stream_names = "; ".join(channel_data['stream_names'])
                        
                        writer.writerow([
                            will_update,
                            channel_data['channel_id'],
                            channel_data['channel_name'],
                            channel_data['callsign'],
                            len(channel_data['stream_ids']),
                            stream_names
                        ])
                
                logger.info(f"📄 [Stream-Mapparr] CSV export created: {csv_filepath}")
                self._prune_exports_after_write(settings, csv_filepath)
                
            except Exception as csv_error:
                logger.error(f"[Stream-Mapparr] Error creating CSV: {_exc_label(csv_error)}")
            
            # If dry run, stop here
            if dry_run:
                logger.info("✅ [Stream-Mapparr] US OTA MATCHING PREVIEW COMPLETED")
                logger.info(f"[Stream-Mapparr] Matched {len(matched_channels)} channels")
                logger.info(f"[Stream-Mapparr] CSV preview: {csv_filepath}")

                dry_run_msg = (
                    f"Dry run complete. Matched {len(matched_channels)} OTA channel(s). "
                    f"Disable Dry Run Mode to assign. Report: {csv_filename}"
                )
                if regex_rejected > 0:
                    dry_run_msg += f" ⚠ {regex_rejected} regex rule(s) rejected — see logs."
                return {
                    "status": "success",
                    "message": dry_run_msg,
                }
            
            # Assign streams to channels (LIVE MODE using Django ORM)
            overwrite = settings.get('overwrite_streams', PluginConfig.DEFAULT_OVERWRITE_STREAMS)
            if isinstance(overwrite, str):
                overwrite = overwrite.lower() in ('true', 'yes', '1')
            keep_custom_streams = self._resolve_keep_custom_streams(settings)

            success_count = 0
            ota_streams_assigned = 0
            error_count = 0
            
            for idx, channel_data in enumerate(matched_channels, 1):
                try:
                    channel_id = channel_data['channel_id']
                    stream_ids = channel_data['stream_ids']
                    
                    if idx % 50 == 0:
                        logger.info(f"[Stream-Mapparr] Assigning streams {idx}/{len(matched_channels)}...")
                    
                    streams_added, _custom_kept = self._write_channel_streams(
                        channel_id, stream_ids, overwrite, keep_custom_streams, logger)
                    ota_streams_assigned += streams_added

                    success_count += 1
                    
                except Exception as e:
                    logger.error(f"[Stream-Mapparr] Error assigning streams to channel {channel_data['channel_name']}: {_exc_label(e)}")
                    error_count += 1
            
            logger.info("✅ [Stream-Mapparr] US OTA MATCHING COMPLETED")
            logger.info(f"[Stream-Mapparr] Successfully assigned: {success_count} channels")
            if error_count > 0:
                logger.warning(f"[Stream-Mapparr] Errors: {error_count} channels")
            logger.info(f"[Stream-Mapparr] CSV export: {csv_filepath}")
            
            msg = f"Assigned streams to {success_count} OTA channel(s) by callsign."
            if error_count > 0:
                msg += f" {error_count} error(s)."
            msg += f" Report: {csv_filename}"
            if regex_rejected > 0:
                msg += f" ⚠ {regex_rejected} regex rule(s) rejected — see logs."
            details = {
                'dry_run': False,
                'channels_matched': len(matched_channels),
                'channels_assigned': success_count,
                'errors': error_count,
                'csv': csv_filename,
                'regex_rules_rejected': regex_rejected,
            }
            self._send_progress_update('match_us_ota_only', 'success', 100, msg, context, details)
            return {"status": "success", "message": msg}
            
        except Exception as e:
            self._log_exception(logger, "Error in US OTA matching", e)
            return {"status": "error", "message": f"Error in US OTA matching: {_exc_label(e)}"}
        finally:
            self._record_streams_matched(
                "match_us_ota_only", success_count,
                ota_streams_assigned, dry_run=dry_run)

    @staticmethod
    def _mirror_backups():
        """The pure planning module behind Fill Mirror Backups."""
        try:
            from . import mirror_backups
        except ImportError:
            import mirror_backups
        return mirror_backups

    def _channels_in_scope(self, settings, logger):
        """Channels in the selected profile(s) and group filter, as (channels, error).

        The same scope Sort uses, resolved from the live settings dict (bug-139).
        """
        profile_name = (settings.get('profile_name') or '').strip()
        if profile_name == "_none":
            profile_name = ""
        if not profile_name:
            return None, "Profile name is required"
        profile_names = [p.strip() for p in profile_name.split(',')]
        profile_ids = [p['id'] for p in self._get_all_profiles(logger) if p['name'] in profile_names]
        if not profile_ids:
            return None, f"Profile(s) not found: {profile_name}"

        member_ids = set(ChannelProfileMembership.objects.filter(
            channel_profile_id__in=profile_ids, enabled=True
        ).values_list('channel_id', flat=True))
        channels = [ch for ch in self._get_all_channels(logger) if ch['id'] in member_ids]

        selected_groups_str = (settings.get('selected_groups') or '').strip()
        if selected_groups_str:
            group_name_to_id = {g['name']: g['id'] for g in self._get_all_groups(logger)
                                if 'name' in g and 'id' in g}
            selected_groups = [g.strip() for g in selected_groups_str.split(',') if g.strip()]
            valid_group_ids = [group_name_to_id[n] for n in selected_groups if n in group_name_to_id]
            if not valid_group_ids:
                return None, f"None of the specified channel groups were found: {selected_groups_str}"
            channels = self._filter_by_group_ids(
                channels, valid_group_ids, self._resolve_group_filter_mode(settings), 'channel_group_id')
        return channels, None

    def fill_mirror_backups_action(self, settings, logger, context=None, is_scheduled=False, trigger=None):
        """Give each channel a stream from every active provider host in its server group.

        M3U accounts in one server group are treated as mirrors: the same
        provider stream id on a different host. For every channel in scope,
        the streams it holds from a server-group account name the provider
        stream ids; the mirror from each other ACTIVE account whose host the
        channel has no stream from yet is added after the last provider stream
        and before any trailing stream with no host (a custom placeholder).

        Adds only. Before writing, every changed channel's previous order is
        saved to PluginConfig.CHANNEL_SNAPSHOT_DIR; if that fails nothing is
        written. Provider hosts are compared but never logged or reported.
        """
        from apps.m3u.models import M3UAccount
        from django.db import transaction

        mirror_backups = self._mirror_backups()
        dry_run = self._get_bool_setting(settings, 'dry_run_mode', False)
        mode_label = "DRY RUN (Preview)" if dry_run else "LIVE MODE"
        logger.info(f"[Stream-Mapparr] === FILL MIRROR BACKUPS STARTED ({mode_label}) ===")

        channels, error = self._channels_in_scope(settings, logger)
        if error:
            return {"status": "error", "message": error}

        try:
            rows = list(M3UAccount.objects.all().values(
                'id', 'name', 'server_group_id', 'is_active', 'server_url'))
        except Exception as e:
            return {"status": "error",
                    "message": f"Could not read M3U accounts or their server groups: {_exc_label(e)}"}
        accounts = {
            r['id']: {"name": r['name'], "group_id": r['server_group_id'],
                      "active": bool(r['is_active']), "host": mirror_backups.host_key(r['server_url'])}
            for r in rows
        }
        del rows
        grouped_ids = [a_id for a_id, a in accounts.items() if a['group_id'] is not None]
        if not grouped_ids:
            return {"status": "success",
                    "message": "No M3U account is in a server group, so there are no mirrors to add."}

        channel_by_id = {ch['id']: ch for ch in channels}
        channel_streams = {}
        for channel_id, stream_id, account_id, provider_id in ChannelStream.objects.filter(
                channel_id__in=list(channel_by_id)).order_by('channel_id', 'order').values_list(
                'channel_id', 'stream_id', 'stream__m3u_account_id', 'stream__stream_id'):
            channel_streams.setdefault(channel_id, []).append(
                {"id": stream_id, "account_id": account_id, "provider_id": provider_id})

        wanted = {s['provider_id'] for streams in channel_streams.values() for s in streams
                  if s['provider_id'] is not None and s['account_id'] in grouped_ids}
        mirror_index = {}
        if wanted:
            for account_id, provider_id, stream_id in Stream.objects.filter(
                    m3u_account_id__in=grouped_ids, stream_id__in=list(wanted)).order_by('id').values_list(
                    'm3u_account_id', 'stream_id', 'id'):
                mirror_index.setdefault((account_id, provider_id), stream_id)

        stats = {}
        plan = mirror_backups.plan_mirror_fill(
            channel_streams, accounts, mirror_index, tick=self._cooperative_yield, stats=stats)
        # A channel in scope with no stream at all never reaches the planner.
        stats["no_source"] = stats.get("no_source", 0) + len(channel_by_id) - len(channel_streams)
        added_total = sum(len(e['added']) for e in plan)
        logger.info(f"[Stream-Mapparr] Mirror backups: {added_total} stream(s) to add on "
                    f"{len(plan)} of {len(channel_by_id)} channel(s) in scope")

        snapshot_path = None
        written, written_streams, changed_meanwhile = 0, 0, 0
        if plan and not dry_run:
            try:
                os.makedirs(PluginConfig.CHANNEL_SNAPSHOT_DIR, exist_ok=True)
                snapshot_path = os.path.join(
                    PluginConfig.CHANNEL_SNAPSHOT_DIR,
                    f"stream_mapparr_mirror_fill_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json")
                self._write_json_atomic(snapshot_path, {
                    "action": "fill_mirror_backups",
                    "written_at": datetime.now().isoformat(),
                    "channels": {str(e['channel_id']): e['old_order'] for e in plan},
                })
                # _write_json_atomic logs and swallows its own failure, so the
                # file on disk is the only proof the snapshot exists.
                if not os.path.isfile(snapshot_path):
                    raise OSError(f"{snapshot_path} was not written")
            except Exception as e:
                logger.error(f"[Stream-Mapparr] Could not save the channel snapshot, nothing written: {_exc_label(e)}")
                return {"status": "error",
                        "message": f"Could not save the channel snapshot, so nothing was changed: {_exc_label(e)}"}
            logger.info(f"[Stream-Mapparr] Previous stream order of {len(plan)} channel(s) saved to {snapshot_path}")

            for entry in plan:
                self._cooperative_yield()
                channel_id = entry['channel_id']
                with transaction.atomic():
                    current = list(ChannelStream.objects.select_for_update().filter(
                        channel_id=channel_id).order_by('order').values_list('stream_id', flat=True))
                    if current != entry['old_order']:
                        # Something else changed this channel since it was read;
                        # the plan no longer describes it, so leave it alone.
                        changed_meanwhile += 1
                        continue
                    ChannelStream.objects.filter(channel_id=channel_id).delete()
                    ChannelStream.objects.bulk_create([
                        ChannelStream(channel_id=channel_id, stream_id=sid, order=index)
                        for index, sid in enumerate(entry['new_order'])
                    ])
                # Issue 75: bulk_create sends no post_save, so the added
                # mirrors never reached Dispatcharr's catch-up hook.
                self._rollup_catchup([channel_id], logger)
                written += 1
                written_streams += len(entry['added'])
            if written:
                self._trigger_frontend_refresh(settings, logger)

        readout_path = self._write_mirror_fill_readout(
            plan, accounts, channel_by_id, dry_run, written, changed_meanwhile, snapshot_path,
            stats, logger)

        outcome = (f"Of {len(channel_by_id)} channels in scope: {stats.get('covered', 0)} already have "
                   f"every active host, {stats.get('no_source', 0)} have no server-group stream to copy "
                   f"from, {stats.get('no_mirror_found', 0)} miss a host whose accounts lack the same "
                   f"stream.")
        if not plan:
            message = f"Nothing to add. {outcome}"
        elif dry_run:
            message = (f"Dry run: would add {added_total} mirror stream(s) to {len(plan)} channel(s). "
                       f"Nothing was changed.")
        else:
            message = f"Added {written_streams} mirror stream(s) to {written} channel(s)."
            if changed_meanwhile:
                message += (f" {changed_meanwhile} channel(s) changed while this ran and were left alone; "
                            f"run it again to fill them.")
        logger.info(f"[Stream-Mapparr] {message}")
        result = {"status": "success", "message": message}
        if readout_path:
            result["file"] = readout_path
        return result

    def _write_mirror_fill_readout(self, plan, accounts, channel_by_id, dry_run, written,
                                   changed_meanwhile, snapshot_path, stats, logger):
        """Write every planned addition to a readout file and return its path, or None."""
        names = {}
        added_ids = [a['stream_id'] for e in plan for a in e['added']]
        for i in range(0, len(added_ids), 1000):
            names.update(dict(Stream.objects.filter(id__in=added_ids[i:i + 1000]).values_list('id', 'name')))
        per_account = {}
        for e in plan:
            for a in e['added']:
                per_account[a['account_id']] = per_account.get(a['account_id'], 0) + 1

        lines = [
            "Stream-Mapparr: Fill Mirror Backups",
            "===================================",
            "",
            f"Mode                          : {'DRY RUN, nothing changed' if dry_run else 'LIVE'}",
            f"Channels in scope             : {len(channel_by_id)}",
            f"Channels that gain a mirror   : {len(plan)}",
            f"Mirror streams planned        : {sum(len(e['added']) for e in plan)}",
            f"Already have every active host: {stats.get('covered', 0)}",
            f"No server-group stream to copy: {stats.get('no_source', 0)}",
            f"Host missing, mirror not there: {stats.get('no_mirror_found', 0)}",
        ]
        if not dry_run:
            lines.append(f"Channels written              : {written}")
            lines.append(f"Changed meanwhile, left alone : {changed_meanwhile}")
            if snapshot_path:
                lines.append(f"Previous order saved to       : {snapshot_path}")
        lines.append("")
        lines.append("Server group accounts (only active ones are added from):")
        for a_id, a in sorted(accounts.items()):
            if a['group_id'] is not None:
                lines.append(f"  {a['name']}  group {a['group_id']}  "
                             f"{'active' if a['active'] else 'INACTIVE'}  added {per_account.get(a_id, 0)}")
        if plan:
            lines.append("")
            lines.append("Additions, by channel:")
            for e in plan:
                ch = channel_by_id.get(e['channel_id'], {})
                lines.append(f"  {ch.get('channel_number')}  {ch.get('name')}")
                for a in e['added']:
                    lines.append(f"      + {accounts[a['account_id']]['name']}: "
                                 f"{names.get(a['stream_id'], a['stream_id'])}")
        try:
            path = os.path.join(self._readout_dir(), "fill-mirror-backups.txt")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("\n".join(lines) + "\n")
            return path
        except Exception as e:
            logger.warning(f"[Stream-Mapparr] Could not write the mirror backup readout: {_exc_label(e)}")
            return None

    @staticmethod
    def _resolve_keep_custom_streams(settings):
        """Issue 70: read keep_custom_streams from the live settings dict."""
        value = (settings or {}).get('keep_custom_streams', PluginConfig.DEFAULT_KEEP_CUSTOM_STREAMS)
        if isinstance(value, str):
            return value.strip().lower() in ('true', 'yes', '1', 'on')
        return bool(value)

    @staticmethod
    def _split_custom_tail(streams):
        """Split stream dicts into (provider streams, custom streams), each in its old order.

        Issue 70: a custom stream such as the Could Not Dispatch fallback must
        stay after every provider stream, so Sort ranks only the provider ones.
        """
        regular = [s for s in streams if not s.get('is_custom')]
        custom = [s for s in streams if s.get('is_custom')]
        return regular, custom

    def _write_channel_streams(self, channel_id, stream_ids, overwrite, keep_custom, logger):
        """Write a channel's matched streams; return (rows added, custom streams kept).

        With overwrite on, every existing row is replaced by stream_ids. With
        keep_custom on as well, the custom streams already on the channel
        (Stream.is_custom) are written back after stream_ids in their old
        order (issue 70). A failed read of those custom streams keeps nothing,
        which is how overwrite behaved before, and logs a warning.
        With overwrite off, only streams not on the channel yet are added.
        """
        from django.db import transaction

        custom_tail = []
        if overwrite and keep_custom:
            try:
                custom_tail = list(ChannelStream.objects.filter(
                    channel_id=channel_id, stream__is_custom=True
                ).order_by('order').values_list('stream_id', flat=True))
            except Exception as e:
                logger.warning(
                    f"[Stream-Mapparr] Could not read the custom streams of channel {channel_id}, "
                    f"so none are kept: {_exc_label(e)}")
                custom_tail = []

        with transaction.atomic():
            if overwrite:
                ChannelStream.objects.filter(channel_id=channel_id).delete()
                tail_set = set(custom_tail)
                ordered = [sid for sid in stream_ids if sid not in tail_set] + custom_tail
                rows = [ChannelStream(channel_id=channel_id, stream_id=sid, order=index)
                        for index, sid in enumerate(ordered)]
            else:
                existing = set(ChannelStream.objects.filter(channel_id=channel_id)
                               .values_list('stream_id', flat=True))
                rows = [ChannelStream(channel_id=channel_id, stream_id=sid, order=index)
                        for index, sid in enumerate(stream_ids) if sid not in existing]
            if rows:
                ChannelStream.objects.bulk_create(rows)
        # Issue 75: bulk_create sends no post_save, so Dispatcharr's catch-up
        # hook never sees the new rows. Recompute the channel's flags here.
        if overwrite or rows:
            self._rollup_catchup([channel_id], logger)
        return len(rows) - len(custom_tail), len(custom_tail)

    def _rollup_catchup(self, channel_ids, logger):
        """Recompute Channel.is_catchup / catchup_days with Dispatcharr's own helper.

        Issue 75: Dispatcharr derives those fields in a post_save/post_delete
        hook on ChannelStream, and bulk_create sends no post_save. This is a
        backstop: a Dispatcharr without rollup_catchup_for_channels, or a
        rollup that raises, logs a warning and returns False; it never undoes
        or blocks the stream write that came before it.
        """
        ids = [cid for cid in channel_ids if cid is not None]
        if not ids:
            return True
        try:
            from apps.channels.utils import rollup_catchup_for_channels
        except ImportError:
            logger.warning(
                "[Stream-Mapparr] This Dispatcharr has no rollup_catchup_for_channels, so "
                f"the catch-up flags of channel(s) {ids} were not recomputed")
            return False
        try:
            rollup_catchup_for_channels(ids)
            return True
        except Exception as e:
            logger.warning(
                f"[Stream-Mapparr] Could not recompute the catch-up flags of channel(s) {ids}: {_exc_label(e)}")
            return False

    def _apply_sorted_order(self, channel_id, expected_ids, new_ids, logger):
        """Write a sorted stream order onto the channel's existing ChannelStream rows.

        Issue 75: deleting every row and bulk-creating them again cleared the
        channel's catch-up flags. This changes ChannelStream.order in place
        (bulk_update, which sends no signal and leaves the flags alone) and
        deletes only the rows Sort drops (an opposite-zone stream), whose
        post_delete hook recomputes the flags itself. The rollup afterwards
        also repairs a channel an earlier version left with cleared flags.

        Returns False and writes nothing when the channel's stream list is no
        longer expected_ids, since the sort was planned from that list.
        """
        from django.db import transaction

        with transaction.atomic():
            rows = list(ChannelStream.objects.select_for_update().filter(
                channel_id=channel_id).order_by('order'))
            if [r.stream_id for r in rows] != list(expected_ids):
                logger.info(
                    f"[Stream-Mapparr] Channel {channel_id} changed since Sort read it, left as it is")
                return False
            position = {sid: index for index, sid in enumerate(new_ids)}
            dropped = [r.pk for r in rows if r.stream_id not in position]
            if dropped:
                ChannelStream.objects.filter(channel_id=channel_id, pk__in=dropped).delete()
            moved = []
            for r in rows:
                index = position.get(r.stream_id)
                if index is not None and r.order != index:
                    r.order = index
                    moved.append(r)
            if moved:
                ChannelStream.objects.bulk_update(moved, ['order'])
        self._rollup_catchup([channel_id], logger)
        return True

    def sort_streams_action(self, settings, logger, context=None, is_scheduled=False, trigger=None):
        """Sort existing alternate streams by quality for all channels"""
        try:
            # Check dry run mode
            dry_run = settings.get('dry_run_mode', False)
            if isinstance(dry_run, str):
                dry_run = dry_run.lower() in ('true', 'yes', '1')
            
            mode_label = "DRY RUN (Preview)" if dry_run else "LIVE MODE"
            logger.info(f"[Stream-Mapparr] === SORT STREAMS ACTION STARTED ({mode_label}) ===")

            # bug-139: Sort never calls load_process_channels_action, so it must resolve
            # this itself — otherwise _sort_streams_by_quality falls through its getattr
            # default and orders by M3U source before quality regardless of the setting.
            self._prioritize_quality = self._resolve_prioritize_quality(settings)
            logger.info(
                f"[Stream-Mapparr] Prioritize quality: {self._prioritize_quality} "
                f"({'quality tier before M3U source' if self._prioritize_quality else 'M3U source before quality tier'})"
            )

            # issue 40: same reason again. Sort is the action that reorders a
            # channel's alternates, so if it does not resolve the placeholder
            # rule itself the getattr default decides, and a Sort run silently
            # undoes what Match and Assign just applied. Priming also sets the
            # primed flag, without which the sort re-primed from saved_settings
            # and replaced the two values resolved below.
            self._prime_throughput_state(settings)
            self._content_starved_enabled = self._resolve_demote_content_starved(settings)
            self._content_starved_floor_kbps = self._resolve_content_starved_floor(settings)
            logger.info(
                f"[Stream-Mapparr] Demote placeholder streams: {self._content_starved_enabled} "
                f"(floor {self._content_starved_floor_kbps:.0f} kbps at 720p and above)"
            )
            self._bitrate_sort_step_kbps = self._resolve_bitrate_sort_step(settings)
            self._bitrate_sort_tolerance_pct = self._resolve_bitrate_sort_tolerance(settings)
            logger.info(
                f"[Stream-Mapparr] Bitrate sort step: {self._bitrate_sort_step_kbps:.0f} kbps"
                f"{' (off)' if not self._bitrate_sort_step_kbps else ''}"
            )
            logger.info(
                f"[Stream-Mapparr] Bitrate sort tolerance: {self._bitrate_sort_tolerance_pct:.0f} percent"
            )

            # bug-158 review I2: Sort must resolve this itself too, for the same
            # reason as _prioritize_quality above -- otherwise a scheduled/manual
            # Sort silently reverts the country-first ordering Match & Assign just
            # applied. channels_data is only loaded when the setting is on (an
            # unfiltered channel database file read is otherwise pure waste, and
            # would be a behaviour-invisible-but-still-a-change when off).
            restrict_matching_to_country = self._resolve_restrict_matching_to_country(settings)
            channels_data = self._load_channels_data(logger, settings) if restrict_matching_to_country else []
            keep_custom_streams = self._resolve_keep_custom_streams(settings)

            # Get settings
            profile_name = settings.get('profile_name', '').strip()
            if profile_name == "_none":
                profile_name = ""
            if not profile_name:
                return {"status": "error", "message": "Profile name is required"}
            
            selected_groups_str = settings.get('selected_groups', '').strip()
            
            # Fetch all channels for the profile via ORM
            logger.info(f"[Stream-Mapparr] Fetching channels for profile: {profile_name}")

            # Get profile IDs via ORM
            all_profiles = self._get_all_profiles(logger)
            profile_names = [p.strip() for p in profile_name.split(',')]
            profile_ids = []
            for profile in all_profiles:
                if profile['name'] in profile_names:
                    profile_ids.append(profile['id'])

            if not profile_ids:
                return {"status": "error", "message": f"Profile(s) not found: {profile_name}"}

            # Fetch channel groups via ORM if filtering is needed
            group_name_to_id = {}
            if selected_groups_str:
                logger.info("[Stream-Mapparr] Fetching channel groups for filtering...")
                all_groups = self._get_all_groups(logger)
                group_name_to_id = {g['name']: g['id'] for g in all_groups if 'name' in g and 'id' in g}

            # Fetch ALL channels via ORM
            all_channels = self._get_all_channels(logger)
            logger.info(f"[Stream-Mapparr] Fetched {len(all_channels)} total channels")
            
            # Filter to channels in the specified profile(s) (single bulk query)
            profile_channel_ids = set(ChannelProfileMembership.objects.filter(
                channel_profile_id__in=profile_ids,
                enabled=True
            ).values_list('channel_id', flat=True))
            channels_in_profile = [ch for ch in all_channels if ch['id'] in profile_channel_ids]
            
            logger.info(f"[Stream-Mapparr] Found {len(channels_in_profile)} channels in profile(s): {', '.join(profile_names)}")
            
            # Filter by channel groups if specified
            if selected_groups_str:
                selected_groups = [g.strip() for g in selected_groups_str.split(',') if g.strip()]
                valid_group_ids = [group_name_to_id[name] for name in selected_groups if name in group_name_to_id]
                
                if not valid_group_ids:
                    return {"status": "error", "message": f"None of the specified channel groups were found: {selected_groups_str}"}
                
                # Filter channels by group. Sort must read the mode from the LIVE
                # settings dict for the same reason it resolves prioritize_quality
                # itself (bug-139): it never calls load_process_channels_action, so
                # anything primed there never reaches it, and a scheduled Sort would
                # reorder streams on the very group Match and Assign was told to skip.
                group_mode = self._resolve_group_filter_mode(settings)
                channels_in_profile = self._filter_by_group_ids(
                    channels_in_profile, valid_group_ids, group_mode, 'channel_group_id')
                scope_word = "excluding" if group_mode == "exclude" else "in"
                logger.info(f"[Stream-Mapparr] Filtered to {len(channels_in_profile)} channels "
                            f"{scope_word} groups: {', '.join(selected_groups)}")
            
            # bug-068: zone-aware ordering so Sort keeps West feeds on West channels
            # instead of reverting to pure quality (which would undo Match & Assign).
            _ig_q, _ig_r, _ig_g, _ig_m = self._resolve_ignore_flags(settings)
            _ig_tags_str = settings.get('ignore_tags', '').strip()
            _ig_tags = self._parse_tags(_ig_tags_str) if _ig_tags_str else []
            zone_routed = self._zone_routed_map(channels_in_profile, _ig_tags, _ig_q, _ig_r, _ig_g, _ig_m)

            # Build M3U priority map if M3U sources are specified
            selected_m3us_str = (settings.get('selected_m3us') or '').strip()
            # Sort never drops a stream: a source the list does not cover ranks
            # last (M3U_UNLISTED_PRIORITY), or at the wildcard's position.
            m3u_priorities = self._resolve_m3u_priorities('', {})
            if selected_m3us_str:
                # Fetch M3U sources via ORM
                try:
                    all_m3us = self._get_all_m3u_accounts(logger)
                    m3u_name_to_id = {m['name']: m['id'] for m in all_m3us if 'name' in m and 'id' in m}
                    m3u_priorities = self._resolve_m3u_priorities(selected_m3us_str, m3u_name_to_id)
                    if m3u_priorities["names"]:
                        logger.info(f"[Stream-Mapparr] M3U priority order: {self._m3u_order_for_log(m3u_priorities['names'], m3u_name_to_id)}")
                except Exception as e:
                    logger.warning(f"[Stream-Mapparr] Could not fetch M3U sources for prioritization: {_exc_label(e)}")
            
            # Get channels with multiple streams using Django ORM
            channels_with_multiple_streams = []
            for channel in channels_in_profile:
                channel_id = channel['id']
                # Query ChannelStream relationships to get stream count
                stream_ids = list(ChannelStream.objects.filter(channel_id=channel_id).order_by('order').values_list('stream_id', flat=True))
                
                if len(stream_ids) > 1:
                    # Fetch stream details including stats and M3U account
                    streams = []
                    for stream_id in stream_ids:
                        try:
                            stream = Stream.objects.get(id=stream_id)
                            
                            # Get M3U priority for this stream
                            m3u_account_id = stream.m3u_account_id
                            m3u_priority = self._m3u_priority_for(m3u_account_id, m3u_priorities)

                            # bug-158 review I2: without this, _stream_country_code
                            # here sees only the raw name (no group signal), which
                            # can disagree with Match & Assign's verdict for the
                            # SAME stream and reorder it differently on the next
                            # scheduled sort.
                            # bug-161 residual 1: only pay for the lazy channel_group
                            # FK lookup when the setting is actually on -- this is a
                            # SECOND per-stream query (Sort already does one to load
                            # the Stream itself) inside a non-yielding greenlet
                            # (bug-117 family), and with the setting off nothing ever
                            # reads channel_group__name, so fetching it was pure waste
                            # that also violated "setting off -> byte-for-byte
                            # unaffected" on the cost axis.
                            channel_group_name = None
                            if restrict_matching_to_country and getattr(stream, 'channel_group_id', None):
                                try:
                                    channel_group_name = stream.channel_group.name
                                except Exception:
                                    channel_group_name = None

                            streams.append({
                                'id': stream.id,
                                'name': stream.name,
                                'stats': stream.stream_stats or {},
                                '_m3u_priority': m3u_priority,
                                'channel_group__name': channel_group_name,
                                'is_custom': bool(getattr(stream, 'is_custom', False)),
                            })
                        except Stream.DoesNotExist:
                            logger.warning(f"[Stream-Mapparr] Stream {stream_id} no longer exists, skipping")
                    
                    if len(streams) > 1:
                        channel['streams'] = streams
                        # Issue 75: the rows as read, so the write can check
                        # nothing changed the channel in between.
                        channel['_db_stream_ids'] = stream_ids
                        channels_with_multiple_streams.append(channel)
            
            if not channels_with_multiple_streams:
                message = "No channels found with multiple streams to sort."
                logger.info(f"[Stream-Mapparr] {message}")
                return {"status": "success", "message": message}
            
            # Sort streams for each channel
            sorted_count = 0
            changes = []
            already_sorted_count = 0
            changed_meanwhile = 0
            rank_facts = self._rank_facts(
                [s for c in channels_with_multiple_streams for s in c['streams']], settings, logger)

            for channel in channels_with_multiple_streams:
                self._cooperative_yield()
                channel_id = channel['id']
                channel_name = channel['name']
                streams = channel.get('streams', [])
                
                # Sort streams by quality, then zone-route (bug-068) so a West
                # channel keeps West feeds first instead of reverting to quality only.
                # bug-158 review I2 / bug-161 residual 3: _streams_for_channel applies
                # the same-country-first partition for EVERY channel (not just
                # zone-routed ones -- see its docstring), so Sort no longer reverts
                # the country-first ordering on a scheduled run, including for a lone
                # marked-zone channel with no opposite-zone sibling.
                # Issue 70: custom streams (a fallback such as Could Not
                # Dispatch) are not ranked; they stay after the provider streams.
                if keep_custom_streams:
                    provider_streams, custom_streams = self._split_custom_tail(streams)
                else:
                    provider_streams, custom_streams = streams, []
                sorted_streams = self._catchup_first(
                    self._sort_streams_by_quality(provider_streams), rank_facts)
                same_country_ids = self._same_country_ids_for(
                    channel, sorted_streams, channels_data, logger, restrict_matching_to_country,
                    ignore_tags=_ig_tags)
                sorted_streams = self._streams_for_channel(
                    sorted_streams, channel_id, zone_routed, same_country_ids)
                # After the country and zone steps, or a dead same-country
                # stream would stay ahead of a working one (issue 77).
                sorted_streams = self._dead_last(sorted_streams, rank_facts) + custom_streams

                # Check if order changed
                original_ids = [s['id'] for s in streams]
                sorted_ids = [s['id'] for s in sorted_streams]
                
                if original_ids != sorted_ids:
                    sorted_count += 1

                    # Log the reordering
                    stream_names = [s['name'] for s in sorted_streams]
                    logger.info(f"[Stream-Mapparr] Channel '{channel_name}': Reordered {len(sorted_streams)} streams")
                    logger.debug(f"[Stream-Mapparr]   Order: {' -> '.join(stream_names[:3])}")

                    # Per-stream throughput diagnostics (aligned with stream_names).
                    # Read directly from the in-memory cache that _sort_streams_by_quality
                    # primed; if throughput sorting is off we just emit blank columns.
                    cache_for_csv = getattr(self, '_throughput_cache', None) or {}
                    margin_for_csv = float(getattr(self, '_bitrate_safety_margin',
                                                   PluginConfig.DEFAULT_BITRATE_SAFETY_MARGIN))
                    tiers, mbps_list, edges, placeholders = [], [], [], []
                    for s in sorted_streams:
                        # issue 40: a stream demoted for carrying too little
                        # video reports as a placeholder here, so the export
                        # shows the reason next to the position.
                        label = self._stream_tier_label(s, cache_for_csv, margin_for_csv, rank_facts)
                        entry = cache_for_csv.get(str(s.get('id'))) or {}
                        tiers.append(label)
                        if label == PluginConfig.CONTENT_STARVED_LABEL:
                            placeholders.append(s.get('name'))
                        mbps_val = entry.get('throughput_mbps')
                        mbps_list.append(f"{float(mbps_val):.2f}" if mbps_val is not None else "")
                        edges.append(entry.get('edge_ip') or "")

                    changes.append({
                        'channel_id': channel_id,
                        'channel_name': channel_name,
                        'stream_count': len(sorted_streams),
                        'stream_names': stream_names,
                        'tiers': tiers,
                        'throughput_mbps': mbps_list,
                        'edge_ips': edges,
                        'placeholder_streams': placeholders,
                    })
                    
                    # Apply changes if not dry run
                    # Issue 75: reorder the existing rows in place; delete and
                    # bulk_create cleared the channel's catch-up flags.
                    if not dry_run and not self._apply_sorted_order(
                            channel_id, channel.get('_db_stream_ids', original_ids),
                            sorted_ids, logger):
                        changes.pop()
                        sorted_count -= 1
                        changed_meanwhile += 1
                else:
                    already_sorted_count += 1
            
            # Log summary with clarification
            logger.info(f"[Stream-Mapparr] Sorted streams for {sorted_count} channels ({already_sorted_count} already in correct order)")
            if changed_meanwhile:
                logger.warning(
                    f"[Stream-Mapparr] {changed_meanwhile} channel(s) changed while Sort ran and were not reordered")
            
            # Create CSV if dry run OR if export setting enabled
            create_csv = settings.get('enable_scheduled_csv_export', PluginConfig.DEFAULT_ENABLE_CSV_EXPORT)
            if isinstance(create_csv, str):
                create_csv = create_csv.lower() in ('true', 'yes', '1')
            
            csv_created = None
            if dry_run or create_csv:
                try:
                    timestamp = self._epg_local_now().strftime("%Y%m%d_%H%M%S")
                    filename = f"stream_mapparr_sorted_{timestamp}.csv" if not dry_run else f"stream_mapparr_preview_{timestamp}.csv"
                    filepath = os.path.join(PluginConfig.EXPORTS_DIR, filename)
                    os.makedirs(PluginConfig.EXPORTS_DIR, exist_ok=True)
                    
                    # Build processed_data dict for header generator
                    selected_groups = [g.strip() for g in selected_groups_str.split(',') if g.strip()] if selected_groups_str else []
                    processed_data_for_header = {
                        'profile_name': profile_name,
                        'selected_groups': selected_groups,
                        'selected_stream_groups': [],
                        'selected_m3us': [],
                        'ignore_tags': [],
                        'visible_channel_limit': 1,
                        'ignore_quality': True,
                        'ignore_regional': True,
                        'ignore_geographic': True,
                        'ignore_misc': True,
                        'filter_dead_streams': False
                    }
                    
                    with open(filepath, 'w', newline='', encoding='utf-8') as csvfile:
                        # Write comprehensive header using standard generator
                        header_comment = self._generate_csv_header_comment(
                            settings,
                            processed_data_for_header,
                            action_name="Sort Alternate Streams",
                            is_scheduled=is_scheduled,
                            trigger=trigger,
                            total_visible_channels=sorted_count,
                            total_matched_streams=0
                        )
                        csvfile.write(header_comment)
                        
                        fieldnames = ['channel_id', 'channel_name', 'stream_count',
                                      'stream_names', 'tiers', 'throughput_mbps', 'edge_ips']
                        writer = csv.DictWriter(csvfile, fieldnames=fieldnames)
                        writer.writeheader()

                        for change in changes:
                            writer.writerow({
                                'channel_id': change['channel_id'],
                                'channel_name': change['channel_name'],
                                'stream_count': change['stream_count'],
                                'stream_names': '; '.join(change['stream_names']),
                                'tiers': '; '.join(change.get('tiers') or []),
                                'throughput_mbps': '; '.join(change.get('throughput_mbps') or []),
                                'edge_ips': '; '.join(change.get('edge_ips') or []),
                            })
                    
                    logger.info(f"[Stream-Mapparr] 📄 CSV EXPORT CREATED: {filepath}")
                    csv_created = filepath
                    self._prune_exports_after_write(settings, filepath)
                except Exception as e:
                    logger.error(f"[Stream-Mapparr] Failed to create CSV export: {_exc_label(e)}")
            
            # Single-line message suitable for the Mantine notification.
            if dry_run:
                message = f"Dry run complete. Would sort {sorted_count} channel(s) with multiple streams."
            else:
                message = f"Sorted {sorted_count} channel(s) with multiple streams."
                self._trigger_frontend_refresh(settings, logger)
            if csv_created:
                message += f" Report: {os.path.basename(csv_created)}"

            logger.info(f"[Stream-Mapparr] {message}")
            details = {
                'dry_run': bool(dry_run),
                'channels_sorted': sorted_count,
                'csv': os.path.basename(csv_created) if csv_created else None,
            }
            self._send_progress_update('sort_streams', 'success', 100, message, context, details)

            return {"status": "success", "message": message}
            
        except Exception as e:
            self._log_exception(logger, "Error in sort_streams_action", e)
            return {"status": "error", "message": f"Error sorting streams: {_exc_label(e)}"}

    def manage_channel_visibility_action(self, settings, logger, context=None):
        """Disable all channels, then enable only channels with 1 or more streams."""
        if not os.path.exists(self.processed_data_file):
            return {"status": "error", "message": "No processed data found. Please run 'Load/Process Channels' first."}

        try:
            self._send_progress_update("manage_channel_visibility", 'running', 5, 'Initializing...', context)
            
            self._send_progress_update("manage_channel_visibility", 'running', 10, 'Loading channel data...', context)
            with open(self.processed_data_file, 'r') as f:
                processed_data = json.load(f)

            profile_id = processed_data.get('profile_id')
            channels = processed_data.get('channels', [])
            channels_data = self._load_channels_data(logger, settings)

            # Step 1: Get stream counts (single bulk query)
            self._send_progress_update("manage_channel_visibility", 'running', 20, 'Counting streams...', context)
            from django.db.models import Count
            channel_ids = [ch['id'] for ch in channels]
            stream_counts_qs = ChannelStream.objects.filter(
                channel_id__in=channel_ids
            ).values('channel_id').annotate(count=Count('id'))
            stream_count_map = {row['channel_id']: row['count'] for row in stream_counts_qs}
            channel_stream_counts = {}
            for channel in channels:
                ch_id = channel['id']
                channel_stream_counts[ch_id] = {'name': channel['name'], 'stream_count': stream_count_map.get(ch_id, 0)}

            # Step 2: Disable all channels using Django ORM
            self._send_progress_update("manage_channel_visibility", 'running', 40, f'Disabling all {len(channels)} channels...', context)
            logger.info(f"[Stream-Mapparr] Disabling all {len(channels)} channels using Django ORM...")

            channel_ids = [ch['id'] for ch in channels]
            ChannelProfileMembership.objects.filter(
                channel_profile_id=profile_id,
                channel_id__in=channel_ids
            ).update(enabled=False)
            
            logger.info(f"[Stream-Mapparr] Disabled {len(channel_ids)} channels in profile {profile_id}")

            # Step 3: Determine channels to enable
            self._send_progress_update("manage_channel_visibility", 'running', 60, 'Determining channels to enable...', context)
            channels_to_enable = []

            # Reuse grouping logic
            ignore_tags = processed_data.get('ignore_tags', [])
            ignore_quality = processed_data.get('ignore_quality', True)
            ignore_regional = processed_data.get('ignore_regional', True)
            ignore_geographic = processed_data.get('ignore_geographic', True)
            ignore_misc = processed_data.get('ignore_misc', True)
            # No filter_dead here on purpose: this action groups and enables channels
            # and never matches streams, so the setting has nothing to act on. It was
            # copied in with the grouping arguments above and never read.
            # bug-158 review I1: resolved from LIVE settings (never processed_data,
            # never cached on self -- same shape as bug-139/_resolve_prioritize_quality)
            # and threaded into the SAME _build_channel_groups helper Match & Assign
            # and Preview use. Without this, this action re-merged the country-split
            # groups those two actions create (e.g. "cnn@@US" + "cnn@@UK" back into
            # one "cnn"), and its "enable one channel per group" latch below then
            # enabled only one country's channel -- disabling the very channel this
            # branch was written to fix.
            restrict_matching_to_country = self._resolve_restrict_matching_to_country(settings)

            channel_groups = self._build_channel_groups(
                channels, channels_data, logger, ignore_tags, ignore_quality, ignore_regional,
                ignore_geographic, ignore_misc, restrict_matching_to_country)

            for group_key, group_channels in channel_groups.items():
                sorted_channels = self._sort_channels_by_priority(group_channels)
                enabled_in_group = False
                for ch in sorted_channels:
                    stream_count = channel_stream_counts[ch['id']]['stream_count']
                    is_attached = ch.get('attached_channel_id') is not None

                    if not is_attached and not enabled_in_group and stream_count >= 1:
                        channels_to_enable.append(ch['id'])
                        enabled_in_group = True

            # Step 4: Enable channels using Django ORM
            self._send_progress_update("manage_channel_visibility", 'running', 80, f'Enabling {len(channels_to_enable)} channels...', context)
            logger.info(f"[Stream-Mapparr] Enabling {len(channels_to_enable)} channels using Django ORM...")

            if channels_to_enable:
                ChannelProfileMembership.objects.filter(
                    channel_profile_id=profile_id,
                    channel_id__in=channels_to_enable
                ).update(enabled=True)
                
                logger.info(f"[Stream-Mapparr] Enabled {len(channels_to_enable)} channels in profile {profile_id}")

            self._trigger_frontend_refresh(settings, logger)
            
            success_msg = f"Visibility managed. Enabled {len(channels_to_enable)} of {len(channels)} channels."
            self._send_progress_update("manage_channel_visibility", 'success', 100, success_msg, context)
            return {"status": "success", "message": success_msg}

        except Exception as e:
            self._log_exception(logger, "Error managing visibility", e)
            return {"status": "error", "message": f"Error: {_exc_label(e)}"}

    def probe_throughput_action(self, settings, logger, context=None):
        """Measure sustained throughput for streams currently assigned to channels in
        the selected profile. Updates the throughput cache used by alternate-stream
        sorting.

        Constraints honored:
        - Probes are serialized per M3U account (avoids hitting per-account
          concurrent-connection limits) with a small delay between probes.
        - A global rate cap (`probe_rate_per_minute`) bounds how aggressively we run.
        - Only streams with stale or missing cache entries are re-probed.
        """
        try:
            self._prime_throughput_state(settings)

            try:
                duration_s = int(settings.get('probe_duration_seconds', PluginConfig.DEFAULT_PROBE_DURATION_SECONDS))
            except (TypeError, ValueError):
                duration_s = PluginConfig.DEFAULT_PROBE_DURATION_SECONDS
            try:
                ttl_minutes = int(settings.get('probe_cache_ttl_minutes', PluginConfig.DEFAULT_PROBE_CACHE_TTL_MINUTES))
            except (TypeError, ValueError):
                ttl_minutes = PluginConfig.DEFAULT_PROBE_CACHE_TTL_MINUTES
            try:
                rate_per_min = max(1, int(settings.get('probe_rate_per_minute', PluginConfig.DEFAULT_PROBE_RATE_PER_MINUTE)))
            except (TypeError, ValueError):
                rate_per_min = PluginConfig.DEFAULT_PROBE_RATE_PER_MINUTE

            profile_name = (settings.get('profile_name') or '').strip()
            if profile_name == "_none":
                profile_name = ""
            if not profile_name:
                return {"status": "error", "message": "No Channel Profile selected."}

            # Resolve channels enabled in the chosen profile, optionally narrowed to
            # the channel groups the user picked in settings (same field used by
            # match/sort actions). Without this, "Probe Throughput" would scan the
            # entire profile even when the user clearly scoped to one group.
            profile = ChannelProfile.objects.filter(name=profile_name).first()
            if profile is None:
                return {"status": "error", "message": f"Profile '{profile_name}' not found."}
            channel_ids = list(
                ChannelProfileMembership.objects.filter(channel_profile_id=profile.id, enabled=True)
                .values_list('channel_id', flat=True)
            )
            if not channel_ids:
                return {"status": "success", "message": "No enabled channels in profile."}

            selected_groups_str = (settings.get('selected_groups') or '').strip()
            if selected_groups_str:
                wanted = [g.strip() for g in selected_groups_str.split(',') if g.strip()]
                # This site narrows through a database query rather than a Python
                # list, so it cannot use _filter_by_group_ids. Exclude mode must
                # keep channels that have NO group at all, which .exclude() does
                # not do on its own: a NULL channel_group makes the comparison
                # NULL rather than false, so those rows are dropped. The explicit
                # isnull branch puts them back, matching _filter_by_group_ids.
                group_mode = self._resolve_group_filter_mode(settings)
                query = Channel.objects.filter(id__in=channel_ids)
                if group_mode == "exclude":
                    query = query.exclude(channel_group__name__in=wanted)
                    ungrouped = list(
                        Channel.objects.filter(id__in=channel_ids, channel_group__isnull=True)
                        .values_list('id', flat=True)
                    )
                else:
                    query = query.filter(channel_group__name__in=wanted)
                    ungrouped = []
                channel_ids = list(dict.fromkeys(list(query.values_list('id', flat=True)) + ungrouped))
                scope_word = "excluding" if group_mode == "exclude" else "scoped to"
                logger.info(f"[Stream-Mapparr] Throughput probe {scope_word} groups: "
                            f"{', '.join(wanted)} ({len(channel_ids)} channels)")
                if not channel_ids:
                    return {"status": "success", "message": "No enabled channels match selected groups."}

            # Pull every assigned stream once, with the fields we need.
            stream_ids = list(
                ChannelStream.objects.filter(channel_id__in=channel_ids)
                .values_list('stream_id', flat=True).distinct()
            )
            if not stream_ids:
                return {"status": "success", "message": "No streams assigned to enabled channels."}

            streams = list(Stream.objects.filter(id__in=stream_ids).values(
                'id', 'name', 'url', 'm3u_account_id', 'stream_stats'
            ))
            logger.info(f"[Stream-Mapparr] Throughput probe: {len(streams)} candidate streams")

            # Pre-filter to streams whose cache entry is stale/missing.
            cache = self._throughput_cache or {}
            to_probe = []
            for s in streams:
                key = str(s['id'])
                entry = cache.get(key)
                if not self._is_probe_fresh(entry, ttl_minutes):
                    to_probe.append(s)
            logger.info(f"[Stream-Mapparr] {len(to_probe)} need probing (TTL {ttl_minutes}m)")

            if not to_probe:
                return {"status": "success", "message": "All cached probes are still fresh."}

            # Group by m3u_account_id to serialize per-account.
            from collections import defaultdict, deque
            queues = defaultdict(deque)
            for s in to_probe:
                queues[s.get('m3u_account_id') or 0].append(s)

            # Cache UA per account for the duration of this run.
            ua_by_account = {
                acct_id: self._get_m3u_user_agent(acct_id) for acct_id in queues.keys()
            }

            # Track when each account is next eligible for a probe.
            now = time.time()
            next_eligible = {acct_id: now for acct_id in queues.keys()}
            account_delay = float(PluginConfig.DEFAULT_PROBE_PER_ACCOUNT_DELAY)

            # Global rate cap: if rate is N/min, min wall-time per probe is 60/N seconds.
            min_global_gap = 60.0 / float(rate_per_min)
            last_probe_started = 0.0

            probed_ok = 0
            probed_fail = 0
            total_eligible = sum(len(q) for q in queues.values())
            tracker = ProgressTracker(total_eligible, "probe_throughput", logger,
                                      context=context, send_progress_callback=self._send_progress_update,
                                      plugin=self)

            while any(queues.values()):
                # Pick the account whose queue is non-empty and next_eligible is soonest.
                candidates = [(acct_id, next_eligible[acct_id])
                              for acct_id, q in queues.items() if q]
                if not candidates:
                    break
                candidates.sort(key=lambda x: x[1])
                acct_id, ready_at = candidates[0]

                # Wait for whichever gate is later: per-account delay, or global rate cap.
                wait_until = max(ready_at, last_probe_started + min_global_gap)
                sleep_for = wait_until - time.time()
                if sleep_for > 0:
                    time.sleep(sleep_for)

                stream = queues[acct_id].popleft()
                url = (stream.get('url') or '').strip()
                if not url:
                    probed_fail += 1
                    tracker.update(1)
                    next_eligible[acct_id] = time.time() + account_delay
                    continue

                last_probe_started = time.time()
                logger.debug(f"[Stream-Mapparr] Probing stream {stream['id']} (account={acct_id})")
                mbps, edge = self._probe_stream_throughput(
                    url, duration_s, ua_by_account.get(acct_id), logger,
                    stream_id=stream['id']
                )
                next_eligible[acct_id] = time.time() + account_delay

                stats = stream.get('stream_stats') or {}
                nominal = self._estimate_nominal_bitrate(
                    *self._stats_dimensions(stats), stats.get('source_fps', 0)
                )
                entry = {
                    'throughput_mbps': mbps,
                    # Django's timezone.now() returns aware-UTC; timezone.utc was removed in Django 5.
                    'throughput_measured_at': timezone.now().isoformat(),
                    'edge_ip': edge,
                    'nominal_bitrate_mbps': nominal,
                    'probe_duration_s': duration_s,
                }
                cache[str(stream['id'])] = entry
                if mbps is None:
                    probed_fail += 1
                else:
                    probed_ok += 1
                    logger.info(
                        f"[Stream-Mapparr] {stream.get('name', stream['id'])}: "
                        f"{mbps:.2f} Mbps (nominal ~{nominal:.2f})"
                    )
                tracker.update(1)

                # Persist incrementally so partial work survives an interrupt.
                self._throughput_cache = cache
                self._save_throughput_cache()

            self._throughput_cache = cache
            self._save_throughput_cache()
            tracker.force_update()

            return {
                "status": "success",
                "message": f"Probed {probed_ok} stream(s), {probed_fail} failed. "
                           f"Cache TTL {ttl_minutes}m.",
            }
        except Exception as e:
            self._log_exception(logger, "Throughput probe failed", e)
            return {"status": "error", "message": f"Error: {_exc_label(e)}"}

    def clear_csv_exports_action(self, settings, logger):
        """Delete all CSV export files created by this plugin"""
        try:
            export_dir = PluginConfig.EXPORTS_DIR
            if not os.path.exists(export_dir):
                return {"status": "success", "message": "No export directory found."}

            deleted_count = 0
            for filename in os.listdir(export_dir):
                if filename.startswith("stream_mapparr_") and filename.endswith(".csv"):
                    try:
                        os.remove(os.path.join(export_dir, filename))
                        deleted_count += 1
                    except Exception: pass

            return {"status": "success", "message": f"Deleted {deleted_count} CSV files."}
        except Exception as e:
            return {"status": "error", "message": f"Error clearing CSV exports: {_exc_label(e)}"}

    def clear_operation_lock_action(self, settings, logger):
        """Manually clear the operation lock file"""
        try:
            present = [path for path in self._state_paths("OPERATION_LOCK_FILE") if os.path.exists(path)]
            if not present:
                return {"status": "success", "message": "No operation lock found."}

            # Read lock info before deleting
            try:
                with open(present[0], 'r') as f:
                    lock_data = json.load(f)
                action_name = lock_data.get('action', 'unknown')
                lock_time_str = lock_data.get('start_time')
                if lock_time_str:
                    lock_time = datetime.fromisoformat(lock_time_str)
                    age_minutes = (datetime.now() - lock_time).total_seconds() / 60
                    lock_info = f"{action_name} (started {age_minutes:.1f} minutes ago)"
                else:
                    lock_info = action_name
            except:
                lock_info = "unknown operation"
            
            # Delete the lock file (both, while the rollout keeps the old /data one)
            for path in present:
                os.remove(path)
            logger.info(f"[Stream-Mapparr] Operation lock cleared manually: {lock_info}")
            
            return {
                "status": "success",
                "message": f"✅ Operation lock cleared.\n\nRemoved lock for: {lock_info}\n\nYou can now run operations normally."
            }
        except Exception as e:
            logger.error(f"[Stream-Mapparr] Error clearing operation lock: {_exc_label(e)}")
            return {"status": "error", "message": f"Error clearing lock: {_exc_label(e)}"}
