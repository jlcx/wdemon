#!/usr/bin/env python3
"""
Editor context for flags the revert-risk stream doesn't cover.

triage.py ranks a flag partly on who made the edit: edit count, account age
and user groups. For an item edit those come from the edit's revert-risk
score (revert_risk.py), which records them as they were at the edit. Edits
to properties and lexemes, edits made while the monitor ran without that
stream, and scores not yet arrived have none. This fills editor_profiles
for the editors of such open flags from the Wikidata API (list=users, 50
names a request). These are the editor's values now, not at the edit.

IP editors have no account and are skipped. Profiles are refetched after
--max-age.

Usage:
    python editor_context.py [--since '7 days'] [--max-age '7 days'] [--max-users 500]
"""
import argparse
import logging
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

DB_CONNINFO = "dbname=algae"
API_URL = "https://www.wikidata.org/w/api.php"
USER_AGENT = "wdemon/0.1 (https://github.com/jlcx/wdemon)"
API_BATCH = 50

PROFILES_DDL = """
CREATE TABLE IF NOT EXISTS editor_profiles (
    user_name     VARCHAR(255) PRIMARY KEY,
    edit_count    INTEGER,
    registered_at TIMESTAMPTZ,
    user_groups   TEXT[],
    missing       BOOLEAN NOT NULL DEFAULT FALSE,  -- the API knows no such account
    fetched_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
"""


def ensure_profiles_table(db_pool):
    try:
        with db_pool.connection() as conn, conn.cursor() as cur:
            cur.execute(PROFILES_DDL)
        return True
    except Exception as e:
        logger.error(f"could not create editor_profiles: {e}", exc_info=True)
        return False


def _parse_dt(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace('Z', '+00:00')).astimezone(timezone.utc)
    except ValueError:
        return None


def parse_users_response(data):
    """{user name: profile dict} from a list=users response (formatversion 2)."""
    out = {}
    for u in (data.get('query') or {}).get('users') or []:
        name = u.get('name')
        if not name:
            continue
        if u.get('missing') or u.get('invalid'):
            out[name] = {'edit_count': None, 'registered_at': None,
                         'user_groups': None, 'missing': True}
            continue
        groups = u.get('groups')
        count = u.get('editcount')
        out[name] = {
            'edit_count': count if isinstance(count, int) else None,
            'registered_at': _parse_dt(u.get('registration')),
            'user_groups': [g for g in groups if g != '*'] if isinstance(groups, list) else None,
            'missing': False,
        }
    return out


def fetch_profiles(session, names):
    """Profiles for `names` from the API, batched. Returns (profiles, errors)."""
    profiles, errors = {}, 0
    for i in range(0, len(names), API_BATCH):
        chunk = names[i:i + API_BATCH]
        try:
            resp = session.get(API_URL, params={
                'action': 'query', 'list': 'users', 'ususers': '|'.join(chunk),
                'usprop': 'editcount|registration|groups', 'format': 'json',
                'formatversion': '2', 'maxlag': '5'}, timeout=20)
            resp.raise_for_status()
            data = resp.json()
            if 'error' in data:
                raise RuntimeError(f"API error: {data['error'].get('code')}")
        except Exception as e:
            logger.warning(f"editor profile query failed: {e}")
            errors += 1
            continue
        profiles.update(parse_users_response(data))
    return profiles, errors


# Editors of open flags with no score-based context and no fresh profile.
STALE_EDITORS_SQL = """
    SELECT DISTINCT f.event_user
      FROM flagged_events f
      LEFT JOIN revert_risk_scores s ON s.rev_id = f.revision_new
      LEFT JOIN editor_profiles p ON p.user_name = f.event_user
     WHERE f.reverted_at IS NULL AND f.corrected_at IS NULL
       AND COALESCE(f.event_timestamp, f.processed_timestamp) > NOW() - %(since)s::interval
       AND f.event_user IS NOT NULL
       AND f.event_user !~ %(ipv4)s AND f.event_user !~ %(ipv6)s
       AND s.edit_count IS NULL
       AND (p.user_name IS NULL OR p.fetched_at < NOW() - %(max_age)s::interval)
     LIMIT %(max_users)s
"""

UPSERT_SQL = """
    INSERT INTO editor_profiles
        (user_name, edit_count, registered_at, user_groups, missing, fetched_at)
    VALUES (%(name)s, %(edit_count)s, %(registered_at)s, %(user_groups)s,
            %(missing)s, NOW())
    ON CONFLICT (user_name) DO UPDATE
       SET edit_count = EXCLUDED.edit_count,
           registered_at = EXCLUDED.registered_at,
           user_groups = EXCLUDED.user_groups,
           missing = EXCLUDED.missing,
           fetched_at = NOW()
"""


def refresh_profiles(db_pool, session, since='7 days', max_age='7 days',
                     max_users=500):
    """Fetch and store profiles for editors of open flags that lack context.
    Returns {'asked': n, 'stored': n, 'api_errors': n}."""
    from revert_risk import ensure_scores_table
    from utils import IPV4_USER_RE, IPV6_USER_RE
    ensure_scores_table(db_pool)
    ensure_profiles_table(db_pool)
    with db_pool.connection() as conn, conn.cursor() as cur:
        cur.execute(STALE_EDITORS_SQL, {
            'since': since, 'max_age': max_age, 'max_users': max_users,
            'ipv4': IPV4_USER_RE, 'ipv6': IPV6_USER_RE})
        names = [r[0] for r in cur.fetchall()]
    if not names:
        return {'asked': 0, 'stored': 0, 'api_errors': 0}
    profiles, errors = fetch_profiles(session, names)
    with db_pool.connection() as conn, conn.cursor() as cur:
        for name, prof in profiles.items():
            cur.execute(UPSERT_SQL, {'name': name, **prof})
    return {'asked': len(names), 'stored': len(profiles), 'api_errors': errors}


def main():
    import requests
    from psycopg_pool import ConnectionPool

    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--since', default='7 days',
                    help="Open flags on edits within this interval")
    ap.add_argument('--max-age', default='7 days',
                    help="Refetch profiles older than this")
    ap.add_argument('--max-users', type=int, default=500)
    args = ap.parse_args()

    session = requests.Session()
    session.headers['User-Agent'] = USER_AGENT
    pool = ConnectionPool(conninfo=DB_CONNINFO, min_size=1, max_size=2, open=True)
    try:
        print(refresh_profiles(pool, session, args.since, args.max_age,
                               args.max_users))
    finally:
        pool.close()


if __name__ == '__main__':
    main()
