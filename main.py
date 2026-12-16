#!/usr/bin/env python3
import csv
import logging
import os
import re
import time
from datetime import datetime, timezone

import pywikibot
from psycopg_pool import ConnectionPool
from pywikibot.comms.eventstreams import EventStreams
from indicators import (
    large_removal, self_reference_added,
    life_dates_changed, dob_first_century, bad_description,
    known_vandalism_value,
    high_wp_count_removed, labels_less_consistent, time_travel_edge,
    end_before_beginning, constraint_check_candidate,
)
from db import (
    record_flag, mark_reverts, mark_corrections, mark_reverts_from_tags,
    RevertedRevisions, ensure_flag_columns,
)
from stream_state import StreamPositions

logger = logging.getLogger('wdemon')

DB_CONNINFO = "dbname=algae"

# Tier 1 indicators — need only the event dict
TIER1_INDICATORS = [large_removal, self_reference_added, life_dates_changed, dob_first_century,
                    bad_description, known_vandalism_value]

# Tier 2 indicators — also need a psycopg ConnectionPool
TIER2_INDICATORS = [high_wp_count_removed, labels_less_consistent, time_travel_edge, end_before_beginning]

# Measurement-only — silent on stdout, persisted to a CSV file rather than
# flagged_events. Used to size Tier 3 API-call volume before committing.
MEASUREMENT_INDICATORS = {constraint_check_candidate}

ALL_INDICATORS = TIER1_INDICATORS + TIER2_INDICATORS + list(MEASUREMENT_INDICATORS)

# recentchange carries the edits; revision-tags-change tells us, in any UI
# language, when MediaWiki tags one of them 'mw-reverted'.
TAGS_CHANGE_STREAM = 'mediawiki.revision-tags-change'
# Only recentchange has a short alias; the other needs its full name (else 400).
STREAMS = ('recentchange', TAGS_CHANGE_STREAM)
# The same streams as named in each event's meta.stream. Each has its own row
# in stream_state, keyed '<prefix>:<stream>'.
POSITION_STREAMS = ('mediawiki.recentchange', TAGS_CHANGE_STREAM)
POSITION_PREFIX = 'wikidatawiki'

CONSTRAINT_LOG_PATH = "constraint_candidates.csv"
CONSTRAINT_LOG_FIELDS = ("event_ts", "rc_id", "qid", "property_id", "action", "has_qid_value")

# Wikidata entity namespaces: Item (0), Property (120), Lexeme (146),
# EntitySchema (640). Everything else on wikidatawiki — project pages, talk,
# user pages, and above all the bot-maintained Wikidata:Database reports/* —
# is not an entity edit, and indicators without a title guard (e.g.
# large_removal) fire spuriously on them.
ENTITY_NAMESPACES = frozenset({0, 120, 146, 640})
ENTITY_TITLE_RE = re.compile(r'^(Q\d+|Property:P\d+|Lexeme:L\d+|EntitySchema:E\d+)$')


def is_entity_event(event):
    """True if the event targets a Wikidata entity page. Falls back to the
    title shape when the stream omits `namespace`."""
    ns = event.get('namespace')
    if ns is not None:
        return ns in ENTITY_NAMESPACES
    return bool(ENTITY_TITLE_RE.match(event.get('title') or ''))


def _log_measurement(writer, event, result):
    ts = event.get('timestamp')
    event_ts = (
        datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
        if isinstance(ts, (int, float)) else ''
    )
    rc_id = event.get('id') or event.get('rc_id') or ''
    writer.writerow([
        event_ts, rc_id,
        result.get('qid', ''),
        result.get('property_id') or '',
        result.get('action', ''),
        '1' if result.get('has_qid_value') else '0',
    ])

def is_wikidata_event(event):
    """Both streams we read name the wiki differently: recentchange uses
    `wiki`, revision-tags-change uses `database`."""
    return (event.get('wiki') == 'wikidatawiki'
            or event.get('database') == 'wikidatawiki')


def is_tags_change(event):
    return (event.get('meta') or {}).get('stream') == TAGS_CHANGE_STREAM


def handle_recentchange(event, db_pool=None, measurement_writer=None,
                        reverted_revisions=None):
    """Run indicators and revert/correction tracking on one recentchange event.
    `reverted_revisions` (RevertedRevisions) covers reverts seen before it."""
    user = event.get('user', 'Unknown User')
    title = event.get('title', 'Unknown Title')
    comment = event.get('comment', 'No comment')
    timestamp = event.get('timestamp', int(time.time()))

    readable_time = time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime(timestamp))

    pywikibot.output(f"[{readable_time}] {user}: {title} — {comment}")

    fired = set()
    for indicator in ALL_INDICATORS:
        try:
            result = indicator(event, logger=logger, db_pool=db_pool)
        except Exception as e:
            logger.warning(f"{indicator.__name__} error on {title}: {e}")
            continue
        if not result:
            continue
        if indicator in MEASUREMENT_INDICATORS:
            if measurement_writer is not None:
                _log_measurement(measurement_writer, event, result)
            continue
        fired.add(indicator.__name__)
        rev = event.get('revision', {}).get('new', '?')
        pywikibot.output(f"  ⚑ {indicator.__name__} [{title} r{rev}]: {result}")
        reverted_at = reverted_revisions.get(rev) if reverted_revisions else None
        record_flag(db_pool, event, indicator.__name__, result,
                    reverted_at=reverted_at)

    corrected = mark_corrections(db_pool, event, fired)
    if corrected:
        pywikibot.output(f"  ✓ marked {corrected} row(s) corrected via {user}")

    reverted = mark_reverts(db_pool, event)
    if reverted:
        pywikibot.output(f"  ↩ marked {reverted} row(s) reverted via {user}")


def run_wikidata_monitor(db_pool=None, measurement_writer=None):
    """
    Consumes the Wikimedia 'recentchange' and 'revision-tags-change' streams
    for Wikidata. recentchange events on entity pages (see ENTITY_NAMESPACES;
    others are skipped silently) run Tier 1 + Tier 2 indicators and print any
    that trigger; tags-change events mark flags reverted when their revision
    gains 'mw-reverted'. Measurement indicators (e.g.
    constraint_check_candidate) are written to `measurement_writer` instead of
    stdout/flagged_events.

    The newest event handled on each stream is saved to `stream_state`, and
    every (re)connection resumes with `since` from the stream furthest behind,
    so a disconnect or a restart (even during a replay) drops no edits.
    """
    pywikibot.output(">>> Starting Wikidata Recent Changes Monitor...")

    position = StreamPositions(db_pool, POSITION_PREFIX, POSITION_STREAMS)
    position.load()
    reverted_revisions = RevertedRevisions()

    while True:
        try:
            since = position.since()
            stream_kwargs = {'streams': list(STREAMS)}
            if since:
                stream_kwargs['since'] = since
            stream = EventStreams(**stream_kwargs)
            stream.register_filter(is_wikidata_event)

            if since:
                pywikibot.output(f">>> Connection established. Resuming from {since}...")
            else:
                pywikibot.output(">>> Connection established. Listening for changes...")

            for event in stream:
                if is_tags_change(event):
                    reverted_revisions.observe(event)
                    reverted = mark_reverts_from_tags(db_pool, event)
                    if reverted:
                        pywikibot.output(
                            f"  ↩ marked {reverted} row(s) reverted via mw-reverted "
                            f"tag on r{event.get('rev_id')}")
                elif is_entity_event(event):
                    handle_recentchange(event, db_pool, measurement_writer,
                                        reverted_revisions)
                position.observe(event)

        except KeyboardInterrupt:
            position.save()
            pywikibot.output("\n>>> Monitor stopped by user.")
            break
        except (ConnectionError, Exception) as e:
            position.save()
            pywikibot.error(f"Stream interrupted: {e}")
            pywikibot.output(">>> Retrying in 10 seconds...")
            time.sleep(10)

if __name__ == "__main__":
    # Ensure pywikibot is configured (requires a user-config.py in the same dir)
    pool = ConnectionPool(conninfo=DB_CONNINFO, min_size=1, max_size=4, open=True)
    ensure_flag_columns(pool)
    need_header = (
        not os.path.exists(CONSTRAINT_LOG_PATH)
        or os.path.getsize(CONSTRAINT_LOG_PATH) == 0
    )
    try:
        with open(CONSTRAINT_LOG_PATH, 'a', buffering=1, newline='') as csv_file:
            writer = csv.writer(csv_file)
            if need_header:
                writer.writerow(CONSTRAINT_LOG_FIELDS)
            run_wikidata_monitor(db_pool=pool, measurement_writer=writer)
    except Exception as fatal_e:
        print(f"Fatal error outside of loop: {fatal_e}")
    finally:
        pool.close()