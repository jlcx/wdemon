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


T_EDIT = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)
T_FIX = T_EDIT + timedelta(minutes=10)


def _times(pool):
    with pool.connection() as conn:
        return conn.execute(
            'SELECT reverted_at, corrected_at FROM flagged_events').fetchall()


def test_revert_tag_replayed_before_the_edit(pool, monkeypatch):
    import main
    monkeypatch.setattr(main, 'ALL_INDICATORS', [main.large_removal])
    seen = main.RevertedRevisions()
    tag_ev = {'database': 'wikidatawiki', 'rev_id': 555,
              'meta': {'dt': T_FIX.isoformat()},
              'tags': ['mw-reverted'], 'prior_state': {'tags': []}}
    seen.observe(tag_ev)
    assert main.mark_reverts_from_tags(pool, tag_ev) == 0
    edit = _event(rev=555, ts=T_EDIT.timestamp())
    edit['length'] = {'old': 9000, 'new': 10}
    main.handle_recentchange(edit, pool, reverted_revisions=seen)
    assert _times(pool) == [(T_FIX, None)]


@pytest.mark.parametrize('comment', [
    '/* undo:0||555|U */', '/* restore:0||554|U */',
    'Reverted edits by [[Special:Contributions/U|U]]'])
def test_comment_reverts_use_event_time(pool, comment):
    from db import mark_reverts, record_flag
    record_flag(pool, _event(rev=555), 'large_removal', {'details': 'x'})
    ev = dict(_event(2, 556, T_FIX.timestamp()), comment=comment)
    assert mark_reverts(pool, ev) == 1
    assert _times(pool) == [(T_FIX, None)]


@pytest.mark.parametrize('name,details,comment', [
    ('bad_description', {'lang': 'en'}, '/* wbsetdescription-set:1|en */ x'),
    ('labels_less_consistent', {'lang': 'en'}, '/* wbsetlabel-set:1|en */ x'),
    ('self_reference_added', {'property_id': 'P31'},
     '/* wbsetclaim-update:2||1 */ [[Property:P31]]: [[Q5]]')])
def test_corrections_use_event_time(pool, name, details, comment):
    from db import mark_corrections, record_flag
    record_flag(pool, _event(), name, details)
    ev = dict(_event(2, 101, T_FIX.timestamp()), comment=comment)
    assert mark_corrections(pool, ev, set()) == 1
    assert _times(pool) == [(None, T_FIX)]


@pytest.mark.parametrize('name,details,comment', [
    ('bad_description', {'lang': 'en'}, '/* wbsetdescription-set:1|en */ x'),
    ('labels_less_consistent', {'lang': 'en'}, '/* wbsetlabel-set:1|en */ x'),
    ('self_reference_added', {'property_id': 'P31'},
     '/* wbsetclaim-update:2||1 */ [[Property:P31]]: [[Q5]]'),
    ('large_removal', {}, '/* restore:0||90|U */'),
    ('large_removal', {}, 'Reverted edits by [[Special:Contributions/U|U]]')])
def test_replayed_older_edit_does_not_close_newer_flag(
        pool, name, details, comment):
    from db import mark_corrections, mark_reverts, record_flag
    record_flag(pool, _event(rev=100), name, dict(details, details='x'))
    older = dict(_event(2, 95), comment=comment)
    assert mark_corrections(pool, older, set()) == 0
    assert mark_reverts(pool, older) == 0
    newer = dict(_event(3, 105), comment=comment)
    assert mark_corrections(pool, newer, set()) + mark_reverts(pool, newer) == 1


@pytest.mark.parametrize('name,details,comment', [
    ('bad_description', {'lang': 'be-tarask'},
     '/* wbsetdescription-remove:1|be-tarask */ the best singer.'),
    ('self_reference_added', {'property_id': 'P361'},
     '/* wbremoveclaims-remove:1| */ [[Property:P361]]: [[Q42]]')])
def test_removing_the_problem_corrects_its_flag(
        pool, monkeypatch, name, details, comment):
    import main
    monkeypatch.setattr(main, 'ALL_INDICATORS',
                        [main.bad_description, main.self_reference_added])
    main.record_flag(pool, _event(), name, details)
    main.handle_recentchange(
        dict(_event(2, 101, T_FIX.timestamp()), comment=comment), pool)
    assert _times(pool) == [(None, T_FIX)]


def _split(rows):
    """{(group, indicator): (judged, reverted, corrected, standing, fresh, inferred)}"""
    return {(g, i): tuple(c[:5]) + (c[6],) for g, i, *c in rows}


def test_record_flag_stores_language_and_editor_type(pool):
    from db import record_flag
    ev = dict(_event(), user='192.0.2.1',
              comment='/* wbsetdescription-add:1|de */ bester Sänger')
    record_flag(pool, ev, 'bad_description', {'lang': 'de'})
    record_flag(pool, dict(_event(2, 101), bot=True), 'large_removal', {})
    with pool.connection() as conn:
        rows = conn.execute('SELECT rc_id, edit_lang, editor_type FROM '
                            'flagged_events ORDER BY rc_id').fetchall()
    assert rows == [(1, 'de', 'ip'), (2, None, 'bot')]


def test_split_outcomes_mix_stored_and_older_rows(pool):
    from db import record_flag
    from report import fetch_split_outcomes
    old = (datetime.now(timezone.utc) - timedelta(days=2)).timestamp()
    term = '/* wbsetlabel-set:1|fr */ x'
    record_flag(pool, dict(_event(1, 10, old), user='~2026-10001-01',
                           comment=term), 'labels_less_consistent', {'lang': 'fr'})
    record_flag(pool, dict(_event(2, 11, old), user='Bot', bot=True),
                'large_removal', {})
    record_flag(pool, dict(_event(3, 12), user='A', comment=term),
                'labels_less_consistent', {'lang': 'fr'})  # fresh
    # Rows stored before the columns existed: editor type from the user
    # name, language from the details.
    record_flag(pool, dict(_event(4, 13, old), user='2001:DB8:0:0:8:800:200C:417A'),
                'bad_description', {'lang': 'en'})
    record_flag(pool, dict(_event(5, 14, old), user='Bot'), 'large_removal', {})
    with pool.connection() as conn:
        conn.execute("UPDATE flagged_events SET edit_lang = NULL, editor_type = NULL "
                     "WHERE rc_id IN (4, 5)")
        conn.execute("UPDATE flagged_events SET reverted_at = "
                     "event_timestamp + interval '1 hour' WHERE rc_id IN (1, 4)")
        with conn.cursor() as cur:
            editor = _split(fetch_split_outcomes(cur, 'editor', '7 days', '1 day'))
            lang = _split(fetch_split_outcomes(cur, 'language', '7 days', '1 day'))
    assert editor[('temp', None)] == (1, 1, 0, 0, 0, 0)
    assert editor[('ip', 'bad_description')] == (1, 1, 0, 0, 0, 1)
    assert editor[('bot', None)] == (1, 0, 0, 1, 0, 0)
    assert editor[('registered', None)] == (1, 0, 0, 1, 1, 1)
    assert lang[('fr', None)] == (1, 1, 0, 0, 1, 0)
    assert lang[('en', 'bad_description')] == (1, 1, 0, 0, 0, 0)
    assert lang[(None, 'large_removal')] == (2, 0, 0, 2, 0, 0)


def test_split_outcomes_before_columns_exist(pool):
    from db import ensure_flag_columns, record_flag
    from report import fetch_split_outcomes
    old = (datetime.now(timezone.utc) - timedelta(days=2)).timestamp()
    with pool.connection() as conn:
        conn.execute('ALTER TABLE flagged_events DROP COLUMN edit_lang, '
                     'DROP COLUMN editor_type')
        conn.execute("INSERT INTO flagged_events (rc_id, event_timestamp, "
                     "event_user, indicator_name, indicator_details) VALUES "
                     "(1, to_timestamp(%s), '192.0.2.9', 'bad_description', "
                     "'{\"lang\": \"nl\"}')", (old,))
        with conn.cursor() as cur:
            editor = _split(fetch_split_outcomes(cur, 'editor', '7 days', '1 day'))
            lang = _split(fetch_split_outcomes(cur, 'language', '7 days', '1 day'))
    assert editor[('ip', None)] == (1, 0, 0, 1, 0, 1)
    assert lang[('nl', None)] == (1, 0, 0, 1, 0, 0)
    assert ensure_flag_columns(pool)
    assert record_flag(pool, dict(_event(2, 20), user='X'), 'large_removal', {}) == 1


def test_flags_still_stored_when_columns_cannot_be_added(pool, monkeypatch):
    import db
    with pool.connection() as conn:
        conn.execute('ALTER TABLE flagged_events DROP COLUMN edit_lang, '
                     'DROP COLUMN editor_type')
    # Stand-in for an ALTER the monitor's role isn't allowed to run.
    monkeypatch.setattr(db, 'FLAG_COLUMNS_DDL', 'SELECT no_such_column')
    monkeypatch.setattr(db, '_store_context', True)
    assert db.ensure_flag_columns(pool) is False
    assert db.record_flag(pool, _event(), 'large_removal', {}) == 1
    monkeypatch.undo()
    assert db.ensure_flag_columns(pool) is True
    assert db.record_flag(pool, dict(_event(2, 101), user='192.0.2.1'),
                          'large_removal', {}) == 1
    with pool.connection() as conn:
        rows = conn.execute('SELECT rc_id, editor_type FROM flagged_events '
                            'ORDER BY rc_id').fetchall()
    assert rows == [(1, None), (2, 'ip')]


class _DownPool:
    def connection(self):
        raise ConnectionError('database is starting up')


@pytest.mark.parametrize('columns_exist', [True, False])
def test_database_down_at_startup_is_rechecked(pool, monkeypatch, columns_exist):
    import db
    monkeypatch.setattr(db, '_store_context', None)
    if not columns_exist:
        with pool.connection() as conn:
            conn.execute('ALTER TABLE flagged_events DROP COLUMN edit_lang, '
                         'DROP COLUMN editor_type')
    assert db.ensure_flag_columns(_DownPool()) is False
    assert db.record_flag(pool, _event(), 'large_removal', {}) == 1
    assert db._store_context is columns_exist
    if columns_exist:
        with pool.connection() as conn:
            row = conn.execute('SELECT editor_type FROM flagged_events').fetchone()
        assert row == ('registered',)


def test_overlong_language_does_not_lose_the_flag(pool):
    from db import record_flag
    ev = dict(_event(), comment=f"/* wbsetlabel-set:1|{'a' * 41} */ x")
    assert record_flag(pool, ev, 'large_removal', {}) == 1
