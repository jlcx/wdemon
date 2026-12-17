#!/usr/bin/env python3
"""
Wikimedia's Wikidata revert-risk scores, stored next to wdemon's flags so
the two can be compared.

Since July 2026 Lift Wing scores Wikidata edits with the revertrisk-wikidata
model and publishes each score on the public EventStreams stream
mediawiki.page_revert_risk_wikidata_prediction_change.v1 (Phabricator
T420883; listed in the EventStreams allowed_streams). No account or key is
needed. Only main-namespace items are scored (edits, creations and moves of
pages that aren't redirects), so properties, lexemes and merged items have
no score.

Each event is a mediawiki/page/prediction_classification_change: the
page_change it scored (revision.rev_id, page.page_title, performer) plus
predicted_classification {model_name, model_version, predictions,
probabilities}, where probabilities is {"true": p, "false": 1 - p} and p is
the chance the edit will be reverted. The performer carries the editor's
edit count, registration time and groups as they were at the edit, which
triage.py uses as editor context.

main.py stores every score in revert_risk_scores (or only those at least
WDEMON_REVERT_RISK_STORE_MIN, plus those of flagged edits), and marks rows
reverted from the same mw-reverted tag events it uses for flags, so both sides
are judged by the same outcome. Scores can arrive days after the edit, often
after its revert, so those tag events are kept in reverted_revisions and
applied when the score is stored.

Usage (the comparison report):
    python revert_risk.py [--since '7 days'] [--settle '1 day']
                          [--high 0.8] [--low 0.2] [--limit 15]
    python revert_risk.py --prune '14 days' [--keep-above 0.5]
    python revert_risk.py --recheck [--since '7 days'] [--high 0.8]
        # ask the API about high scores not known to be reverted, for
        # reverts made while the monitor wasn't running
"""
import argparse
import logging
from datetime import datetime, timezone

from stream_state import event_dt

logger = logging.getLogger(__name__)

DB_CONNINFO = "dbname=algae"

STREAM = 'mediawiki.page_revert_risk_wikidata_prediction_change.v1'
WIKI_ID = 'wikidatawiki'

# Defaults for "the model and wdemon disagree".
DEFAULT_HIGH = 0.8
DEFAULT_LOW = 0.2

SCORES_DDL = """
CREATE TABLE IF NOT EXISTS revert_risk_scores (
    rev_id           BIGINT PRIMARY KEY,
    item_qid         VARCHAR(20),
    event_timestamp  TIMESTAMPTZ,
    event_user       VARCHAR(255),
    probability      REAL NOT NULL,
    model_version    VARCHAR(40),
    page_change_kind VARCHAR(20),
    edit_count       INTEGER,
    registered_at    TIMESTAMPTZ,
    user_groups      TEXT[],
    is_bot           BOOLEAN,
    is_temp          BOOLEAN,
    reverted_at      TIMESTAMPTZ,
    received_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_revert_risk_scores_ts
    ON revert_risk_scores(event_timestamp);
CREATE TABLE IF NOT EXISTS reverted_revisions (
    rev_id      BIGINT PRIMARY KEY,
    reverted_at TIMESTAMPTZ NOT NULL
);
"""


def is_revert_risk_event(event):
    return (event.get('meta') or {}).get('stream') == STREAM


def _parse_dt(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def revert_probability(predicted):
    """The model's probability that the edit gets reverted, or None.

    Lift Wing sends {"true": p, "false": 1 - p}. Booleans as keys of other
    spellings are accepted too, and "false" alone is turned around."""
    probs = (predicted or {}).get('probabilities')
    if not isinstance(probs, dict):
        return None
    by_key = {str(k).strip().lower(): v for k, v in probs.items()}
    for key in ('true', '1', 'yes', 'revert', 'reverted'):
        v = by_key.get(key)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return float(v)
    for key in ('false', '0', 'no'):
        v = by_key.get(key)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return 1.0 - float(v)
    return None


def parse_revert_risk(event):
    """The fields stored per score, or None if the event isn't a usable
    Wikidata score (other wiki, no revision id, no probability)."""
    wiki = event.get('wiki_id') or event.get('database')
    if wiki is not None and wiki != WIKI_ID:
        return None
    revision = event.get('revision') or {}
    rev_id = revision.get('rev_id')
    if not isinstance(rev_id, int) or isinstance(rev_id, bool):
        return None
    predicted = event.get('predicted_classification') or {}
    p = revert_probability(predicted)
    if p is None or not 0.0 <= p <= 1.0:
        return None
    performer = event.get('performer') or revision.get('editor') or {}
    groups = performer.get('groups')
    edit_count = performer.get('edit_count')
    return {
        'rev_id': rev_id,
        'item_qid': (event.get('page') or {}).get('page_title'),
        'event_ts': _parse_dt(revision.get('rev_dt')) or event_dt(event),
        'user': performer.get('user_text'),
        'probability': p,
        'model_version': str(predicted.get('model_version') or '')[:40] or None,
        'page_change_kind': (event.get('page_change_kind') or None),
        'edit_count': edit_count if isinstance(edit_count, int) else None,
        'registered_at': _parse_dt(performer.get('registration_dt')),
        'user_groups': [str(g) for g in groups] if isinstance(groups, list) else None,
        'is_bot': performer.get('is_bot') if isinstance(performer.get('is_bot'), bool) else None,
        'is_temp': performer.get('is_temp') if isinstance(performer.get('is_temp'), bool) else None,
    }


_table_ready = False


def ensure_scores_table(db_pool):
    """Create revert_risk_scores and reverted_revisions if they aren't there.
    Returns True on success."""
    global _table_ready
    if not db_pool:
        return False
    try:
        with db_pool.connection() as conn, conn.cursor() as cur:
            cur.execute(SCORES_DDL)
        _table_ready = True
    except Exception as e:
        logger.error(f"could not create revert_risk_scores: {e}", exc_info=True)
        _table_ready = False
    return _table_ready


INSERT_SCORE_SQL = """
INSERT INTO revert_risk_scores
    (rev_id, item_qid, event_timestamp, event_user, probability,
     model_version, page_change_kind, edit_count, registered_at,
     user_groups, is_bot, is_temp, reverted_at)
VALUES (%(rev_id)s, %(item_qid)s, %(event_ts)s, %(user)s, %(probability)s,
        %(model_version)s, %(page_change_kind)s, %(edit_count)s,
        %(registered_at)s, %(user_groups)s, %(is_bot)s, %(is_temp)s,
        COALESCE(%(reverted_at)s::timestamptz,
                 (SELECT r.reverted_at FROM reverted_revisions r
                   WHERE r.rev_id = %(rev_id)s)))
ON CONFLICT (rev_id) DO NOTHING
"""


def flagged_indicators(db_pool, rev_id):
    """Set of indicators stored for a revision. Scores can arrive long after
    the edit, past a restart, so the monitor's memory isn't enough."""
    if not db_pool:
        return set()
    try:
        with db_pool.connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT DISTINCT indicator_name FROM flagged_events "
                        "WHERE revision_new = %s", (rev_id,))
            return {r[0] for r in cur.fetchall()}
    except Exception as e:
        logger.error(f"flagged_indicators failed for r{rev_id}: {e}", exc_info=True)
        return set()


def record_revert_risk(db_pool, score, reverted_at=None, store_min=0.0):
    """Store a parsed score, as reverted if `reverted_at` is given or its
    revert was seen earlier (reverted_revisions). Returns rows inserted (0
    when it was already stored, e.g. in a replay, or is below `store_min`).
    Never raises."""
    if not db_pool or score is None or score['probability'] < store_min:
        return 0
    if not _table_ready and not ensure_scores_table(db_pool):
        return 0
    try:
        with db_pool.connection() as conn, conn.cursor() as cur:
            cur.execute(INSERT_SCORE_SQL, {**score, 'reverted_at': reverted_at})
            return cur.rowcount
    except Exception as e:
        logger.error(f"record_revert_risk failed for r{score.get('rev_id')}: {e}",
                     exc_info=True)
        return 0


def mark_score_reverted(db_pool, rev_id, when):
    """Note that a revision gained mw-reverted: on its score if that is stored,
    and in reverted_revisions for a score still to come. Returns the number of
    scores updated."""
    if not db_pool or rev_id is None or not _table_ready:
        return 0
    try:
        with db_pool.connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO reverted_revisions (rev_id, reverted_at)
                VALUES (%s, COALESCE(%s, NOW()))
                ON CONFLICT (rev_id) DO NOTHING
                """,
                (rev_id, when),
            )
            cur.execute(
                """
                UPDATE revert_risk_scores
                   SET reverted_at = COALESCE(%s, NOW())
                 WHERE rev_id = %s AND reverted_at IS NULL
                """,
                (when, rev_id),
            )
            return cur.rowcount
    except Exception as e:
        logger.error(f"mark_score_reverted failed for r{rev_id}: {e}", exc_info=True)
        return 0


def disagreement(probability, flagged, high=DEFAULT_HIGH, low=DEFAULT_LOW):
    """'model_only' when the model rates an unflagged edit at least `high`,
    'wdemon_only' when wdemon flagged an edit the model rates at most `low`,
    else None."""
    if probability is None:
        return None
    if not flagged and probability >= high:
        return 'model_only'
    if flagged and probability <= low:
        return 'wdemon_only'
    return None


# ---------------------------------------------------------------------------
# Comparison report

# One row per scored or flagged revision in the window, with what each side
# said and the outcome. Flags without a score (not an item, not scored yet,
# or monitor without the stream) are kept so coverage can be reported.
# tag_reverted_at is what the bands compare: for a scored revision only what
# the score's row knows. Flags have more ways to be marked reverted (undo
# comments, recheck.py), which would favour flagged edits.
COMPARISON_CTE = """
    WITH flags AS (
        SELECT revision_new AS rev_id,
               array_agg(DISTINCT indicator_name ORDER BY indicator_name) AS indicators,
               MIN(COALESCE(event_timestamp, processed_timestamp)) AS edit_ts,
               MIN(reverted_at) AS flag_reverted_at,
               MIN(corrected_at) AS corrected_at,
               MIN(item_qid) AS item_qid,
               MIN(event_user) AS event_user
          FROM flagged_events
         WHERE revision_new IS NOT NULL
           AND COALESCE(event_timestamp, processed_timestamp)
               > NOW() - %(since)s::interval
         GROUP BY revision_new
    ), scores AS (
        SELECT rev_id, probability, reverted_at, item_qid, event_user,
               COALESCE(event_timestamp, received_at) AS edit_ts
          FROM revert_risk_scores
         WHERE COALESCE(event_timestamp, received_at)
               > NOW() - %(since)s::interval
    ), joined AS (
        SELECT COALESCE(f.rev_id, s.rev_id) AS rev_id,
               COALESCE(f.item_qid, s.item_qid) AS item_qid,
               COALESCE(f.event_user, s.event_user) AS event_user,
               COALESCE(f.edit_ts, s.edit_ts) AS edit_ts,
               f.indicators, s.probability,
               COALESCE(s.reverted_at, f.flag_reverted_at) AS reverted_at,
               CASE WHEN s.rev_id IS NOT NULL THEN s.reverted_at
                    ELSE f.flag_reverted_at END AS tag_reverted_at,
               f.corrected_at,
               f.rev_id IS NOT NULL AS flagged
          FROM flags f FULL JOIN scores s ON s.rev_id = f.rev_id
    )
"""

# Per band of model score: how many edits wdemon flagged and how many were
# reverted, for flagged and unflagged edits separately. `band` is NULL for
# flags with no score.
BANDS_SQL = COMPARISON_CTE + """
    SELECT CASE WHEN probability IS NULL THEN NULL
                WHEN probability >= %(high)s THEN 'high'
                WHEN probability <= %(low)s THEN 'low'
                ELSE 'middle' END AS band,
           flagged,
           COUNT(*) AS n,
           COUNT(*) FILTER (WHERE edit_ts <= NOW() - %(settle)s::interval) AS n_judged,
           COUNT(*) FILTER (WHERE edit_ts <= NOW() - %(settle)s::interval
                              AND tag_reverted_at IS NOT NULL) AS n_reverted,
           COUNT(*) FILTER (WHERE edit_ts <= NOW() - %(settle)s::interval
                              AND tag_reverted_at IS NULL
                              AND corrected_at IS NOT NULL) AS n_corrected
      FROM joined
     GROUP BY 1, 2
"""

# Flags by indicator against the model's score.
BY_INDICATOR_SQL = """
    WITH f AS (
        SELECT fe.indicator_name, fe.reverted_at, fe.corrected_at,
               COALESCE(fe.event_timestamp, fe.processed_timestamp) AS edit_ts,
               s.probability
          FROM flagged_events fe
          LEFT JOIN revert_risk_scores s ON s.rev_id = fe.revision_new
         WHERE COALESCE(fe.event_timestamp, fe.processed_timestamp)
               > NOW() - %(since)s::interval
    )
    SELECT indicator_name,
           COUNT(*) AS n,
           COUNT(probability) AS n_scored,
           percentile_cont(0.5) WITHIN GROUP (ORDER BY probability)
               AS median_p,
           COUNT(*) FILTER (WHERE probability >= %(high)s) AS n_high,
           COUNT(*) FILTER (WHERE probability <= %(low)s) AS n_low,
           COUNT(*) FILTER (WHERE probability <= %(low)s
                              AND edit_ts <= NOW() - %(settle)s::interval) AS n_low_judged,
           COUNT(*) FILTER (WHERE probability <= %(low)s
                              AND edit_ts <= NOW() - %(settle)s::interval
                              AND (reverted_at IS NOT NULL
                                   OR corrected_at IS NOT NULL)) AS n_low_resolved
      FROM f
     GROUP BY indicator_name
     ORDER BY n DESC, indicator_name
"""

EXAMPLES_SQL = COMPARISON_CTE + """
    SELECT rev_id, item_qid, event_user, edit_ts, probability, indicators,
           reverted_at IS NOT NULL AS reverted,
           corrected_at IS NOT NULL AS corrected
      FROM joined
     WHERE (%(kind)s = 'model_only' AND NOT flagged AND probability >= %(high)s)
        OR (%(kind)s = 'wdemon_only' AND flagged AND probability <= %(low)s)
     ORDER BY CASE WHEN %(kind)s = 'model_only' THEN -probability
                   ELSE probability END,
              edit_ts DESC
     LIMIT %(limit)s
"""


def _params(since, settle, high, low, **extra):
    return {'since': since, 'settle': settle, 'high': high, 'low': low, **extra}


def fetch_bands(cur, since, settle, high, low):
    cur.execute(BANDS_SQL, _params(since, settle, high, low))
    return cur.fetchall()


def fetch_by_indicator(cur, since, settle, high, low):
    cur.execute(BY_INDICATOR_SQL, _params(since, settle, high, low))
    return cur.fetchall()


def fetch_examples(cur, kind, since, settle, high, low, limit):
    cur.execute(EXAMPLES_SQL, _params(since, settle, high, low,
                                      kind=kind, limit=limit))
    return cur.fetchall()


def _pct(part, whole):
    return f"{100.0 * part / whole:5.1f}%" if whole else "    –"


def format_bands(rows, since, settle, high, low):
    """Text for the agreement table. rows: (band, flagged, n, judged,
    reverted, corrected)."""
    cells = {(r[0], r[1]): r[2:] for r in rows}
    total_scores = sum(r[2] for r in rows if r[0] is not None)
    total_flags = sum(r[2] for r in rows if r[1])
    scored_flags = sum(r[2] for r in rows if r[1] and r[0] is not None)
    lines = [f"=== Revert risk and wdemon (edits in last {since}, judged after "
             f"{settle}; high >= {high}, low <= {low}) ===",
             f"Scored edits: {total_scores}. Flagged revisions: {total_flags}, "
             f"of which scored: {scored_flags} ({_pct(scored_flags, total_flags).strip()})."]
    if not rows:
        lines.append("(none)")
        return lines
    lines.append(f"{'model score':<12} {'wdemon':<10} {'edits':>8} {'judged':>8} "
                 f"{'reverted':>9} {'rev %':>7}")
    for band in ('high', 'middle', 'low', None):
        for flagged in (True, False):
            if (band, flagged) not in cells:
                continue
            n, judged, reverted, _corrected = cells[(band, flagged)]
            name = band or 'no score'
            lines.append(f"{name:<12} {'flagged' if flagged else 'no flag':<10} "
                         f"{n:>8} {judged:>8} {reverted:>9} "
                         f"{_pct(reverted, judged):>7}")
    return lines


def format_by_indicator(rows, high, low):
    lines = [f"=== Flags by indicator against the model "
             f"(low = score <= {low}, high = score >= {high}) ===",
             f"{'indicator':<28} {'flags':>6} {'scored':>7} {'median':>7} "
             f"{'high':>5} {'low':>5} {'low resolved':>13}"]
    if not rows:
        lines.append("(none)")
        return lines
    for (ind, n, scored, med, n_high, n_low, low_judged, low_resolved) in rows:
        med_s = f"{med:.2f}" if med is not None else "–"
        lines.append(f"{ind:<28} {n:>6} {scored:>7} {med_s:>7} {n_high:>5} "
                     f"{n_low:>5} {_pct(low_resolved, low_judged):>13}")
    lines.append("'low resolved' is the share of judged low-score flags that "
                 "were reverted or corrected anyway: wdemon catching what the "
                 "model missed.")
    return lines


def format_examples(rows, kind):
    title = {'model_only': "High model score, no wdemon flag",
             'wdemon_only': "wdemon flag, low model score"}[kind]
    lines = [f"--- {title} ---"]
    if not rows:
        lines.append("(none)")
        return lines
    for (rev, qid, user, ts, p, indicators, reverted, corrected) in rows:
        when = ts.strftime('%Y-%m-%d %H:%M') if ts else '?'
        outcome = ('reverted' if reverted else 'corrected' if corrected
                   else 'standing')
        ind = f"  [{', '.join(indicators)}]" if indicators else ''
        lines.append(f"{when}  {qid or '?':<12} r{rev}  p={p:.2f}  {outcome:<9} "
                     f"{user or '?'}{ind}")
    return lines


def prune(cur, older_than, keep_above):
    """Delete scores older than `older_than` below `keep_above` on revisions
    wdemon didn't flag. Returns rows deleted. Also forgets reverts that old,
    but never ones under 14 days, whose score may still be on its way."""
    cur.execute(
        "DELETE FROM reverted_revisions WHERE reverted_at "
        "< NOW() - GREATEST(%s::interval, interval '14 days')", (older_than,))
    cur.execute(
        """
        DELETE FROM revert_risk_scores s
         WHERE COALESCE(s.event_timestamp, s.received_at)
               < NOW() - %s::interval
           AND s.probability < %s
           AND NOT EXISTS (SELECT 1 FROM flagged_events f
                            WHERE f.revision_new = s.rev_id)
        """,
        (older_than, keep_above),
    )
    return cur.rowcount


def recheck_scores(db_pool, session, since='7 days', high=DEFAULT_HIGH,
                   limit=2000):
    """Ask the API whether scored edits of at least `high`, flagged or not,
    have been reverted without the monitor seeing it. Newest first. Returns
    {'checked': n, 'reverted': n, 'api_errors': n}."""
    from recheck import _check_reverted
    with db_pool.connection() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT rev_id FROM revert_risk_scores
             WHERE reverted_at IS NULL AND probability >= %s
               AND COALESCE(event_timestamp, received_at) > NOW() - %s::interval
             ORDER BY rev_id DESC LIMIT %s
            """, (high, since, limit))
        revs = [r[0] for r in cur.fetchall()]
    reverted, errors = _check_reverted(
        session, [{'id': rev, 'revision_new': rev} for rev in revs])
    if reverted:
        with db_pool.connection() as conn, conn.cursor() as cur:
            cur.execute("UPDATE revert_risk_scores SET reverted_at = NOW() "
                        "WHERE rev_id = ANY(%s) AND reverted_at IS NULL",
                        (list(reverted),))
    return {'checked': len(revs), 'reverted': len(reverted), 'api_errors': errors}


def main():
    from psycopg_pool import ConnectionPool

    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--since', default='7 days')
    ap.add_argument('--settle', default='1 day',
                    help="Judge only edits at least this old (default: '1 day')")
    ap.add_argument('--high', type=float, default=DEFAULT_HIGH)
    ap.add_argument('--low', type=float, default=DEFAULT_LOW)
    ap.add_argument('--limit', type=int, default=15,
                    help="Examples to list of each kind of disagreement")
    ap.add_argument('--prune', metavar='INTERVAL',
                    help="Instead of reporting, delete scores older than this "
                         "below --keep-above on unflagged revisions")
    ap.add_argument('--recheck', action='store_true',
                    help="Instead of reporting, ask the API which scores of at "
                         "least --high were reverted unseen")
    ap.add_argument('--keep-above', type=float, default=DEFAULT_HIGH)
    args = ap.parse_args()

    pool = ConnectionPool(conninfo=DB_CONNINFO, min_size=1, max_size=2, open=True)
    try:
        ensure_scores_table(pool)
        if args.recheck:
            import requests
            from recheck import USER_AGENT
            session = requests.Session()
            session.headers['User-Agent'] = USER_AGENT
            print(recheck_scores(pool, session, args.since, args.high))
            return
        with pool.connection() as conn, conn.cursor() as cur:
            if args.prune:
                print(f"Deleted {prune(cur, args.prune, args.keep_above)} scores.")
                return
            a = (args.since, args.settle, args.high, args.low)
            for line in format_bands(fetch_bands(cur, *a), *a):
                print(line)
            print()
            for line in format_by_indicator(fetch_by_indicator(cur, *a),
                                            args.high, args.low):
                print(line)
            for kind in ('model_only', 'wdemon_only'):
                print()
                for line in format_examples(
                        fetch_examples(cur, kind, *a, args.limit), kind):
                    print(line)
    finally:
        pool.close()


if __name__ == '__main__':
    main()
