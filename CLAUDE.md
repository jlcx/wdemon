# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this project is

**wdemon** is a Wikidata edit monitor. It consumes the Wikimedia real-time EventStreams API (`recentchange` stream), filters for Wikidata edits, and applies indicator functions to flag potentially problematic changes.

## Running the monitor

```bash
# Simple monitor — prints all Wikidata changes to stdout
python main.py

# Web dashboard over flagged_events (live-updating)
python dashboard.py [--host 127.0.0.1] [--port 8000]

# Open flags ranked by triage score; --calibration checks the ranking
python triage.py [--since '7 days'] [--limit 30]
python triage.py --calibration [--since '30 days']

# Where Wikimedia's revert-risk score and wdemon disagree
python revert_risk.py [--since '7 days'] [--high 0.8] [--low 0.2]
python revert_risk.py --prune '14 days'          # drop old low scores on unflagged edits
python revert_risk.py --recheck                  # find reverts of high scores the monitor missed

# Editor edit count, registration and groups from the API, for open flags
# the revert-risk stream doesn't cover
python editor_context.py
```

`main.py` reads Wikimedia's Wikidata revert-risk stream unless `WDEMON_REVERT_RISK=0`. `WDEMON_REVERT_RISK_STORE_MIN` (default 0) skips storing scores below it, except on flagged edits.

`main.py` requires a pywikibot `user-config.py` in the same directory.

## Architecture

### Entry points
- **`main.py`** — Monitor using `pywikibot.comms.eventstreams.EventStreams` on two streams, `recentchange` and `mediawiki.revision-tags-change`, filtered to `wikidatawiki`. Prints each change, runs indicators on entity edits, and marks flags reverted when a tags-change event adds `mw-reverted`. Saves the newest event time per stream to `stream_state` (`stream_state.py`) and reconnects with `since` from the stream furthest behind (they don't replay in step) after a disconnect or restart, so downtime gaps are replayed (EventStreams keeps about 7-31 days; older gaps are clamped to 7 days and logged).
- **`main.py`** also reads `mediawiki.page_revert_risk_wikidata_prediction_change.v1` (public since July 2026, T420883): Lift Wing's revertrisk-wikidata score of each main-namespace item edit (not properties, lexemes or redirects). `handle_revert_risk` stores it in `revert_risk_scores` (`revert_risk.py`), keyed by revision, with the editor's edit count, registration time and groups at the edit, and prints a `?` line when the model and wdemon disagree on a revision it saw flagged (`RecentFlags`, in memory). mw-reverted tag events set `revert_risk_scores.reverted_at` as they do for flags, so both are judged by the same outcome. Scores can lag edits by days (46 hours in December 2026), so nothing may rely on the monitor's memory alone: `reverted_revisions` keeps every mw-reverted event for scores still to come, and flags are looked up in the database. The stream is optional: it never decides the resume point (`StreamPositions(optional=)`), and if the server refuses the connection (an unknown stream name gives 400 for all of them) the monitor goes on without it. The probability is `predicted_classification.probabilities["true"]`.
- **`dashboard.py`** — FastAPI web dashboard over `flagged_events`. Serves `dashboard.html` (single-file vanilla-JS frontend) plus `GET /api/flags?since_hours=&limit=` which returns a time-window slice with `score` extracted from `indicator_details->>'score'`, and `POST /api/recheck` (optional body `{"ids": [...]}`) which runs `recheck.recheck_flags`. The client polls every 5 s and does all indicator/user/score/status filtering and sorting locally; stat tiles are the status filter, the per-indicator bars are the indicator filter. A "Recheck active" button (and clicking a row's "active" chip) triggers the API recheck.

### Revert/correction tracking
Two complementary mechanisms resolve flags:
- **Stream-side** (`db.py`): `mark_reverts_from_tags` handles `mediawiki.revision-tags-change` events — when a Wikidata revision gains the `mw-reverted` tag (any revert method, any UI language) its flags are marked reverted. In a replay that event can arrive before the edit itself, so `RevertedRevisions` remembers it and `record_flag` stores the flag as already reverted. Stream-side `reverted_at` / `corrected_at` are the event's time, not the processing time, and an edit only resolves flags on revisions older than itself, so replayed old edits can't close newer flags. `mark_reverts` also parses recentchange edit comments, since recentchange itself has **no `tags` field**. Handled shapes: standard `/* undo:0||<rev>|<user> */` and `/* restore:0||<rev>|<user> */` summaries (language-independent; restore reverts all rows on the item with `revision_new` > the restored-to revision) and English rollback "Reverted edits by [[Special:Contributions/X|X]]". `mark_corrections` watches same-slot non-flagging edits: `bad_description` / `labels_less_consistent` (slot = item + language) and `self_reference_added` (slot = item + property; any claim edit on the slot that doesn't re-fire the indicator counts — value changed or claim removed).
- **API recheck** (`recheck.py`): batched Wikidata API checks for flags the stream missed (monitor downtime, unusual edit paths). Revert check: `mw-reverted` tag on `revision_new` (`prop=revisions`, 50/request; deleted revisions also count). Term check: refetches current label/description and marks `corrected_at` if the flagged issue is gone (`labels_less_consistent`: current label ≠ flagged bad label; `bad_description`: re-score via `indicators.score_description` below threshold). Claim check (`self_reference_added`, `known_vandalism_value`): refetches current claims once per item and dispatches on indicator via `CLAIM_CHECKS` — `self_reference_added` is corrected when no statement on the flagged property points at the item itself (property taken from `details->>'property_id'`, falling back to the `P123` token in the details string for old rows); `known_vandalism_value` when no statement on the flagged property carries `details->>'value_qid'` any more (rows without a property fall back to searching the whole item).

### Triage (`triage.py`)
One 0-100 score per flag. It starts from the indicator's smoothed share of judged flags later reverted or corrected (`indicator_rate`) and adds fixed log-odds steps (`WEIGHTS`) for editor type, `editor_patrolled` (recentchange's `patrolled` at the edit, stored on the flag), trusted groups, edit count and account age at the edit (from `revert_risk_scores`, else `editor_profiles` from `editor_context.py`, which are values now), the editor's earlier flags (reverted ones raise the score; 3+ at least a day old with none reverted or corrected lower it), extra indicators on the same revision, and the revert-risk score. Flags with no stored `editor_type` are classed by user name. Earlier flags are read once per editor and counted in Python (`_add_history`): the dashboard runs this every poll, and a per-flag SQL lookup took 13 s. The weights are guesses; `--calibration` scores judged flags with only what was known at the edit (no later reverts, no `editor_profiles` edit counts or groups) and prints the AUC of the score, the indicator alone and the revert-risk score alone. The dashboard's Triage column shows it, with the largest steps on hover.

### Indicator system (`indicators.py`)
Indicators are functions that accept a processed event dict and return either `None` (not triggered) or a dict describing the flag. They are organized in tiers by what they need:

- **Tier 1** — event data only: `ip_edit`, `temp_edit`, `large_removal` (not items emptied by a merge), `self_reference_added`, `life_dates_changed` (edits to existing P569/P570 statements; not new statements, nor reference-only or rank-only edits), `known_vandalism_value` (claim create/update whose value is a QID from `VANDALISM_MAGNET_QIDS` — a small hand-maintained set of repeat vandalism targets)
- **Tier 2** — Tier 1 + PostgreSQL DB queries via `psycopg` connection pool: `time_travel_edge` (stub), `high_wp_count_removed`
- **Tier 3** — web API calls (not yet implemented)

Edit comments name the value an edit touched even when it was removed, and join the editor's own note on after it. Indicators that flag an added value must skip removals (`_is_removal`), and ones that read a date must use `_edited_claim`, which drops the note.

All indicators have the signature `indicator(processed_event, logger=None, db_pool=None)`.

### Constants (`wd_constants.py`)
Wikidata property IDs organized by semantic role:
- `cg_rels` — causal/creative graph relationships (used to build the graph in `live_graph.py`)
- `nested_time_rels` — relationships that may carry nested date qualifiers
- `starts` / `ends` / `others` — temporal property sets for ordering checks
- `combined_inverses` — mapping of properties to their inverse properties

### Utilities (`utils.py`)
`parse_edit_comment(comment_string)` parses Wikibase-generated edit comments (e.g., `/* wbsetclaim-update:P31[[Q5]] */`) into structured dicts with keys: `action`, `property_id`, `language`, `is_standard`, `details`.

### Database (`create_tables.sql`)
PostgreSQL schema for a `flagged_events` table storing triggered indicator results. Fields include `rc_id`, `item_qid`, `event_user`, `indicator_name`, and `indicator_details` (JSONB). `record_flag` skips a row whose `(rc_id, indicator_name)` is already stored, so replays after a resume don't duplicate flags (index `idx_flagged_events_rc_indicator`). `stream_state` holds the resume position, one row per stream. `edit_lang` (language of a label, description or alias edit; NULL otherwise) and `editor_type` (`utils.editor_type`: bot from the event's `bot` flag, ip, temp for `~YYYY-` temporary accounts, registered, unknown) are stored with each flag for the report's splits. `editor_patrolled` (recentchange `patrolled`) is stored the same way. They were added later: `db.ensure_flag_columns`, run by `main.py` at startup, adds them to an existing table, and older rows have them NULL. `revert_risk_scores` and `editor_profiles` are created on first use; `revert_risk_disagreements` is a view (create_tables.sql) of model-only (score >= 0.8, no flag) and wdemon-only (flagged, score <= 0.2) revisions.

### Reports (`report.py`)
Outcomes by indicator (flags judged after `--settle`, default 1 day: reverted, corrected, still standing, share resolved, median time to revert), then the same outcomes split by editor type and by language (`--split editor,language`, the default; `none` skips them), each group's subtotal with its indicators beneath. The language split shows the `--limit` languages with most judged flags, then edits with no language. Rows from before `edit_lang`/`editor_type` existed fall back to `indicator_details->>'lang'` and to classing the user name with the same regexes as `utils.editor_type` (so their bots count as registered, and the report says how many), and the report also works on a table without the new columns. Then top users and recent unreverted flags. `--outcomes-only` prints just the outcomes sections.

## Key design notes

- Indicator functions are designed to be stateless and independently callable — pass `logger` and `db_pool` only when available.
- `wd_constants.all_times` is the union of `starts`, `ends`, and `others` property sets.
