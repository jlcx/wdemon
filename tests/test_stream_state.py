"""Tests for stream_state: resume position maths and save throttling."""
from datetime import datetime, timedelta, timezone

from stream_state import (
    MAX_RESUME_AGE, RESUME_OVERLAP, StreamPosition, event_dt, format_since,
    resume_since,
)

NOW = datetime(2026, 12, 14, 12, 0, 0, tzinfo=timezone.utc)


def test_event_dt_prefers_meta_dt():
    ev = {'meta': {'dt': '2026-12-14T11:59:30.123Z'}, 'timestamp': 0}
    assert event_dt(ev) == datetime(2026, 12, 14, 11, 59, 30, 123000,
                                    tzinfo=timezone.utc)


def test_event_dt_falls_back_to_timestamp():
    ev = {'meta': {}, 'timestamp': 1765713600}
    assert event_dt(ev) == datetime.fromtimestamp(1765713600, tz=timezone.utc)


def test_event_dt_none_when_unparseable():
    assert event_dt({'meta': {'dt': 'garbage'}}) is None
    assert event_dt({}) is None


def test_resume_none_when_no_saved_position():
    assert resume_since(None, now=NOW) == (None, False)


def test_resume_steps_back_by_overlap():
    last = NOW - timedelta(minutes=5)
    assert resume_since(last, now=NOW) == (last - RESUME_OVERLAP, False)


def test_resume_capped_at_max_age():
    last = NOW - timedelta(days=30)
    since, capped = resume_since(last, now=NOW)
    assert capped is True
    assert since == NOW - MAX_RESUME_AGE


def test_resume_never_in_future():
    last = NOW + timedelta(hours=1)
    assert resume_since(last, now=NOW) == (NOW, False)


def test_format_since():
    assert format_since(datetime(2026, 1, 2, 3, 4, 5, 999, tzinfo=timezone.utc)) \
        == '2026-01-02T03:04:05Z'


class FakeCursor:
    def __init__(self, store):
        self.store = store
        self.row = None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        if sql.lstrip().startswith('INSERT INTO stream_state'):
            name, dt = params
            self.store['writes'].append(dt)
            old = self.store['rows'].get(name)
            self.store['rows'][name] = max(old, dt) if old else dt
        elif sql.lstrip().startswith('SELECT last_event_dt'):
            v = self.store['rows'].get(params[0])
            self.row = (v,) if v else None

    def fetchone(self):
        return self.row


class FakePool:
    def __init__(self):
        self.store = {'rows': {}, 'writes': []}

    def connection(self):
        pool = self

        class Conn:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def cursor(self):
                return FakeCursor(pool.store)
        return Conn()


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def _ev(dt):
    return {'meta': {'dt': dt.isoformat().replace('+00:00', 'Z')}}


def test_position_saves_first_event_then_throttles():
    pool, clock = FakePool(), Clock()
    pos = StreamPosition(pool, 's', save_interval=10, clock=clock)
    pos.observe(_ev(NOW))
    clock.t = 5
    pos.observe(_ev(NOW + timedelta(seconds=5)))
    assert pool.store['writes'] == [NOW]
    clock.t = 11
    pos.observe(_ev(NOW + timedelta(seconds=11)))
    assert pool.store['writes'] == [NOW, NOW + timedelta(seconds=11)]


def test_position_does_not_go_backwards():
    pool, clock = FakePool(), Clock()
    pos = StreamPosition(pool, 's', save_interval=0, clock=clock)
    pos.observe(_ev(NOW))
    pos.observe(_ev(NOW - timedelta(minutes=1)))
    assert pos.last_dt == NOW
    assert pool.store['writes'] == [NOW]


def test_position_round_trip_and_since():
    pool, clock = FakePool(), Clock()
    StreamPosition(pool, 's', clock=clock).observe(_ev(NOW))
    pos = StreamPosition(pool, 's', clock=clock)
    assert pos.load() == NOW
    assert pos.since(now=NOW + timedelta(minutes=1)) == \
        format_since(NOW - RESUME_OVERLAP)


def test_position_without_pool_is_harmless():
    pos = StreamPosition(None, 's')
    assert pos.load() is None
    pos.observe(_ev(NOW))
    pos.save()
    assert pos.last_dt == NOW
