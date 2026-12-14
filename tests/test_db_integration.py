"""
Database round-trip tests for replay-safe inserts, tag-based reverts, the
outcomes query and the stream position table. They need a scratch PostgreSQL
database and are skipped unless WDEMON_TEST_DSN is set, e.g.

    createdb wdemon_test
    WDEMON_TEST_DSN="dbname=wdemon_test" pytest tests/test_db_integration.py

Each test runs in tables it creates in a temporary schema.
"""
import os
import pathlib
from datetime import datetime, timedelta, timezone

import pytest

DSN = os.environ.get('WDEMON_TEST_DSN')
pytestmark = pytest.mark.skipif(not DSN, reason="WDEMON_TEST_DSN not set")

SCHEMA_SQL = (pathlib.Path(__file__).resolve().parent.parent
              / 'create_tables.sql').read_text()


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


def _event(rc_id=1, rev=100, ts=None):
    ts = ts or datetime.now(timezone.utc).timestamp()
    return {'id': rc_id, 'timestamp': ts, 'title': 'Q42', 'user': 'U',
            'revision': {'old': rev - 1, 'new': rev}}


def test_record_flag_is_replay_safe(pool):
    from db import record_flag
    ev = _event()
    assert record_flag(pool, ev, 'large_removal', {'details': 'x'}) == 1
    assert record_flag(pool, ev, 'large_removal', {'details': 'x'}) == 0
    assert record_flag(pool, ev, 'bad_description', {'details': 'y'}) == 1
    with pool.connection() as conn:
        n = conn.execute('SELECT COUNT(*) FROM flagged_events').fetchone()[0]
    assert n == 2


def test_mark_reverts_from_tags(pool):
    from db import mark_reverts_from_tags, record_flag
    record_flag(pool, _event(rev=555), 'large_removal', {'details': 'x'})
    tag_ev = {'database': 'wikidatawiki', 'rev_id': 555,
              'tags': ['mw-reverted'], 'prior_state': {'tags': []}}
    assert mark_reverts_from_tags(pool, tag_ev) == 1
    assert mark_reverts_from_tags(pool, tag_ev) == 0


def test_outcomes_query(pool):
    from db import record_flag
    from report import fetch_indicator_outcomes
    old = (datetime.now(timezone.utc) - timedelta(days=2)).timestamp()
    record_flag(pool, _event(1, 10, old), 'a', {'details': ''})
    record_flag(pool, _event(2, 11, old), 'a', {'details': ''})
    record_flag(pool, _event(3, 12, old), 'a', {'details': ''})
    record_flag(pool, _event(4, 13), 'a', {'details': ''})  # fresh
    with pool.connection() as conn:
        conn.execute("UPDATE flagged_events SET reverted_at = "
                     "event_timestamp + interval '1 hour' WHERE rc_id = 1")
        conn.execute("UPDATE flagged_events SET corrected_at = NOW() WHERE rc_id = 2")
        with conn.cursor() as cur:
            rows = fetch_indicator_outcomes(cur, '7 days', '1 day')
    assert len(rows) == 1
    name, judged, rev, corr, standing, fresh, med = rows[0]
    assert (name, judged, rev, corr, standing, fresh) == ('a', 3, 1, 1, 1, 1)
    assert round(med) == 3600


def test_stream_position_round_trip(pool):
    from stream_state import StreamPosition
    t = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)
    pos = StreamPosition(pool, 'test', save_interval=0)
    pos.observe({'meta': {'dt': '2026-12-14T12:00:00Z'}})
    pos.observe({'meta': {'dt': '2026-12-14T11:00:00Z'}})
    again = StreamPosition(pool, 'test')
    assert again.load() == t
