"""Database write helpers for wdemon."""
import logging
from collections import OrderedDict
from datetime import datetime, timezone

from psycopg.types.json import Jsonb

from stream_state import event_dt
from utils import editor_type, parse_edit_comment

logger = logging.getLogger(__name__)

# How far back to look when matching a "Reverted edits by X" event (no specific
# revision id) to prior flagged rows by that user on the same item.
REVERT_LOOKBACK = "1 day"


# Columns added after the first release. ensure_flag_columns adds them to an
# existing table, so a database made from an older create_tables.sql keeps
# working; rows stored before then have them NULL.
FLAG_COLUMNS_DDL = """
ALTER TABLE flagged_events
    ADD COLUMN IF NOT EXISTS edit_lang VARCHAR(40),
    ADD COLUMN IF NOT EXISTS editor_type VARCHAR(20),
    ADD COLUMN IF NOT EXISTS editor_patrolled BOOLEAN
"""
# The columns record_flag writes besides the original ones. All must exist
# for it to write any of them.
FLAG_CONTEXT_COLUMNS = ('edit_lang', 'editor_type', 'editor_patrolled')


# Width of edit_lang. Real language codes are far shorter; a longer "code" from
# a malformed comment is dropped, since it would make the whole INSERT fail.
MAX_LANG_LEN = 40

# Whether record_flag writes FLAG_CONTEXT_COLUMNS. False when any of them is
# missing and can't be added (say, the monitor's database role doesn't own
# the table), so flags are still stored. None = not known yet, e.g. the
# database was down at startup; record_flag then checks before its next insert.
_store_context = None


def _has_flag_columns(cur):
    cur.execute(
        """
        SELECT COUNT(*) FROM pg_attribute
         WHERE attrelid = 'flagged_events'::regclass
           AND attname = ANY(%s)
           AND NOT attisdropped
        """, (list(FLAG_CONTEXT_COLUMNS),))
    return cur.fetchone()[0] == len(FLAG_CONTEXT_COLUMNS)


def ensure_flag_columns(db_pool):
    """Add any missing flagged_events columns (see FLAG_COLUMNS_DDL). Returns
    True when the columns exist afterwards. If they are missing and can't be
    added, logs it and has record_flag store flags without them until the
    table's owner re-runs create_tables.sql and the monitor is restarted. If
    the database can't be reached, record_flag checks again later. Only alters
    the table when a column is missing, so a restart takes no lock."""
    global _store_context
    if not db_pool:
        return False
    try:
        with db_pool.connection() as conn, conn.cursor() as cur:
            if not _has_flag_columns(cur):
                cur.execute(FLAG_COLUMNS_DDL)
        _store_context = True
        return True
    except Exception as e:
        logger.warning(f"ensure_flag_columns could not add columns: {e}")
    _store_context = None
    try:
        with db_pool.connection() as conn, conn.cursor() as cur:
            return _check_store_context(cur)
    except Exception as e:
        logger.error(f"ensure_flag_columns check failed, will check again when "
                     f"storing a flag: {e}", exc_info=True)
        return False


def _check_store_context(cur):
    """Set _store_context from the table's actual columns, and return it."""
    global _store_context
    _store_context = _has_flag_columns(cur)
    if not _store_context:
        logger.error("flagged_events lacks some of "
                     f"{', '.join(FLAG_CONTEXT_COLUMNS)}; flags are "
                     "stored without them until create_tables.sql is re-run "
                     "and the monitor restarted")
    return _store_context


def flag_context(event):
    """Language and editor context stored with every flag, for report.py's
    outcome splits and triage.py's ranking. edit_lang is the language of a
    label, description or alias edit, else None (statements and sitelinks
    have no language). editor_patrolled is recentchange's `patrolled` at the
    time of the edit: True when MediaWiki marked the edit patrolled as it was
    saved, which on Wikidata means the editor is autopatrolled (or a bot or
    admin); None when the event doesn't say."""
    parsed = parse_edit_comment(event.get('comment') or '')
    patrolled = event.get('patrolled')
    lang = parsed.get('language')
    if lang and len(lang) > MAX_LANG_LEN:
        lang = None
    return {
        'edit_lang': lang,
        'editor_type': editor_type(event.get('user'), bool(event.get('bot'))),
        'editor_patrolled': patrolled if isinstance(patrolled, bool) else None,
    }


def _insert_flag_sql(with_context):
    """INSERT for record_flag, with or without FLAG_CONTEXT_COLUMNS."""
    columns = "".join(f", {c}" for c in FLAG_CONTEXT_COLUMNS) if with_context else ""
    values = ("".join(f", %({c})s" for c in FLAG_CONTEXT_COLUMNS)
              if with_context else "")
    return f"""
    INSERT INTO flagged_events
        (rc_id, event_timestamp, item_qid, event_user,
         indicator_name, indicator_details,
         revision_old, revision_new, reverted_at{columns})
    SELECT %(rc_id)s::bigint, %(event_ts)s, %(item_qid)s, %(user)s,
           %(indicator)s::varchar, %(details)s,
           %(rev_old)s, %(rev_new)s, %(reverted_at)s::timestamptz{values}
     WHERE NOT EXISTS (
           SELECT 1 FROM flagged_events
            WHERE rc_id = %(rc_id)s::bigint
              AND indicator_name = %(indicator)s::varchar)
"""


INSERT_FLAG_SQL = _insert_flag_sql(with_context=True)
# For a table that lacks FLAG_CONTEXT_COLUMNS (see ensure_flag_columns).
INSERT_FLAG_SQL_NO_CONTEXT = _insert_flag_sql(with_context=False)


def record_flag(db_pool, event, indicator_name, result, reverted_at=None):
    """
    INSERT a triggered indicator into flagged_events, unless a row for the
    same (rc_id, indicator_name) already exists. Returns the number of rows
    inserted (0 or 1; None when there is nothing to do). `reverted_at` is set
    when the revision is already known to be reverted. Swallows errors
    after logging so DB issues don't stop the monitor.
    """
    if not db_pool:
        return

    rc_id = event.get('id') or event.get('rc_id')
    if rc_id is None:
        return

    ts = event.get('timestamp')
    event_ts = (
        datetime.fromtimestamp(ts, tz=timezone.utc)
        if isinstance(ts, (int, float)) else None
    )
    revision = event.get('revision') or {}
    context = flag_context(event)

    if isinstance(result, dict):
        details_payload = result
    elif result:
        details_payload = {"value": str(result)}
    else:
        return

    try:
        with db_pool.connection() as conn:
            with conn.cursor() as cur:
                # The WHERE NOT EXISTS makes the insert replay-safe: after a
                # resume with `since` (see stream_state.py) the stream repeats
                # events we already handled, and they must not double-count.
                store_context = (_check_store_context(cur)
                                 if _store_context is None else _store_context)
                cur.execute(
                    INSERT_FLAG_SQL if store_context else INSERT_FLAG_SQL_NO_CONTEXT,
                    {
                        'rc_id': rc_id, 'event_ts': event_ts,
                        'item_qid': event.get('title'), 'user': event.get('user'),
                        'indicator': indicator_name,
                        'details': Jsonb(details_payload),
                        'rev_old': revision.get('old'),
                        'rev_new': revision.get('new'),
                        'reverted_at': reverted_at,
                        **context,
                    },
                )
                return cur.rowcount
    except Exception as e:
        logger.error(
            f"record_flag failed for {indicator_name} on {event.get('title')}: {e}",
            exc_info=True,
        )


# Larger than any revision id (BIGINT maximum).
_MAX_REV = 2**63 - 1


def _own_revision(event):
    """The event's revision id. An edit can only resolve flags on earlier
    revisions: without this limit, an old edit repeated by a replay would
    close flags raised after it. No limit when the event has no revision."""
    rev = (event.get('revision') or {}).get('new')
    return rev if isinstance(rev, int) else _MAX_REV


def mark_corrections(db_pool, event, fired_indicators):
    """
    For indicators whose domain matches this event's action but which did NOT
    fire on it, mark prior unreverted + uncorrected flagged_events rows on the
    same slot as corrected. Returns total rowcount across indicators.

    Slot mapping per indicator:
      bad_description         -> (item_qid, details->>'lang')   action wbsetdescription-*
      labels_less_consistent  -> (item_qid, details->>'lang')   action wbsetlabel-set
      self_reference_added    -> (item_qid, property_id)        claim edits (see below)

    For self_reference_added, any claim edit (wbsetclaim-*, wbcreateclaim-*,
    wbremoveclaims-*) on the same (item, property) that does not itself fire
    the indicator counts as a correction — changing the self-referencing value
    or removing the claim. Old rows lack a structured property_id, so matching
    falls back to the ' P123 ' token in the details string.

    Known limitations: if a correction is itself later reverted, the bad
    content comes back, but the flag's corrected_at remains set (it is not
    cleared). A property with multiple statements can be marked corrected by
    an edit to a different statement while the self-reference remains; the
    API recheck (recheck.py) is the authority in that case.
    """
    if not db_pool:
        return 0

    parsed = parse_edit_comment(event.get('comment', ''))
    action = parsed.get('action', '') or ''
    qid = event.get('title')
    lang = parsed.get('language')
    if not qid:
        return 0

    before_rev = _own_revision(event)
    total = 0
    try:
        with db_pool.connection() as conn, conn.cursor() as cur:
            if (action.startswith('wbsetdescription')
                    and 'bad_description' not in fired_indicators
                    and lang):
                cur.execute(
                    """
                    UPDATE flagged_events
                       SET corrected_at = COALESCE(%s, NOW())
                     WHERE indicator_name = 'bad_description'
                       AND item_qid = %s
                       AND (indicator_details->>'lang') = %s
                       AND revision_new < %s
                       AND reverted_at IS NULL
                       AND corrected_at IS NULL
                    """,
                    (event_dt(event), qid, lang, before_rev),
                )
                total += cur.rowcount

            pid = parsed.get('property_id')
            if (action.startswith(('wbsetclaim', 'wbcreateclaim', 'wbremoveclaims'))
                    and 'self_reference_added' not in fired_indicators
                    and pid):
                cur.execute(
                    """
                    UPDATE flagged_events
                       SET corrected_at = COALESCE(%s, NOW())
                     WHERE indicator_name = 'self_reference_added'
                       AND item_qid = %s
                       AND ((indicator_details->>'property_id') = %s
                            OR indicator_details->>'details' LIKE %s)
                       AND revision_new < %s
                       AND reverted_at IS NULL
                       AND corrected_at IS NULL
                    """,
                    (event_dt(event), qid, pid, f'% {pid} %', before_rev),
                )
                total += cur.rowcount

            if (action == 'wbsetlabel-set'
                    and 'labels_less_consistent' not in fired_indicators
                    and lang):
                cur.execute(
                    """
                    UPDATE flagged_events
                       SET corrected_at = COALESCE(%s, NOW())
                     WHERE indicator_name = 'labels_less_consistent'
                       AND item_qid = %s
                       AND (indicator_details->>'lang') = %s
                       AND revision_new < %s
                       AND reverted_at IS NULL
                       AND corrected_at IS NULL
                    """,
                    (event_dt(event), qid, lang, before_rev),
                )
                total += cur.rowcount
        return total
    except Exception as e:
        logger.error(
            f"mark_corrections failed on event {event.get('id')}: {e}", exc_info=True
        )
        return 0


def mark_reverts(db_pool, event):
    """
    If `event` looks like an undo/restore/revert, mark matching flagged_events
    rows as reverted and return the total rowcount across strategies. Returns 0
    on no match, error, or non-revert events.

    Note: the recentchange stream carries no `tags` field, so detection relies
    entirely on the edit comment. All three forms below are produced verbatim
    by MediaWiki/Wikibase; undo and restore are language-independent.

    Strategies (combined; a row reverted_at by one is skipped by the next):
      1. Undo: '/* undo:0||<rev>|<user> */' (or English 'Undo revision N')
         names the exact revision being undone. UPDATEs rows where
         revision_new = that revision.
      2. Restore: '/* restore:0||<rev>|<user> */' restores the item to <rev>,
         wiping every later revision. UPDATEs rows on the same item where
         revision_new > <rev> (revision ids are monotonic).
      3. Mass-rollback by user: 'Reverted edits by X'. UPDATEs rows matching
         (item_qid, event_user) within REVERT_LOOKBACK.
    """
    if not db_pool:
        return 0

    parsed = parse_edit_comment(event.get('comment', ''))
    action = parsed.get('action')
    details = parsed.get('details') or {}

    undone_rev = details.get('undone_rev_id') if action == 'undo' else None
    restored_rev = details.get('restored_rev_id') if action == 'restore' else None

    if undone_rev is None and restored_rev is None and action != 'revert':
        return 0

    before_rev = _own_revision(event)
    total = 0
    try:
        with db_pool.connection() as conn, conn.cursor() as cur:
            if undone_rev is not None:
                cur.execute(
                    """
                    UPDATE flagged_events
                       SET reverted_at = COALESCE(%s, NOW())
                     WHERE revision_new = %s AND reverted_at IS NULL
                    """,
                    (event_dt(event), undone_rev),
                )
                total += cur.rowcount
            if restored_rev is not None and event.get('title'):
                cur.execute(
                    """
                    UPDATE flagged_events
                       SET reverted_at = COALESCE(%s, NOW())
                     WHERE item_qid = %s
                       AND revision_new > %s
                       AND revision_new < %s
                       AND reverted_at IS NULL
                    """,
                    (event_dt(event), event['title'], restored_rev, before_rev),
                )
                total += cur.rowcount
            if action == 'revert':
                reverted_user = details.get('reverted_user')
                item = event.get('title')
                if reverted_user and item:
                    cur.execute(
                        f"""
                        UPDATE flagged_events
                           SET reverted_at = COALESCE(%s, NOW())
                         WHERE item_qid = %s
                           AND event_user = %s
                           AND revision_new < %s
                           AND reverted_at IS NULL
                           AND processed_timestamp > NOW() - INTERVAL '{REVERT_LOOKBACK}'
                        """,
                        (event_dt(event), item, reverted_user, before_rev),
                    )
                    total += cur.rowcount
        return total
    except Exception as e:
        logger.error(
            f"mark_reverts failed on event {event.get('id')}: {e}", exc_info=True
        )
        return 0


# MediaWiki tags a revision 'mw-reverted' once any later edit reverts it:
# undo, rollback, restore or a manual edit back to an earlier state, in any
# interface language. The public mediawiki.revision-tags-change stream emits
# an event when that tag is added, so this is the language-independent
# counterpart of mark_reverts' comment parsing.
REVERTED_TAG = 'mw-reverted'
WIKIDATA_DB = 'wikidatawiki'


def added_tags(event):
    """Tags present on a revision-tags-change event but not in its prior state."""
    now = set(event.get('tags') or ())
    before = set((event.get('prior_state') or {}).get('tags') or ())
    return now - before


def reverted_rev_from_tags(event, wiki=WIKIDATA_DB):
    """rev_id of a revision that just gained 'mw-reverted' on `wiki`, else None."""
    if event.get('database') != wiki:
        return None
    if REVERTED_TAG not in added_tags(event):
        return None
    rev_id = event.get('rev_id')
    return rev_id if isinstance(rev_id, int) else None


class RevertedRevisions:
    """Revisions recently seen gaining 'mw-reverted', with the time of it.

    During a replay the tags stream can run ahead of recentchange, so the
    revert arrives before the edit is flagged; mark_reverts_from_tags then has
    no row to update. record_flag gets the time from here instead.

    In memory only: a restart resumes from the stream furthest behind, which
    replays the tag events of every edit not handled yet. Beyond `max_size`
    the oldest entries are dropped.
    """

    def __init__(self, max_size=500_000):
        self._seen = OrderedDict()
        self._max_size = max_size

    def observe(self, event):
        """Remember the revision if `event` adds 'mw-reverted' to it."""
        rev_id = reverted_rev_from_tags(event)
        if rev_id is None:
            return
        self._seen[rev_id] = event_dt(event) or datetime.now(timezone.utc)
        self._seen.move_to_end(rev_id)
        if len(self._seen) > self._max_size:
            self._seen.popitem(last=False)

    def get(self, rev_id):
        """When `rev_id` was reverted, or None if not known to be."""
        return self._seen.get(rev_id)


def mark_reverts_from_tags(db_pool, event):
    """
    Handle a mediawiki.revision-tags-change event: if it adds 'mw-reverted'
    to a Wikidata revision, mark flags on that revision reverted. Returns the
    rowcount (0 when the event is not a revert tag or nothing matched).
    """
    if not db_pool:
        return 0
    rev_id = reverted_rev_from_tags(event)
    if rev_id is None:
        return 0
    try:
        with db_pool.connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                UPDATE flagged_events
                   SET reverted_at = COALESCE(%s, NOW())
                 WHERE revision_new = %s AND reverted_at IS NULL
                """,
                (event_dt(event), rev_id),
            )
            return cur.rowcount
    except Exception as e:
        logger.error(
            f"mark_reverts_from_tags failed for rev {rev_id}: {e}", exc_info=True
        )
        return 0
