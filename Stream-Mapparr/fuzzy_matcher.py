"""
Fuzzy Matcher Module for Dispatcharr Plugins
Handles fuzzy matching, normalization, and channel database loading.
Reusable across multiple plugins (Stream-Mapparr, Channel Mapparr, etc.)
"""

import os
import re
import time
import json
import logging
import unicodedata
from glob import glob

# The pure matching primitives (normalize_name, calculate_similarity,
# process_string_for_matching, the callsign ladder, the regex tables, ...) live in the
# vendored shared core. This plugin subclasses it (class FuzzyMatcher below) and keeps
# only its plugin-specific layer. See MATCHER-STANDARDIZATION-PLAN.md.
try:  # plugin package context (production)
    from .matching_core import (
        FuzzyMatcherCore,
        _is_decorative_char,  # noqa: F401  re-exported for the decoration unit tests
        _normalize_emoji,  # noqa: F401
        _strip_stylized_tokens,  # noqa: F401
    )
except ImportError:  # standalone load (tests / direct import)
    from matching_core import (
        FuzzyMatcherCore,
        _is_decorative_char,  # noqa: F401
        _normalize_emoji,  # noqa: F401
        _strip_stylized_tokens,  # noqa: F401
    )

# Version: YY.DDD.HHMM (Julian date format: Year.DayOfYear.Time)
__version__ = "26.165.0009"

# Setup logging
LOGGER = logging.getLogger("plugins.fuzzy_matcher")


# Canonical feed-zone detection (East/West) for zone-aware stream routing.
# Matches parenthesized (W)/(E)/(WEST)/(EAST) or the bare words WEST/EAST. Bare
# single letters W/E are intentionally NOT matched (e.g. the UK channel "W",
# "E! Entertainment") and "EAST"/"WEST" embedded in a larger word ("EastEnders")
# is excluded by the word boundaries.
#
# A BARE marker must also STAND ALONE: parenthesized, the last meaningful word,
# or followed only by a quality/format tag. A marker followed by another WORD is
# part of a place name, not a feed zone. Measured on a live installation
# 2026-08-02: of 191 assignments an opposite-zone exclusion would have removed,
# 24 were place names -- "West Palm Beach", "WEST HASTINGS, NE", "WEST HARTFORD,
# CT" -- and two channels would have been left with no streams at all. This cost
# nothing while zone detection only REORDERED a channel's streams; it deletes a
# working assignment once opposite-zone streams are dropped.
_ZONE_TRAILING_TAGS = (
    r'(?:HD|SD|FHD|UHD|4K|8K|HEVC|H\.?265|H\.?264|RAW|FPS|'
    r'\d+P?|\([A-Z]{1,4}\))'
)
# Decorations providers append after a real marker: superscripts, symbols, and
# any non-letter run. These must not hide the fact that the marker was last.
_ZONE_TAIL = r'(?:\W|[^\x00-\x7F])*'
_ZONE_STANDALONE = (
    r'(?:' + _ZONE_TAIL + r'$'                                    # last word
    r'|\s+' + _ZONE_TRAILING_TAGS + r'(?:\s+' + _ZONE_TRAILING_TAGS + r')*'
    + _ZONE_TAIL + r'$)'                                          # then only tags
)
_ZONE_WEST_RE = re.compile(
    r'\(\s*W(?:EST)?\s*\)|\bWEST\b' + _ZONE_STANDALONE, re.IGNORECASE)
_ZONE_EAST_RE = re.compile(
    r'\(\s*E(?:AST)?\s*\)|\bEAST\b' + _ZONE_STANDALONE, re.IGNORECASE)
# Pacific folds into WEST: a US premium channel's "West" feed IS its Pacific-time feed
# (bug-126 follow-up). Bare PACIFIC + parenthesized (Pacific)/(PT) only — a bare '(P)'
# is too ambiguous (premium/etc.) to read as a zone.
_ZONE_PACIFIC_RE = re.compile(
    r'\(\s*PACIFIC\s*\)|\(\s*PT\s*\)|\bPACIFIC\b' + _ZONE_STANDALONE, re.IGNORECASE)


# East and West only mean a TIME ZONE in a country that has more than one. The
# UK has a single one, so "BBC ONE WEST" is one of the BBC's English regions,
# sitting in a set with East, South East, North West, West Midlands and the rest.
# Dropping it from a channel as though it were a time-shifted feed would be
# wrong, and arbitrary: measured on a live installation, the plain "BBC One"
# channel had been given both BBC ONE EAST and BBC ONE WEST, and a country-blind
# rule deletes one and keeps the other for no reason.
#
# Listed by exclusion rather than inclusion: a country marker this set does not
# recognise still gets zone detection, so an unprefixed name (most of a US
# lineup) behaves exactly as before.
_SINGLE_TIMEZONE_COUNTRIES = frozenset({
    "UK", "IE", "DE", "FR", "NL", "BE", "ES", "IT", "PT", "AT", "CH",
    "SE", "NO", "DK", "FI", "PL", "CZ", "GR", "TR", "IN", "ZA",
})


def _country_has_one_timezone(name):
    """True when the name carries a country marker for a single-time-zone
    country, so East and West on it are regions rather than feeds.

    Never raises: country detection is optional here and a failure must fall
    through to the ordinary zone rules rather than break matching.
    """
    try:
        from . import country as _country_mod
    except ImportError:
        try:
            import country as _country_mod
        except Exception:
            return False
    except Exception:
        return False
    try:
        code = _country_mod.country_from_name(name)
    except Exception:
        return False
    return code in _SINGLE_TIMEZONE_COUNTRIES



# A channel DESIGNATOR is the short token that tells numbered siblings apart:
# the 1 in "Fox Sports 1", and equally the F1 in "Sky Sports F1". The shared core
# splits a letter from a following digit unconditionally, which turns F1 into
# "F 1" and so manufactures a bare "1" that is indistinguishable from the sibling
# it must be told apart from. Reported as issue #50 with a reproduction:
# "Sky Sports F1 UHD" and "Sky Sports UHD 1" scored 0.857, over the 0.85 default.
#
# Two letters are allowed before the digits so TF1 survives as well as F1, and no
# more, because rejoining longer stems would glue "ITV 4" into "ITV4" and change
# far more names than this is about.
_REJOIN_DESIGNATOR_RE = re.compile(
    r"(?<![A-Za-z0-9])([A-Za-z]{1,2}) ([0-9]{1,2})(?![A-Za-z0-9])")
# Which designators the RAW name actually had glued together. Only a split the
# core made is undone; nothing the source wrote apart is ever joined. Measured
# without this restriction: "High Street TV 1" became "High Street TV1",
# "That's 60s" became "That's60 s" and "at 49ers" became "at49 ers", and the
# guard changed its decision on thousands of candidate streams instead of the
# handful this is about.
_SOURCE_DESIGNATOR_RE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]{1,2}[0-9]{1,2}")
_DESIGNATOR_RE = re.compile(r"^(?:[0-9]{1,2}|[a-z]{1,3}[0-9]{1,2})$")


def is_designator_token(token):
    """True when a token is the part of a name that distinguishes siblings.

    Digits alone (1, 12) or a short stem with digits (f1, e4, m6, tf1). A word
    such as "sports" or "hd" is not one, and neither is a bare letter.
    """
    return bool(_DESIGNATOR_RE.match((token or "").strip().lower()))

# Names between yields in precompute_normalizations. Dispatcharr runs plugins
# under gevent with early monkey-patching, where time.sleep(0) is gevent.sleep(0)
# and hands the worker back; on this installation 7,261 stream names held it for 0.5 s with no yield
# (measured 2026-10-17). Elsewhere time.sleep(0) does nothing.
PRECOMPUTE_YIELD_EVERY = 500


class FuzzyMatcher(FuzzyMatcherCore):
    """Stream-Mapparr matcher: the shared pure core (FuzzyMatcherCore) plus this
    plugin's layer — channel/broadcast DB loading, zone expansion, and the matching
    entry points (find_best_match / alias_lookup / fuzzy_match / OTA)."""
    
    def normalize_name(self, name, *args, **kwargs):
        """The shared core normalization, with channel designators kept whole.

        The core splits a letter from a following digit unconditionally, so F1,
        E4 and M6 become "F 1", "E 4", "M 6". That destroys the token that tells
        a channel apart from its numbered siblings, and worse, it manufactures a
        bare digit that then LOOKS like the sibling to the guard in
        find_best_match, which is what let "Sky Sports F1 UHD" link to
        "Sky Sports UHD 1" (issue #50).

        Repairing the output rather than reimplementing the core keeps the
        divergence to one line and leaves the vendored matching_core.py
        byte-identical to the shared source, so this stays a change to ONE plugin
        rather than to the four that share that file.

        Rejoining alone does NOT fix the reported match: it raises that pair from
        0.857 to 0.923, because the similarity is character-level and closing the
        gap makes the strings more alike. It is the guard, reading the restored
        designator, that refuses them.
        """
        out = super().normalize_name(name, *args, **kwargs)
        if not out:
            return out
        glued = {m.group(0).lower()
                 for m in _SOURCE_DESIGNATOR_RE.finditer(name or "")}
        if not glued:
            return out

        def _repair(match):
            joined = match.group(1) + match.group(2)
            return joined if joined.lower() in glued else match.group(0)

        return _REJOIN_DESIGNATOR_RE.sub(_repair, out)

    def __init__(self, plugin_dir=None, match_threshold=85, logger=None):
        """
        Initialize the fuzzy matcher.

        Args:
            plugin_dir: Directory where the plugin and channel JSON files are located (optional)
            match_threshold: Minimum similarity score (0-100) for a match to be accepted
            logger: Logger instance (optional)
        """
        super().__init__(match_threshold=match_threshold, logger=logger)
        self.plugin_dir = plugin_dir or os.path.dirname(__file__)

        # Channel data storage
        self.broadcast_channels = []  # Channels with callsigns
        self.premium_channels = []  # Channel names only (for fuzzy matching)
        self.premium_channels_full = []  # Full channel objects with category
        self.channel_lookup = {}  # Callsign -> channel data mapping
        self.country_codes = None  # Track which country databases are currently loaded

        # Normalization cache for performance (avoids redundant normalize_name calls)
        self._norm_cache = {}          # raw_name -> normalized_lower
        self._norm_nospace_cache = {}   # raw_name -> normalized with spaces/&/- removed
        self._processed_cache = {}     # raw_name -> process_string_for_matching result
        self._cached_ignore_tags = None  # user_ignored_tags used during precompute
        self._cached_flags = {}        # ignore_quality/regional/geographic/misc used during precompute

        # Load all channel databases if plugin_dir is provided
        if self.plugin_dir:
            self._load_channel_databases()
    
    def _expand_zones(self, channel):
        """Expand a channel dict with a "zones" array into one dict per zone.

        A channel declaring `"zones": ["East", "West"]` yields one entry per
        zone with the zone suffix appended to `channel_name`. The base is NOT
        emitted — under `strip_all` tag handling the variants collapse to the
        same normalized key (so a zoneless stream still matches via fuzzy
        similarity), and under `keep_regional` the variants stay distinct.
        Emitting the base too would cause 3-way slot contention.

        Channels without a `zones` field yield themselves unchanged.
        """
        zones = channel.get('zones')
        if zones is None:
            yield channel
            return
        if not isinstance(zones, list):
            self.logger.warning(
                f"Malformed 'zones' field (expected list) on channel "
                f"{channel.get('channel_name')!r}: {zones!r} — treating as unzoned"
            )
            yield {k: v for k, v in channel.items() if k != 'zones'}
            return
        base = {k: v for k, v in channel.items() if k != 'zones'}
        base_name = base.get('channel_name', '').strip()
        if not zones:
            yield base
            return
        seen = set()
        for zone in zones:
            zone = str(zone).strip()
            if not zone or zone.lower() in seen:
                continue
            seen.add(zone.lower())
            variant = dict(base)
            variant['channel_name'] = f"{base_name} {zone}" if base_name else zone
            yield variant

    def _load_channel_databases(self):
        """Load all *_channels.json files from the plugin directory."""
        pattern = os.path.join(self.plugin_dir, "*_channels.json")
        channel_files = glob(pattern)
        
        if not channel_files:
            self.logger.warning(f"No *_channels.json files found in {self.plugin_dir}")
            return False
        
        self.logger.info(f"Found {len(channel_files)} channel database file(s): {[os.path.basename(f) for f in channel_files]}")
        
        total_broadcast = 0
        total_premium = 0
        
        for channel_file in channel_files:
            try:
                with open(channel_file, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                    # Extract the channels array from the JSON structure
                    channels_list = data.get('channels', []) if isinstance(data, dict) else data

                file_broadcast = 0
                file_premium = 0

                for raw_channel in channels_list:
                    channel_type = raw_channel.get('type', '').lower()

                    if 'broadcast' in channel_type or channel_type == 'broadcast (ota)':
                        # Broadcast channel with callsign (zones not applied to OTA)
                        self.broadcast_channels.append(raw_channel)
                        file_broadcast += 1

                        callsign = raw_channel.get('callsign', '').strip()
                        if callsign:
                            self.channel_lookup[callsign] = raw_channel
                            base_callsign = re.sub(r'-(?:TV|CD|LP|DT|LD)$', '', callsign)
                            if base_callsign != callsign:
                                self.channel_lookup[base_callsign] = raw_channel
                    else:
                        # Premium/cable/national channel — expand zones into variants
                        for channel in self._expand_zones(raw_channel):
                            channel_name = channel.get('channel_name', '').strip()
                            if channel_name:
                                self.premium_channels.append(channel_name)
                                self.premium_channels_full.append(channel)
                                file_premium += 1
                
                total_broadcast += file_broadcast
                total_premium += file_premium
                
                self.logger.info(f"Loaded from {os.path.basename(channel_file)}: {file_broadcast} broadcast, {file_premium} premium channels")
                
            except Exception as e:
                self.logger.error(f"Error loading {channel_file}: {type(e).__name__}")
        
        self.logger.info(f"Total channels loaded: {total_broadcast} broadcast, {total_premium} premium")
        self._load_broadcast_stations()
        # Feed the real, DB-known callsigns to the core's confidence ladder so a
        # denylisted-but-real station (KING/WAVE/WOOD/WHO) is rescued and still
        # extracts, while junk K/W words (WITH/WIND/...) stay denied.
        self.set_known_callsigns({k.upper() for k in self.channel_lookup})
        return True

    def _load_broadcast_stations(self):
        """Load the FCC station table (networks.json) into the OTA lookup.

        The per-country *_channels.json databases ship only premium
        (National/Regional) entries — no ``broadcast`` type, no ``callsign``
        field — so OTA/callsign matching relies on this US station table:
        callsign -> {network_affiliation, community_served_city,
        community_served_state, ...}. Each station is appended to
        ``broadcast_channels`` and indexed in ``channel_lookup`` by both its
        full callsign (``WEWS-TV``) and base callsign (``WEWS``) so a stream
        citing either form resolves. A missing file is non-fatal. Ported from
        Channel-Maparr to revive OTA matching after the US database lost its
        broadcast entries. bug-063.

        Returns the number of stations loaded.
        """
        stations_path = os.path.join(self.plugin_dir, "networks.json")
        if not os.path.exists(stations_path):
            self.logger.info("No networks.json present — OTA station table not loaded")
            return 0

        try:
            with open(stations_path, 'r', encoding='utf-8') as f:
                stations = json.load(f)
        except Exception as e:
            self.logger.error(f"Error loading networks.json: {type(e).__name__}")
            return 0

        loaded = 0
        for station in stations:
            callsign = (station.get('callsign') or '').strip().upper()
            if not callsign:
                continue
            self.broadcast_channels.append(station)
            # setdefault: keep the first (primary) station for a given key so a
            # later subchannel entry can't clobber the main affiliate.
            self.channel_lookup.setdefault(callsign, station)
            base_callsign = re.sub(r'-(?:TV|CD|LP|DT|LD)$', '', callsign)
            if base_callsign != callsign:
                self.channel_lookup.setdefault(base_callsign, station)
            loaded += 1

        self.logger.info(f"Loaded {loaded} OTA broadcast stations from networks.json")
        return loaded

    def reload_databases(self, country_codes=None):
        """
        Reload channel databases with specific country codes.

        Args:
            country_codes: List of country codes to load (e.g., ['US', 'UK', 'CA'])
                          If None, loads all available databases.

        Returns:
            bool: True if databases were loaded successfully, False otherwise
        """
        # Clear existing channel data
        self.broadcast_channels = []
        self.premium_channels = []
        self.premium_channels_full = []
        self.channel_lookup = {}

        # Update country_codes tracking
        self.country_codes = country_codes

        # Determine which files to load
        if country_codes:
            # Load only specified country databases
            channel_files = []
            for code in country_codes:
                file_path = os.path.join(self.plugin_dir, f"{code}_channels.json")
                if os.path.exists(file_path):
                    channel_files.append(file_path)
                else:
                    self.logger.warning(f"Channel database not found: {code}_channels.json")
        else:
            # Load all available databases
            pattern = os.path.join(self.plugin_dir, "*_channels.json")
            channel_files = glob(pattern)

        if not channel_files:
            self.logger.warning(f"No channel database files found to load")
            return False

        self.logger.info(f"Loading {len(channel_files)} channel database file(s): {[os.path.basename(f) for f in channel_files]}")

        total_broadcast = 0
        total_premium = 0

        for channel_file in channel_files:
            try:
                with open(channel_file, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                    # Extract the channels array from the JSON structure
                    channels_list = data.get('channels', []) if isinstance(data, dict) else data

                file_broadcast = 0
                file_premium = 0

                for raw_channel in channels_list:
                    channel_type = raw_channel.get('type', '').lower()

                    if 'broadcast' in channel_type or channel_type == 'broadcast (ota)':
                        # Broadcast channel with callsign (zones not applied to OTA)
                        self.broadcast_channels.append(raw_channel)
                        file_broadcast += 1

                        callsign = raw_channel.get('callsign', '').strip()
                        if callsign:
                            self.channel_lookup[callsign] = raw_channel
                            base_callsign = re.sub(r'-(?:TV|CD|LP|DT|LD)$', '', callsign)
                            if base_callsign != callsign:
                                self.channel_lookup[base_callsign] = raw_channel
                    else:
                        # Premium/cable/national channel — expand zones into variants
                        for channel in self._expand_zones(raw_channel):
                            channel_name = channel.get('channel_name', '').strip()
                            if channel_name:
                                self.premium_channels.append(channel_name)
                                self.premium_channels_full.append(channel)
                                file_premium += 1

                total_broadcast += file_broadcast
                total_premium += file_premium

                self.logger.info(f"Loaded from {os.path.basename(channel_file)}: {file_broadcast} broadcast, {file_premium} premium channels")

            except Exception as e:
                self.logger.error(f"Error loading {channel_file}: {type(e).__name__}")

        self.logger.info(f"Total channels loaded: {total_broadcast} broadcast, {total_premium} premium")
        self._load_broadcast_stations()
        # Feed the real, DB-known callsigns to the core's confidence ladder so a
        # denylisted-but-real station (KING/WAVE/WOOD/WHO) is rescued and still
        # extracts, while junk K/W words (WITH/WIND/...) stay denied.
        self.set_known_callsigns({k.upper() for k in self.channel_lookup})
        return True

    
    
    def precompute_normalizations(self, names, user_ignored_tags=None,
                                   ignore_quality=True, ignore_regional=True,
                                   ignore_geographic=True, ignore_misc=True):
        """
        Pre-normalize a list of names and cache the results.
        Call this once before matching loops to avoid redundant normalization
        when matching many channels against the same stream list.
        Flags must match the flags passed to fuzzy_match() for correct results.
        """
        self._norm_cache.clear()
        self._norm_nospace_cache.clear()
        self._processed_cache.clear()
        self._cached_ignore_tags = user_ignored_tags
        self._cached_flags = {
            'ignore_quality': ignore_quality,
            'ignore_regional': ignore_regional,
            'ignore_geographic': ignore_geographic,
            'ignore_misc': ignore_misc,
        }

        for index, name in enumerate(names):
            if index and index % PRECOMPUTE_YIELD_EVERY == 0:
                time.sleep(0)
            norm = self.normalize_name(name, user_ignored_tags,
                                       ignore_quality=ignore_quality,
                                       ignore_regional=ignore_regional,
                                       ignore_geographic=ignore_geographic,
                                       ignore_misc=ignore_misc)
            if norm and len(norm) >= 2:
                norm_lower = norm.lower()
                self._norm_cache[name] = norm_lower
                self._norm_nospace_cache[name] = re.sub(r'[\s&\-]+', '', norm_lower)
                self._processed_cache[name] = self.process_string_for_matching(norm)

        self.logger.info(f"Pre-normalized {len(self._norm_cache)} stream names (from {len(names)} total)")

    def _get_cached_norm(self, name, user_ignored_tags=None):
        """Get cached normalization or compute on the fly using stored flags."""
        if name in self._norm_cache:
            return self._norm_cache[name], self._norm_nospace_cache[name]
        tags = user_ignored_tags if user_ignored_tags is not None else self._cached_ignore_tags
        norm = self.normalize_name(name, tags, **self._cached_flags)
        if not norm or len(norm) < 2:
            return None, None
        norm_lower = norm.lower()
        return norm_lower, re.sub(r'[\s&\-]+', '', norm_lower)

    def _get_cached_processed(self, name, user_ignored_tags=None):
        """Get cached processed string or compute on the fly using stored flags."""
        if name in self._processed_cache:
            return self._processed_cache[name]
        tags = user_ignored_tags if user_ignored_tags is not None else self._cached_ignore_tags
        norm = self.normalize_name(name, tags, **self._cached_flags)
        if not norm or len(norm) < 2:
            return None
        return self.process_string_for_matching(norm)

    @staticmethod
    def extract_zone(name):
        """Canonical feed zone for zone-aware routing: 'WEST', 'EAST', or 'DEFAULT'.

        Recognizes parenthesized (W)/(E)/(WEST)/(EAST) and the bare words
        WEST/EAST. A Pacific marker (bare PACIFIC or (Pacific)/(PT)) folds into
        WEST — the West feed of a US premium channel is its Pacific-time feed.
        Bare single letters W/E (outside parentheses) are NOT zones — too many
        false positives ("W", "E! Entertainment"). 'DEFAULT' means unmarked
        (conventionally the East/primary feed in US lineups).
        """
        n = name or ''
        if _country_has_one_timezone(n):
            return 'DEFAULT'
        if _ZONE_WEST_RE.search(n) or _ZONE_PACIFIC_RE.search(n):
            return 'WEST'
        if _ZONE_EAST_RE.search(n):
            return 'EAST'
        return 'DEFAULT'

    
    def extract_tags(self, name, user_ignored_tags=None):
        """
        Extract regional indicators, extra tags, and quality tags to preserve them.
        
        Returns:
            Tuple of (regional, extra_tags, quality_tags)
        """
        if user_ignored_tags is None:
            user_ignored_tags = []
        
        regional = None
        extra_tags = []
        quality_tags = []
        
        # Extract regional indicator
        regional_pattern_paren = r'\((East|West|Pacific|Central|Mountain|Atlantic)\)'
        regional_match = re.search(regional_pattern_paren, name, re.IGNORECASE)
        if regional_match:
            regional = regional_match.group(1).capitalize()
        else:
            regional_pattern_word = r'\b(East|West|Pacific|Central|Mountain|Atlantic)\b(?!.*\b(East|West|Pacific|Central|Mountain|Atlantic)\b)'
            regional_match = re.search(regional_pattern_word, name, re.IGNORECASE)
            if regional_match:
                regional = regional_match.group(1).capitalize()
        
        # Extract ALL tags in parentheses
        paren_tags = re.findall(r'\(([^\)]+)\)', name)
        first_paren_is_prefix = name.strip().startswith('(') if paren_tags else False
        
        for idx, tag in enumerate(paren_tags):
            # Skip first tag if it is a prefix
            if idx == 0 and first_paren_is_prefix:
                continue
            
            # Check if tag should be ignored
            if f"({tag})" in user_ignored_tags or f"[{tag}]" in user_ignored_tags:
                continue
            
            tag_upper = tag.upper()
            
            # Skip regional indicators
            if tag_upper in ['EAST', 'WEST', 'PACIFIC', 'CENTRAL', 'MOUNTAIN', 'ATLANTIC']:
                continue
            
            # Skip callsigns
            if re.match(r'^[KW][A-Z]{3}(?:-(?:TV|CD|LP|DT|LD))?$', tag_upper):
                continue
            
            extra_tags.append(f"({tag})")
        
        # Extract ALL quality/bracketed tags
        bracketed_tags = re.findall(r'\[([^\]]+)\]', name)
        for tag in bracketed_tags:
            # Check if tag should be ignored
            if f"[{tag}]" in user_ignored_tags or f"({tag})" in user_ignored_tags:
                continue
            quality_tags.append(f"[{tag}]")
        
        return regional, extra_tags, quality_tags
    
    
    
    def find_best_match(self, query_name, candidate_names, user_ignored_tags=None, remove_cinemax=False,
                        ignore_quality=True, ignore_regional=True, ignore_geographic=True, ignore_misc=True):
        """
        Find the best fuzzy match for a name among a list of candidate names.

        Args:
            query_name: Name to match
            candidate_names: List of candidate names to match against
            user_ignored_tags: User-configured tags to ignore
            remove_cinemax: If True, remove "Cinemax" from candidate names
            ignore_quality: If True, remove ALL quality indicators during normalization
            ignore_regional: If True, remove regional indicator patterns during normalization
            ignore_geographic: If True, remove ALL country code patterns during normalization
            ignore_misc: If True, remove ALL content within parentheses during normalization

        Returns:
            Tuple of (matched_name, score) or (None, 0) if no match found
        """
        if not candidate_names:
            return None, 0

        if user_ignored_tags is None:
            user_ignored_tags = []

        # Normalize the query (channel name - don't remove Cinemax from it)
        normalized_query = self.normalize_name(query_name, user_ignored_tags,
                                                ignore_quality=ignore_quality,
                                                ignore_regional=ignore_regional,
                                                ignore_geographic=ignore_geographic,
                                                ignore_misc=ignore_misc)
        
        if not normalized_query:
            return None, 0

        # Process query for token-sort matching
        processed_query = self.process_string_for_matching(normalized_query)

        # Numeric-sibling guard: when the query contains digit-only tokens (e.g. "Fox Sports 1"),
        # the discriminating digit becomes a single-char edit under token-sort Levenshtein and
        # long shared prefixes mask it — FS1 vs FS2 scores 25/26 = 96% and slips past threshold 95.
        # Require any candidate with digits to share at least one with the query.
        query_digit_tokens = {t.lower() for t in normalized_query.split()
                             if is_designator_token(t)}

        best_score = -1.0
        best_match = None

        for candidate in candidate_names:
            if query_digit_tokens:
                candidate_lower, _ = self._get_cached_norm(candidate, user_ignored_tags)
                if candidate_lower:
                    cand_digit_tokens = {t.lower() for t in candidate_lower.split() if is_designator_token(t)}
                    if not cand_digit_tokens or not (query_digit_tokens & cand_digit_tokens):
                        continue

            # Use cached processed string when available
            processed_candidate = self._get_cached_processed(candidate, user_ignored_tags)
            if not processed_candidate:
                # Fallback: normalize and process on the fly
                candidate_normalized = self.normalize_name(candidate, user_ignored_tags,
                                                            ignore_quality=ignore_quality,
                                                            ignore_regional=ignore_regional,
                                                            ignore_geographic=ignore_geographic,
                                                            ignore_misc=ignore_misc,
                                                            remove_cinemax=remove_cinemax)
                if not candidate_normalized or len(candidate_normalized) < 2:
                    continue
                processed_candidate = self.process_string_for_matching(candidate_normalized)

            score = self.calculate_similarity(processed_query, processed_candidate,
                                              min_ratio=self.match_threshold / 100.0)

            if score > best_score:
                best_score = score
                best_match = candidate
        
        # Convert to percentage and check threshold
        percentage_score = int(best_score * 100)
        
        if percentage_score >= self.match_threshold:
            return best_match, percentage_score
        
        return None, 0
    
    @staticmethod
    def _fold_alias_key(name):
        """Case and whitespace insensitive form of an alias map key.

        casefold rather than lower, because channel names carry non-ASCII text
        and casefold is the correct comparison for it. Surrounding whitespace is
        stripped because a user editing the JSON by hand leaves stray spaces,
        and an entry ignored for that reason fails exactly as silently as one
        ignored for its capitalisation.
        """
        return (name or "").strip().casefold()

    def _folded_alias_index(self, alias_map):
        """Case-folded view of an alias map, built once per map.

        Alias lookup runs once per channel, so folding the whole map on every
        call would put a full scan on the matching path. The index is cached
        against the map's identity and size, which is enough here because the
        map is rebuilt rather than mutated in place.

        Duplicate folded keys resolve first-wins, following the map's insertion
        order, so the result is deterministic when a user files two entries
        whose names differ only in capitalisation.
        """
        cached = getattr(self, "_alias_fold_cache", None)
        if (cached is not None and cached[0] is alias_map
                and cached[1] == len(alias_map)):
            return cached[2]
        index = {}
        for key, variants in alias_map.items():
            index.setdefault(self._fold_alias_key(key), variants)
        self._alias_fold_cache = (alias_map, len(alias_map), index)
        return index

    def alias_lookup(self, query_name, candidate_names, alias_map,
                     user_ignored_tags=None, ignore_quality=True, ignore_regional=True,
                     ignore_geographic=True, ignore_misc=True):
        """Exact-normalized alias match.

        Returns the list of candidate_names whose normalized form (spaced OR
        punctuation-stripped) exactly equals the normalized form of any alias
        variant of query_name. Pure; no fuzzy/similarity. Empty list when the
        map is empty or the channel has no alias entry.
        """
        if not alias_map or not candidate_names:
            return []
        # Exact first, so the common case costs nothing and behaves exactly as
        # it did. The case-folded lookup is the fallback, not the primary.
        variants = alias_map.get(query_name)
        if not variants:
            variants = self._folded_alias_index(alias_map).get(
                self._fold_alias_key(query_name))
        if not variants:
            return []

        def _forms(s):
            n = self.normalize_name(
                s, user_ignored_tags, ignore_quality=ignore_quality,
                ignore_regional=ignore_regional, ignore_geographic=ignore_geographic,
                ignore_misc=ignore_misc)
            if not n:
                return None, None
            low = n.lower()
            return low, re.sub(r'[\s&\-]+', '', low)

        alias_low, alias_nospace = set(), set()
        for v in variants:
            low, nospace = _forms(v)
            if low:
                alias_low.add(low)
                alias_nospace.add(nospace)
        if not alias_low:
            return []

        hits = []
        for cand in candidate_names:
            # Reuse the precompute cache for candidates (mirrors how fuzzy_match
            # normalizes candidates) — avoids re-normalizing every stream name.
            low, nospace = self._get_cached_norm(cand, user_ignored_tags)
            if low is None:
                # The cache drops names shorter than two characters, which fuzzy
                # scoring cannot use. An alias hit is exact equality, so a name
                # that cleans to "3" ("Three") can still equal its alias (#68).
                low, nospace = _forms(cand)
            if low and (low in alias_low or nospace in alias_nospace):
                hits.append(cand)
        return hits

    def fuzzy_match(self, query_name, candidate_names, user_ignored_tags=None, remove_cinemax=False,
                    ignore_quality=True, ignore_regional=True, ignore_geographic=True, ignore_misc=True):
        """
        Generic fuzzy matching function that can match any name against a list of candidates.
        This is the main entry point for fuzzy matching.

        Args:
            query_name: Name to match (channel name)
            candidate_names: List of candidate names to match against (stream names)
            user_ignored_tags: User-configured tags to ignore
            remove_cinemax: If True, remove "Cinemax" from candidate names (for channels with "max")
            ignore_quality: If True, remove ALL quality indicators during normalization
            ignore_regional: If True, remove regional indicator patterns during normalization
            ignore_geographic: If True, remove ALL country code patterns during normalization
            ignore_misc: If True, remove ALL content within parentheses during normalization

        Returns:
            Tuple of (matched_name, score, match_type) or (None, 0, None) if no match found
        """
        if not candidate_names:
            return None, 0, None

        if user_ignored_tags is None:
            user_ignored_tags = []

        # Normalize query (channel name - don't remove Cinemax from it)
        normalized_query = self.normalize_name(query_name, user_ignored_tags,
                                                ignore_quality=ignore_quality,
                                                ignore_regional=ignore_regional,
                                                ignore_geographic=ignore_geographic,
                                                ignore_misc=ignore_misc)
        
        if not normalized_query:
            return None, 0, None

        # Numeric-sibling guard: when the query contains digit-only tokens (e.g. "Fox Sports 1"),
        # the discriminating digit becomes a single-char edit under token-sort Levenshtein and
        # long shared prefixes mask it — FS1 vs FS2 scores 25/26 = 96% and slips past threshold 95.
        # Mirrors the inline guard in plugin.py (~2329). Applied to every stage for defense in depth.
        query_digit_tokens = {t.lower() for t in normalized_query.split()
                             if is_designator_token(t)}

        best_match = None
        best_ratio = 0
        match_type = None

        # Stage 1: Exact match (after normalization)
        normalized_query_lower = normalized_query.lower()
        normalized_query_nospace = re.sub(r'[\s&\-]+', '', normalized_query_lower)

        for candidate in candidate_names:
            # Use cached normalization when available
            candidate_lower, candidate_nospace = self._get_cached_norm(candidate, user_ignored_tags)
            if not candidate_lower:
                continue

            if query_digit_tokens:
                cand_digit_tokens = {t.lower() for t in candidate_lower.split() if is_designator_token(t)}
                if not cand_digit_tokens or not (query_digit_tokens & cand_digit_tokens):
                    continue

            # Exact match (space/punctuation insensitive)
            if normalized_query_nospace == candidate_nospace:
                return candidate, 100, "exact"

            # Very high similarity (97%+)
            ratio = self.calculate_similarity(normalized_query_lower, candidate_lower, min_ratio=0.97)
            if ratio >= 0.97 and ratio > best_ratio:
                best_match = candidate
                best_ratio = ratio
                match_type = "exact"

        if best_match:
            return best_match, int(best_ratio * 100), match_type

        # Stage 2: Substring matching
        for candidate in candidate_names:
            # Use cached normalization when available
            candidate_lower, _ = self._get_cached_norm(candidate, user_ignored_tags)
            if not candidate_lower:
                continue

            if query_digit_tokens:
                cand_digit_tokens = {t.lower() for t in candidate_lower.split() if is_designator_token(t)}
                if not cand_digit_tokens or not (query_digit_tokens & cand_digit_tokens):
                    continue

            # Check if one is a substring of the other
            if normalized_query_lower in candidate_lower or candidate_lower in normalized_query_lower:
                length_ratio = min(len(normalized_query_lower), len(candidate_lower)) / max(len(normalized_query_lower), len(candidate_lower))
                if length_ratio >= 0.75:
                    ratio = self.calculate_similarity(normalized_query_lower, candidate_lower,
                                                      min_ratio=self.match_threshold / 100.0)
                    if ratio > best_ratio:
                        best_match = candidate
                        best_ratio = ratio
                        match_type = "substring"

        if best_match and int(best_ratio * 100) >= self.match_threshold:
            return best_match, int(best_ratio * 100), match_type

        # Stage 3: Fuzzy matching with token sorting
        processed_query = self.process_string_for_matching(normalized_query)
        best_score = -1.0
        best_fuzzy = None
        threshold_ratio = self.match_threshold / 100.0

        for candidate in candidate_names:
            if query_digit_tokens:
                candidate_lower, _ = self._get_cached_norm(candidate, user_ignored_tags)
                if candidate_lower:
                    cand_digit_tokens = {t.lower() for t in candidate_lower.split() if is_designator_token(t)}
                    if not cand_digit_tokens or not (query_digit_tokens & cand_digit_tokens):
                        continue

            # Use cached processed string when available
            processed_candidate = self._get_cached_processed(candidate, user_ignored_tags)
            if not processed_candidate:
                continue

            score = self.calculate_similarity(processed_query, processed_candidate,
                                              min_ratio=threshold_ratio)
            if score > best_score:
                best_score = score
                best_fuzzy = candidate

        percentage_score = int(best_score * 100)
        if percentage_score >= self.match_threshold and best_fuzzy:
            return best_fuzzy, percentage_score, f"fuzzy ({percentage_score})"

        return None, 0, None
    
    def match_broadcast_channel(self, channel_name):
        """
        Match broadcast (OTA) channel by callsign.
        
        Args:
            channel_name: Channel name potentially containing a callsign
        
        Returns:
            Tuple of (callsign, station_data) or (None, None) if no match
        """
        callsign = self.extract_callsign(channel_name)
        
        if not callsign:
            return None, None
        
        # Try exact match first
        station = self.channel_lookup.get(callsign)
        
        if station:
            return callsign, station
        
        # Try base callsign (without suffix)
        base_callsign = self.normalize_callsign(callsign)
        station = self.channel_lookup.get(base_callsign)
        
        if station:
            return callsign, station
        
        return callsign, None
    
    def get_category_for_channel(self, channel_name, user_ignored_tags=None):
        """
        Get the category for a channel by matching it in the database.
        
        Args:
            channel_name: Channel name to look up
            user_ignored_tags: User-configured tags to ignore
        
        Returns:
            Category string or None if not found
        """
        if user_ignored_tags is None:
            user_ignored_tags = []
        
        # Try broadcast channel first
        callsign, station = self.match_broadcast_channel(channel_name)
        if station:
            return station.get('category')
        
        # Try premium channel matching
        if self.premium_channels:
            matched_name, score, match_type = self.fuzzy_match(
                channel_name, 
                self.premium_channels, 
                user_ignored_tags
            )
            
            if matched_name:
                # Find the full channel object
                for channel_obj in self.premium_channels_full:
                    if channel_obj.get('channel_name') == matched_name:
                        return channel_obj.get('category')
        
        return None
    
    def build_final_channel_name(self, base_name, regional, extra_tags, quality_tags):
        """
        Build final channel name with regional indicator, extra tags, and quality tags.
        Format: "Channel Name Regional (Extra) [Quality1] [Quality2] ..."
        """
        parts = [base_name]
        
        # Add regional indicator WITHOUT parentheses
        if regional:
            parts.append(regional)
        
        # Add extra tags (already have parentheses)
        if extra_tags:
            parts.extend(extra_tags)
        
        # Add quality tags (preserve original case and count)
        if quality_tags:
            parts.extend(quality_tags)
        
        return " ".join(parts)