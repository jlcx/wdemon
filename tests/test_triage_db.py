"""
Database tests for editor context, revert-risk scores and triage. Skipped
unless WDEMON_TEST_DSN names a scratch PostgreSQL database (see
test_db_integration.py).
"""
import os
import pathlib
from datetime import datetime, timedelta, timezone

import pytest

DSN = os.environ.get('WDEMON_TEST_DSN')
pytestmark = pytest.mark.skipif(not DSN, reason="WDEMON_TEST_DSN not set")

SCHEMA_SQL = (pathlib.Path(__file__).resolve().parent.parent
              / 'create_tables.sql').read_text()
NOW = datetime.now(timezone.utc)


@pytest.fixture
def pool():
    from psycopg_pool import ConnectionPool
    schema = 'wdemon_test_' + os.urandom(4).hex()
    p = ConnectionPool(conninfo=DSN, min_size=1, max_size=2, open=True,
                       kwargs={'options': f'-c search_path={schema}',
                               'autocommit': True})
    with p.connection() as conn:
        conn.execute(f'CREATE SCHEMA {schema}')
        conn.execute(SCHEMA_SQL)
    yield p
    with p.connection() as conn:
        conn.execute(f'DROP SCHEMA {schema} CASCADE')
    p.close()


def _event(rc_id, rev, user='U', age=timedelta(days=2), **extra):
    return {'id': rc_id, 'timestamp': (NOW - age).timestamp(), 'title': 'Q42',
            'user': user, 'revision': {'old': rev - 1, 'new': rev}, **extra}


def _score(rev, p, user='U', age=timedelta(days=2), **extra):
    return {'rev_id': rev, 'item_qid': 'Q42', 'event_ts': NOW - age,
            'user': user, 'probability': p, 'model_version': '3',
            'page_change_kind': 'edit', 'edit_count': None,
            'registered_at': None, 'user_groups': None, 'is_bot': None,
            'is_temp': None, **extra}


def test_patrolled_is_stored(pool):
    from db import record_flag
    record_flag(pool, _event(1, 10, patrolled=True), 'large_removal', {})
    record_flag(pool, _event(2, 11, patrolled=False), 'large_removal', {})
    record_flag(pool, _event(3, 12), 'large_removal', {})
    with pool.connection() as conn:
        rows = conn.execute('SELECT rc_id, editor_patrolled FROM flagged_events '
                            'ORDER BY rc_id').fetchall()
    assert rows == [(1, True), (2, False), (3, None)]


def test_patrolled_column_added_to_old_table(pool):
    import db
    with pool.connection() as conn:
        conn.execute('ALTER TABLE flagged_events DROP COLUMN editor_patrolled')
    assert db.ensure_flag_columns(pool) is True
    assert db.record_flag(pool, _event(1, 10, patrolled=True), 'x', {}) == 1


def test_scores_are_replay_safe_and_marked_reverted(pool):
    from revert_risk import mark_score_reverted, record_revert_risk
    assert record_revert_risk(pool, _score(10, 0.9)) == 1
    assert record_revert_risk(pool, _score(10, 0.9)) == 0
    assert record_revert_risk(pool, _score(11, 0.1), store_min=0.5) == 0
    when = NOW - timedelta(days=1)
    assert record_revert_risk(pool, _score(12, 0.3), reverted_at=when) == 1
    assert mark_score_reverted(pool, 10, when) == 1
    assert mark_score_reverted(pool, 10, NOW) == 0
    with pool.connection() as conn:
        rows = conn.execute('SELECT rev_id, reverted_at IS NOT NULL FROM '
                            'revert_risk_scores ORDER BY rev_id').fetchall()
    assert rows == [(10, True), (12, True)]


@pytest.fixture
def compared(pool):
    """Flags and scores covering each case of the comparison."""
    from db import mark_reverts_from_tags, record_flag
    from revert_risk import mark_score_reverted, record_revert_risk
    # 10: flagged, high score, reverted. 11: flagged, low score, standing.
    # 12: flagged, no score. 13: unflagged, high score, reverted.
    # 14: unflagged, low score.
    record_flag(pool, _event(1, 10), 'large_removal', {})
    record_flag(pool, _event(2, 10), 'bad_description', {'lang': 'en'})
    record_flag(pool, _event(3, 11), 'large_removal', {})
    record_flag(pool, _event(4, 12), 'large_removal', {})
    for rev, p in ((10, 0.9), (11, 0.05), (13, 0.95), (14, 0.01)):
        record_revert_risk(pool, _score(rev, p))
    for rev in (10, 13):
        tag = {'database': 'wikidatawiki', 'rev_id': rev, 'tags': ['mw-reverted'],
               'prior_state': {'tags': []},
               'meta': {'dt': (NOW - timedelta(days=1)).isoformat()}}
        mark_reverts_from_tags(pool, tag)
        mark_score_reverted(pool, rev, NOW - timedelta(days=1))
    return pool


def test_comparison_report(compared):
    from revert_risk import fetch_bands, fetch_by_indicator, fetch_examples
    a = ('7 days', '1 day', 0.8, 0.2)
    with compared.connection() as conn, conn.cursor() as cur:
        bands = {(b, f): rest for b, f, *rest in fetch_bands(cur, *a)}
        by_ind = {r[0]: r[1:] for r in fetch_by_indicator(cur, *a)}
        model_only = fetch_examples(cur, 'model_only', *a, 10)
        wdemon_only = fetch_examples(cur, 'wdemon_only', *a, 10)
    assert bands[('high', True)] == [1, 1, 1, 0]
    assert bands[('high', False)] == [1, 1, 1, 0]
    assert bands[('low', True)] == [1, 1, 0, 0]
    assert bands[('low', False)] == [1, 1, 0, 0]
    assert bands[(None, True)] == [1, 1, 0, 0]
    # large_removal: 3 flags, 2 scored, 1 high, 1 low (standing).
    assert by_ind['large_removal'][:2] == (3, 2)
    assert by_ind['large_removal'][3:] == (1, 1, 1, 0)
    assert [r[0] for r in model_only] == [13]
    assert [(r[0], r[5]) for r in wdemon_only] == [(11, ['large_removal'])]


def test_disagreement_view(compared):
    with compared.connection() as conn:
        rows = conn.execute('SELECT kind, rev_id, indicators FROM '
                            'revert_risk_disagreements ORDER BY rev_id').fetchall()
    assert rows == [('wdemon_only', 11, ['large_removal']),
                    ('model_only', 13, None)]


def test_prune_keeps_flagged_and_high(compared):
    from revert_risk import prune
    with compared.connection() as conn, conn.cursor() as cur:
        assert prune(cur, '1 day', 0.5) == 1
        cur.execute('SELECT rev_id FROM revert_risk_scores ORDER BY rev_id')
        assert [r[0] for r in cur.fetchall()] == [10, 11, 13]


def test_triage_ranks_open_flags(pool):
    from db import record_flag
    from revert_risk import record_revert_risk
    import triage
    # 'Vandal' had an earlier flag reverted; their new edit has a high
    # score and a new account. 'Veteran' is patrolled with many edits.
    record_flag(pool, _event(1, 10, user='Vandal', age=timedelta(days=3)),
                'large_removal', {}, reverted_at=NOW - timedelta(days=2))
    record_flag(pool, _event(2, 20, user='Vandal', age=timedelta(hours=2),
                             patrolled=False), 'large_removal', {})
    record_revert_risk(pool, _score(20, 0.9, user='Vandal',
                                    age=timedelta(hours=2), edit_count=4,
                                    registered_at=NOW - timedelta(days=3)))
    record_flag(pool, _event(3, 30, user='Veteran', age=timedelta(hours=1),
                             patrolled=True), 'large_removal', {})
    record_revert_risk(pool, _score(30, 0.05, user='Veteran',
                                    age=timedelta(hours=1), edit_count=90000,
                                    user_groups=['autopatrolled']))
    with pool.connection() as conn, conn.cursor() as cur:
        rows = triage.triage_open(cur)
    assert [r['event_user'] for r in rows] == ['Vandal', 'Veteran']
    top = rows[0]
    assert top['n_prior'] == 1 and top['n_prior_reverted'] == 1
    assert top['edit_count'] == 4 and top['context_from'] == 'edit'
    labels = [l for l, _ in top['reasons']]
    assert '1 earlier reverted' in labels and '<10 edits' in labels
    assert top['triage'] > 80 > 10 > rows[1]['triage']


def test_triage_ids_on_dict_cursor_and_profiles(pool):
    from psycopg.rows import dict_row
    from db import record_flag
    import triage
    record_flag(pool, _event(1, 10, user='P', age=timedelta(hours=1)),
                'large_removal', {})
    with pool.connection() as conn:
        conn.execute("INSERT INTO editor_profiles (user_name, edit_count, "
                     "registered_at) VALUES ('P', 5, NOW() - interval '1 year')")
        with conn.cursor(row_factory=dict_row) as cur:
            fid = conn.execute('SELECT id FROM flagged_events').fetchone()[0]
            scores = triage.triage_ids(cur, [fid])
            cur.execute('SELECT 1 AS one')
            assert cur.fetchone() == {'one': 1}
    score, reasons = scores[fid]
    assert ('<10 edits', 0.8) in reasons


def test_calibration_uses_reverts_known_at_the_edit(pool):
    from db import record_flag
    import triage
    # The earlier flag was reverted after the later edit, so calibration
    # must not count it; open triage does.
    record_flag(pool, _event(1, 10, user='X', age=timedelta(days=5)),
                'large_removal', {}, reverted_at=NOW - timedelta(days=1))
    record_flag(pool, _event(2, 20, user='X', age=timedelta(days=3)),
                'large_removal', {})
    with pool.connection() as conn, conn.cursor() as cur:
        judged = triage.fetch_contexts(cur, triage.JUDGED_WHERE, since='30 days',
                                       settle='1 day', as_of_edit=True)
        live = triage.fetch_contexts(cur, triage.OPEN_WHERE, since='30 days')
        rates = triage.fetch_rates(cur)
    later = [r for r in judged if r['revision_new'] == 20][0]
    assert (later['n_prior'], later['n_prior_reverted']) == (1, 0)
    assert (live[0]['n_prior'], live[0]['n_prior_reverted']) == (1, 1)
    lines = triage.calibration(judged, rates)
    assert any('triage score' in l for l in lines)


def test_refresh_profiles(pool):
    from db import record_flag
    from revert_risk import record_revert_risk
    import editor_context
    record_flag(pool, _event(1, 10, user='NeedsLookup'), 'large_removal', {})
    record_flag(pool, _event(2, 11, user='192.0.2.5'), 'large_removal', {})
    record_flag(pool, _event(3, 12, user='HasScore'), 'large_removal', {})
    record_revert_risk(pool, _score(12, 0.3, user='HasScore', edit_count=7))

    class Resp:
        def __init__(self, data):
            self.data = data

        def raise_for_status(self):
            pass

        def json(self):
            return self.data

    class Session:
        asked = []

        def get(self, url, params, timeout):
            self.asked.append(params['ususers'])
            return Resp({'query': {'users': [
                {'name': n, 'editcount': 3, 'registration': '2026-12-01T00:00:00Z',
                 'groups': ['*', 'user']} for n in params['ususers'].split('|')]}})

    s = Session()
    result = editor_context.refresh_profiles(pool, s)
    assert s.asked == ['NeedsLookup']
    assert result == {'asked': 1, 'stored': 1, 'api_errors': 0}
    # Fresh profiles aren't asked for again.
    assert editor_context.refresh_profiles(pool, s)['asked'] == 0


def test_late_score_knows_flags_and_reverts_from_before_a_restart(pool):
    """No RecentFlags or RevertedRevisions entry, as after a restart."""
    pytest.importorskip('pywikibot')
    import main
    from db import record_flag
    from revert_risk import ensure_scores_table, mark_score_reverted
    from tests.test_revert_risk import rr_event
    ensure_scores_table(pool)
    when = NOW - timedelta(days=1)
    record_flag(pool, _event(1, 10), 'large_removal', {})
    assert mark_score_reverted(pool, 11, when) == 0  # no score yet
    kinds = [main.handle_revert_risk(rr_event(rev_id=r, p=p), pool,
                                     recent_flags=main.RecentFlags(), store_min=0.5)
             for r, p in ((10, 0.05), (11, 0.95), (12, 0.05))]
    assert kinds == ['wdemon_only', 'model_only', None]
    with pool.connection() as conn:
        rows = conn.execute('SELECT rev_id, reverted_at FROM revert_risk_scores '
                            'ORDER BY rev_id').fetchall()
    # 10 is below store_min but flagged; 12 is below it and not flagged.
    assert rows == [(10, None), (11, when)]


def test_bands_use_the_same_revert_source_for_both_sides(pool):
    from db import record_flag
    from revert_risk import fetch_bands, record_revert_risk
    # Marked reverted by recheck.py; the monitor missed the tag event.
    record_flag(pool, _event(1, 10), 'large_removal', {}, reverted_at=NOW)
    record_revert_risk(pool, _score(10, 0.9))
    with pool.connection() as conn, conn.cursor() as cur:
        assert fetch_bands(cur, '7 days', '1 day', 0.8, 0.2) == \
            [('high', True, 1, 1, 0, 0)]


def test_recheck_scores(pool, monkeypatch):
    import recheck
    from revert_risk import recheck_scores, record_revert_risk
    for rev, p in ((10, 0.9), (11, 0.95), (12, 0.1)):
        record_revert_risk(pool, _score(rev, p))
    monkeypatch.setattr(recheck, '_api_get', lambda session, params: {
        'query': {'pages': [{'revisions': [
            {'revid': int(r), 'tags': ['mw-reverted'] if r == '11' else []}
            for r in params['revids'].split('|')]}]}})
    assert recheck_scores(pool, None) == {'checked': 2, 'reverted': 1, 'api_errors': 0}
    assert recheck_scores(pool, None)['checked'] == 1


def test_history_counts_match_per_flag_definition(pool):
    """The in-memory counts against a direct count for every flag."""
    import random
    import triage
    from db import record_flag
    rnd = random.Random(1)
    flags = []
    for i in range(150):
        ts = NOW - timedelta(hours=rnd.randrange(1, 24 * 120))
        rev = 1000 + i
        user = rnd.choice('AB')
        done = {k: ts + timedelta(hours=rnd.randrange(1, 400))
                if rnd.random() < 0.3 else None for k in ('rev', 'corr')}
        record_flag(pool, dict(_event(i + 1, rev, user=user), timestamp=ts.timestamp()),
                    'large_removal', {}, reverted_at=done['rev'])
        with pool.connection() as conn:
            conn.execute('UPDATE flagged_events SET corrected_at = %s WHERE rc_id = %s',
                         (done['corr'], i + 1))
            ts = conn.execute('SELECT event_timestamp FROM flagged_events '
                              'WHERE rc_id = %s', (i + 1,)).fetchone()[0]
        flags.append((user, rev, ts, done['rev'], done['corr']))
    for as_of in (False, True):
        with pool.connection() as conn, conn.cursor() as cur:
            rows = triage.fetch_contexts(cur, 'TRUE', as_of_edit=as_of)
        assert len(rows) == 150
        for r in rows:
            t = r['edit_ts']
            prior = [f for f in flags if f[0] == r['event_user']
                     and t - timedelta(days=90) < f[2] < t]

            def done(k):
                return sum(f[k] is not None and (not as_of or f[k] <= t) for f in prior)
            ref = (t if as_of else NOW) - timedelta(days=1)
            assert (r['n_prior'], r['n_prior_reverted'], r['n_prior_corrected'],
                    r['n_prior_settled']) == \
                (len(prior), done(3), done(4), sum(f[2] <= ref for f in prior))


def test_editor_type_from_name_and_profile_not_used_as_of_edit(pool):
    import triage
    from db import record_flag
    record_flag(pool, _event(1, 10, user='192.0.2.5'), 'large_removal', {})
    record_flag(pool, _event(2, 11, user='P'), 'large_removal', {})
    with pool.connection() as conn:
        conn.execute('UPDATE flagged_events SET editor_type = NULL')
        conn.execute("INSERT INTO editor_profiles (user_name, edit_count, "
                     "registered_at, user_groups) VALUES ('P', 20000, NOW() - "
                     "interval '1 year', '{autopatrolled}')")
        with conn.cursor() as cur:
            now = {r['rc']: r for r in _by_rev(triage.fetch_contexts(cur, 'TRUE'))}
            then = {r['rc']: r for r in _by_rev(
                triage.fetch_contexts(cur, 'TRUE', as_of_edit=True))}
    assert now[10]['editor_type'] == 'ip' and now[11]['editor_type'] == 'registered'
    assert now[11]['edit_count'] == 20000 and now[11]['user_groups'] == ['autopatrolled']
    assert then[11]['edit_count'] is None and then[11]['user_groups'] is None
    assert then[11]['registered_at'] is not None


def _by_rev(rows):
    return [dict(r, rc=r['revision_new']) for r in rows]


def test_missing_indexes_are_created(pool):
    import triage
    with pool.connection() as conn:
        for name in triage.INDEXES:
            conn.execute(f'DROP INDEX {name}')
    triage.ensure_tables(pool)
    with pool.connection() as conn:
        for name in triage.INDEXES:
            assert conn.execute('SELECT to_regclass(%s)', (name,)).fetchone()[0]
