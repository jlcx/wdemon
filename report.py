#!/usr/bin/env python3
"""
CLI report of unreverted flagged_events.

Three sections:
  1. Outcomes by indicator: of the flags old enough to judge, how many were
     later reverted, corrected or are still standing
  2. Top users by unreverted flag count
  3. Most recent unreverted flags (detail lines)

Usage:
    python report.py [--since '7 days'] [--limit 20] [--user USERNAME]
                     [--settle '1 day'] [--outcomes-only]
"""
import argparse

from psycopg_pool import ConnectionPool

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
    ap.add_argument('--outcomes-only', action='store_true',
                    help="Print only the outcomes-by-indicator section")
    args = ap.parse_args()

    pool = ConnectionPool(conninfo=DB_CONNINFO, min_size=1, max_size=2, open=True)
    try:
        with pool.connection() as conn, conn.cursor() as cur:
            print_indicator_outcomes(cur, args.since, args.settle, args.user)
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
