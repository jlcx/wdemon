#!/usr/bin/env python3
"""
One triage score per flag, to rank open flags for review.

The score (0-100) starts from how often the flag's indicator turns out
right: the share of its judged flags that were later reverted or corrected,
smoothed toward PRIOR_RATE so an indicator with few flags isn't taken at its
word. It then moves with the editor and the edit:

  - editor type: IP and temporary accounts up, bots down
  - patrolled at the edit (recentchange `patrolled`; on Wikidata that means
    the editor is autopatrolled), or trusted user groups: down
  - few edits or a new account at the edit: up; many edits: down
  - the editor's earlier flags that were reverted: up; several earlier
    flags old enough to judge, with none reverted or corrected: down
  - more than one indicator on the same revision: up
  - Wikimedia's revert-risk score for the edit, where there is one

Edit count, account age and groups come from the edit's revert-risk score
(values at the edit, revert_risk.py) or else from editor_profiles (values
now, editor_context.py).

Each step is a fixed amount on the log-odds scale (WEIGHTS). They are
starting guesses, not fitted: `--calibration` shows how well the score
ranks flags whose outcome is known, next to the indicator alone and the
revert-risk score alone, so they can be tuned.

Usage:
    python triage.py [--since '7 days'] [--limit 30]      # open flags, best first
    python triage.py --calibration [--since '30 days'] [--settle '1 day']
"""
import argparse
import logging
import math
from bisect import bisect_left, bisect_right, insort
from collections import defaultdict
from datetime import datetime, timezone

from utils import editor_type

logger = logging.getLogger(__name__)

DB_CONNINFO = "dbname=algae"

# Smoothing of an indicator's resolved share: PRIOR_RATE counted as
# PRIOR_WEIGHT flags.
PRIOR_RATE = 0.3
PRIOR_WEIGHT = 10

# Log-odds steps. Positive = more likely to need action.
WEIGHTS = {
    'ip': 0.7,
    'temp': 0.7,
    'bot': -1.5,
    'patrolled': -1.0,
    'trusted_group': -0.8,
    'edits_under_10': 0.8,
    'edits_under_100': 0.4,
    'edits_10000_plus': -0.4,
    'account_under_1_day': 0.5,
    'account_under_30_days': 0.25,
    'prior_reverted_each': 0.4,   # per earlier reverted flag, up to 3
    'prior_clean': -0.3,          # 3+ settled earlier flags, none resolved
    'extra_indicator_each': 0.3,  # per further indicator on the revision, up to 2
    'revert_risk': 0.5,           # times logit(p), clipped to +-4
}

# Groups whose edits are autopatrolled or who patrol others.
TRUSTED_GROUPS = frozenset({'sysop', 'rollbacker', 'autopatrolled', 'bot',
                            'flood', 'bureaucrat', 'checkuser', 'oversight'})


def _logit(p):
    p = min(max(p, 1e-4), 1 - 1e-4)
    return math.log(p / (1 - p))


def _sigmoid(x):
    return 1 / (1 + math.exp(-x))


def indicator_rate(judged, resolved):
    """Smoothed share of an indicator's judged flags that were resolved."""
    return (resolved + PRIOR_RATE * PRIOR_WEIGHT) / (judged + PRIOR_WEIGHT)


def _aware(dt):
    if dt is not None and dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def score_flag(ctx, base_rate=PRIOR_RATE):
    """(score 0-100, reasons) for one flag. `ctx` keys (all optional):
    editor_type, editor_patrolled, edit_count, registered_at, user_groups,
    edit_ts, n_prior_settled, n_prior_reverted, n_prior_corrected,
    n_indicators, probability.
    reasons: [(label, log-odds step)] in the order applied."""
    reasons = []

    def step(label, amount):
        reasons.append((label, amount))

    total = _logit(base_rate)
    etype = ctx.get('editor_type')
    if etype in ('ip', 'temp', 'bot'):
        step(etype, WEIGHTS[etype])

    groups = set(ctx.get('user_groups') or ())
    if ctx.get('editor_patrolled') is True:
        step('patrolled', WEIGHTS['patrolled'])
    elif etype != 'bot' and groups & TRUSTED_GROUPS:
        step('trusted group', WEIGHTS['trusted_group'])

    count = ctx.get('edit_count')
    if isinstance(count, int) and etype not in ('ip', 'bot'):
        if count < 10:
            step('<10 edits', WEIGHTS['edits_under_10'])
        elif count < 100:
            step('<100 edits', WEIGHTS['edits_under_100'])
        elif count >= 10000:
            step('10k+ edits', WEIGHTS['edits_10000_plus'])

    reg, edit_ts = _aware(ctx.get('registered_at')), _aware(ctx.get('edit_ts'))
    if reg is not None and edit_ts is not None and etype not in ('ip', 'bot'):
        age_days = (edit_ts - reg).total_seconds() / 86400
        if age_days < 1:
            step('account <1 day', WEIGHTS['account_under_1_day'])
        elif age_days < 30:
            step('account <30 days', WEIGHTS['account_under_30_days'])

    n_settled = ctx.get('n_prior_settled') or 0
    n_prior_rev = ctx.get('n_prior_reverted') or 0
    if n_prior_rev:
        step(f'{n_prior_rev} earlier reverted',
             WEIGHTS['prior_reverted_each'] * min(n_prior_rev, 3))
    elif n_settled >= 3 and not ctx.get('n_prior_corrected'):
        # Only flags others have had time to act on say anything good.
        step(f'{n_settled} earlier flags, none reverted', WEIGHTS['prior_clean'])

    n_ind = ctx.get('n_indicators') or 1
    if n_ind > 1:
        step(f'{n_ind} indicators', WEIGHTS['extra_indicator_each'] * min(n_ind - 1, 2))

    p = ctx.get('probability')
    if p is not None:
        step(f'revert risk {p:.2f}',
             WEIGHTS['revert_risk'] * max(-4.0, min(4.0, _logit(p))))

    total += sum(a for _, a in reasons)
    return 100 * _sigmoid(total), reasons


def format_reasons(reasons, top=3):
    """'patrolled -1.0, revert risk 0.93 +1.3' for the largest steps."""
    biggest = sorted(reasons, key=lambda r: -abs(r[1]))[:top]
    return ', '.join(f"{label} {amount:+.1f}" for label, amount in biggest)


# Base rate per indicator, from flags old enough to judge.
RATES_SQL = """
    SELECT indicator_name,
           COUNT(*) AS judged,
           COUNT(*) FILTER (WHERE reverted_at IS NOT NULL
                              OR corrected_at IS NOT NULL) AS resolved
      FROM flagged_events
     WHERE COALESCE(event_timestamp, processed_timestamp)
           BETWEEN NOW() - %(rate_window)s::interval AND NOW() - %(settle)s::interval
     GROUP BY indicator_name
"""


def fetch_rates(cur, rate_window='30 days', settle='1 day'):
    from psycopg.rows import tuple_row
    previous, cur.row_factory = cur.row_factory, tuple_row
    try:
        cur.execute(RATES_SQL, {'rate_window': rate_window, 'settle': settle})
        return {name: indicator_rate(j, r) for name, j, r in cur.fetchall()}
    finally:
        cur.row_factory = previous


# Context for each flag, except the editor's earlier flags (_add_history).
# With %(as_of_edit)s the profile's edit count and groups are left out: they
# are today's values, and --calibration mustn't use what happened later.
CONTEXT_SQL = """
    SELECT f.id, f.indicator_name, f.item_qid, f.event_user, f.revision_new,
           COALESCE(f.event_timestamp, f.processed_timestamp) AS edit_ts,
           f.reverted_at, f.corrected_at, f.editor_type, f.editor_patrolled,
           s.probability,
           COALESCE(s.edit_count, CASE WHEN NOT %(as_of_edit)s
                                       THEN p.edit_count END) AS edit_count,
           COALESCE(s.registered_at, p.registered_at) AS registered_at,
           COALESCE(s.user_groups, CASE WHEN NOT %(as_of_edit)s
                                        THEN p.user_groups END) AS user_groups,
           CASE WHEN s.edit_count IS NOT NULL OR s.registered_at IS NOT NULL
                THEN 'edit' WHEN p.user_name IS NOT NULL THEN 'now' END
               AS context_from,
           (SELECT COUNT(DISTINCT o.indicator_name) FROM flagged_events o
             WHERE o.revision_new = f.revision_new) AS n_indicators
      FROM flagged_events f
      LEFT JOIN revert_risk_scores s ON s.rev_id = f.revision_new
      LEFT JOIN editor_profiles p ON p.user_name = f.event_user
     WHERE {where}
"""

OPEN_WHERE = """COALESCE(f.event_timestamp, f.processed_timestamp) > NOW() - %(since)s::interval
       AND f.reverted_at IS NULL AND f.corrected_at IS NULL"""
JUDGED_WHERE = """COALESCE(f.event_timestamp, f.processed_timestamp)
           BETWEEN NOW() - %(since)s::interval AND NOW() - %(settle)s::interval"""
IDS_WHERE = "f.id = ANY(%(ids)s)"


# Indexes the queries here depend on, also in create_tables.sql.
INDEXES = {
    'idx_flagged_events_user': 'event_user',
    'idx_flagged_events_revision_new': 'revision_new',
}


def ensure_indexes(db_pool):
    """Create INDEXES that are missing. Building one takes a second or so on
    a table of a few hundred thousand flags, during which inserts wait."""
    try:
        with db_pool.connection() as conn, conn.cursor() as cur:
            for name, column in INDEXES.items():
                cur.execute("SELECT to_regclass(%s) IS NULL", (name,))
                if cur.fetchone()[0]:
                    cur.execute(f"CREATE INDEX IF NOT EXISTS {name} "
                                f"ON flagged_events({column})")
        return True
    except Exception as e:
        logger.warning(f"could not create triage indexes; triage will be slow: {e}")
        return False


def ensure_tables(db_pool):
    """The tables, columns and indexes triage reads, created if missing."""
    from db import ensure_flag_columns
    from editor_context import ensure_profiles_table
    from revert_risk import ensure_scores_table
    ensure_flag_columns(db_pool)
    ensure_scores_table(db_pool)
    if ensure_profiles_table(db_pool):  # else the database is likely down
        ensure_indexes(db_pool)


HISTORY_SQL = """
    SELECT event_user, revision_new,
           MIN(COALESCE(event_timestamp, processed_timestamp)) AS ts,
           MIN(reverted_at) AS reverted_at, MIN(corrected_at) AS corrected_at
      FROM flagged_events
     WHERE event_user = ANY(%(users)s) AND revision_new IS NOT NULL
       AND COALESCE(event_timestamp, processed_timestamp)
           > %(first)s::timestamptz - %(history)s::interval
     GROUP BY event_user, revision_new
"""


def _count_resolved(prior, key, times, history, as_of_edit):
    """{t: how many of `prior` before t, within `history`, have `key` set},
    for ascending `times`. With as_of_edit, only those set by t."""
    pending = sorted((max(p['ts'], p[key]) if as_of_edit else p['ts'], p['ts'])
                     for p in prior if p[key] is not None)
    known, i, out = [], 0, {}
    for t in times:
        while i < len(pending) and pending[i][0] <= t:
            insort(known, pending[i][1])
            i += 1
        out[t] = bisect_left(known, t) - bisect_right(known, t - history)
    return out


def _add_history(cur, rows, history, settle, as_of_edit):
    """Add counts of the same editor's earlier flagged revisions to each row:
    n_prior, n_prior_settled (at least `settle` old: now, or at the edit with
    as_of_edit), n_prior_reverted and n_prior_corrected.

    Each editor's flags are read once and counted here. Doing it in SQL per
    flag reads a busy editor's whole history for every one of their flags."""
    by_user = defaultdict(list)
    for r in rows:
        r.update(n_prior=0, n_prior_settled=0, n_prior_reverted=0,
                 n_prior_corrected=0)
        if r['event_user'] is not None and r['edit_ts'] is not None:
            by_user[r['event_user']].append(r)
    if not by_user:
        return
    cur.execute("SELECT %s::interval AS history, %s::interval AS settle",
                (history, settle))
    spans = cur.fetchone()
    cur.execute(HISTORY_SQL, {
        'users': list(by_user), 'history': history,
        'first': min(r['edit_ts'] for rs in by_user.values() for r in rs)})
    prior_by_user = defaultdict(list)
    for p in cur.fetchall():
        prior_by_user[p['event_user']].append(p)
    now = datetime.now(timezone.utc)
    for user, flags in by_user.items():
        prior = prior_by_user[user]
        stamps = sorted(p['ts'] for p in prior)
        times = sorted({r['edit_ts'] for r in flags})
        reverted = _count_resolved(prior, 'reverted_at', times,
                                   spans['history'], as_of_edit)
        corrected = _count_resolved(prior, 'corrected_at', times,
                                    spans['history'], as_of_edit)
        for r in flags:
            t = r['edit_ts']
            first = bisect_right(stamps, t - spans['history'])
            end = bisect_left(stamps, t)
            settled_by = (t if as_of_edit else now) - spans['settle']
            r['n_prior'] = end - first
            r['n_prior_settled'] = max(
                0, min(end, bisect_right(stamps, settled_by)) - first)
            r['n_prior_reverted'] = reverted[t]
            r['n_prior_corrected'] = corrected[t]


def fetch_contexts(cur, where, **params):
    """A dict per flag matching `where`, with the keys score_flag reads."""
    from psycopg.rows import dict_row
    params = {'as_of_edit': False, 'history': '90 days', 'settle': '1 day',
              **params}
    previous, cur.row_factory = cur.row_factory, dict_row
    try:
        cur.execute(CONTEXT_SQL.format(where=where), params)
        rows = cur.fetchall()
        _add_history(cur, rows, params['history'], params['settle'],
                     params['as_of_edit'])
        for r in rows:
            # Flags stored before editor_type existed: go by the user name,
            # as report.py does (a bot then counts as registered).
            r['editor_type'] = r['editor_type'] or editor_type(r['event_user'])
        return rows
    finally:
        cur.row_factory = previous


def score_rows(rows, rates):
    """Adds 'triage' and 'reasons' to each context row, in place."""
    for r in rows:
        r['triage'], r['reasons'] = score_flag(
            r, rates.get(r['indicator_name'], PRIOR_RATE))
    return rows


def triage_open(cur, since='7 days', rate_window='30 days', settle='1 day'):
    """Open flags on edits within `since`, scored, best first."""
    rows = fetch_contexts(cur, OPEN_WHERE, since=since, settle=settle)
    score_rows(rows, fetch_rates(cur, rate_window, settle))
    rows.sort(key=lambda r: -r['triage'])
    return rows


def triage_ids(cur, ids, rate_window='30 days', settle='1 day'):
    """{flag id: (score, reasons)} for the given flags."""
    if not ids:
        return {}
    rows = fetch_contexts(cur, IDS_WHERE, ids=list(ids), settle=settle)
    score_rows(rows, fetch_rates(cur, rate_window, settle))
    return {r['id']: (r['triage'], r['reasons']) for r in rows}


def auc(scored):
    """Area under the ROC curve for [(score, resolved_bool)]: the chance a
    resolved flag outranks an unresolved one (ties count half). None when
    either side is empty."""
    pos = [s for s, y in scored if y]
    neg = [s for s, y in scored if not y]
    if not pos or not neg:
        return None
    ranked = sorted(scored, key=lambda t: t[0])
    # Average ranks over ties, then Mann-Whitney U.
    ranks, i = {}, 0
    while i < len(ranked):
        j = i
        while j + 1 < len(ranked) and ranked[j + 1][0] == ranked[i][0]:
            j += 1
        for k in range(i, j + 1):
            ranks[k] = (i + j) / 2 + 1
        i = j + 1
    rank_sum = sum(ranks[k] for k, (_, y) in enumerate(ranked) if y)
    return (rank_sum - len(pos) * (len(pos) + 1) / 2) / (len(pos) * len(neg))


BANDS = ((0, 20), (20, 40), (40, 60), (60, 80), (80, 101))


def calibration(rows, rates):
    """Lines comparing how well three rankings sort judged flags."""
    score_rows(rows, rates)
    outcome = [bool(r['reverted_at'] or r['corrected_at']) for r in rows]
    lines = []
    lines.append(f"{'triage band':<12} {'flags':>7} {'resolved':>9} {'share':>7}")
    for lo, hi in BANDS:
        band = [y for r, y in zip(rows, outcome) if lo <= r['triage'] < hi]
        share = f"{100 * sum(band) / len(band):5.1f}%" if band else "    –"
        lines.append(f"{lo:>3}-{min(hi, 100):<8} {len(band):>7} {sum(band):>9} {share:>7}")

    def fmt(v):
        return f"{v:.3f}" if v is not None else "–"

    tri = auc([(r['triage'], y) for r, y in zip(rows, outcome)])
    ind = auc([(rates.get(r['indicator_name'], PRIOR_RATE), y)
               for r, y in zip(rows, outcome)])
    scored = [(r['probability'], y) for r, y in zip(rows, outcome)
              if r['probability'] is not None]
    rr = auc(scored)
    tri_scored = auc([(r['triage'], y) for r, y in zip(rows, outcome)
                      if r['probability'] is not None])
    lines.append("")
    lines.append("How well each ranks resolved above unresolved flags "
                 "(AUC: 0.5 = no better than chance, 1 = perfect):")
    lines.append(f"  triage score        {fmt(tri)}  ({len(rows)} flags)")
    lines.append(f"  indicator alone     {fmt(ind)}")
    lines.append(f"  on flags with a revert-risk score ({len(scored)}):")
    lines.append(f"    revert risk alone {fmt(rr)}")
    lines.append(f"    triage score      {fmt(tri_scored)}")
    return lines


def format_open(rows, limit):
    lines = [f"{'score':>5}  {'when (UTC)':<16} {'indicator':<24} {'item':<11} "
             f"{'user':<22} why"]
    for r in rows[:limit]:
        when = r['edit_ts'].strftime('%Y-%m-%d %H:%M') if r['edit_ts'] else '?'
        user = (r['event_user'] or '?')[:22]
        lines.append(f"{r['triage']:5.1f}  {when:<16} {r['indicator_name'][:24]:<24} "
                     f"{(r['item_qid'] or '?'):<11} {user:<22} "
                     f"{format_reasons(r['reasons'])}")
    if len(rows) > limit:
        lines.append(f"... {len(rows) - limit} more")
    return lines


def main():
    from psycopg_pool import ConnectionPool

    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--since', default=None,
                    help="Edits within this interval (default: '7 days', "
                         "or '30 days' with --calibration)")
    ap.add_argument('--settle', default='1 day',
                    help="Only flags at least this old count toward an "
                         "indicator's rate and the calibration")
    ap.add_argument('--rate-window', default='30 days',
                    help="Flags used for each indicator's rate")
    ap.add_argument('--limit', type=int, default=30)
    ap.add_argument('--calibration', action='store_true',
                    help="Score judged flags and compare with their outcomes")
    args = ap.parse_args()

    pool = ConnectionPool(conninfo=DB_CONNINFO, min_size=1, max_size=2, open=True)
    try:
        ensure_tables(pool)
        with pool.connection() as conn, conn.cursor() as cur:
            if args.calibration:
                since = args.since or '30 days'
                rows = fetch_contexts(cur, JUDGED_WHERE, since=since,
                                      settle=args.settle, as_of_edit=True)
                rates = fetch_rates(cur, args.rate_window, args.settle)
                print(f"=== Triage calibration (edits in last {since}, judged "
                      f"after {args.settle}) ===")
                print("Indicator rates come from the same flags, so the "
                      "'indicator alone' figure is a little flattering.")
                for line in calibration(rows, rates):
                    print(line)
            else:
                since = args.since or '7 days'
                rows = triage_open(cur, since, args.rate_window, args.settle)
                print(f"=== Open flags by triage score (edits in last {since}) ===")
                for line in format_open(rows, args.limit):
                    print(line)
    finally:
        pool.close()


if __name__ == '__main__':
    main()
