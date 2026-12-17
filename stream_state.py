"""
Persisted stream position, so the monitor can resume after a disconnect or a
restart instead of silently skipping every edit made while it was away.

EventStreams accepts a `since` timestamp and replays history from there
(Wikimedia keeps roughly 7-31 days, depending on the stream). We keep the
`meta.dt` of the newest event we processed in a one-row-per-stream table and
pass it back, minus a small overlap, whenever the stream is (re)opened.

Streams sharing one connection do not replay in step, so each has its own
position and the connection resumes from the oldest (see StreamPositions).

Replayed events are harmless: record_flag skips a flag that is already stored
for the same (rc_id, indicator), and the revert/correction updates only touch
rows that are still unresolved.
"""
import logging
import time
from datetime import datetime, timedelta, timezone

logger = logging.getLogger(__name__)

STATE_DDL = """
CREATE TABLE IF NOT EXISTS stream_state (
    stream_name   TEXT PRIMARY KEY,
    last_event_dt TIMESTAMPTZ NOT NULL,
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
)
"""

# EventStreams retention is "likely between 7 and 31 days"; asking for more
# than the shortest guarantee just gets whatever the server still has, so cap
# the request and say so in the log.
MAX_RESUME_AGE = timedelta(days=7)
# Partitions are not strictly ordered by meta.dt, so step back a little.
RESUME_OVERLAP = timedelta(seconds=30)
# Write the position at most this often; a crash then replays at most this
# much plus the overlap.
SAVE_INTERVAL_SECONDS = 10.0


def event_dt(event):
    """UTC datetime of an event: meta.dt when present, else the recentchange
    `timestamp` (Unix seconds). None if neither parses."""
    meta = event.get('meta') or {}
    dt = meta.get('dt')
    if isinstance(dt, str) and dt:
        try:
            parsed = datetime.fromisoformat(dt.replace('Z', '+00:00'))
        except ValueError:
            parsed = None
        if parsed is not None:
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.astimezone(timezone.utc)
    ts = event.get('timestamp')
    if isinstance(ts, (int, float)):
        return datetime.fromtimestamp(ts, tz=timezone.utc)
    return None


def resume_since(last_dt, now=None, max_age=MAX_RESUME_AGE,
                 overlap=RESUME_OVERLAP):
    """
    The `since` value to open the stream with, or None to start at "now".

    Returns (since_datetime_or_None, capped) where `capped` is True when the
    saved position was older than `max_age` and the request was clamped, i.e.
    events between last_dt and the returned value are lost for good.
    """
    if last_dt is None:
        return None, False
    now = now or datetime.now(timezone.utc)
    since = last_dt - overlap
    oldest = now - max_age
    if since < oldest:
        return oldest, True
    if since > now:
        # Clock skew or a bogus saved value; don't ask for the future.
        return now, False
    return since, False


def format_since(dt):
    """ISO 8601 with a Z suffix, the form EventStreams documents for `since`."""
    return dt.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


class StreamPosition:
    """Tracks the newest event seen and saves it to `stream_state`.

    Use one instance per logical consumer (`name`), call observe() for every
    event handled, and since() when opening or reopening the stream.
    """

    def __init__(self, db_pool, name, save_interval=SAVE_INTERVAL_SECONDS,
                 clock=time.monotonic):
        self.db_pool = db_pool
        self.name = name
        self.save_interval = save_interval
        self._clock = clock
        self._last_dt = None
        self._saved_dt = None
        self._last_save = None
        self._ensured = False

    @property
    def last_dt(self):
        return self._last_dt

    def _ensure_table(self, cur):
        if not self._ensured:
            cur.execute(STATE_DDL)
            self._ensured = True

    def start_at(self, dt):
        """Set and save the position if there is none yet."""
        if self._last_dt is None:
            self._last_dt = dt
            self.save()

    def load(self):
        """Read the saved position into memory. Returns it (or None)."""
        if not self.db_pool:
            return None
        try:
            with self.db_pool.connection() as conn, conn.cursor() as cur:
                self._ensure_table(cur)
                cur.execute(
                    "SELECT last_event_dt FROM stream_state WHERE stream_name = %s",
                    (self.name,),
                )
                row = cur.fetchone()
        except Exception as e:
            logger.error(f"stream_state load failed: {e}", exc_info=True)
            return None
        if row and row[0] is not None:
            saved = row[0]
            if self._last_dt is None or saved > self._last_dt:
                self._last_dt = saved
            self._saved_dt = saved
        return self._last_dt

    def observe(self, event):
        """Advance the in-memory position and save it if the interval passed."""
        dt = event_dt(event)
        if dt is None:
            return
        if self._last_dt is None or dt > self._last_dt:
            self._last_dt = dt
        now = self._clock()
        if self._last_save is None or now - self._last_save >= self.save_interval:
            self.save()

    def save(self):
        """Write the in-memory position. Never raises."""
        self._last_save = self._clock()
        if not self.db_pool or self._last_dt is None:
            return
        if self._saved_dt is not None and self._last_dt <= self._saved_dt:
            return
        try:
            with self.db_pool.connection() as conn, conn.cursor() as cur:
                self._ensure_table(cur)
                cur.execute(
                    """
                    INSERT INTO stream_state (stream_name, last_event_dt, updated_at)
                    VALUES (%s, %s, NOW())
                    ON CONFLICT (stream_name) DO UPDATE
                       SET last_event_dt = GREATEST(stream_state.last_event_dt,
                                                    EXCLUDED.last_event_dt),
                           updated_at = NOW()
                    """,
                    (self.name, self._last_dt),
                )
            self._saved_dt = self._last_dt
        except Exception as e:
            logger.error(f"stream_state save failed: {e}", exc_info=True)

    def since(self, now=None):
        """`since` string for EventStreams, or None to start live.

        Logs a warning when the gap exceeds MAX_RESUME_AGE (events lost)."""
        since_dt, capped = resume_since(self._last_dt, now=now)
        if since_dt is None:
            return None
        if capped:
            logger.warning(
                f"{self.name}: last position {self._last_dt.isoformat()} is older "
                f"than {MAX_RESUME_AGE}; resuming from {since_dt.isoformat()}, "
                f"edits in between are not replayed (run recheck.py for "
                f"flags already stored)")
        return format_since(since_dt)


class StreamPositions:
    """One StreamPosition per stream read over a shared connection.

    `streams` are the names events carry in `meta.stream`. since() is based on
    the stream that is furthest behind; the others replay events they already
    handled, which is harmless (see the module docstring).

    Streams in `optional` never decide where to resume. One that went quiet or
    was switched off for a while would otherwise make every other stream replay
    from its old position. The cost is that an interruption while an optional
    stream lags behind the others skips the events in between.
    """

    def __init__(self, db_pool, prefix, streams, optional=(), **kwargs):
        self._optional = frozenset(optional)
        self._positions = {
            s: StreamPosition(db_pool, f'{prefix}:{s}', **kwargs)
            for s in streams
        }

    def load(self):
        for pos in self._positions.values():
            pos.load()

    def observe(self, event):
        """Advance the position of the stream the event came from."""
        stream = (event.get('meta') or {}).get('stream')
        pos = self._positions.get(stream)
        if pos is None:
            logger.warning(f"event from untracked stream {stream!r}")
            return
        pos.observe(event)

    def save(self):
        for pos in self._positions.values():
            pos.save()

    def since(self, now=None):
        """`since` string for EventStreams, or None to start live.

        A stream without a position gets one here (the oldest known, or now
        on a first run). Otherwise an interruption before its first event
        would resume from the other streams' positions and skip its events."""
        known = [p for s, p in self._positions.items()
                 if p.last_dt is not None and s not in self._optional]
        oldest = min(known, key=lambda p: p.last_dt) if known else None
        start = oldest.last_dt if oldest else now or datetime.now(timezone.utc)
        for pos in self._positions.values():
            pos.start_at(start)
        return oldest.since(now=now) if oldest else None
