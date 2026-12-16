"""Tests for language-independent revert detection from revision-tags-change."""
from datetime import datetime, timezone

from db import RevertedRevisions, added_tags, reverted_rev_from_tags


def _ev(**kw):
    base = {'database': 'wikidatawiki', 'rev_id': 2530834010,
            'tags': ['mw-reverted', 'mobile edit'],
            'prior_state': {'tags': ['mobile edit']}}
    base.update(kw)
    return base


def test_added_tags():
    assert added_tags(_ev()) == {'mw-reverted'}


def test_added_tags_without_prior_state():
    assert added_tags({'tags': ['mw-reverted']}) == {'mw-reverted'}


def test_reverted_rev_detected():
    assert reverted_rev_from_tags(_ev()) == 2530834010


def test_other_wiki_ignored():
    assert reverted_rev_from_tags(_ev(database='enwiki')) is None


def test_tag_already_present_ignored():
    ev = _ev(prior_state={'tags': ['mw-reverted', 'mobile edit']})
    assert reverted_rev_from_tags(ev) is None


def test_other_tag_added_ignored():
    ev = _ev(tags=['mobile edit', 'mw-manual-revert'])
    assert reverted_rev_from_tags(ev) is None


def test_missing_rev_id_ignored():
    ev = _ev()
    del ev['rev_id']
    assert reverted_rev_from_tags(ev) is None


def test_reverted_revisions_remembers_event_time():
    seen = RevertedRevisions()
    seen.observe(_ev(meta={'dt': '2026-12-14T12:00:00Z'}))
    seen.observe(_ev(rev_id=7, tags=['mobile edit']))
    assert seen.get(2530834010) == datetime(2026, 12, 14, 12, tzinfo=timezone.utc)
    assert seen.get(7) is None


def test_reverted_revisions_drops_oldest():
    seen = RevertedRevisions(max_size=2)
    for rev in (1, 2, 3):
        seen.observe(_ev(rev_id=rev))
    assert seen.get(1) is None
    assert seen.get(2) and seen.get(3)
