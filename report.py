#!/usr/bin/env python3
"""
CLI report of unreverted flagged_events.

Sections:
  1. Outcomes by indicator: of the flags old enough to judge, how many were
     later reverted, corrected or are still standing
  2. The same outcomes split by editor type (bot, ip, temp, registered) and
     by language (label, description and alias edits), each with its
     indicators beneath it; --split picks which
  3. Top users by unreverted flag count
  4. Most recent unreverted flags (detail lines)

Usage:
    python report.py [--since '7 days'] [--limit 20] [--user USERNAME]
                     [--settle '1 day'] [--split editor,language]
                     [--outcomes-only]
"""
import argparse

from psycopg_pool import ConnectionPool

from utils import IPV4_USER_RE, IPV6_USER_RE, TEMP_USER_RE

DB_CONNINFO = "dbname=algae"


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--since', default='7 days',
                    help="PostgreSQL interval string (default: '7 days')")
    ap.add_argument('--limit', type=int, default=20,
                    help="Max rows per section (default: 20)")
    ap.add_argument('--user', default=None,
                    help="Restrict to one user (skips the rollup section)")
    ap.add_argument('--settle', default='1 day',
                    help="Only judge flags at least this old in the outcomes "
                         "section; younger ones are counted as 'fresh' "
                         "(default: '1 day')")
    ap.add_argument('--split', default='editor,language', type=_parse_split,
                    help="Comma-separated outcome splits to print after the "
                         "by-indicator table: editor, language, or none "
                         "(default: editor,language). The language split "
                         "shows the --limit languages with most judged flags.")
    ap.add_argument('--outcomes-only', action='store_true',
                    help="Print only the outcomes sections")
    args = ap.parse_args()

    pool = ConnectionPool(conninfo=DB_CONNINFO, min_size=1, max_size=2, open=True)
    try:
        with pool.connection() as conn, conn.cursor() as cur:
            print_indicator_outcomes(cur, args.since, args.settle, args.user)
            for split in args.split:
                print()
                print_split_outcomes(cur, split, args.since, args.settle,
                                     args.user, args.limit)
            if args.outcomes_only:
                return
            print()
            if args.user is None:
                print_user_rollup(cur, args.since, args.limit)
                print()
            print_recent_flags(cur, args.since, args.limit, args.user)
    finally:
        pool.close()


# Window and settling use the edit's own time when we have it: flags written
# while replaying a backlog (stream resume) get a recent processed_timestamp
# for an older edit.
OUTCOMES_SQL = """
    WITH f AS (
        SELECT indicator_name, reverted_at, corrected_at,
               COALESCE(event_timestamp, processed_timestamp) AS edit_ts
          FROM flagged_events
         WHERE COALESCE(event_timestamp, processed_timestamp) > NOW() - %(since)s::interval
           AND (%(user)s::text IS NULL OR event_user = %(user)s::text)
    )
    SELECT indicator_name,
           COUNT(*) FILTER (WHERE edit_ts <= NOW() - %(settle)s::interval) AS n_judged,
           COUNT(*) FILTER (WHERE edit_ts <= NOW() - %(settle)s::interval
                              AND reverted_at IS NOT NULL) AS n_reverted,
           COUNT(*) FILTER (WHERE edit_ts <= NOW() - %(settle)s::interval
                              AND reverted_at IS NULL
                              AND corrected_at IS NOT NULL) AS n_corrected,
           COUNT(*) FILTER (WHERE edit_ts <= NOW() - %(settle)s::interval
                              AND reverted_at IS NULL
                              AND corrected_at IS NULL) AS n_standing,
           COUNT(*) FILTER (WHERE edit_ts > NOW() - %(settle)s::interval) AS n_fresh,
           percentile_cont(0.5) WITHIN GROUP (
               ORDER BY EXTRACT(EPOCH FROM (reverted_at - edit_ts)))
               FILTER (WHERE reverted_at IS NOT NULL AND reverted_at >= edit_ts)
               AS median_revert_secs
      FROM f
     GROUP BY indicator_name
     ORDER BY n_judged DESC, indicator_name
"""


def fetch_indicator_outcomes(cur, since, settle, user=None):
    """Rows of (indicator, judged, reverted, corrected, standing, fresh,
    median_revert_secs) for flags on edits made within `since`."""
    cur.execute(OUTCOMES_SQL, {'since': since, 'settle': settle, 'user': user})
    return cur.fetchall()


def _pct(part, whole):
    return f"{100.0 * part / whole:5.1f}%" if whole else "    –"


def _duration(secs):
    if secs is None:
        return '–'
    secs = float(secs)
    if secs < 3600:
        return f"{secs / 60:.0f}m"
    if secs < 86400 * 2:
        return f"{secs / 3600:.1f}h"
    return f"{secs / 86400:.1f}d"


def format_indicator_outcomes(rows, since, settle, user=None):
    """Text lines for the outcomes section (kept separate for testing)."""
    hdr = f"=== Outcomes by indicator (edits in last {since}, judged after {settle}"
    if user:
        hdr += f", user={user}"
    hdr += ") ==="
    lines = [hdr]
    if not rows:
        lines.append("(none)")
        return lines
    lines.append(f"{'indicator':<28} {'judged':>7} {'reverted':>9} {'corrected':>10} "
                 f"{'standing':>9} {'resolved':>9} {'fresh':>6} {'med. revert':>12}")
    lines.append("-" * 96)
    totals = [0, 0, 0, 0, 0]
    for name, judged, rev, corr, standing, fresh, med in rows:
        for i, v in enumerate((judged, rev, corr, standing, fresh)):
            totals[i] += v
        lines.append(f"{name:<28} {judged:>7} {rev:>9} {corr:>10} {standing:>9} "
                     f"{_pct(rev + corr, judged):>9} {fresh:>6} {_duration(med):>12}")
    judged, rev, corr, standing, fresh = totals
    lines.append("-" * 96)
    lines.append(f"{'all':<28} {judged:>7} {rev:>9} {corr:>10} {standing:>9} "
                 f"{_pct(rev + corr, judged):>9} {fresh:>6} {'':>12}")
    lines.append("resolved = (reverted + corrected) / judged. Median time runs "
                 "from the edit to when wdemon saw the revert, so rows marked "
                 "by recheck.py read late.")
    return lines


def print_indicator_outcomes(cur, since, settle, user=None):
    rows = fetch_indicator_outcomes(cur, since, settle, user)
    print("\n".join(format_indicator_outcomes(rows, since, settle, user)))


SPLITS = ('editor', 'language')


def _parse_split(value):
    parts = [p.strip() for p in value.split(',') if p.strip()]
    if parts == ['none']:
        return []
    bad = [p for p in parts if p not in SPLITS]
    if bad:
        raise argparse.ArgumentTypeError(
            f"unknown split {', '.join(bad)} (choose from {', '.join(SPLITS)}, or none)")
    return list(dict.fromkeys(parts))


def _flag_columns(cur):
    """Names of the optional flagged_events columns present (edit_lang,
    editor_type): a database made before they existed lacks them until
    main.py or create_tables.sql adds them."""
    cur.execute(
        """
        SELECT attname FROM pg_attribute
         WHERE attrelid = 'flagged_events'::regclass
           AND attname IN ('edit_lang', 'editor_type')
           AND NOT attisdropped
        """)
    return {row[0] for row in cur.fetchall()}


# Rows without a stored editor_type (recorded before it existed) are
# classified from the user name with the same patterns as utils.editor_type.
# The bot flag was not kept for them, so their bots count as 'registered'.
EDITOR_FROM_NAME = """CASE
        WHEN event_user IS NULL OR event_user = '' THEN 'unknown'
        WHEN event_user ~ %(ipv4_re)s OR event_user ~ %(ipv6_re)s THEN 'ip'
        WHEN event_user ~ %(temp_re)s THEN 'temp'
        ELSE 'registered' END"""
# Before edit_lang existed only the term indicators kept a language, in
# their details.
LANG_FROM_DETAILS = "NULLIF(indicator_details->>'lang', '')"


def _split_exprs(columns):
    """SQL for (editor type, language, is-inferred) given the columns present."""
    if 'editor_type' in columns:
        editor = f"COALESCE(editor_type, {EDITOR_FROM_NAME})"
        inferred = "editor_type IS NULL"
    else:
        editor, inferred = EDITOR_FROM_NAME, "TRUE"
    if 'edit_lang' in columns:
        lang = f"COALESCE(edit_lang, {LANG_FROM_DETAILS})"
    else:
        lang = LANG_FROM_DETAILS
    return editor, lang, inferred


# One row per (group, indicator) plus a subtotal per group (indicator NULL),
# with the same counts as OUTCOMES_SQL. {group} is a fixed expression from
# _split_exprs, never user input.
SPLIT_OUTCOMES_SQL = """
    WITH f AS (
        SELECT indicator_name, reverted_at, corrected_at,
               {group} AS grp,
               ({inferred}) AS inferred,
               COALESCE(event_timestamp, processed_timestamp) AS edit_ts
          FROM flagged_events
         WHERE COALESCE(event_timestamp, processed_timestamp) > NOW() - %(since)s::interval
           AND (%(user)s::text IS NULL OR event_user = %(user)s::text)
    )
    SELECT grp, indicator_name,
           COUNT(*) FILTER (WHERE edit_ts <= NOW() - %(settle)s::interval) AS n_judged,
           COUNT(*) FILTER (WHERE edit_ts <= NOW() - %(settle)s::interval
                              AND reverted_at IS NOT NULL) AS n_reverted,
           COUNT(*) FILTER (WHERE edit_ts <= NOW() - %(settle)s::interval
                              AND reverted_at IS NULL
                              AND corrected_at IS NOT NULL) AS n_corrected,
           COUNT(*) FILTER (WHERE edit_ts <= NOW() - %(settle)s::interval
                              AND reverted_at IS NULL
                              AND corrected_at IS NULL) AS n_standing,
           COUNT(*) FILTER (WHERE edit_ts > NOW() - %(settle)s::interval) AS n_fresh,
           percentile_cont(0.5) WITHIN GROUP (
               ORDER BY EXTRACT(EPOCH FROM (reverted_at - edit_ts)))
               FILTER (WHERE reverted_at IS NOT NULL AND reverted_at >= edit_ts)
               AS median_revert_secs,
           COUNT(*) FILTER (WHERE inferred) AS n_inferred
      FROM f
     GROUP BY GROUPING SETS ((grp, indicator_name), (grp))
"""


def fetch_split_outcomes(cur, split, since, settle, user=None):
    """Rows of (group, indicator or None for the group's subtotal, judged,
    reverted, corrected, standing, fresh, median_revert_secs, inferred) for
    `split` 'editor' or 'language'. Language group None = edits with no
    language. inferred counts rows whose editor type came from the user name
    (always 0 for the language split)."""
    editor, lang, inferred = _split_exprs(_flag_columns(cur))
    if split == 'editor':
        sql = SPLIT_OUTCOMES_SQL.format(group=editor, inferred=inferred)
    elif split == 'language':
        sql = SPLIT_OUTCOMES_SQL.format(group=lang, inferred='FALSE')
    else:
        raise ValueError(f"unknown split {split!r}")
    cur.execute(sql, {'since': since, 'settle': settle, 'user': user,
                      'ipv4_re': IPV4_USER_RE, 'ipv6_re': IPV6_USER_RE,
                      'temp_re': TEMP_USER_RE})
    return cur.fetchall()


# Fixed order for editor types; languages go by judged count instead.
EDITOR_ORDER = {'ip': 0, 'temp': 1, 'registered': 2, 'bot': 3, 'unknown': 4}
NO_LANGUAGE = '(no language)'
SPLIT_TITLES = {'editor': 'editor type', 'language': 'language'}


def format_split_outcomes(rows, split, since, settle, user=None, limit=None):
    """Text lines for an editor-type or language split: one subtotal line per
    group with its indicators indented beneath. The language split keeps the
    `limit` languages with most judged flags, then edits with no language."""
    title = SPLIT_TITLES[split]
    hdr = (f"=== Outcomes by {title} (edits in last {since}, "
           f"judged after {settle}")
    if user:
        hdr += f", user={user}"
    hdr += ") ==="
    lines = [hdr]
    groups = {}
    for grp, ind, *counts in rows:
        g = groups.setdefault(grp, {'total': None, 'indicators': []})
        if ind is None:
            g['total'] = counts
        else:
            g['indicators'].append((ind, counts))
    groups = {k: v for k, v in groups.items() if v['total'] is not None}
    if not groups:
        lines.append("(none)")
        return lines

    keys = list(groups)
    omitted = 0
    if split == 'editor':
        keys.sort(key=lambda k: (EDITOR_ORDER.get(k, 99), str(k)))
    else:
        langs = sorted((k for k in keys if k is not None),
                       key=lambda k: (-groups[k]['total'][0], k))
        if limit is not None and len(langs) > limit:
            omitted = len(langs) - limit
            langs = langs[:limit]
        keys = langs + ([None] if None in groups else [])

    lines.append(f"{title + ' / indicator':<32} {'judged':>7} {'reverted':>9} "
                 f"{'corrected':>10} {'standing':>9} {'resolved':>9} {'fresh':>6} "
                 f"{'med. revert':>12}")
    lines.append("-" * 100)

    def row(label, counts):
        judged, rev, corr, standing, fresh, med = counts[:6]
        return (f"{label:<32} {judged:>7} {rev:>9} {corr:>10} {standing:>9} "
                f"{_pct(rev + corr, judged):>9} {fresh:>6} {_duration(med):>12}")

    inferred = 0
    for k in keys:
        g = groups[k]
        label = NO_LANGUAGE if k is None else str(k)
        lines.append(row(label, g['total']))
        inferred += g['total'][6]
        for ind, counts in sorted(g['indicators'], key=lambda x: (-x[1][0], x[0])):
            lines.append(row('  ' + ind, counts))
    lines.append("-" * 100)
    if omitted:
        lines.append(f"{omitted} more language(s) not shown; raise --limit to see them.")
    if split == 'language':
        lines.append("Only edits to one language's label, description or aliases "
                     f"have a language. {NO_LANGUAGE} holds the rest: statements, "
                     "sitelinks, merges, undos, whole-item edits (which may "
                     "change terms too), and older flags stored without one.")
    elif inferred:
        lines.append(f"{inferred} flag(s) predate stored editor types and are "
                     "classed by user name, so any bots among them count as "
                     "registered.")
    return lines


def print_split_outcomes(cur, split, since, settle, user=None, limit=None):
    rows = fetch_split_outcomes(cur, split, since, settle, user)
    print("\n".join(format_split_outcomes(rows, split, since, settle, user, limit)))


def print_user_rollup(cur, since, limit):
    cur.execute(
        """
        SELECT event_user,
               COUNT(*) AS n_flags,
               COUNT(DISTINCT item_qid) AS n_items,
               ARRAY_AGG(DISTINCT indicator_name ORDER BY indicator_name) AS indicators,
               MAX(processed_timestamp) AS last_flag_at
          FROM flagged_events
         WHERE reverted_at IS NULL
           AND corrected_at IS NULL
           AND processed_timestamp > NOW() - %s::interval
         GROUP BY event_user
         ORDER BY n_flags DESC, last_flag_at DESC
         LIMIT %s
        """,
        (since, limit),
    )
    rows = cur.fetchall()
    print(f"=== Top users by unreverted flags (last {since}, top {limit}) ===")
    if not rows:
        print("(none)")
        return
    print(f"{'user':<30} {'flags':>6} {'items':>6}  {'last_flag_at':<20}  indicators")
    print("-" * 100)
    for user, n, items, inds, last in rows:
        user_s = (user or '(unknown)')
        if len(user_s) > 29:
            user_s = user_s[:28] + '…'
        print(f"{user_s:<30} {n:>6} {items:>6}  "
              f"{last.strftime('%Y-%m-%d %H:%M:%S'):<20}  {', '.join(inds)}")


def print_recent_flags(cur, since, limit, user_filter):
    sql = """
        SELECT processed_timestamp, event_user, item_qid, indicator_name,
               indicator_details, revision_new
          FROM flagged_events
         WHERE reverted_at IS NULL
           AND corrected_at IS NULL
           AND processed_timestamp > NOW() - %s::interval
    """
    params = [since]
    if user_filter is not None:
        sql += " AND event_user = %s"
        params.append(user_filter)
    sql += " ORDER BY processed_timestamp DESC LIMIT %s"
    params.append(limit)

    cur.execute(sql, params)
    rows = cur.fetchall()

    hdr = f"=== Most recent unreverted flags (last {since}, top {limit}"
    if user_filter:
        hdr += f", user={user_filter}"
    hdr += ") ==="
    print(hdr)
    if not rows:
        print("(none)")
        return
    for ts, user, qid, ind, details, rev in rows:
        summary = ''
        if isinstance(details, dict):
            summary = details.get('details') or details.get('value') or ''
        rev_s = f"r{rev}" if rev else ''
        user_s = (user or '?')[:20]
        print(f"{ts.strftime('%Y-%m-%d %H:%M:%S')}  {ind:<25} {qid or '?':<10}  "
              f"by {user_s:<20} {rev_s:<12} {summary}")


if __name__ == '__main__':
    main()
