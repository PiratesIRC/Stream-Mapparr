# Stream-Mapparr CHANGELOG

## 1.26.3611656 (2026-12-27)

### Security

- If you posted a container log publicly after running Probe Stream
  Throughput, check it. A failed probe wrote the full stream URL to the log,
  and that URL usually holds the provider user name and password. A probe that
  worked wrote the host name of the provider. The log now gives the stream id
  or name, never the address.
- Error text no longer reaches the log, the result messages or the reports.
  A database error can name the host and the login. Most errors now show their
  type, for example `OperationalError`. Errors that only describe code, JSON or
  a pattern keep their text.
- Log lines give the id of an M3U source and not its name, which is often the
  host name of the provider.

### Added

- **Rank Dead Streams Last**, off by default. Streams that IPTV Checker found
  dead, black or frozen go after every other stream of the channel. Nothing is
  removed, and a stream that was never tested is not treated as dead. Answers
  issue #77.
- **Prefer Catch-up Streams**, off by default. Streams with catch-up go ahead
  of quality and source priority. The first stream is also the one that plays
  live, so the live picture can be of lower quality.
- Both settings apply to Sort, Preview, Match and Assign and Match US OTA.

### Removed

- The usage reporting, its setting and its code. The plugin sends no usage
  data. Answers the Plugin Hub audit (issue #722).

### Fixed

- The sort reads Audio Channels Priority and Audio Codec Priority from the
  settings of the action that is running. It read them from the saved
  `settings.json` copy, so a change on the settings page did not always reach
  the sort.
- Demote Placeholder Streams stored as the text "false" was read as on.

## 1.26.3331356 (2026-11-29)

### Added

- A scheduled run, or a run started by an IPTV Checker scan, that stops at
  the settings check now sends one Newsflasharr error notification a day
  (event `scheduled_run_failed`), naming the setting that failed. Before this
  the only record was a log line. The notification is sent only when
  Newsflasharr notifications are switched on. It carries the setting name
  only, never the error text, which can hold details of the database
  connection.

## 1.26.3302105 (2026-11-26)

### Fixed

- After a failed first copy of the match tally, each legacy tally line is
  counted once, and the catch-up happens in the same process. Answers the Plugin
  Hub storage audit (issue #622).
- Match tally lines are appended under a lock, so two runs that finish at the
  same moment cannot interleave their lines.
- The state files Stream-Mapparr writes are owner-only, including a temporary
  file left behind by an earlier crash.
- When the IPTV Checker progress reader falls back to the legacy path, it logs
  one warning per process instead of one per read.

## 1.26.3301534 (2026-11-26)

### Changed

- **Stream-Mapparr finds IPTV Checker's progress file in its new location.**
  IPTV Checker's next release keeps its progress file in Dispatcharr's plugin
  data directory (`/data/plugins/_data/`). Stream-Mapparr now reads whichever
  of the new file and the old `/data/iptv_checker_progress.json` was written
  most recently, so the scheduled run still waits while an IPTV Checker scan
  is running, before and after IPTV Checker updates.
- The code that places Stream-Mapparr's own files in the plugin data
  directory now comes from a shared module (`plugin_storage.py`). File
  locations and behaviour are unchanged.

## 1.26.3281300 (2026-11-24)

### Fixed

- **The two lock files are now created readable and writable by their owner
  only (mode 600).** Mode 660 in 1.26.3281249 was still refused by the Plugin
  Hub's code scan because it lets the group write the file, so neither
  1.26.3281235 nor 1.26.3281249 was published to the Hub. Every Dispatcharr
  worker runs as the same user, so nothing else changes.

## 1.26.3281249 (2026-11-24)

### Fixed

- **The lock files that guard the data-directory copy and the match tally
  are no longer readable by other users.** They were created with mode 644
  and are now created with mode 660. The files are empty. The Plugin Hub's
  code scan refused 1.26.3281235 for this, so that version was not published
  to the Hub. A lock file that already exists keeps its mode.

## 1.26.3281235 (2026-11-24)

### Changed

- **Stream-Mapparr keeps its private files in Dispatcharr's per-plugin data
  directory.** On Dispatcharr 0.34 the state moves from `/data/stream_mapparr_*`
  to `/data/plugins/_data/<plugin id>/`, and the reports Newsflasharr attaches
  move to `/data/plugins/_shared/newsflasharr/stream-mapparr/`. The first run
  on this version copies the old files across, leaves them in place and lists
  what it copied in `migrated.json`. Delete the old files by hand only once
  `migrated.json` lists no failures and no old file has changed since then: a
  process still running the earlier version writes them until it reloads the
  plugin. Dispatcharr 0.33 is unchanged. Uninstalling with "delete data" now
  removes the data directory, including the match tally behind the Streams
  Matched badge and the anonymous usage id. See "Where Stream-Mapparr keeps its files" in the README.
  (Dispatcharr/Plugins#622)

## 1.26.3262042 (2026-11-22)

### Changed

- **Long actions report their real result in Dispatcharr 0.34.** Preview,
  Match & Assign, Sort, Fill Mirror Backups, the US OTA match, Probe
  Throughput and Channel Visibility now run as Dispatcharr tasks. The task
  banner turns green or red with the plugin's own message when the run ends,
  and the plugin page's Tasks list shows the percentage while it runs. A
  Plugins page reload waits until a running action finishes.
- **One View Status button replaces View Check Progress and View Last
  Results.** It shows the running operation's progress and estimate, or the
  last finished result when nothing is running. Scheduled runs appear here
  and not in Dispatcharr's Tasks list.
- **Times are shown in Dispatcharr's time zone.** View Status shows when the
  last run finished and how long ago, and report file names use local time
  instead of UTC.
- **The "started in background" estimate uses this machine's measured speed.**
  It said 47 minutes for a run that took 5.6 seconds.
- **Preview is much faster.** A TV station channel whose name ends in its call
  letters, such as "CBS - IN Evansville (WEVV)", now takes the same
  call-letter path as Match & Assign, and each stream name is cleaned once per
  run. A Preview of 166 station channels took 13.5 seconds where it had
  estimated 30 minutes.
- **New M3U sources and stream groups appear in the settings lists after an
  M3U refresh** without reloading the plugin by hand. The plugin asks
  Dispatcharr to reload it only when those names changed.
- **Built-in aliases for channels that were being missed:** ESPN8 The Ocho,
  Yahoo Finance, ITV (ITV1), National Geographic Wild, Crime + Investigation,
  Great! Movies and Sky Cinema Sci-Fi & Horror.

### Fixed

- **A station channel no longer gets another network's streams.** Many
  stations carry a second network on a subchannel under the same call
  letters, so a CBS channel could receive the FOX, ABC, NBC, CW or MyNetwork
  feed. A call-letter match whose name names a different network is now
  dropped, including names written like "ABC7" or "FOX2". When every stream
  with those call letters belongs to another network, the channel gets none
  and keeps the streams it has.
- **A channel marked East with no West sibling drops West feeds,** for
  example "HBO Drama HD East".
- **Foreign platform feeds stay off channels of another country.** A stream
  tagged "(PLUTO Brazil)", "(PLUTO UK)" or "(PLUTO Latin)" is now read as that
  country even when the provider files it under a United States category.
- **The Match & Assign report lists each channel's own streams.** It listed
  the whole group's streams, so "HBO" and "HBO West" both showed East and West
  feeds although the streams written were correct. Dry-run counts use each
  channel's own list as well.

## 1.26.3251830 (2026-11-21)

### Changed

- **The settings page uses the new form in Dispatcharr 0.34.** Settings are
  grouped into collapsible sections. Channel Groups, Stream Groups, M3U
  Sources, Scheduled Run Times and Channel Database are pick lists, so a name
  can no longer be mistyped. Custom Aliases, Stream Prefix Countries and the
  three regex rule lists are tables with one row per entry, so no JSON has to
  be written by hand. Your saved settings carry over: each pick list and table
  starts from the value you had.
- **Channel Database can now hold several countries** on Dispatcharr 0.34.
  Pick one or more databases, pick None to load no list, or leave it empty for
  every database. Aliases for each picked country are used.
- **This version needs Dispatcharr 0.34.0 or later in the Plugin Hub.**
  Dispatcharr 0.33 still shows the old flat form if the plugin is installed by
  hand.

## 1.26.3221213 (2026-11-18)

### Added

- **Bitrate Sort Tolerance (%), a new setting under Stream Selection, default
  20.** Two streams in different bitrate steps now change places only when the
  higher bitrate is more than this percentage above the lower one; otherwise
  they keep the channel's current order. A stream's measured bitrate varies
  from one IPTV Checker scan to the next, and a small change across a step
  boundary reordered the channel on every scan: on this author's server the
  Sort after a scan changed 288 and 240 channels, against 90 to 118 before the
  bitrate tie-breaker, and 357 streams crossed a step and crossed back between
  two scans. Bitrate is still compared before measured throughput speed. Set 0
  to compare the steps only, as before. The CSV report header records the
  setting.

### Fixed

- **Sort Alternate Streams no longer turns off a channel's catch-up (issue
  #75).** Sort deleted a channel's stream rows and created them again in the
  new order. Dispatcharr recalculates a channel's catch-up flags when a stream
  row is deleted, but not when rows are created in bulk, so the channel lost
  its archive: the Xtream Codes output showed `tv_archive=0` and archive
  playback had no stream to use, while the catch-up stream was still assigned.
  Sort now changes the order of the existing rows and deletes only a stream it
  removes, such as an opposite-zone feed. Sort, Match and Assign, and Fill
  Mirror Backups then ask Dispatcharr to recalculate the channel's catch-up
  flags, which also repairs a channel an earlier version left without them.
  If the recalculation is not available or fails, a warning is logged and the
  stream changes are kept. Sort also leaves a channel alone when its streams
  changed while Sort was running, and logs how many it left. Thanks to
  mclgoerg for the report and the suggested fix (#75).

- **A placeholder stream no longer keeps its rank because of an old video
  bitrate.** When a working channel starts serving a provider placeholder,
  the stored stats keep the video bitrate of the real broadcast beside the
  low output bitrate of the placeholder. The higher value was used, so the
  stream was not demoted and its 1080p label could put it ahead of a working
  720p source. It is now demoted when the output bitrate is under the floor,
  the video bitrate is more than four times the output bitrate, and the audio
  is 44100 Hz at about 44 kbit/s. Any missing value still keeps the stream.

## 1.26.3052124 (2026-11-01)

### Added

- **Keep Custom Streams Last, a new setting under Matching and Run Behaviour,
  default on.** Custom streams are the streams created in Dispatcharr rather
  than read from an M3U source, such as the fallback stream the Could Not
  Dispatch plugin adds to the end of every channel. Before, Match and Assign
  with Overwrite Existing Streams on deleted them along with the provider
  streams, and Sort could move one above the provider streams. Now Match and
  Assign writes them back after the streams it matched, in their old order,
  and Sort ranks only the provider streams and leaves the custom ones after
  them. Turn it off to have Overwrite remove custom streams as before. The
  CSV report header records the setting. Thanks to amddeus for the report
  (#70).

## 1.26.3021330 (2026-10-29)

### Added

- **Bitrate Sort Step (kbps), a new setting under Stream Selection, default
  500.** When two streams of a channel match on resolution, frame rate and
  audio, the one with the higher measured video bitrate is now placed first.
  Before, they tied and kept their existing order, so a provider's "HEVC LB"
  feed could stay ahead of its "HEVC HB" feed on every channel. Bitrates are
  rounded down to the step before they are compared, so two streams within one
  step keep their order and a small change between IPTV Checker runs does not
  swap them. A stream with no measured bitrate goes after one that has one.
  Bitrate never outranks source order, resolution or frame rate. Set 0 to turn
  it off.

### Fixed

- **Sort, Preview and Match and Assign now use the settings on the form.**
  Demote Placeholder Streams, Placeholder Bitrate Floor and Enable
  Throughput-Based Sorting were read from a saved copy that only Update
  Schedule or a Dispatcharr restart refreshes, so a change to them could be
  ignored until then.
- **A country is now read from names that use the left quarter block
  character as a separator**, such as "NL &#9614;NEDERLAND HD". Restrict
  Matching To Same Country treated those streams as having no country and kept
  them on channels of every country. Thanks to dillardblom (#69).

## 1.26.2981400 (2026-10-25)

### Fixed

- **A Custom Aliases entry now works for a channel whose name is one word that
  cleans down to a single character** (issue #68). Before matching, names are
  cleaned, and "Three" becomes "3". Matching skips any name shorter than two
  characters, and the alias check applied the same limit to stream names, so
  an entry such as {"Three": ["Three"]} matched nothing. An alias match needs
  the whole cleaned name to be equal, so the limit no longer applies to it:
  that entry now matches streams named "Three", "NZ: Three" or "Three HD" and
  still leaves out "BBC Three" and "Three +1". A channel with no alias entry
  is matched exactly as before.

## 1.26.2911937 (2026-10-18)

### Added

- **Fill Mirror Backups, a new button and an optional scheduled step.** Some
  providers offer the same lineup from several servers. When those M3U
  accounts are placed in one Dispatcharr server group, this button gives each
  channel a stream from every server in the group. For every channel in the
  selected profile and groups, it looks up the stream the channel already has
  by its provider stream id on the other accounts in the group, and adds that
  stream from each active account whose server the channel has no stream from
  yet. Two accounts on the same server count as one, and inactive accounts are
  skipped. Added streams go after the channel's existing provider streams and
  before any custom stream. It only adds and never removes. It follows Dry Run
  Mode. In live mode it first saves each changed channel's previous stream
  order to /data/stream_mapparr_snapshots/ and changes nothing if that save
  fails. The notification says how many channels gained a stream, how many
  already had every server, and how many had no stream to copy from, and a
  readout lists every addition. The new setting Schedule: Fill Mirror Backups,
  off by default, runs it in scheduled runs before Sort Streams, so the added
  streams are sorted in the same run.

### Fixed

- The step counter in the scheduled run log counted Sort Streams as two steps.

## 1.26.2911353 (2026-10-18)

### Fixed

- **Streams previewed in Dispatcharr are now ranked by their real resolution.**
  When Dispatcharr previews or plays a stream it records the resolution as text
  such as "1920x1080", without separate width and height values. IPTV Checker
  records all three. Sorting read only width and height, so a stream that had
  only been previewed was ranked as if it had no stats at all, behind a lower
  resolution stream that IPTV Checker had checked. A 1080p stream could end up
  below a 576p one. Sorting now falls back to the resolution text. Placeholder
  detection and the throughput bitrate estimate had the same gap and use the
  same fallback. Reported by subzero79.

## 1.26.2901847 (2026-10-17)

### Fixed

- **Matching no longer pauses the rest of Dispatcharr while it prepares.** Before
  matching, each run prepares every stream name once, and that step never paused
  for other work: on an installation with about 7,000 distinct stream names it held
  the Dispatcharr worker for half a second, so other requests and streams served by
  that worker waited. It now pauses every 500 names. Match results are unchanged.
- **Readout files are written even when /config cannot be written.** Check Stream
  Countries, Scan Placeholder Names, Report a Bug and Test Regex Rules wrote their
  file only to /config/stream-mapparr, which a stock Dispatcharr image does not
  let plugins write, so the file was missing there. They now use
  /config/stream-mapparr when it can be written and /data/stream_mapparr_readouts
  otherwise. Installations where /config already worked are unchanged.

### Changed

- The release archive now carries signed build provenance. Check a downloaded
  copy with `gh attestation verify Stream-Mapparr.zip -R PiratesIRC/Stream-Mapparr
  --signer-workflow PiratesIRC/Stream-Mapparr/.github/workflows/ci.yml`. 

## 1.26.2901408 (2026-10-17)

### Fixed

- **Disabling, deleting or reloading the plugin did not stop its scheduled
  runs.** Dispatcharr stops a plugin by calling its `stop()` method, and the
  plugin had none, so the scheduler kept running and could start the daily
  job while the plugin was disabled. The plugin now has `stop()`. Dispatcharr
  calls it in only one of its worker processes, so the scheduler in every
  other worker now also checks, every five minutes, whether the plugin is
  still enabled and stops when it is not. If that check cannot reach the
  database, the schedule keeps running.

## 1.26.2841900 (2026-10-11)

### Fixed

- **A tag in parentheses at the end of a channel name could be read as a TV
  station callsign** (issue #62). A channel named "Event 12 HD (WEB)" was
  treated as a local station with the callsign WEB, so it received every
  stream containing the word WEB at any Match Sensitivity, and a numbered
  family of 20 such channels each received all 20 streams. Ignore Tags are
  now removed from the channel name before a callsign is looked for, and a
  three-letter callsign in parentheses is accepted only when the FCC station
  list the plugin ships contains it (WGN, WWL, KYW and the other real
  three-letter stations are all there).
- **A numbered channel could collect streams whose number contains its own**
  (issue #62). Below Exact (95), Event 1 received Events 10 to 19 and Event 2
  received Event 20, because a channel name contained in a stream name
  skipped the number check. That check now applies there too.

## 1.26.2841112 (2026-10-11)

### Added

- **Poland channel database.** PL_channels.json adds 382 Polish channels in 13
  categories, contributed by grandfso in pull request #66. Choose PL in Channel
  Database to match against it. Two limits: a stream written "PL| name" is not
  stripped of its PL tag and does not match ("PL: name" does), and twelve
  names spelled with the Polish letter L with stroke can score lower when a
  provider writes that letter as a plain L.

### Fixed

- **Channel Database set to All could give a channel the wrong country.** When
  two databases spelled a channel name in different letter case, only the
  exact-case entry was consulted, so with Restrict Matching To Same Country on,
  a Norwegian channel named "CANAL+ 1" was treated as Polish and its Norwegian
  streams were refused. Every entry is now compared regardless of case; when
  they disagree, the channel's group decides, as it already did for names such
  as CNN that appear in several databases. This affects only installs using All
  with Restrict Matching To Same Country on.

### Changed

- The README lists all 16 channel databases (it omitted DO, PE and PT).

## 1.26.2831803 (2026-10-10)

### Added

- **Anonymous usage counts.** A new setting, Share anonymous usage counts, in
  its own section at the end of the settings and on by default, sends this
  plugin's Streams Matched total and a random id to the plugin author's counter
  so the README badges count every install, not only the author's. It sends
  when an action or a scheduled run finishes, at most once an hour, or ten
  minutes after the last successful send when a run has just assigned streams.
  No names, channels, streams, URLs, providers or settings are sent. Untick it
  to stop sending; this install's figures are deleted from the server the next
  time an action or scheduled run finishes. Details are in the README under
  Anonymous usage counts.

## 1.26.2831654 (2026-10-10)

### Fixed

- **A Plugin Hub install now reads its saved settings.** The plugin looked up
  its own settings row under the name `stream-mapparr`, but the Hub installs
  it as `stream_mapparr`, so on a Hub install the lookup found nothing. The
  check that takes the schedule from the saved settings when the settings
  file disagrees therefore never ran, and the scheduler used whatever the
  file held. The name is now worked out from the folder the plugin is
  installed in, the same way Dispatcharr names it. On a Hub install the
  saved schedule now replaces a disagreeing settings file at the next start,
  which is the behaviour a copied install already had.

## 1.26.2821334 (2026-10-09)

### Fixed

- **Filter Dead Streams now removes dead streams (#65).** It had never
  removed anything: it looked for the picture size in the wrong place, so
  every stream looked unchecked and was kept. It now reads each stream's
  recorded stats. A stream counts as dead when IPTV Checker has cleared its
  stats, when its width or height is 0, or when its resolution reads `0x0`.
  A stream with no stats at all is kept. A channel whose only matches are
  dead keeps the streams it already has.

### Changed

- **Auto-match after M3U refresh runs only after a successful refresh.**
  From Dispatcharr 0.32.0, a refresh that ends in an error does not send the
  refresh event, so no match runs after it. The setting text and README now
  say so. Tested on Dispatcharr 0.32.0; nothing else needed changing.

## 1.26.2681209 (2026-09-25)

### Added

- **A `*` entry in M3U Sources stands for every source you did not name.**
  Without it, Match and Assign and Preview use only the listed sources, so
  naming one preferred provider dropped all the others. With it, nothing is
  dropped: named sources rank in the order written and every other source
  takes the position of the `*`. `Free Provider, *` puts Free Provider first
  and every other source after it, including sources added later; `*, Backup`
  puts Backup last. A list without `*` behaves as before. Sort Alternate
  Streams reads the list the same way.
- **Channel aliases for the Dominican Republic and Peru**, contributed by
  taos15, with new `DO` and `PE` channel databases. The country aliases apply
  when Channel Database is set to exactly `DO` or `PE`; with All selected no
  country aliases are used, which is unchanged for every country.

### Fixed

- **Validate Settings now says when the Custom Aliases box cannot be used.**
  The box must hold one JSON object with a key per channel. A list of
  separate objects, invalid JSON, or anything else was ignored in full, and
  only the container log said so. Validate Settings now shows a warning for
  each of these and names entries it skipped, and the help text shows two
  channels in one object. These are warnings, not errors: matching still runs
  with the built-in aliases.
- **A source named twice in M3U Sources keeps its first position.** Before, a
  repeat moved it to its last position.

## 1.26.2621504 (2026-09-19)

### Fixed

- **A West channel no longer receives the unmarked East feed.** Reported as
  issue #55. A stream name with no East or West marker is the East feed in a
  US lineup, and an unmarked channel was already treated as East, but a West
  channel dropped only streams literally marked East. So the same feed was
  removed from `Investigation Channel West` when the provider wrote
  `INVESTIGATION CHANNEL (EAST)` and kept when it wrote `INVESTIGATION
  CHANNEL`. A West channel now keeps West streams only, in Match and Assign,
  Preview and Sort Alternate Streams alike. Expect the next Sort to remove
  those unmarked streams from West channels that also carry a West feed.
- **When no West stream matches, a West channel that already has streams is
  left as it is.** Before, every matched stream was assigned to it rather than
  none. That still happens for a channel holding no streams at all, where the
  choice is the East feed or nothing, and it is logged. Preview marks a
  channel that will be left alone instead of listing streams for it.

## 1.26.2571153 (2026-09-14)

### Changed

- **A scheduled run now stands aside when IPTV Checker is mid-scan and Run After
  IPTV Checker Scan is on.** On the first morning the trigger fired, the fixed-time
  run had been waiting for that same scan under Wait for IPTV Checker Completion,
  saw the scan end, and sorted the same channels one second after the triggered run,
  in a different worker process, while that run was still writing. Nothing was
  damaged, but two delete-and-recreate passes over the same rows at once is not a
  state to leave open. The fixed-time run now checks, before it waits, whether a
  scan is running and the trigger will cover the day; if both are true it logs that
  it is standing aside and returns without running. A missing or unreadable
  progress file counts as not running, so an installation without IPTV Checker
  keeps its schedule exactly as before. The scheduled-run timestamp behind
  Validate Settings is not written for a run that stood aside.

## 1.26.2561754 (2026-09-13)

### Added

- **Run After IPTV Checker Scan, a new setting in the IPTV Checker Integration
  section.** When the IPTV Checker plugin finishes a scheduled scan that reached
  the end of its channel list, it now calls this plugin directly and the
  scheduled steps run at once: Sort Alternate Streams and Match and Assign,
  whichever the schedule has ticked. Until now the only way to sort against a
  fresh scan was to guess when the scan would end and set the fixed time after
  it. IPTV Checker must have its own Trigger Stream-Mapparr After Scheduled
  Check setting on. A run already holding the operation lock is left alone and
  nothing is queued; the next scan tries again.

  Dispatcharr's event system was not usable for this, because it drops any
  event name outside its fixed list, so the hand-off is an in-process call
  through the plugin manager, the same call Dispatcharr makes for its own M3U
  refresh event. The new hidden action `on_iptv_checker_scan` receives it.

### Changed

- The fixed-time scheduler and the new trigger run one shared sequence, so the
  two cannot drift apart. The wait for a running IPTV Checker and the
  scheduled-run timestamp behind Validate Settings belong to the fixed-time
  path only: a triggered run starts because the scan just finished, and the
  timestamp means the timer fired.
- The CSV header's `Execution Mode` line reads `Scheduled (after IPTV Checker
  scan)` for a triggered run, so a report says who started it.

## 1.26.2491549 (2026-09-06)

### Added

- **New action, Scan for Placeholder Patterns, which finds the numbered stream
  name families your Placeholder Name Patterns do not cover.** Requested as
  issue #43. The setting only ever helped with the naming schemes you already
  thought to write down, and nothing in the interface told apart "this
  installation has no placeholder families" from "the patterns you wrote match
  none of them". The reporter found two whole uncovered families, one of them
  their largest, only by pulling every stream name through the API by hand.

  The scan replaces the numbers in every stream name with a slot, so MAX 100 and
  MAX 101 become the one family MAX #, and reports the families that no
  configured pattern covers, each with an anchored regular expression to paste.
  It reads one database column that matching already loads, opens no provider
  connection, changes no setting and writes nothing to the database. The full
  readout goes to `/config/stream-mapparr/placeholder-name-scan.txt`, because a
  notification shows only about 280 characters.

  Three decisions in it were measured rather than assumed, against 25,068 live
  stream names:

  A digit immediately followed by K is left alone, because `4K` and `8K` are
  resolution tags rather than slot numbers. With that rule off, 15 further
  templates covering 418 streams are grouped by their resolution tag instead of
  by a slot number.

  A family needs at least three different numbers in its slot, not merely three
  streams. Five rows of `HBO 1` from five sources are five sources for one name,
  not five slots. A separate stream-count threshold was written and then removed,
  because three distinct numbers already implies three streams, so the second
  rule could never refuse anything the first admitted.

  Families whose streams carry EPG data are reported first and separately from
  those carrying none, because a placeholder can only ever be resolved when
  there is guide data to resolve it from. This matters more than expected: on
  this installation 131 families are uncovered and only 16 hold a stream with an
  EPG identifier, so a single undifferentiated list would report a problem eight
  times larger than the one worth acting on. The detailed list is capped, and
  says how many it left out rather than cutting silently.

  The readout is plain ASCII, the same rule as the CSV export preamble, with any
  other character written as a backslash-u escape. Provider names really do carry
  such characters here. Python regular expressions accept that form, so every
  suggested pattern still matches the name it came from; all 132 suggestions
  generated from live data were checked against their own example name.

  This reports only. Nothing is ever added to your pattern list, and not every
  numbered family is a placeholder: a numbered channel family whose names are
  already informative matches better as it is.

  Two code reviews of the first version found four defects, all reproduced
  before they were changed and all now covered by a named test that fails when
  the fix is reverted:

  A character above the basic plane, such as an emoji or a flag, was escaped in
  the four-digit form. That form carries a minimum of four digits, not exactly
  four, so an emoji produced five and Python read only the first four. The
  pattern compiled, matched nothing, and the family kept reporting as uncovered
  with nothing saying why. The earlier test used a character inside the basic
  plane, the one class that already worked.

  A backslash followed by a digit produced the same two characters as an escaped
  literal hash, so two different names grouped into one family and the suggested
  pattern matched neither.

  The scan ran inside the request with no yield, no input cap and no time
  budget, while the pattern safety gate deliberately admits patterns that can
  backtrack polynomially on the promise that the runtime bounds them. It now
  hands the worker back every 500 names, skips a name over 500 characters and
  stops at a five second budget, using the same limits as the regex
  pre-processing path. A stopped scan is reported as partial rather than passed
  off as finished, because a family the walk never reached is missing, not
  covered.

  A failure to write the readout returned a plain success. The full readout
  exists only in that file, so the notification now says the file is missing,
  and says it first, because the notification drops lines from the end.

  **The ranking was reversed after four independent reviews and a measurement
  of the live database.** The first version ranked uncovered families by how
  many of their streams carried an EPG identifier, and split the readout into
  families that carried one and families that did not, suggesting a pattern only
  for the first group. Measured against the live installation, that was wrong in
  both directions.

  Reading the code settles which direction the risk runs. A stream with no EPG
  identifier returns from the resolver immediately, so adding a pattern for such
  a family cannot change matching at all. A stream that does resolve has its
  matching name replaced by the programme currently airing. So the old ranking
  promoted the families where a pattern changes behaviour and demoted the ones
  where it cannot.

  Measured on the database rather than argued: 3,700 streams carry an EPG
  identifier, only 218 of those identifiers match a guide row, and 28 streams
  could resolve a programme at the moment of measurement. Of the 16 families the
  old ranking promoted, one contained a stream whose identifier matched a guide
  row, and none could resolve a programme. That one was a numbered channel
  lineup, which is the case a pattern harms. Meanwhile the largest family on the
  installation, at 273 streams, was reduced to a single line with no suggested
  pattern.

  Families are now ranked by size, largest first, which is what the reporter of
  the issue did by hand. Every uncovered family gets a suggested pattern. The
  EPG identifier count stays as a note on each family, saying how many of its
  streams carry one out of how many, and a family where at least half of them do
  is marked with a caution explaining that a pattern there replaces a working
  name with whatever is airing. On the live data that caution fires on 13
  families, every one a recognisable channel lineup such as ITV or BeIN Sports,
  and those families moved from the top of the list to ranks 31 to 60.

  Also from those reviews: distinct slot numbers are counted within one slot
  rather than across slots, a resolution tag groups regardless of the case of
  its K, a suggestion too long for the setting to accept is marked as such
  instead of being offered as though it worked, a database row that is not a
  dictionary is skipped rather than raising, and the second listing is capped
  and says how many it left out.

## v1.26.2481756 (September 5, 2026)

### Fixed
- **Channel designators such as F1, E4 and M6 are no longer torn apart, so a
  channel stops linking to its numbered siblings.** Reported as issue #50 with a
  reproduction: on a UK lineup, "Sky Sports F1 UHD" linked to "Sky Sports UHD 1",
  a different channel, because the shared matcher splits a letter from a
  following digit unconditionally. That turns F1 into "F 1", which destroys the
  token that tells the two apart and leaves a bare 1 on both sides.

  The fix has two halves and needs both. The designator is put back together, but
  only where the name was written that way to begin with, so a name like
  "High Street TV 1" is left alone. And the guard that already existed to keep
  numbered siblings apart now recognises a letter-plus-digit token as a
  designator in its own right, so F1 against 1 is a mismatch rather than an
  absence. Putting the designator back on its own is not enough: it raises that
  pair's score rather than lowering it.

  Measured against 8,568 live channel and stream names: 65 names normalize
  differently, 7 channels are affected, 1,171 wrong pairings are refused, none is
  newly allowed, and all 7 of those channels still match their own streams
  exactly.

  This change is confined to this plugin. The matcher file shared with three
  other plugins is untouched.

## v1.26.2481620 (September 5, 2026)

Version 1.26.2291209 was prepared in August and never released, so everything
written under it ships here instead.

### Fixed
- **Report a Bug no longer attaches another plugin's file.** It selected the
  newest CSV in /data/exports and emailed it, but that directory is shared:
  measured on one installation, the newest file in it belonged to a different
  plugin. So the button could attach and send a file this plugin did not write,
  sanitised only against this plugin's own M3U account names, which say nothing
  about what another plugin recorded in its own report. Both the attachment and
  the file list in the report body now consider only this plugin's exports.

- **The export preamble no longer claims a result it was not given.** Two of the
  four actions that write a report do not know the counts at the moment the
  preamble is built, so the section headed "What This Run Did" printed zero for
  them. A live run assigning streams to hundreds of channels shipped a report
  saying it had changed none, directly above a table listing every change. The
  section is now written only when the numbers are known, and a run that really
  did change nothing still says so.

- **The preamble now uses the same names as the settings page.** Three lines had
  been reworded, so a reader could not find the setting they described, and the
  match threshold gave a number without naming the dropdown that sets it.

- **A setting stored as text now reads in the report the way the run treats it.**
  There were two spellings of the rule that turns a stored value into a yes or
  no, and they disagreed on one input, so a setting could print as on in a report
  while the run treated it as off. There is now one rule.

- **The scheduler picks up a change to Dispatcharr's Time Zone.** It re-reads its
  schedule every few minutes but resolved the timezone only once, when it
  started, so a worker could keep running on the old zone indefinitely.

- **Preview Changes renders with the button style it advertises.** The two places
  actions are declared disagreed about it.

- **The badge refresh no longer reports failure for a successful run.** Its
  scheduled-task wrapper treated a single line of ordinary output on the error
  stream as a fatal error, discarded the real output, and recorded a failure for
  a run that had worked.

- **Cleaning up old exports costs nothing when it is switched off**, which is the
  default. It listed and inspected every file in a shared directory of over a
  hundred before checking whether it had anything to do.

### Added
- **A new setting, "Delete CSV Exports Older Than (Days)", tidies up old
  reports.** Zero, the default, keeps everything, so nothing is deleted by
  upgrading. Set a number and this plugin's older reports are removed from
  /data/exports after each new one is written, on manual runs as well as
  scheduled ones.

  That directory is shared. Measured on one installation it held 126 files
  belonging to seven plugins, and only 65 of them were this plugin's. So only
  files whose name both starts with this plugin's prefix and ends with .csv are
  ever considered, and a dry run of a seven day rule against that real directory
  selected 58 files, none of which belonged to another plugin.

  Three things always survive. The report just written, whatever its age says.
  The newest report, so a small number here cannot empty the directory. And any
  file whose modification time cannot be read, since its age is unknown rather
  than old. Age comes from the modification time rather than the timestamp in
  the filename, which can be malformed or missing, and a file exactly the
  retention age is kept, because that is not older than the limit.

  Tidying up can never fail a run: a delete that is refused is logged and the
  export still reports success. The Clear CSV Exports button is unchanged and
  still clears everything, because that is what pressing it means.

- **Validate Settings now says when the report settings cannot produce a
  report.** Notifications could be switched on, with "Email A Report After" set,
  and no report would ever be sent, because the emailed report is built only by
  Match and Assign Streams and a schedule can be set to run Sort Alternate
  Streams alone. Nothing said so. Measured on one installation, no report had
  been produced for nearly a month while every setting read as switched on.

  The existing delivery check made that harder to spot rather than easier: it
  inspects the route to the mail server, found it healthy, and reported that
  reports route to email. True, and misleading, because no report was ever going
  to be handed over to be delivered. The two questions are now asked separately.

  It is a warning, not an error. Running Sort on a schedule while keeping
  notifications on for manual runs is a legitimate choice. Warnings also now
  appear in the message Validate Settings returns, rather than only in the
  container log where nobody would see them.

- **A lifetime tally of the streams this plugin has assigned, behind a badge on
  the repository page.** Match and Assign Streams and Match US OTA Only each
  append one line to `/data/stream_mapparr_match_counts.jsonl` recording how
  many stream-to-channel assignments that run wrote. The file is appended to and
  never rewritten, because the number cannot be recovered afterwards: the
  last-results file holds only the most recent run, and a CSV export exists only
  when CSV export is switched on.

  The number counts assignments written, which is work done rather than distinct
  streams, since a daily schedule re-matches the same library and counts it
  again. A dry run records nothing, because it writes nothing to the database,
  and neither does a run that assigned nothing, which is the correct outcome
  with Overwrite Existing Streams off and an unchanged library. Sorting
  alternate streams records nothing either, because it reorders assignments that
  already exist rather than making new ones.

  The line is written from a finally block, so a run that fails part way still
  records what it managed to assign. Recording it can never fail a run: any
  error while writing is swallowed and logged at debug level. Only integers are
  stored, so no channel name, stream name or provider host is written.

### Changed
- **The settings form is divided into ten sections, so a setting can be found by
  the group it belongs to.** The form served 49 settings with a single topical
  heading, "EPG-Aware Placeholder Matching", and nothing closed it, so the 32
  settings after it read as part of that one optional feature. The setting
  directly beneath it was Prioritize Quality Before Source, which has nothing to
  do with EPG data. A heading that is never closed is worse than no heading at
  all, because it actively misinforms.

  Nothing was reordered except Dry Run Mode, which sat alone between the IPTV
  Checker settings and the scheduling settings and so read as a scheduling
  option. Its own help text says it applies to manual actions and scheduled runs
  alike, and it now sits with the other run-behaviour settings at the top. Its
  setting name is unchanged, so a saved value is unaffected.

  Each heading says what its section governs and adds one thing that is not
  obvious from the field labels, such as the M3U source list being ordered and
  that order setting source priority, or the throughput probe opening real
  provider connections and therefore using a connection slot.

- **Action button colour now reflects what an action does.** Match and Assign
  Streams was blue, the same colour as View Last Results, which only reads a
  file. Match and Assign replaces a channel's entire stream list when Overwrite
  Existing Streams is on, so a channel can finish with fewer streams than it
  started with. Clear CSV Exports, which deletes export files and no channel
  data, was the only red button on the page.

  Red is now reserved for the three actions that can remove streams or take a
  channel off air: Match and Assign Streams, Match US OTA Only, and Manage
  Channel Visibility. Orange marks actions that write data or clear state but
  remove nothing, green marks operations that write no channel data, cyan marks
  actions that send something outward, and blue marks actions that only read and
  report. Sort Alternate Streams is orange rather than red on purpose: it
  rebuilds a channel's stream rows, but the set of streams is unchanged and only
  the order differs, so it cannot empty a channel.

  Two actions that had no colour at all, Preview Changes and Report a Bug, now
  have one. The action list in the manifest had also drifted from the list the
  plugin serves, disagreeing in both directions on labels, colours and
  confirmation prompts, and the two are now checked against each other by a test.

### Fixed
- **A schedule changed in the interface now reaches every worker process,
  instead of waiting for a container restart.** The background scheduler thread
  closed over the parsed time list and the settings dictionary it was handed
  when it was armed, and never looked at either again. Re-arming happens only
  when the Plugin is constructed, and Dispatcharr 0.30.0 constructs it only
  inside PluginManager.discover_plugins, which is cached per process and re-runs
  only when the plugin reload token file is newer or a caller forces a reload.
  A uWSGI worker reaches that path through the plugins API. A Celery worker
  discovers once, at worker_ready, and then never again. So a worker kept firing
  the schedule it was armed with when the container started.

  Measured on the live installation on 2026-09-05: the daily job ran at both
  05:00 and 05:05 on two consecutive days, although the saved schedule held a
  single time, 05:05, changed three days earlier. Both slots were recorded as
  claimed in the cross-worker slot claim file and two report files were written
  five minutes apart. The work was not duplicated, because the cross-worker slot
  claim still held, but the second run was neither wanted nor visible as a
  fault.

  The loop now re-reads the saved settings from the database every five minutes
  and adopts a changed schedule, including one the operator has cleared. The
  settings the scheduled actions run with are adopted at the same time, because
  they drift by the same mechanism and a stale channel group list produces a
  successful run against the wrong scope. Nothing is written back to the
  settings file: every worker runs this on a timer, so writing would put
  concurrent non-atomic writes of identical content on a schedule for no gain.

  The database row is OVERLAID onto the settings the scheduler already holds,
  never substituted for them. Measured on the live installation: the settings
  file the scheduler arms from held 23 keys the database row does not carry at
  all, 17 of them with real values, and no key existed in both and disagreed.
  Substituting would have dropped those 17 and made every scheduled run fall
  back to code defaults for them without saying so. Where the row has a value it
  is the authority; where it says nothing that is not evidence of anything, and
  Dispatcharr never prunes a stored setting, so a key missing from the row is
  not a key the operator removed.

  The existing once-per-process database reconciliation could not cover this. It
  is performed at most once per process, on the per-request construction path,
  so it can never see a change made later in that process's life.

  A read that could not be performed, and a plugin row that holds no settings at
  all, both leave the running schedule alone: a database outage must not look
  like a cleared schedule. A time string the parser cannot use is also refused,
  because adopting it would disarm the scheduler and look identical to a
  deliberate clear.

- **A bracketed group in the middle of a name no longer joins the words around
  it.** The shared matcher core removed regional, geographic and bracketed
  groups by substituting the match with an empty string, and every one of those
  patterns also consumes the whitespace flanking its match. A group at the end
  of a name showed nothing wrong, because nothing follows it, but a group in
  the middle glued its neighbours together: "Big Ten Network (Southern
  California) Alternate" normalized to "Big 10 NetworkAlternate", which matches
  nothing. The substitution now leaves a space, the same correction the quality
  tag loop in the same file received earlier; this pattern list had been
  missed.

  The leading "The" rule was re-anchored to tolerate a leading space, because
  a stripped prefix now leaves one and the anchored rule had silently stopped
  firing: "DMX: The Playground" normalized to "The Playground" instead of
  "Playground".

  Measured through this plugin's matcher against 25,231 real channel and guide
  names: 156 names normalize differently, every one a pure space insertion,
  with zero names gaining or losing any other text.

## v1.26.2241602 (August 12, 2026)

### Fixed
- **The schedule now comes from the database, so a stale cache file can no
  longer silence it.** The background scheduler bootstrapped from
  `/data/stream_mapparr_settings.json`, which is a copy of what the interface
  last wrote, rather than from the plugin's saved settings in the database,
  which is what the interface actually saved. The two can disagree, and on the
  installation this was found on they did: the database held a daily 05:00 Sort
  and the plugin was enabled, while the file held an empty string for the same
  setting and had not been written since a month earlier. Every worker logged
  "No scheduled times configured, scheduler not started" and the daily job had
  not run in that whole time. Nothing reported a problem, because as far as the
  scheduler could tell there was no schedule to run.

  On startup the plugin now compares the two and takes the database, rewriting
  the file so the disagreement does not come back. It wins in both directions:
  adopting only a schedule that appears in the database would revive one the
  operator had deliberately cleared.

  Two things about the cost, because the plugin is rebuilt on Dispatcharr's
  per-request path and an unconditional query there is what once made every
  channel listing pay for scheduler work. The database is read at most once per
  worker process, with the marker kept in the same reload-proof place the rest
  of the scheduler state lives in. A read that FAILED is not recorded as done,
  so it is tried again, because the plugin can be built before the database is
  accepting connections during container start and giving up at that moment
  would leave the schedule dead until the next restart, which is the same
  failure arriving by a different route.

  The whole reconciliation is wrapped so it can never be the reason a request
  fails, and a plugin with no saved settings at all is treated as the database
  answering rather than as a failed read.

## v1.26.2241529 (August 12, 2026)

### Fixed
- **A run no longer holds a web worker to itself for its whole duration.**
  Dispatcharr's uWSGI runs gevent with early monkey-patching, which means a
  thread inside a plugin is a greenlet: it keeps the worker until it chooses to
  step aside, and a greenlet doing arithmetic never chooses to. The matching
  loops did arithmetic and nothing else, so while a run was in progress every
  other request that worker was asked to serve waited for it. Choosing the
  background path did not help, because the background thread is a greenlet too.

  The four loops that do per-item matching work now hand the worker back on
  every iteration, using the same mechanism the regular expression
  pre-processing pass already used. Where nothing has monkey-patched the
  runtime, as in the tests, the call does nothing and cannot fail. Tests pin one
  call per loop and pin the count, because the way this kind of change usually
  fails is by being applied to some of the places that need it.

- **The runtime estimate now sizes the job the current settings describe.**
  It counts channel groups out of the file written by the last load, and it was
  counting all of them regardless of which groups are selected now. Changing the
  Channel Groups setting and starting a run therefore produced an estimate for
  the previous selection. That number decides whether the run happens inside the
  request or in the background, so it was not a display-only error.

  The cached list is now narrowed by the current selection, honouring include
  and exclude mode, and matching on group name so no database query is needed.
  When the selection names a group the last load never saw, the estimate reports
  that it cannot tell rather than guessing, and an estimate that cannot tell
  already sends the run to the background. That is the safe direction.

- **The regex rule test writes its full readout to a file.** The action produces
  up to twenty before-and-after samples of up to about 165 characters each, and
  a Dispatcharr toast shows roughly 280 characters, clipped from the middle with
  no ellipsis. So most of what the action produced was being discarded with
  nothing on screen to say so. The complete readout now goes to
  `/config/stream-mapparr/test-regex-rules.txt` and the toast carries the
  headline, the same arrangement the country label check and the bug report
  already use. If that file cannot be written the action still answers, and says
  so, rather than failing.

### Added
- **A shared helper for messages assembled from a list**, used by the schedule
  update, the periodic task cleanup and both regex rule test paths. A message
  built from one line per item has no length bound, so it silently lost its
  middle. The helper keeps whole lines from the start and states how many it
  dropped, on the grounds that a truncation the reader can see is a different
  thing from one they cannot.

- **CODE_OF_CONDUCT.md**, covering conduct in issues, pull requests and
  discussions, with private reporting and a note asking reporters not to paste
  provider credentials or stream URLs into a public thread.

### Removed
- **Nine unused local variables and two unused imports in `plugin.py`.** Three
  of them built sentences describing which channel group, stream group and M3U
  source filters had been applied, and then displayed them nowhere; the group
  filter log line now names the groups instead, so nothing is lost. The rest
  were counters and lookups that nothing read. None of this changed behaviour,
  and the point of removing it is that code which looks like it works, and does
  not run, is harder to reason about than code that is absent.

## v1.26.2222318 (August 10, 2026)

### Added
- **Stream Prefix Countries, a setting that tells the country filter what a
  provider prefix means.** Comma-separated `PREFIX=COUNTRY` entries, for example
  `NOW=UK`. It exists because a prefix is often a PLATFORM rather than a country
  and the same platform means different countries in different markets: NOW is
  Sky's service in the United Kingdom and also in Italy, so no shipped default
  can be right for everyone and the table is empty unless you fill it in.

  It is consulted LAST, after the group label and the channel name, so an entry
  fills a gap and can never overrule a country the provider stated. That order
  matters because overruling would REMOVE streams: a typo naming the wrong
  country would mark them foreign. An entry naming a country the plugin does not
  know is dropped for the same reason, since an invented code compares unequal
  to every real one. Matching is anchored, so `NOW` matches `NOW: Sky Sports`
  and `(NOW) Sky Sports` but never the word inside `The Now Show`.

- **Check Stream Country Labels, an action that compares two independent country
  signals** without opening a single provider connection: the country prefix on
  a stream's group name, which the country filter trusts, and the two-letter
  suffix on its EPG identifier, written by whoever built the guide. It reports
  where they disagree and never filters on the result, because a channel carried
  in one country and made in another is ordinary rather than wrong. Measured on
  one installation: 3,500 streams carry both signals and 3,449 agree.

  The appeal is the cost. The only other way to verify a provider's country
  claim is to open the stream and look at the picture, which spends one of a
  small number of provider connections and can interrupt someone watching.

### Fixed
- **A stream whose name differs only in where the words break is now matched.**
  Normalisation splits a name at an internal capital, so the channel
  `UnXplained Zone` was compared as `un xplained zone` while a provider writing
  the same channel in upper case gave `unxplained zone`. Two separate obstacles
  rejected it: a fast token gate required every channel token to appear in the
  stream, and then the similarity score fell below an Exact threshold because of
  the single missing space. Both now treat a name spelled identically once
  spaces are removed as the same name.

  MEASURED across an installation of 1,440 channels and 25,323 streams: 17
  channels affected, of which 11 had been matching NOTHING at all, including
  `IndiePlex`, `MoviePlex`, `MovieSphere`, `GolfPass`, `DraftKings`,
  `AccuWeather`, `HerSphere`, `GoTraveler`, `EuroNews` and `UnXplained Zone`.

  Removing the spaces keeps every other character, so only names spelled the
  same can pass: `Premier Sports 1` still does not match `Premier Sports 2`, and
  `Game Show` is still not `Game Show Central`. Word ORDER is preserved. A first
  attempt compared the two token sets joined in SORTED order, which agrees with
  real word order only by accident of the alphabet: `IndiePlex` and `MoviePlex`
  passed by that coincidence while `RetroPlex`, whose `plex` sorts before
  `retro`, did not.

- **A fast installation can now learn its own speed.** Every run records its real
  cost so the next estimate uses the machine rather than a shipped guess, but the
  reader rejected any rate below 0.01 and a live installation measured 0.008:
  117 channel groups over 19,493 streams in 18.2 seconds. Its own correct timing
  was thrown away on every run and the opening estimate read 1 hour 1 minute for
  a job that took 18 seconds, permanently.

  The floor moved rather than disappeared, because the bracket still has to
  reject a reading from a run that was cut short. It is not arbitrary: a rate
  small enough to predict under the synchronous-dispatch threshold would send a
  real job inline, where a processor-bound matching loop freezes the whole worker
  rather than one request.

- **The dispatch decision now takes the pessimistic rate.** Believing the
  measured rate is right for the number an operator reads and wrong for the
  number that chooses synchronous versus background. Measured on one machine
  minutes apart: 0.008 against a 1,899-entry channel database and 0.4849 against
  a 31,823-entry one, sixty times apart, because the model has no term for the
  database size. Under-estimating is the dangerous direction, so the gate uses
  the slower of the measured rate and the shipped fallback while the progress
  display keeps using the measured one.

- **A run that matched but had nothing to add no longer reports zero as its
  headline.** With Overwrite Existing Streams off, only streams a channel does
  not already have are added, so a second run over an unchanged library
  correctly adds none. Reporting "assigned 0 streams" for that reads as a
  failure and sent an operator looking for a fault that was not there. The
  message now says so and names the setting that would change it.

- **The Report a Bug button no longer writes your M3U source names into a file
  it tells you to paste in public.** Those names are commonly the provider's
  hostname. Measured on a live installation, the file carried it three times.
  The source list is now masked the way the webhook already was, keeping the
  COUNT because that is the part a maintainer needs.

- **Five settings that ask for one entry per line, or for JSON, now render as a
  multi-line box.** They were declared as a single-line input, where a newline
  cannot be typed at all, so the instructions described something the control
  could not accept: Custom Aliases, Stream Name Regex Rules, Placeholder Name
  Patterns, EPG Title Cleanup Rules and Channel Schedule Suffix Cleanup Rules.

### Changed
- **One report now sends ONE email, carrying the HTML page.** Choosing to email
  both formats sent two separate emails per run, because a notification carries a
  single attachment and the code emitted one event per file. Both files are still
  written, and the email names the one it did not attach so it is not mistaken
  for missing.

- **The Report a Bug button can email the report** when notifications are
  enabled, respecting the Email A Report After setting so never means never. The
  report text rides in the body, because only `.html`, `.htm` and `.csv` can be
  attached and a bug report is a text file. The single attachment slot carries a
  freshly sanitised copy of the newest CSV export, never the export itself,
  because those label every stream with its M3U source. If the account names
  cannot be read the CSV is omitted rather than sent unsanitised.

- **The HTML report is built from shared page furniture** rather than its own
  private copy of the stylesheet, masthead, stat tiles, bar chart and footer.
  The page now groups channels into collapsible sections with coloured dots and
  a bar chart: channels where nothing matched, channels holding a stream demoted
  as a probable placeholder, and channels matched cleanly. The problem cases
  lead, which matters because assigning replaces a channel's whole stream list.
  The masthead carries the plugin logo and version.

- **The CSV export preamble records the Stream Prefix Countries map**, with the
  count of accepted entries beside the raw text, so a reader comparing two
  exports can see that it changed. Printed only when the country restriction is
  on, since nothing else consumes it.

- **The Channel Database setting moved to the top of the settings form**, above
  Channel Profile. It was appended last, below the throughput probe options,
  which is the wrong place for a setting that defines matching SCOPE: it decides
  which country's channel list loads, and that list is the primary signal for a
  channel's country, which is what Restrict Matching To Same Country filters on.
  Measured on a live installation, the setting had never been touched, so it
  fell back to the United States list while a United Kingdom group was being
  processed, and enabling the country filter then classified 34 of 181 British
  channels as American and dropped their British streams as foreign.

## v1.26.2142011 (August 2, 2026)

Response to maintainer review on PR #42 — measured, reproducible findings on
all four points; every repro case re-verified against the fixed code.

### Fixed
- **`epg_placeholder_name_patterns` bypassed the regex safety gate.** It compiled
  user-supplied patterns with a bare `re.compile()`, skipping the same
  `_pattern_is_unsafe()` check `stream_name_regex_rules` already goes through —
  measured live: `^(a+)+$` rejected by the existing gate, accepted by this one,
  then 3+ seconds to match a single 27-character stream name, inside a
  uWSGI/gevent worker that never yields mid-match. `_resolve_epg_placeholder_patterns`
  now runs the exact same gate (reject + log unsafe/over-length patterns, cap
  pattern count), and the placeholder-matching loop in
  `_apply_epg_resolution_to_streams` gained the same runtime containment
  `_apply_regex_rules_to_streams` already has (input length cap, cumulative
  wall-clock budget, cooperative yields). `_is_epg_placeholder_name` also
  switched `.search()` to `.fullmatch()` — a no-op against the shipped
  (already-anchored) defaults, but correct for a future unanchored
  user-written pattern deciding whole-name eligibility.
- **The "is this event today" check read Django's active timezone (UTC), not
  Dispatcharr's configured one.** `_epg_next_event_date_is_today` used
  `timezone.localtime(timezone.now())`, which only ever reflects
  `settings.TIME_ZONE` — a plugin never sees the per-request timezone
  activation Django applies in the normal request path. Measured live: Django's
  active tz was UTC while `CoreSettings.get_system_time_zone()` was
  America/Phoenix, a 7-hour gap where the two calendar days disagree every
  single day — exactly the evening hours live events actually air. New
  `_epg_local_now()` helper resolves through `_dispatcharr_timezone()` (the
  same helper the scheduler already uses), matching its `pytz.timezone(...)` +
  `datetime.now(tz)` idiom.
- **The date comparison was string equality, not a real date compare.**
  `"August 5"` and `"Aug 05"` were silently rejected even when today was
  "Aug 5" — nothing logged, so there was no way to notice. Now parses the
  captured date (trying abbreviated and full month names, both accepting
  1- or 2-digit days) and compares `(month, day)` tuples. An unrecognized
  format is now logged and treated permissively, instead of silently and
  irreversibly discarding the match.
- **N+1 EPG queries per channel group.** `_collect_epg_watch_streams` rebuilt
  its lookup cache on every call and `_resolve_current_epg_title_for_epg_data_id`
  never cached its `ProgramData` query at all — measured live at roughly 8600
  synchronous ORM queries in a single pass on a 1440-channel instance, inside a
  non-yielding greenlet. New per-run `epg_title_cache`, built once alongside
  the existing `channel_info_cache` and threaded through the same call chain,
  memoizes the resolved title per EPG record id for the whole pass.

### Changed
- `epg_skip_titles` and `epg_watch_source_streams` now guard against an
  explicit `None` value the same way `epg_channel_schedule_cleanup_rules`
  already did — previously only that one setting had the `is None` check,
  so the other two could raise `AttributeError` on a null value.
- `_collect_epg_watch_streams` now requires a channel name to clean down to
  at least 2 tokens before attempting the containment check — a single-token
  name ("Max", "Live", "News") would otherwise force-include a watched stream
  on a large fraction of its daily programming, the same shape of over-match
  this plugin already hit once (a shared idle EPG title over-matching 130
  streams) arriving from a different angle.

## v1.26.2141957 (August 2, 2026)

### Added
- **`GB` is accepted for the United Kingdom and `DR` for the Dominican Republic.**
  Reported by a user: providers disagree about which code a country gets. Some
  prefix United Kingdom channels with the official ISO code `GB` and others with
  the common but unofficial `UK`, and the same split exists for the Dominican
  Republic between `DO` and `DR`. Previously `UK:` and `GBR:` resolved while
  `GB:` did not, and `DO:` and `DOM:` resolved while `DR:` did not.

  Both variants fold onto the code the shipped channel databases already use, so
  `UK_channels.json` serves `GB`-prefixed feeds and no database needs
  duplicating. A channel database is chosen by the operator and never by the
  provider's prefix, which is the answer to the other half of that report.

  The new codes are recognised only in the explicit prefix form, `GB:` and
  `DR:`. This is deliberate. `DR` is also the name of Denmark's public
  broadcaster, whose channels are DR1, DR2 and DR3, and a bare `DR` in a name
  must never be read as a country. Tests lock that limit in place.

  This changes nothing for anyone not using Restrict Matching To Same Country,
  and it can only ever add a match: an unrecognised prefix was already treated
  as unknown and kept rather than dropped.

### Fixed
- **A Custom Aliases entry now works whichever way its channel name is
  capitalised.** The alias values were already compared case-insensitively, but
  the channel name the entry is filed under had to match the Dispatcharr channel
  exactly, including capitalisation. An entry filed under `sky sports main event`
  was silently ignored for a channel named `Sky Sports Main Event`. Silently is
  the problem: there was no error and no log line, so it looked identical to an
  alias that simply did not help. Surrounding whitespace on the channel name is
  now ignored too, for the same reason.

### Added
- **Placeholder streams that claim HD but carry almost no video are now ranked
  last.** Providers serve looping slates, black screens and static cards that
  report 1080p in their stats while carrying roughly 190 kbps of actual picture.
  Nothing demoted these before, so one could sit at the front of a channel and
  play a still image while a working alternative waited behind it.

  Neither existing mechanism could catch this. The quality sort ranks on claimed
  resolution and frame rate, so a placeholder wins on its claim. The throughput
  probe and its Bitrate Safety Margin measure how fast the bytes arrive against
  the bitrate expected for the claimed resolution, and a tiny payload arrives
  many times faster than realtime, so the probe rates a placeholder healthy. No
  adjustment to that setting would help, because it is not measuring the amount
  of picture.

  Two new settings control it. Demote Placeholder Streams turns the rule on or
  off, and defaults to on. Placeholder Bitrate Floor (kbps) sets the threshold,
  and defaults to 300. The floor only applies to streams claiming 720p or
  higher, so ordinary standard definition content is never checked.

  Three deliberate choices make a wrong demotion less likely than a missed one.
  The evidence has to be positive, so a stream with no stats, no height or no
  measured bitrate is never demoted. Where a stream records two different
  bitrate figures, the higher one is used, so a disagreement between them keeps
  the stream rather than dropping it. And streams are only moved down the order,
  never removed, because Match and Assign replaces a channel's whole stream list
  and removing one can take a channel off air.

  Measured against one real lineup of 5,311 streams carrying usable statistics:
  at 720p the fifth percentile of measured video bitrate is 1,078 kbps and the
  median is 3,193, so a 300 kbps floor sits far below anything normal. A
  per-resolution floor table was tested and would have flagged one additional
  stream across the whole database, so a single floor is used instead.

- **A demoted stream is now visible rather than silent.** The CSV export written
  by Sort Alternate Streams shows `placeholder` in its per-stream `tiers` column,
  and the emailed report marks the stream name. Without this a stream moved to
  the back of a channel with nothing anywhere saying why.

### Changed
- The bundled notification client moves to 1.2.0. Its redaction now removes the
  host and the stream id from a provider URL, not only the username and
  password. A URL of the form `http://host/live/user/pass/605881.ts` previously
  became `http://host/live/<redacted>/<redacted>/605881.ts`, which still named
  the provider's edge host and the stream. The scheme, the path segments and the
  file extension are kept so a reader can still tell what was removed. Links to
  documentation and issues are left intact.

## v1.26.2141627 (August 2, 2026)

### Fixed
- **East and West are only treated as time zones for countries that have more than
  one.** "BBC ONE WEST" is one of the BBC's English regions, sitting in a set with
  East, South East, South West, North West, West Midlands, East Midlands, Yorkshire
  and London. The UK has a single time zone, so none of those is a time-shifted feed
  and none should be removed from a channel as though it were.

  Measured on one real lineup: the stream pool holds 36 distinct BBC One regional
  names, and the plain BBC One channel had been given both BBC ONE EAST and BBC ONE
  WEST. A rule that knows nothing about countries deletes one of those and keeps the
  other, which is arbitrary because neither is a time shift.

  Countries that really do run time-shifted feeds, including the United States and
  Canada, are unaffected. A name with no country marker is also unaffected, so a
  typical US lineup behaves exactly as before.

## v1.26.2141610 (August 2, 2026)

### Fixed
- **A place name containing the word West or East is no longer mistaken for a time
  zone.** "US: ABC 25 (WPBF) West Palm Beach HD" was being read as a West feed, as were
  "WEST HASTINGS, NE" and "WEST HARTFORD, CT".

  A zone marker now has to stand alone: in brackets like (W), or the last word, or
  followed only by a quality tag such as HD. A marker followed by another word is part
  of a place name. Trailing symbols and superscripts that providers add do not hide a
  real marker.

  This mattered little before, because zone detection only reordered a channel's
  streams and nothing was lost. It matters now that opposite-zone streams are removed
  instead: on one real installation, 24 of the 191 assignments that would have been
  removed were place names, and two over-the-air channels would have been left with no
  streams at all.

  Pacific is treated the same way, so "Asia Pacific News" is no longer read as a West
  feed while "HBO Pacific" still is.

## v1.26.2141602 (August 2, 2026)

### Changed
- **A channel no longer receives streams from the opposite time zone at all.** Before,
  a plain-named channel such as HBO was given every HBO West stream as well, ordered
  below the East ones as backups. That only mattered when every East feed failed:
  Dispatcharr would work down the list, reach HBO West, and play a film three hours
  behind. For a movie channel that is a different programme, not a brief glitch.

  A plain or East channel now gets East and unmarked feeds only. A West channel gets
  West and unmarked feeds only. Unmarked feeds are kept for both, so neither side is
  left short when a provider does not label its zones.

  One exception, and it is logged when it happens: if excluding would leave a channel
  with no streams at all, the streams are kept. Match and Assign replaces a channel's
  whole stream list, so emptying it would take the channel off the air, which is worse
  than the problem being solved.

  Measured effect on one real lineup of 77 movie channels: HBO drops from 18 streams to
  9, Cinemax from 21 to 12, STARZ from 12 to 9, Starz Encore from 18 to 12. Every one
  keeps several same-zone feeds across multiple sources, so failover still works.

  **This changes behaviour for existing installations.** If you would rather keep
  opposite-zone feeds as last-resort backups, say so and it can be made a setting.

## v1.26.2141551 (August 2, 2026)

### Fixed
- **The time estimate shown when you start a run was wildly optimistic, and disagreed
  with the one View Check Progress showed a moment later.** A real run reported about
  30 seconds up front and about 30 minutes once it was underway. It took 23 minutes.

  The estimate multiplied the number of channel groups by a flat 0.8 seconds and
  ignored how many streams it had to search. Matching walks the whole stream pool once
  per channel group, so the work is groups TIMES streams. With a small pool the old
  figure was about 3 times low; with a 19,493-stream pool it was 39 times low.

  The estimate now uses both numbers. On the run above it predicts 1381 seconds against
  a measured 1382. The opening message and View Check Progress now use the same model,
  so they agree.

- **The estimate now calibrates itself.** Each completed run records what it actually
  cost, and the next estimate uses that rate instead of the shipped default. Matching
  speed depends on your machine and on the shape of your channel names, so a figure
  measured on your installation beats one fitted on someone else's. An implausible
  measurement, from a run cut short or one that waited behind a lock, is ignored rather
  than allowed to spoil later estimates.

## v1.26.2141526 (August 2, 2026)

### Changed
- **The action buttons are in a working order rather than the order they were added.**
  Validate and Preview first, then the main run in the sequence the buttons are actually
  pressed: Match and Assign, then Probe Stream Throughput, then Sort Alternate Streams.
  Then the other matching actions, then the ones that show you what happened, then
  scheduling, then tools and recovery.

  The previous order listed Sort Alternate Streams BEFORE Probe Stream Throughput. The
  probe measures download speed into a cache and the sort reads that cache, so sorting
  first sorts against nothing. Scheduling and task cleanup also sat between Validate and
  Preview, splitting the two buttons the quick start tells you to press in order.

- **Preview Changes and Report a Bug now have short button labels**, so they render the
  same width and style as every other button instead of falling back to their full name.

## v1.26.2140004 (August 1, 2026)

### Added
- **Email Report Format**, a new setting choosing which report files are emailed:
  the HTML page only, the CSV only, or both. The default is both.

  A notification carries one attachment, so choosing both sends two separate emails
  per run rather than one email with two files. Choosing a single format halves the
  mail. Both files are still written to /data/stream_mapparr_reports either way;
  this setting only decides which are emailed.

  An unrecognised stored value falls back to both, so a value this build does not
  understand still delivers the report rather than silently delivering nothing.

## v1.26.2132346 (August 1, 2026)

### Added
- **Repeated stream names in the emailed report are collapsed to one line with a
  count**, for example `US: CBS 4 (KMOV) ST. LOUIS HD (x3)`. The same stream name
  legitimately exists in several of your M3U sources and all of them get matched,
  so the report was showing the same entry three times with nothing to tell them
  apart. The source label used to distinguish them, and that label is removed on
  purpose because it is your provider's hostname. The count keeps what the label
  was actually telling you, which is how many sources, without naming them. The
  matched total still counts every stream.
- **Reports can now be emailed to you.** Stream-Mapparr sends notifications through
  Newsflasharr, the central notification plugin, which owns the email settings and
  decides what goes where. Turn on **Send notifications to Newsflasharr**, then pick
  when with **Email A Report After**: never, scheduled runs only, or every run that
  produces a report. **Email Report Now** builds and queues one on demand.

  Each run sends two files, an HTML page styled to match Dustarr's report and a CSV.
  They arrive as two separate emails, because a notification carries one attachment.

  **Those two files are built specifically for sending and are not the CSV exports in
  /data/exports.** The exports label every stream with its M3U source name, which on a
  real installation is your provider's hostname, and an attachment is sent verbatim and
  unredacted. The emailed files never contain a source name, a stream URL or a server
  address. Market labels such as [WINSTON-SALEM] are kept, because for an over-the-air
  station the market is its whole identity.

  Newsflasharr does not have to be installed. With it absent or disabled nothing is
  sent and nothing fails. If it is installed but cannot actually deliver, for example
  because no routing rule sends this plugin to email, Validate Settings says so and
  Email Report Now refuses rather than building a report nobody receives.

- **Validate Settings reports when the schedule last actually ran.** Nothing else could
  answer that question. Newsflasharr's own report-absence detector is stamped by any
  email carrying an attachment, including one you triggered by hand, so it cannot tell
  a working schedule from a dead one you happen to be pressing a button on.

### Removed
- **The plugin's own webhook is gone**, replaced by Newsflasharr routing. The settings
  **Webhook URL** and **Fire Webhook On Completion** no longer appear, and no summary is
  posted to an HTTP endpoint.

  Note that Dispatcharr never removes a stored setting when its field is removed, so the
  webhook address you previously entered still exists in the database. Nothing reads it,
  and a bug report still masks it, because it carried a Discord or Slack token in its
  path and that file is meant to be pasted in public.

## v1.26.2131947 (August 1, 2026)

### Added
- **Channel Groups and Stream Groups can now name the groups to SKIP instead of the groups to
  process.** Each list gets a mode dropdown directly beneath it with two options: process only
  the groups listed, or process all groups except the ones listed. The default is the first
  option, so an existing installation behaves exactly as it did before.

  This is for the case where another tool owns a group and this plugin should leave it alone.
  Previously the only way to express that was to list every other group by hand, which quietly
  stops processing any group created afterwards. Choosing to skip a group instead means a new
  group is processed automatically.

  The mode reaches every action that filters by group: Match and Assign, Preview Changes,
  Match US OTA Only, Sort Alternate Streams, and Probe Stream Throughput. Each one logs which
  mode it applied. Leaving a group box empty still means all groups in either mode, and a group
  name that does not exist is still reported as an error by Validate Settings in both modes,
  because a typo in skip mode would process the group you meant to leave alone.

  The channel group list and the stream group list have separate mode settings, so skipping a
  channel group does not also invert the stream group list. Channels that belong to no group at
  all are processed in skip mode and left out in process-only mode, which is what each mode
  means.

  There is deliberately no equivalent for the M3U Sources list. The order of that list sets
  source priority, and a list of sources to skip leaves no way to express an order for the
  sources that remain, so every one of them would tie and the source priority sort would stop
  having any effect.

## v1.26.2121807 (July 31, 2026)

### Fixed
- **A "Next Event: X at TIME on DATE" placeholder could be reported as today's event
  while actually days or weeks out.** The guide's "what's coming up" block stays the
  CURRENTLY ACTIVE `ProgramData` row until the real event starts, however far off
  that is — confirmed live: 84 such rows active at once, most dated a week-plus in
  the future (e.g. `Next Event: AEW Dynamite: Grand Slam Mexico at 05:00PM on Aug 5`
  live and "current" on Jul 31). Stripping the `at TIME on DATE` clause and matching
  on the bare title (the existing cleanup-rules behavior) would have surfaced that
  future event as though it aired today. `_resolve_current_epg_title_for_epg_data_id`
  now checks the embedded date against today's date (via `timezone.localtime`, the
  configured/active timezone) before resolving a "Next Event" placeholder at all —
  a title with no such date clause (e.g. a live, unwrapped title once the provider
  flips it) is unaffected. Applies to every EPG-aware matching path (placeholder
  names and the new EPG Event Watch) since they share this one primitive.

## v1.26.2121751 (July 31, 2026)

### Added
- **EPG Event Watch: match a real, permanently-named stream by its current programme,
  not just placeholder-named ones.** Some events never get their own dedicated
  placeholder feed at all — a WWE PPV's only guide presence turned out to be
  time-boxed pre-show coverage on ESPN/ESPN2/ESPN News, verified live: a "WWE
  SummerSlam" channel had zero candidates because none of the placeholder-name
  patterns apply to a channel that's genuinely, permanently named "ESPN". New
  setting `epg_watch_source_streams` (comma-separated exact stream names, empty =
  disabled) opts specific real channels into being considered as an EXTRA
  alternate for any channel whose full cleaned name is contained in that stream's
  current EPG title — deliberately a token-containment check, not the usual
  whole-string similarity ratio, since a real programme title is typically the
  event name plus promotional wrapping ("WWE SummerSlam Special") that dilutes a
  string ratio below any reasonable threshold even for a correct hit (measured
  60–63% live against a 70% threshold). A watched stream's own identity is never
  touched — it keeps matching its own literally-named channel exactly as before;
  this only adds it as a candidate elsewhere. First unit test coverage for any
  part of the EPG-aware matching feature (7 tests), including a regression guard
  for an unrelated-show false positive found while validating this live.

## v1.26.2110111 (July 30, 2026)

### Changed
- **Default EPG placeholder name patterns now cover `MAX #` and `Triller TV | Event #`.**
  A live census of one deployment's stream names found six numbered-placeholder families
  sharing the same `Next Event: X at TIME on DATE` / `No Event Today` EPG format as the
  already-covered `HBO #`/`PPV EVENT #`/`PPV # |`/`LIVE EVENT #` patterns — but two of them,
  `MAX #` (128 streams, the single largest category) and `Triller TV | Event #` (14 streams),
  had no matching pattern and so were silently never eligible for EPG resolution. Both use
  the same `ProgramData` shape confirmed against live data before being added. Existing
  saved `epg_placeholder_name_patterns` settings are not retroactively changed — add the two
  new lines yourself if you already customized this setting.

## v1.26.2110101 (July 29, 2026)

### Fixed
- **EPG-aware placeholder matching silently stopped matching schedule-suffixed channel
  names.** Without provider-assigned channel numbers, a natural convention is to name event
  channels with an inline schedule (e.g. `WWE Monday Night Raw | Monday @ 5`). That trailing
  annotation was never stripped before matching, so it diluted the fuzzy-match score against
  a resolved EPG title (`WWE MONDAY NIGHT RAW`) below threshold — confirmed live at 60%/40%
  against a 70% threshold for two real channels — and its stray digit separately tripped the
  channel-has-numbers-so-stream-must-too guard meant for cases like `BBC1` vs `CBBC`. New
  setting `epg_channel_schedule_cleanup_rules` (same `[find, replace]` JSON shape as the
  existing EPG/regex cleanup rules) strips this suffix from the channel name — matching
  only, `Channel.name` is never modified — before it's compared against a resolved EPG
  title. Only applies when EPG-based placeholder matching is enabled, so unrelated matching
  is unaffected.

## v1.26.2080011 (July 26, 2026)

### Changed
- **Report a Bug or Request a Feature is now a button** instead of a block of text on the
  settings page. Pressing it writes a ready-to-paste report to
  /config/stream-mapparr/report-a-bug.txt containing the plugin version, your settings with
  secrets masked, and the paths of your three most recent CSV exports, then shows the issues
  address. The file exists because the popup shows only about 280 characters and closes after a
  few seconds, which is not enough room for anything useful.

### Removed
- **The GitHub update checker is gone.** Opening the plugin settings no longer calls the GitHub
  API, and the cached result file /data/stream_mapparr_version_check.json is no longer written or
  read (delete it if you want to tidy up; nothing reads it). The settings page still shows the
  running version, as plain text, with no claim about whether it is current. Building the settings
  form runs on Dispatcharr's per-request path, so it should never wait on the network.
## v1.26.2072208 (July 26, 2026)

### Added
- **Quick Start block at the top of the settings page.** Names the four steps in order, warns
  that Match & Assign replaces a channel's entire stream list when Overwrite is on, and points
  at View Check Progress, View Last Results and the CSV export rather than the popup, which
  closes after a few seconds and truncates long text.
- **Report a Bug or Request a Feature block**, carrying the GitHub issues address and asking for
  the version, the action that was run, and the CSV report.

### Changed
- **Channel databases refreshed for US, UK, CA, AU and ES.** Updated from the 2025-12-08 and
  2025-11-10 sets to 2026-05-17: US 31,621 to 31,792 channels, UK 1,854 to 1,899, CA 3,244 to
  3,351, AU 50 to 176, ES 546 to 669. No existing channel was removed. The 31 US entries that
  carry East and West zone definitions keep them, so zone-aware routing is unaffected. DE, FR,
  IN, MX, NL, NO and BR were already current and are unchanged.

### Fixed
- **Preview Changes had no button (bug-162).** It was declared in plugin.json but missing from
  the action list in plugin.py, and an enabled plugin serves only the latter, so the dry run the
  documentation tells everyone to run first was unreachable in the UI. Confirmed against the
  deployed 1.26.1992013 build, which served 14 actions with no Preview. plugin.json and plugin.py
  now declare the same set with the same labels, and a test fails if they drift again.
  Load/Process Channels stays internal on purpose: Preview and Match & Assign both run it first.
- **Restrict Matching To Same Country missed most real-world country markers (bug-158,
  bug-159).** The setting only recognized a country code sitting alone at the start of a
  group or channel name, so bare markers like `CANADA`, pipe-delimited ones like
  `CA | Sports`, and multi-token ones like `UK FHD` were all read as "no country detected"
  and silently fell through to legacy cross-country matching. Detection now checks, in
  order: the channel database entry's own country code first, then the group name, then
  the channel name, recognizing bare country names/codes, `|`-delimited markers and
  multi-token prefixes. Streams carrying no recognizable country marker are no longer
  dropped: they are kept as lower-priority alternates behind same-country matches instead
  of being excluded outright. Same-named channels for different countries (for example a
  `CANADA` and a `UK` channel both named "CNN") are now matched separately rather than
  bleeding into each other. The completion summary reports how many groups the filter
  actually engaged on, so a setting that quietly does nothing is visible again.
- **OTA broadcast channels are now exempt from Restrict Matching To Same Country (bug-161).**
  Several US state codes are also ISO-2 country codes (CA, IN, AL, AR, CO, IL), so a US
  locals group labelled `IL: CHICAGO WGN` or `AR: LITTLE ROCK` was read as foreign against
  a US OTA channel and its own streams were dropped. OTA channels are matched by FCC
  callsign, not by name or group, so the country filter never contributed anything for them
  and only created this collision. A blanket US-state denylist was considered and rejected:
  `CA:` is a genuine foreign marker in the reporter's own feed, and denylisting it would
  break the fix this filter exists for. OTA channels now skip the filter entirely, including
  the channel-group key, which is no longer country-qualified for them.
- **Known limitation, documented rather than special-cased: Channel Database = All weakens
  country detection.** With every database enabled, a channel name that exists in several
  of them with disagreeing countries (CNN matches BR/CA/ES/NL/UK/US, TNT matches BR/MX/US,
  USA Network matches CA/US) is ambiguous, so the database signal is correctly refused and
  the filter is skipped for that channel rather than guessing. This is intentional: the
  filter works best with a single Channel Database selected, and the help text now says so.

### Note on ordering parity between actions
- Match & Assign and Preview apply same-country-first ordering to every channel the filter
  engages on, independent of zone routing (`_finalize_streams`, unconditional). Sort's
  reorder previously only applied that ordering to channels that were also zone-routed
  (`_streams_for_channel` was gated on zone membership), so a lone marked-zone channel with
  no opposite-zone sibling (for example a standalone `STARZ Encore (W)`) would revert to
  non-country ordering on a scheduled Sort. `_streams_for_channel` now applies the
  same-country-first partition unconditionally, with zone affinity layered on top only when
  the channel is also zone-routed, closing that gap.

## v1.26.1992013 (July 18, 2026)

### Fixed
- **Sort Streams ignored "Prioritize Quality" (bug-139).** With the setting ticked, the
  Sort Streams action still ordered alternates by M3U source first and quality only within
  each source — a channel with nine streams came out grouped three-by-three by provider.
  The toggle was read from settings in exactly one place, `load_process_channels_action`,
  which cached it on the plugin instance; Sort never calls that action, so the comparator's
  `getattr(..., False)` default silently won every time. Match & Assign and Preview were
  unaffected because both load channels first. Sort now resolves the setting itself, from
  the live settings, and logs which ordering it applied so this is visible in the logs
  rather than only in the resulting stream order.
  Thanks to the reporter for the screenshot that made the three-by-three grouping obvious.

### Added
- **Keep Same-Named Streams From One Source (bug-140, opt-in, default off).** Some providers
  publish several genuinely different feeds under one identical name in a single M3U account
  (a reporter had four distinct `DAZN F1` streams, all named exactly that). Duplicate
  detection keys on name plus source, so three of the four were discarded and the channel
  got a single stream — while the same provider's `Dazn Mundial 1..4` matched all four,
  purely because those were numbered. Enabling this setting adds the stream URL to the
  duplicate key, so distinct feeds sharing a name are all assigned as failover alternates.
  True duplicates (same name, same source and same URL) still collapse, and identically
  named streams from *different* sources are still kept either way. Off by default, so
  existing setups are unchanged until the setting is ticked.

## v1.26.1972151 (July 16, 2026)

### Added
- **Regex pre-processing for stream names (issue #36).** Providers embed junk in stream
  names that defeats fuzzy matching — decorative glyphs, invisible padding, bouquet
  prefixes, badges — and each fix so far (box-bar strip, zero-width strip, mid-name tag
  spacing, Custom Ignore Tags) covers one known shape. **Stream Name Regex Rules** is a
  general escape hatch: a JSON list of `[find, replace]` regex pairs, applied in order to
  stream names before normalization and Custom Aliases, so a new provider quirk no longer
  needs a plugin release. It affects matching only — stream names in Dispatcharr are never
  modified, and quality sorting, zone routing, country restriction, and duplicate detection
  all continue to read the original name (a rule that strips a country prefix for matching
  purposes can't also blind country detection or collapse two genuinely distinct failover
  streams together). Group labels (Selected Groups / country restriction) are out of scope —
  rules only ever touch stream names.
  A new **🧪 Test Regex Rules** action previews the effect against every currently-loaded
  stream without changing anything: per-rule status, an N-of-M changed count, and up to 20
  before → after samples with invisible characters escaped so they're actually visible.
  **Validate Settings** also reports a one-line summary (`N ok, M rejected`), with full
  per-rule detail in the logs.
  Guardrails: patterns with a nested unbounded quantifier or alternation shape known to
  backtrack exponentially (e.g. `(a+)+`) are rejected before use; at runtime, names over 500
  characters skip pre-processing, a rule chain that grows a name past 4x its original length
  is reverted and stopped, and a regex pass is capped at 5 seconds cumulative — a bad rule
  degrades gracefully (and is reported) instead of freezing a worker.
  Thanks to the issue #36 reporter for the flagship example (an invisible zero-width space
  wrapped around a decorative block glyph, `UK ▎BBC 1 FHD`).

## v1.26.1971200 (July 16, 2026)

### Fixed
- **Dispatcharr still crashed (504 / UI hang) when zapping channels with a schedule
  configured — now fixed at the deeper layer (bug-136, follow-up to bug-127).** The
  bug-127 fix made scheduler re-arming a no-op, but its bookkeeping lived in module-level
  variables, which only survive plugin *re-instantiation*. On some installations
  Dispatcharr's plugin loader additionally **re-imports the plugin module** on nearly
  every streaming event (a reload loop in Dispatcharr itself: reacting to a stale
  `.reload_token` re-touches it, so with more than one worker the force-reload never
  converges — one plugin install/update can start it). Each re-import wiped the
  bookkeeping, so every channel zap silently started a NEW background scheduler thread
  and orphaned the old one — accumulating threads until the web workers starved and
  nginx returned 504, while streams kept playing. Scheduler state now lives outside the
  plugin module where the loader's reload cannot wipe it: re-arming after a module
  re-import finds the live thread and does nothing, stopping works across re-imports,
  and a genuine plugin update or schedule/settings change still restarts the thread.
  If you had a schedule configured and saw the UI die during channel surfing on
  1.26.1960020, this release is for you. (An upstream bug report about the reload loop
  itself is included in `docs/`.)
- **A typo in Scheduled Times (e.g. `0330 0445` — space instead of comma) no longer puts
  every request on the slow path.** An unparseable schedule now settles as "scheduler
  off" instead of being retried on every request.
- **Settings changes now reach an already-running schedule.** Changing e.g. the Channel
  Profile without touching the times used to leave the scheduled run firing with the old
  settings until restart; any settings change now restarts the scheduler thread with the
  fresh configuration.
- **Clearing the schedule while a scheduled run is in flight no longer taxes later
  requests.** The stop now releases the thread immediately (it exits on its own at its
  next check) and logs a distinct warning instead of a misleading "stopped".

## v1.26.1960020 (July 15, 2026)

### Fixed
- **East/West zone routing now covers lone unmarked channels, and understands Pacific
  (bug-132).** A channel like "Cinemax" (unmarked = national/East feed) with no East/West
  sibling was left un-routed, so the quality sort could put a West-coast stream first —
  viewers got the feed 3 hours behind. Zone ordering now also applies to any unmarked
  channel (East/national streams lead, West last), while lone *marked* channels are still
  left alone. A Pacific marker (`PACIFIC`, `(Pacific)`, `(PT)`) now counts as West, since a
  US premium channel's West feed is its Pacific-time feed.
- **Dispatcharr web UI 504 / crash when zapping through channels, with a schedule
  configured (bug-127).** Symptom: switching channels made the Stats page show
  "Unnamed Channel" then `Failed to retrieve channels by UUIDs: 504`, and the UI became
  unusable until a container restart. Cause: since the scheduler began arming from
  `__init__` (bug-065), and Dispatcharr re-instantiates the plugin on nearly every
  request, each channels API call was stopping and relaunching the background scheduler
  thread under a global lock — which, with a schedule set, serialized requests until
  nginx timed out. Scheduler arming is now idempotent: re-arming with an unchanged
  schedule does nothing, so ordinary channel activity no longer touches the scheduler.
  Only affected users who had a schedule configured; changing the schedule in the UI
  still takes effect immediately.
- **Streams with a quality tag in the MIDDLE of the name never matched (bug-126).** A stream
  like `UK ▎SKY NEWS FHD ◉ rec` failed to match the channel `Sky News`, while the `HD` and `SD`
  variants of the very same channel matched fine. Removing a quality tag also removed the spaces
  on both sides of it, gluing the surrounding words together: `SKY NEWS FHD rec` normalized to
  `SKY NEWSrec` (and `CNN [HD] USA` to `CNNUSA`). Tags at the end of a name were unaffected,
  which is why only the mid-name variants broke.
- **Custom Ignore Tags could not remove the leftover token.** Because ignore tags are applied
  after normalization and single-word tags match on word boundaries, `rec` could never match
  inside the glued `NEWSrec` — so adding it to the tag filter appeared to do nothing. With the
  glue fixed, a `rec` ignore tag now normalizes the stream to `SKY NEWS` and it matches at 100%.

Shared-matcher-core change, re-vendored to all four plugins. Note that a provider badge such as
`rec` is still a real leftover token: add it to **Custom Ignore Tags** to strip it (the `◉` glyph
itself is already removed automatically, so use `rec`, not `◉ rec`).

## v1.26.1931038 (July 12, 2026)

### Fixed
- **Web UI hang / `504 Gateway Time-out` after running Match & Assign (bug-117).**
  Long matching jobs could run **inline in the HTTP request**, which freezes an entire
  Dispatcharr uWSGI worker: uWSGI runs gevent with `gevent-early-monkey-patch`, so the
  matcher's CPU-bound loop never yields and blocks every request on that worker — not just
  its own. Symptom: the web UI dies and login stops responding, while live streams keep
  playing normally.

  The sync-vs-background gate was mis-calibrated in two ways. Its 25-second threshold was
  chosen for "the typical 30s gunicorn worker timeout", but Dispatcharr runs uWSGI behind
  nginx (`proxy_read_timeout` 300s). And the runtime estimate is optimistic — the
  0.8s-per-channel-group constant measured ~3.4x too low in the field (a 29-group job
  estimated at 23s actually took 1m18s), partly because the estimate is sized from the
  *previous* run's cached channel set, so changing the selected group/category is invisible
  to it.

  The decision is now `_should_run_sync()`, gated by `SYNC_THRESHOLD_SECONDS` (5s) and a new
  `ETA_SAFETY_FACTOR` (4.0), so only a trivial single-group job runs inline; everything else
  — including a job whose size cannot be determined — runs in the background and reports via
  the usual toast/webhook. Regression tests: `tests/test_sync_dispatch.py`.

  Note: background runs still occupy a worker for their duration. Moving matching off the
  uWSGI event loop entirely (Celery dispatch and/or cooperative yields) is tracked as
  follow-up work.

## v1.26.1861801 (July 5, 2026)

### Added
- **Auto-match after M3U refresh (opt-in).** New `Auto-match after M3U refresh`
  setting. When enabled, Stream-Mapparr runs Match & Assign automatically after
  each Dispatcharr M3U refresh (subscribes to the `m3u_refresh` connect event via a
  hidden `on_m3u_refresh` action). Requires a Profile to be selected. Per-account
  refresh events are coalesced: the match runs synchronously under a cross-worker
  `fcntl.flock`, and a dirty-flag marker triggers a rerun so accounts that finish
  during an in-flight match are not dropped (the loop always terminates, since
  refresh events are finite). Inert on Dispatcharr < 0.27, so the minimum version
  is unchanged.

## v1.26.1820605 (July 3, 2026)

### Strip invisible zero-width characters before matching (bug-105 / issue #36)

A user's IPTV provider injected a box-block glyph (`▎`, U+258E) padded with **invisible
zero-width characters** into stream names (e.g. `UK ␣<ZWSP>▎<ZWSP>BBC 1 FHD`), and almost
nothing from that provider matched. The visible block glyph was already dropped, but the
surrounding zero-width chars were not: `normalize_name` never removed Unicode **format
characters** (category `Cf` — ZERO WIDTH SPACE U+200B, ZWNJ/ZWJ, WORD JOINER U+2060, BOM
U+FEFF, SOFT HYPHEN, bidi marks). They are not matched by `\s` and are not in
`_DECORATOR_CATS`, so they survived the whole pipeline (output `"​ ​BBC 1"`) and
poisoned the fuzzy match. Pasting the character into **Ignore Tags** could not fix it.

- **Fix (`matching_core.py`).** Added a category-`Cf` strip at the very top of
  `normalize_name`: `name = ''.join(c for c in name if unicodedata.category(c) != 'Cf')`.
  Characters are **removed** (not replaced with a space) because they are zero-width — a
  ZWSP inside `BB<ZWSP>C` must yield `BBC`, not `BB C`. Edited the canonical
  `_shared/matching_core.py` and re-vendored byte-identically to all four plugins;
  **golden baseline unchanged** (the corpus contains no `Cf` chars), parity gates green.
- Non-ASCII letters (Cyrillic `Россия`, `beИN`) are category `Lu`/`Ll`, untouched.

### OTA common-word callsign false positives — fix + core hardening (bug-098, landed on main June 29, 2026)

The OTA channel `NBC - WA Seattle (KING)` was being assigned unrelated streams whose
names merely contain the word "king": `24/7 KING OF THE HILL`, `THE KING OF QUEENS`,
`WOLF KING` (and the same class for `WHO` → `DOCTOR WHO`, `WOLF` → `TEEN WOLF`). Root
cause: a common English word that is also a real US callsign (KING/WHO/WOLF/WAVE/WOOD/
WEEK/WILL) is rescued out of `_CALLSIGN_DENYLIST` once its station loads, and the OTA
stream-assignment loops matched streams with a bare callsign **word-grep** rather than the
confidence ladder.

- **Stream-side corroboration (`plugin.py`).** New `_callsign_needs_corroboration` +
  `_callsign_corroborated`: when an OTA channel's callsign is a common word, a candidate
  stream must corroborate the station — a parenthesized `(KING)` / suffixed `KING-TV` form,
  or the FCC `network_affiliation` (e.g. `NBC`), or `community_served_city` (e.g. `SEATTLE`).
  Both OTA assignment paths (`_match_streams_to_channel`, `match_us_ota_only`) apply it.
  Non-common-word callsigns (WFTV/WABC) keep the fast bare-word path.
- **Channel-side gate (`plugin.py`).** `_resolve_ota_callsign` now requires a common-word
  callsign to be a HIGH-confidence extraction (parenthesized/suffixed/end) before a channel
  is treated as OTA — so a non-station channel like `24/7 KING OF THE HILL` no longer resolves
  to KING-TV and grabs its streams; it falls through to fuzzy matching on its own name.
- **Shared core hardening (`matching_core.py`).** `_compute_callsign_with_confidence` no longer
  rescues a denylisted word at end-of-name (P3), and rescues it at the loose path (P4) ONLY in
  OTA branding context — immediately followed by a channel number (new `_OTA_NUMBER_CONTEXT`).
  Branded `KING 5` / `WAVE 3` / `WOOD TV8` / `WHO 13` survive; `King of the Hill` / `Doctor Who`
  / `Wolf King` extract nothing. Edited the canonical `_shared/matching_core.py` and re-vendored
  byte-identically; **golden baseline unchanged** (no regen). This makes the core robust by
  default so a future re-vendor that drops a subclass override can't reintroduce the bug.

Validated against 18,893 live streams + the live channel assignments; regression tests added
to `tests/test_ota_callsign_fallback.py`. Merged to `main` as PR #39 (`1.26.1802306`).

---

## v1.26.1791529 (June 29, 2026)

### Shared matcher core migration (landed on main June 28, 2026)

The copy-pasted, drifting `fuzzy_matcher.py` is retired. The pure matching primitives
(`normalize_name`, `calculate_similarity`, `process_string_for_matching`, the callsign
ladder, the regex tables) now live **once** in a shared core, `<workspace>/_shared/
matching_core.py`, vendored **byte-identically** into the inner folder as `matching_core.py`.
This plugin's `FuzzyMatcher` now **subclasses `FuzzyMatcherCore`** and keeps only its
plugin-specific layer (zone routing, OTA callsign resolution, channel-DB loading).
Stream-Mapparr was the migration canary. Matcher fixes now go to the shared core (edit
`_shared/matching_core.py`, re-vendor with `scripts/sync_core.py`, regenerate the golden
baseline if behavior changed) — no more hand-porting a fix to four copies.

- **Hash-pinned + gated.** The vendored core is sha256-pinned in `scripts/core_manifest.json`
  and enforced by a parity gate (`tests/test_core_parity.py`) plus a golden gate
  (`tests/test_matcher_golden.py`) in CI; `.gitattributes` pins `matching_core.py` to LF so a
  CRLF checkout can't change the hash. `matching_core.py` is kept out of `bump_version.py`
  stamping. **Deploy `matching_core.py` with the code** — `fuzzy_matcher.py` imports
  `FuzzyMatcherCore` from it, so the plugin won't load without it.
- **`strip_bare_region` opt-in.** Stripping bare time-zone region words (Pacific/Central/
  Mountain/Atlantic) for scoring is now a class-attr opt-in (`_STRIP_BARE_REGION`); the core
  default leaves them in, preserving Stream-Mapparr's bug-066 behavior (off here). Lineuparr /
  EPG-Janitor opt in.
- **`calculate_similarity` `>= min_ratio` gate.** The early-termination parameter is now
  `min_ratio`, and rapidfuzz's `score_cutoff` is replaced by a Python `>= min_ratio` gate
  applied identically on both code paths (a score landing exactly on the cutoff is kept;
  below-cutoff is zeroed on both). No change to live match decisions.

### Matching & normalization (landed on main June 25, 2026)

Three matcher robustness fixes ported from Lineuparr (PR #13). `calculate_similarity`
was NOT touched: Stream-Mapparr was already canonical (`1 - distance / max(len)`,
rapidfuzz `Levenshtein.normalized_similarity`) and is the reconciliation reference
alongside EPG-Janitor.

- **Non-ASCII names no longer collapse to empty in `process_string_for_matching`.**
  The matching-string builder NFKD-folds, then keeps any `char.isalnum()` (alphanumerics
  of any script) instead of the old ASCII-only `a-z0-9` filter. Cyrillic / CJK / Arabic
  names previously reduced to `''`, which compared as a false **100% match** against any
  other all-non-ASCII name; they now survive and match on their actual characters.

- **Leading box-bar bouquet tags are stripped in `normalize_name`.** A new
  `_LEADING_BAR_TAG_RE` removes a leading `┃…┃` / `│…│` provider/bouquet tag
  (`"┃CANAL+┃ NPO 1"` → `"NPO 1"`). Box bars never occur in real channel names, so the
  strip is always safe and also covers leading `┃XX┃` country/source tags.

- **Box-bar delimiters added to `GEOGRAPHIC_PATTERNS`.** `┃` (U+2503) and `│` (U+2502)
  are now accepted as colon-equivalents after a 2-3 letter code (`"NL┃ NPO 1"` → `"NPO 1"`)
  and as matched pairs (`┃XX┃` / `│XX│`, matched pair only so a stray `|US┃` is left alone).
  Stream-Mapparr has no `PROVIDER_PREFIX_PATTERNS` list, so only `GEOGRAPHIC_PATTERNS` changed.

Full local suite green: **243 passed**.

---

## v1.26.1761110 (June 25, 2026)

**Type**: Packaging hotfix. No functional code change — a version-only
re-release of v1.26.1751210 with a correctly-built release zip.

### Fixed

- **Install fails with "missing plugin.py or package __init__.py" (bug-087).**
  The v1.26.1751210 release zip was packaged on Windows with a tool that writes
  ZIP entry paths using backslash (`\`) separators (PowerShell `Compress-Archive`
  / .NET Framework `ZipFile.CreateFromDirectory`). The ZIP spec mandates forward
  slashes; on Dispatcharr's Linux host the backslash is a literal filename
  character, so every entry extracted as a flat file (`Stream-Mapparr\plugin.py`)
  with no real package directory — failing both direct installs and the Plugin
  Hub (external `source_url` mode re-hosts this zip, and only re-fetches on a
  version bump, so a new version was required to fix the marketplace). The zip is
  now built with forward-slash separators and verified before upload.

### Added

- **`scripts/validate_zip.py` + CI gate.** A release-zip validator that parses the
  raw central-directory bytes for backslash separators (Python's `zipfile`
  normalizes them away on read, hiding the defect), confirms the package root, and
  rejects dev junk. Wired into `.github/workflows/ci.yml` to validate any committed
  release zip. The same guard was ported across the plugin cohort.

---

## v1.26.1751210 (June 24, 2026)

**Type**: Feature + bugfix release. Zone-aware East/West stream routing and a
multi-worker scheduler-dedup fix — both verified live on the container (the
scheduled run was test-fired and confirmed to run exactly once). Two independent
QA passes plus a `/simplify` quality pass across the changes.

### Fixed

- **Scheduled run no longer fires once per worker (bug-069).** Dispatcharr runs
  several worker processes; after the bug-065 fix each armed a scheduler, so the
  05:00 job ran N times (observed: 5 sort CSVs in one minute). Ported the proven
  cross-worker pattern from event-channel-managarr: a shared last-run file
  (`/data/stream_mapparr_scheduler_last_run.json`, `{HH:MM → date}`) plus an
  `fcntl.flock` guard (`/data/stream_mapparr_scheduler.lock`) that makes the
  read-check-stamp atomic. Only the worker that wins the slot runs the job; the
  rest skip before doing any work. (QA: the lock fd is closed if `flock` raises
  after `open` succeeds; a claim-loser skips only its slot, not the whole loop.)
  Harmless before for deterministic Sort, but required before scheduled Match &
  Assign (concurrent ORM writes). Degrades to a plain check-and-stamp on non-POSIX
  hosts (tests/dev). Live-verified: a test-fired slot showed one trigger + one
  "skipping duplicate run" + one CSV.

### Added

- **Zone-aware East/West stream routing (bug-068).** Distinct feeds like
  "Starz Encore" and "STARZ Encore (W)" no longer just share one quality-sorted
  pool — each routed channel's streams are re-ordered so the West channel's
  primary is a West feed and the East/default channel's primary is an East/generic
  feed. `FuzzyMatcher.extract_zone()` derives WEST/EAST/DEFAULT from `(W)`/`(E)`/
  `(WEST)`/`(EAST)` and bare `WEST`/`EAST` words. Routing activates **only** for
  channels that share a zone-stripped base name with a different-zone sibling, so
  the common single-feed case is unchanged. Zone siblings that collapse into one
  group (same-case names) bypass `visible_channel_limit` so each zone still gets a
  channel.

  Applied consistently across **Match & Assign**, **Sort Alternate Streams**, and
  **Preview** (via a shared `_streams_for_channel` seam) — so Preview reflects the
  per-channel order the real run applies, and Sort no longer reverts the zone
  preference. _Note:_ routing **re-orders** the matched pool (per the chosen "West
  never empty, falls back to generic/East" policy) rather than partitioning it, so
  both channels carry the full pool as alternates; **Pacific** folds into the
  DEFAULT (East-like) bucket.

---

## v1.26.1742332 (June 23, 2026)

**Type**: Bugfix + feature release — restores the background scheduler, fixes a
matcher over-strip that merged distinct channels, adds IPTV-Checker-style
progress/results visibility with live notifications, and fixes Discord/Slack
webhook delivery (issue #32).

### Fixed

- **Background scheduler now actually runs (bug-065).** The scheduler armed only
  from `on_load()`, which this Dispatcharr build never invokes — while it
  re-instantiates the `Plugin` constantly. Scheduled runs had silently stopped
  for days (no `Background scheduler started` / `Scheduled scan triggered` in the
  logs; only manual runs). It now bootstraps from `Plugin.__init__()` via
  `_load_settings()`, mirroring the working `event_channel_managarr` sibling. The
  stop→start sequence is serialized with a re-entrant `_scheduler_lock` so
  concurrent construction can't orphan a scheduler thread (would otherwise
  double-fire a scheduled scan).

- **Distinct channels no longer collapse onto one another (bug-066).** Bare
  timezone words ` Pacific`/` Central`/` Mountain`/` Atlantic` were stripped as
  feed markers in `REGIONAL_PATTERNS`, so "Comedy Central" → "Comedy" (collided
  with "Comedy TV") and "The Atlantic" → "The". As bare words these are brand
  tokens far more often than US timezone feeds — they are removed from the bare
  set. Bare `East`/`West` (the canonical dual-feed suffixes) and all
  parenthesized timezone tags (`(Central)`) are kept. Surfaced from a live-DB
  audit where Starz Encore East/West and Comedy Central/Comedy TV shared
  identical stream pools.

- **Discord & Slack webhooks deliver again (bug-067 / issue #32).** Completion
  webhooks POSTed a custom JSON object, which Discord and Slack reject (HTTP 400)
  because the body lacks their required key. `_build_webhook_body` now sends the
  native shape — `{"content": …}` to Discord, `{"text": …}` to Slack
  (host-anchored detection, truncated to platform limits) — while every other URL
  keeps the generic JSON payload unchanged.

### Added

- **📊 View Check Progress** and **📋 View Last Results** actions. Progress
  (action, %, ETA) is persisted to `/data/stream_mapparr_progress.json` and the
  last completed run's summary to `/data/stream_mapparr_last_results.json` (atomic
  writes), so the view actions read accurate live/last state even though each
  action call may hit a fresh `Plugin` instance.

- **Live progress notifications.** Long-running operations now emit a "started"
  toast, periodic `% + ETA` toasts at an adaptive cadence (3s/5s/10s by job
  size), and a completion toast — generic across Match & Assign, Sort, Probe,
  OTA, and Visibility. `load_process_channels` is treated as an internal sub-step
  (no duplicate toasts).

- ~70 regression tests across `tests/test_progress_notifications.py`,
  `test_fuzzy_matcher.py`, and `test_plugin_helpers.py` (suite now 226).

---

## v1.26.1720023 (June 21, 2026)

**Type**: Bugfix release — OTA (broadcast) callsign matching restored, and a
data-loss guard for overwrite runs. Fixes bug-063 (user-reported: running
Match & Assign against US: ABC/CBS/FOX/NBC left almost every channel with no
streams).

### Fixed

- **Overwrite no longer wipes streams on a zero-match run.** In
  `add_streams_to_channels`, a channel that matched 0 streams while
  `overwrite_streams=True` previously had all its existing `ChannelStream`
  rows deleted and nothing assigned — so a run that matched nothing (wrong
  threshold, a database/callsign gap) silently emptied every channel.
  "Overwrite" now only replaces when there are actual replacement streams;
  an empty match set leaves existing streams untouched.

- **OTA affiliates match by callsign again.** OTA detection in
  `_match_streams_to_channel` depended solely on a `US_channels.json` database
  lookup, but that database carries no `broadcast`/`callsign` entries — so
  affiliates like `ABC - AL Montgomery (WNCF)` fell through to strict fuzzy
  name matching and matched nothing. New `_resolve_ota_callsign()` resolves the
  callsign from the FCC station table first, then falls back to a
  parenthesized callsign in the Dispatcharr channel name.

### Added

- **FCC station table (`networks.json`) is now loaded and used.** Stream-Mapparr
  already shipped `networks.json` (1915 US OTA stations: callsign → network /
  city / state) but never loaded it. `FuzzyMatcher._load_broadcast_stations()`
  (ported from Channel-Maparr) now indexes it into `channel_lookup` on every
  load, giving authoritative callsign validation. `_build_us_callsign_database`
  (used by `Match US OTA Only`) is repointed from the empty `US_channels.json`
  to `networks.json`, reviving that action. **`networks.json` is now part of the
  deploy file set** (it was missing from the container entirely).

- 19 regression tests in `tests/test_ota_callsign_fallback.py`.

---

## v1.26.1650116 (June 13, 2026)

**Type**: Maintenance — plugin manifest cleanup (no runtime behavior change).

### Internal

- **`plugin.json` settings manifest de-drifted.** The static `fields` array had gone stale: it still listed the removed `timezone` setting and was missing `custom_aliases` plus the audio / throughput / webhook fields. `plugin.py` defines settings dynamically via the `Plugin.fields` property (the single source of truth, which Dispatcharr always uses when present), so the static array is now intentionally `"fields": []` with an explanatory `_fields_note` — mirroring the Lineuparr convention so it can't drift again. No runtime or settings-form change; the published Plugin Hub entry now shows accurate metadata.

---

## v1.26.1650009 (June 13, 2026)

**Type**: Feature + bugfix release — matcher robustness (stylized-Unicode / emoji / resolution-marker normalization), Phase-1 channel-name alias matching, Dispatcharr-sourced timezone, multi-source stream dedup, CSV source labeling, plus the project's first automated test suite & CI. Consolidates the work shipped across `1.26.1641824`–`1.26.1650009`.

### Matching & normalization

Three normalization passes were added to the top of `FuzzyMatcher.normalize_name` so stylized stream names match their plain channel names. Each was validated by an old-vs-new corpus diff over the real ~54k-name stream pool **and** all channel databases, asserting **0 harmful changes** (no real ASCII or non-Latin name altered).

**Stylized-Unicode decoration stripping** (`bug-048`):
- Streams decorate names with stylized-Unicode tier/format markers — superscripts (`RK: WEATHERNATION ᴿᴬᵂ`, `… ⁶⁰ᶠᵖˢ`, `… ⱽᴵᴾ`, `… ³⁸⁴⁰ᴾ`), Latin small-caps (`… ꜰʜᴅ`), and bullets (`◉`). The ASCII tag regexes couldn't see them, so `RK: WEATHERNATION ᴿᴬᵂ` never matched channel **WeatherNation** (0 matches).
- **Fix**: `normalize_name` now drops whole tokens that are pure stylized decoration, then NFKD-canonicalizes the rest. Decoration is detected by Unicode character **name** (`SUPERSCRIPT` / `SUBSCRIPT` / `SMALL CAPITAL` / `MODIFIER LETTER`), **not** hard-coded code-point ranges — real markers fall outside the obvious blocks (small-cap `H`=U+029C, modifier `V`=U+2C7D). Collision-safe (ASCII `Gold`/`VIP` untouched) and non-Latin-safe (Arabic/Cyrillic/CJK preserved). Runs unconditionally; punctuation-glued ornaments (`◉:`, superscript `HD/RAW`) are handled too.

**Emoji-as-letter substitution** (`bug-051`):
- Some streams use an emoji **as a letter**: `beIN SP⚽RTS` / `Sp⚽rts` (the soccer ball stands in for `o` = SPORTS, the beIN family, ~682 names). Previously the ball became a space (`sp rts`) and never matched `sports`.
- **Fix**: `normalize_name` maps an emoji to the letter it replaces **only when flanked by ASCII letters** (`SP⚽RTS`→`SPORTS`), and strips emoji used purely as decoration (`♬`, `☾`, standalone `⚽`, and zero-width `U+FE0F`/ZWJ). Recovers the base `beIN Sports` feed when its streams are present in the selected sources.

**Numeric resolution-marker stripping** (`bug-055`):
- Resolution tags the keyword quality patterns missed — `3840P`, `2160P`, `1080P`/`1080i`, `720P` — are now stripped via `RESOLUTION_PATTERNS` (`\b\d{3,4}[pi]\b`, gated by quality stripping, applied **before** the keyword patterns to avoid space-gluing). Requires the `p`/`i` glued to the digits, so bare numbers and single-digit channel numbers (`Channel 4`, `Studio 1080`) are untouched.

**Matcher score depended on whether `rapidfuzz` was installed** (`bug-026`):
- `FuzzyMatcher.calculate_similarity` had two implementations — a rapidfuzz fast path returning `1 - distance / max(len)`, and a pure-Python fallback returning `(len1 + len2 - distance) / (len1 + len2)`. They disagreed: at threshold 95, `Fox Sports 1` vs `Fox Sports 2` scored **0.917** (rapidfuzz) vs **0.958** (pure-Python), flipping the match decision.
- **Fix**: the pure-Python branch (and its early-termination bounds) now use `1 - distance / max(len)`, matching rapidfuzz exactly. Production runs the rapidfuzz path, so live behavior is unchanged — only the no-rapidfuzz fallback was corrected. Enforced by an automated parity test.

### Features

- **Phase-1 channel-name alias matching**: an exact-normalized alias layer (`FuzzyMatcher.alias_lookup` + a built-in US alias table) force-includes known aliases into a channel's matches, independent of the fuzzy threshold. A new **Custom Aliases** setting accepts a JSON object of additional `"channel": ["alias", …]` mappings (merged with the built-ins; invalid entries are logged and skipped).
- **Timezone now follows Dispatcharr's global setting**: the plugin's own *Timezone* dropdown was **removed**. Scheduled runs read the timezone from Dispatcharr (`CoreSettings.get_system_time_zone()`), validated via `pytz`, with a `UTC` fallback. One less setting to keep in sync.
- **CSV stream-source labeling**: every stream name in a CSV export is now tagged with its M3U source (e.g. `GO: CNN [provider.tv-alt1]`), so identical names from different providers are distinguishable in reports.
- **Multi-source stream dedup** (GitHub #28 / #29): deduplication is keyed on `(name, m3u_account)`, so the same channel name from **different** providers both survive (multi-source failover); only true same-source duplicates collapse. Runs after the quality sort, so the kept copy is the best one.
- **Norwegian (NO) channel database** (GitHub #30).

### Internal & tooling

- **First automated test suite** (`tests/`, **176 passing**): `fuzzy_matcher` matching/normalization (incl. the three new normalizers, with collision/non-Latin guards), `plugin.py` pure helpers (via a Django-stubbing conftest), channel-database schema validation, and version-sync. Cases are regression locks derived from the bug history — every fix above ships with one.
- **CI** (`.github/workflows/ci.yml`): py_compile + version-sync + database validation + pytest on every push/PR, with a least-privilege `permissions` block and `pytz` installed for the timezone tests.
- **Pre-commit gate** (`.githooks/pre-commit`, opt-in) and helper scripts (`scripts/check_version_sync.py`, `scripts/validate_databases.py`).
- **`docs/DEVELOPMENT.md`** + design specs/plans under `docs/`.
- **Deploy process corrected**: `plugin.json` mtime hot-reload proved unreliable in practice — always `docker restart dispatcharr` after copying, and copy **every** changed file (incl. `fuzzy_matcher.py` and new modules like `aliases.py`).

### Notes
- `fuzzy_matcher.py` bumped to **v26.165.0009**.
- The three normalization fixes are matcher-shared; port guides for the sibling plugins (Channel-Maparr, EPG-Janitor, Lineuparr, Metadata-Trackarr) are kept as local `MATCHER-NORMALIZATION-PORT.md` references.

---

## v1.26.1511211 (May 31, 2026)
**Type**: Bugfix release — numeric-sibling false-positive in fuzzy matcher.

### Bugfix

**Same-prefix numbered channels false-match at threshold 95** (e.g. `Fox Sports 1` pulling in `Fox Sports 2` streams):
- Under Stage 3 token-sort Levenshtein, the discriminating digit is a single-character edit. With long shared prefixes the score sails past threshold — `"1 fox sports"` vs `"2 fox sports"` is edit-distance 1 over total-length 26 = **96.15%**, above the default 95.
- A numeric-token discriminator guard already existed inline in `plugin.py:2329` but not in the two public `FuzzyMatcher` methods, so every caller routed through `fuzzy_match` / `find_best_match` was unprotected.
- **Fix**: mirror the guard into `fuzzy_matcher.fuzzy_match` (all three stages) and `fuzzy_matcher.find_best_match`. When the normalized query contains digit-only tokens, candidates must (a) have at least one digit token and (b) share at least one with the query. Queries without digits are unconstrained (no behavior change for the common case).
- Math sanity: `Channel 4` vs `Channel 4K` is safe because `4K` is stripped by quality patterns before this code sees it. `ESPN 2 HD` vs `ESPN HD` (digit-asymmetric) now correctly rejects.

### Notes
- `fuzzy_matcher.py` bumped to **v26.151.1208** (was 26.095.0100).
- **Stale data caveat**: pre-existing wrong assignments from earlier runs (ESPN2/ESPN+, C-SPAN2/C-SPAN3, FS1/FS2, Discovery Turbo +1) are not cleaned up by this fix. Run `add_streams_to_channels` with `overwrite_streams=true` to re-match and replace polluted assignments.
- QA-reviewed (`pr-review-toolkit:code-reviewer`): zero blocking findings.

---

## v1.26.1362122 (May 16, 2026)
**Type**: Feature + bugfix release — audio-aware stream sorting (fixes GitHub #27) and profile-dropdown loading fix (fixes GitHub #26).

### Bugfixes

**Cannot load channels — "validation failed" when no profiles exist** (fixes GitHub #26):
- The Channel Profile dropdown built a placeholder option with a blank `value` when the Dispatcharr instance had zero `ChannelProfile` rows. Dispatcharr's plugin-field serializer rejects blank option values (`This field may not be blank`) and **dropped the entire `profile_name` field**, so affected users could never select a profile and every run failed with an opaque "Cannot load channels - validation failed."
- The placeholder now uses a non-blank `_none` sentinel; all five `profile_name` read paths (`_validate_plugin_settings`, `load_process_channels`, the secondary load path, `sort_streams`, `probe_throughput`) normalize `_none` back to "not configured".
- `load_process_channels` now surfaces the specific failed validation check (e.g. `Cannot load channels - Profile Name: Not configured`) instead of the generic message.

### Features

**Audio priority dimensions in the quality sort** (addresses "two equal-resolution streams, one 5.1 one stereo" — surround should win):
- Two new opt-in settings, each a comma-separated list ordered most-preferred-first, left to right:
  - `audio_channels_priority` (e.g. `7.1, 5.1, stereo, mono`)
  - `audio_codec_priority` (e.g. `eac3, ac3, aac, mp2`)
- Matching is **case-insensitive substring**. Anything not listed (or with missing audio info) sorts last.
- Audio is factored into `_sort_streams_by_quality` **after** the video resolution/FPS tier and **before** the pixel/FPS tiebreaker. Channel layout is ranked **before** codec.
- Data source is `Stream.stream_stats` (`audio_channels` / `audio_codec`, populated by IPTV Checker) — no probing is performed.

### Notes
- Both settings default to empty (disabled). When blank, the sort is unchanged — **no behavior change on upgrade**.
- Internal: priority-list parsing delegates to the existing quote-aware `_parse_tags` helper instead of a duplicate splitter.

---

## v1.26.1171629 (April 27, 2026)
**Type**: Bugfix series after the v1.26.1171458 throughput-sort feature went live.

### Bugfixes (rolled up from 1171545 → 1171547 → 1171558 → 1171604 → 1171629)
- **`timezone.utc` removed in Django 5** — the probe action used `datetime.now(timezone.utc)` from `django.utils.timezone`. Switched to `timezone.now()` (Django's aware-UTC) and aliased the stdlib's `datetime.timezone` as `dt_timezone` for the `_is_probe_fresh` parser. Same latent bug exists at `_fire_webhook` line 2543 — left for a follow-up since it doesn't fire today.
- **Probe scope ignored `selected_groups`** — clicking *Probe Stream Throughput* with `Movies` selected pulled all 3,425 streams in the profile (45-minute estimate). Probe action now narrows to `Channel.objects.filter(channel_group__name__in=...)` like the other actions.
- **`UserAgent` model passed to `urllib.Request`** — `M3UAccount.user_agent` is a ForeignKey to a `UserAgent` row, not a string. The helper now dives into `.user_agent / .value / .string / .name` on the related instance to extract the actual UA.
- **Failed probes locked re-probing for a TTL window** — `_is_probe_fresh` returned True when a cache entry had a fresh timestamp but `throughput_mbps == None`. After the all-failures run, the entire group was un-re-probable for 30 minutes. Now: any null-mbps entry is treated as never-fresh.
- **Tiny-fast reads no longer report fake 0 Mbps** — if a probe returns under 64 KB in under 1 second, we record null instead of computing a tiny denominator-driven Mbps. Also prepares for HLS-aware probing (`.m3u8` playlists fall in this band today).
- **Probe failures elevated to WARNING** — exception class + message are logged so an "all probes failed" run is diagnosable from normal log output.
- **Sort CSV gains `tiers`, `throughput_mbps`, `edge_ips` columns** — semicolon-joined, indices aligned with `stream_names`. Lets you eyeball which sources got demoted by throughput vs which were simply lower resolution.

### Verified end-to-end on real STL OTA streams
- 33 streams probed, 31 measured. Edge IPs visible (`206.53.1.100`, `213.178.142.x`, etc.).
- KDNL (ABC) had three sources at 0.00 / 8.81 / 13.05 Mbps on three different edges — the broken one was correctly demoted from equal-rank to `insufficient` in the live sort.
- KMOV (CBS): 5 healthy + 1 marginal + 1 unknown + 3 insufficient — tiers slot in exactly as the spec describes.

---

## v1.26.1171458 (April 27, 2026)
**Type**: Feature Release — throughput-based stream sorting.

### Features

**Measured-throughput sort dimension** (addresses the "two 720p60 streams, wildly different real bitrate" problem):
- New `probe_throughput` action: opens a short HTTP GET to each stream currently assigned to a channel in the selected profile, sums bytes over a fixed window (default 8s), and records Mbps + final-URL host (`edge_ip`) in `/data/stream_mapparr_throughput_cache.json`.
- Probes are **serialized per M3U account** with a 1-second per-account gap and a global cap of `probe_rate_per_minute` (default 6).
- Cached probes are reused for `probe_cache_ttl_minutes` minutes (default 30); only stale or missing entries are re-probed.
- A tier dimension is **prepended** to the existing `_sort_streams_by_quality` sort key:
  - `healthy` (≥ nominal × 1.5), `marginal` (≥ nominal × `bitrate_safety_margin`), `unknown` (no fresh probe), `insufficient` (below margin).
  - When all candidates are `unknown`, the prepended dimension collapses and the existing resolution/FPS/M3U-priority order is preserved — feature degrades cleanly if no probes have run.
- Nominal bitrate is estimated from `stream_stats.width/height/source_fps` against a heuristic table (1080p60 ≈ 6 Mbps, 720p60 ≈ 4, etc.) — `PluginConfig.NOMINAL_BITRATE_TABLE`.

### New settings (additive; defaults preserve current behavior when probes haven't run)
- `enable_throughput_sorting` (bool, default `true`)
- `probe_duration_seconds` (default `8`)
- `probe_cache_ttl_minutes` (default `30`)
- `probe_rate_per_minute` (default `6`)
- `bitrate_safety_margin` (default `1.10`)

### Notes
- Probing is opt-in per run via the new action button — sort never blocks on a probe; it always reads the cache.
- Cache file: `/data/stream_mapparr_throughput_cache.json`. Per-stream entry: `{throughput_mbps, throughput_measured_at, edge_ip, nominal_bitrate_mbps, probe_duration_s}`.
- Real-time mid-stream degradation detection is explicitly **out of scope** — that's a ts_proxy concern.

---

## v1.26.1082140 (April 18, 2026)
**Type**: Feature + Performance + UX Release. Version scheme switches to calver (`1.MAJOR.DDDHHMM`, UTC day-of-year + HHMM) to match the Lineuparr / Channel-Mapparr / EPG-Janitor / IPTV Checker cohort. Use `Stream-Mapparr/bump_version.py` to keep `plugin.json` and `plugin.py` versions in sync.

### Features

**Zone-based channel variants** (closes #25):
- Channel JSON databases support a new `"zones": ["East", "West"]` array on premium channels.
- The loader expands each zoned entry into per-zone variants at load time (`FX` → `FX East`, `FX West`) via `FuzzyMatcher._expand_zones`.
- Non-list / empty / duplicate zone values are handled safely (warning logged; case-insensitive dedup).
- 33 major US cable networks pre-populated with East/West zones: FX, FXX, FXM, USA Network, Syfy, TBS, TNT, Comedy Central, A&E, AMC, Disney Channel, Disney XD, Cartoon Network, Nickelodeon, MTV, VH1, HGTV, Food Network, History, TLC, Lifetime, Bravo, E!, Freeform, Paramount Network, BET, CMT, Animal Planet, National Geographic, Oxygen, Travel Channel.
- Use **Tag Handling → Keep Regional Tags** + **Visible Channel Limit ≥ 2** to keep the zones distinct during matching.

**Country-restricted matching** (opt-in, new `restrict_matching_to_country` setting):
- When enabled, a channel only matches streams whose detected country matches the channel's group or name.
- Covers all 11 shipped country DBs with a unified alias dictionary (US, UK, CA, AU, IN, DE, FR, NL, ES, MX, BR).
- Detection handles `[US]` bracket prefixes, `USA: / USA-` punctuation prefixes (not whitespace, to avoid "IN THE NEWS" → India), and full country-name substring matching.
- Two-letter aliases only detect via bracket/prefix forms to prevent English-word collisions.

**Webhook completion notifications** (new `webhook_url` + `fire_webhook_on_completion` settings):
- POSTs a JSON summary (plugin, event, action, status, message, timestamp, counts, CSV basename, dry_run flag) to any HTTP(S) endpoint on action completion.
- Fires in a daemon thread — does not block the action return path.
- Reserved payload keys (`plugin`, `event`, `action`, `status`, `message`, `timestamp`) are never clobbered by caller-supplied details.
- Failures are logged as warnings; webhook delivery never masks a successful matching run.

### Performance

- **`bulk_create` for all ORM write paths** (`add_streams_to_channels`, `match_us_ota_only`, `sort_streams`). Collapses N serial `INSERT` round-trips into one query per channel — ~100× speedup on the write phase.
- **CSV export reuses cached match results** from the main matching loop instead of re-running the full fuzzy-match pipeline + threshold variants. Previous bottleneck was ~108 redundant matches per action; now zero.
- **ETA constant recalibrated** from `0.1 s/item` to `0.8 s/item` based on observed rapidfuzz timing (14s for 18 channels × 19k streams).
- **Hybrid sync/background dispatch**: jobs estimated under 25 seconds run synchronously from `run()` so the Dispatcharr Mantine toast fires with the real completion message. Larger jobs stay background with webhook/WebSocket signalling. Threshold chosen to stay under gunicorn's 30s worker timeout with headroom for `load_process_channels` prelude + ORM + CSV.

### UX

- Action buttons in `plugin.json` and the class-level `Plugin.actions` list gain `button_variant`, `button_color`, `button_label`, and `confirm` dialogs matching the `iptv_checker` pattern.
  - Primary matching action: filled blue.
  - Semi-destructive (modifies channels/streams): orange.
  - Destructive (deletes data): red.
  - Read-only (Validate/Preview): outline blue.
- Completion notification messages tightened to single-line plain text — better fit for Mantine toasts than the previous multi-line banners.
- `manage_channel_visibility` now joins the sync-eligible set so its completion toast fires naturally.

### Fixes

- **Manual runs were incorrectly logged as `Scheduled`**. `add_streams_to_channels_action`'s positional signature `(settings, logger, is_scheduled=False, context=None)` was being called positionally as `(settings, logger, context)`, so the UI context dict was binding to `is_scheduled` (truthy). Now called with explicit `context=` keyword.
- **`validate_settings` and `_send_progress_update` no longer dump multi-line content into the Mantine notification** — full validation detail is routed to logs, notification gets a single summary line.

### Developer

- **`bump_version.py` added** — ports the helper from `iptv_checker`, adapted for Stream-Mapparr's `PluginConfig.PLUGIN_VERSION` class-attribute style. Auto-generates calver or accepts an explicit version argument; verifies `plugin.json` and `plugin.py` stay in sync.
- **`_get_all_channels` ORM fetch extended** to include `channel_group__name` (needed for country detection). Streams already had it.
- **Hot-reload caveat**: Dispatcharr v0.23.0+ reloads plugins on `plugin.json` mtime changes, NOT on `plugin.py` changes alone. `bump_version.py` updates both files' version strings, which bumps `plugin.json` mtime and triggers reload on `docker cp`.

## v0.9.0 (April 4, 2026)
**Type**: Performance & UI Enhancement Release

### Performance Optimizations (ported from Linearr plugin)

**Levenshtein Acceleration**:
- Uses `rapidfuzz` C extension when available (20-50x faster)
- Pure Python fallback with early termination via new `threshold` parameter
- Combined effect: matching 94 channels x 3,362 streams in ~2s (was ~5 minutes)

**Normalization Cache**:
- Added `precompute_normalizations()` to cache stream name normalization once before matching loops
- `fuzzy_match()` and `find_best_match()` use cached results via `_get_cached_norm()` / `_get_cached_processed()`
- Eliminates redundant `normalize_name()` calls across all 3 matching stages
- Cache fallback uses stored ignore flags for consistency

**ETA Calculation**:
- Updated `ESTIMATED_SECONDS_PER_ITEM` from 7.73s to 0.1s to reflect actual performance

### UI Simplification

**Profile Name**: Free-text input replaced with dynamic dropdown populated from database

**Match Sensitivity**: Numeric threshold (0-100) replaced with named presets:
- Relaxed (70), Normal (80), Strict (90), Exact (95)

**Tag Handling**: Four separate boolean toggles consolidated into single dropdown:
- Strip All Tags (default), Keep Regional Tags, Keep All Tags

**Channel Database**: Per-country boolean toggles consolidated into single dropdown:
- None, individual country, or All databases

All changes are backward compatible — legacy field IDs still work as fallbacks.

### Files Modified
- `fuzzy_matcher.py` v26.095.0100: Cache system, rapidfuzz support, early termination
- `plugin.py` v0.9.0: Precompute calls, UI fields, settings resolvers
- `plugin.json` v0.9.0: Updated field definitions

### Version Compatibility
| Plugin Version | Required fuzzy_matcher |
|---------------|------------------------|
| 0.9.0 | 26.095.0100+ |
| 0.8.0b | 26.018.0100+ |
| 0.7.4a | 26.018.0100+ |

---

## v0.8.0b (March 11, 2026)
**Type**: Bugfix Release
**Severity**: HIGH (ORM Migration)

### Bug Fixed: Invalid `group_title` Field on Stream Model

**Issue**: After migrating from HTTP API to Django ORM in v0.8.0a, the plugin used `group_title` as a field name on the Stream model. This field does not exist — the correct field is `channel_group` (a ForeignKey to `ChannelGroup`). Any action that loads streams (Add Streams, Preview Changes, Load/Process Channels) would fail with:
```
Cannot resolve keyword 'group_title' into field.
```

**Root Cause**: During the ORM migration, the old API response field name `group_title` was carried over into ORM `.values()` queries, but the Django model uses `channel_group` (FK) instead.

**Fix**: Replaced `group_title` with `channel_group__name` (Django FK traversal) in two locations:
- `_get_all_streams()`: Stream data query
- `_get_stream_groups()`: Distinct stream group name query

**Files Modified**:
- `plugin.py` v0.8.0b: Fixed ORM field references
- `plugin.json` v0.8.0b: Version bump

---

## v0.7.4a (January 18, 2026)
**Type**: Critical Bugfix Release
**Severity**: HIGH (Stream Matching)

### Bug Fixed: 4K/8K Quality Tags Not Removed During Normalization

**Issue**: Streams with "4K" or "8K" quality suffixes were not matching correctly because the space normalization step was splitting "4K" into "4 K" before quality patterns could remove it.

**Example**:
- Stream: `┃NL┃ RTL 4 4K`
- Expected: Tag removed → "RTL 4" → matches channel
- Actual: "4K" split to "4 K" → patterns fail → "RTL 4 4 K" → no match

**Root Cause**: The digit-to-letter space normalization (`re.sub(r'(\d)([a-zA-Z])', r'\1 \2', name)`) transformed "4K" into "4 K" before quality patterns could match and remove "4K".

**Pattern Observed**:
| Quality Suffix | Affected? | Reason |
|---------------|-----------|--------|
| HD, SD, FHD, UHD | No | All letters, not split |
| 4K, 8K | **Yes** | Digit+letter split to "4 K", "8 K" |

**Fix**: Quality patterns are now applied BEFORE space normalization to prevent "4K"/"8K" from being broken.

**Files Modified**:
- `fuzzy_matcher.py` v26.018.0100: Moved quality pattern removal before space normalization
- `plugin.py` v0.7.4a: Updated version and minimum fuzzy_matcher requirement

---

## v0.7.3c (December 23, 2025)
**Type**: Critical Bugfix Release
**Severity**: HIGH (Unicode tag users)

### Bug Fixed: Custom Ignore Tags with Unicode Characters Not Working

**Issue**: Custom ignore tags containing Unicode or special characters (like `┃NLZIET┃`) were completely ignored during normalization, causing all channels to fail matching.

**Root Cause**: Code used regex word boundaries (`\b`) for all custom tags. Word boundaries only work with alphanumeric characters. Unicode characters like `┃` (U+2503) are not word characters.

**Fix**: Smart tag detection - only use word boundaries for pure alphanumeric tags, use literal matching for Unicode/special character tags.

---

## v0.7.4 (December 22, 2025)
**Type**: Critical Bugfix Release
**Severity**: HIGH (Matching Accuracy)

### Bug #1 Fixed: Substring Matching Too Permissive

**Issue**: "Story" matched "HISTORY" at threshold 80 because substring matching didn't validate semantic similarity.

**Fix**: Added 75% length ratio requirement for substring matches.

### Bug #2 Fixed: Regional Tags Stripped Despite Setting

**Issue**: `Ignore Regional Tags: False` didn't work - "(WEST)" was still being removed by MISC_PATTERNS and callsign patterns.

**Fix**: Conditional MISC_PATTERNS application and callsign pattern with negative lookahead for regional indicators.

---

## v0.7.3 (December 21, 2025)
**Type**: Enhancement Release

### Added FuzzyMatcher Version to CSV Headers

CSV exports now show both plugin and fuzzy_matcher versions for better troubleshooting:
```csv
# Stream-Mapparr Export v0.7.3
# FuzzyMatcher Version: 25.354.1835
```

---

## v0.7.2 (December 20, 2025)
**Type**: Bugfix Release

### Fixed: Incomplete Regional Patterns

Updated fuzzy_matcher dependency to include all 6 US timezone regional indicators (East, West, Pacific, Central, Mountain, Atlantic) instead of just "East".

---

## v0.6.x Series

### v0.6.17 - M3U Source Prioritization
Added M3U source priority ordering for stream sorting.

### v0.6.16 - Channel Loading Fix
Fixed channel loading issues with profile filtering.

### v0.6.15 - Smart Stream Sorting
Implemented quality-based stream sorting using stream_stats (resolution + FPS).

### v0.6.14 - CSV Headers Enhancement
Added comprehensive CSV headers with action name, execution mode, and settings.

### v0.6.13 - Channel Groups Filter Fix
Fixed Sort Alternate Streams ignoring channel groups filter setting.

### v0.6.12 - Sort Streams Fix
Critical fix for Sort Alternate Streams action using wrong API endpoint.

### v0.6.11 - Dry Run Mode & Sort Streams
Added dry run mode toggle, Sort Alternate Streams action, flexible scheduled task configuration.

### v0.6.10 - Lock Detection Enhancement
Added Stream model import, enhanced lock detection, manual lock clear action.

### v0.6.9 - IPTV Checker Integration
Filter dead streams (0x0 resolution) and optional scheduler coordination.

### v0.6.8 - Quality-Based Stream Ordering
Automatic quality-based stream ordering when assigning streams.

### v0.6.7 - Deduplication & Decade Fix
Stream deduplication, decade number preservation ("70s" not matching "90s"), plus sign handling.

### v0.6.3 - Numbered Channel Fix
Fixed false positive matches for numbered channels (Premier Sports 1 vs 2).

### v0.6.2 - Token Matching Fix
Fixed Sky Cinema channels matching incorrect streams.

### v0.6.0 - Major Refactor
Replaced Celery Beat with background threading scheduler, operation lock system, WebSocket notifications, centralized configuration.

---

## Upgrade Instructions

**For v0.7.4a**:
1. Replace `plugin.py` with v0.7.4a
2. Replace `fuzzy_matcher.py` with v26.018.0100
3. Restart Dispatcharr container
4. Re-run "Match & Assign Streams"

**IMPORTANT**: Both files must be updated together!

---

## Version Compatibility

| Plugin Version | Required fuzzy_matcher |
|---------------|------------------------|
| 0.7.4a | 26.018.0100+ |
| 0.7.3c | 25.358.0200+ |
| 0.7.4 | 25.356.0230+ |
| 0.7.3 | 25.354.1835+ |
| 0.7.2 | 25.354.1835+ |
