"""Parsing and handling of Wikidata revert-risk score events."""
from datetime import datetime, timezone

import pytest

import revert_risk
from revert_risk import (disagreement, parse_revert_risk, revert_probability,
                         format_bands, format_examples)


def rr_event(rev_id=2345678901, p=0.91, **over):
    """Shaped like Lift Wing's prediction_classification_change events."""
    ev = {
        '$schema': '/mediawiki/page/prediction_classification_change/1.3.0',
        'meta': {'stream': revert_risk.STREAM, 'domain': 'www.wikidata.org',
                 'dt': '2026-12-16T20:00:05Z'},
        'dt': '2026-12-16T20:00:01Z',
        'wiki_id': 'wikidatawiki',
        'changelog_kind': 'update',
        'page_change_kind': 'edit',
        'page': {'page_id': 1, 'page_title': 'Q42', 'namespace_id': 0,
                 'is_redirect': False},
        'performer': {'user_text': 'NewUser', 'user_id': 9, 'edit_count': 3,
                      'registration_dt': '2026-12-16T08:00:00Z',
                      'groups': ['*', 'user'], 'is_bot': False,
                      'is_temp': False, 'is_system': False},
        'revision': {'rev_id': rev_id, 'rev_dt': '2026-12-16T20:00:00Z',
                     'rev_parent_id': rev_id - 1},
        'predicted_classification': {
            'model_name': 'revertrisk-wikidata', 'model_version': '3',
            'predictions': ['true' if p > 0.5 else 'false'],
            'probabilities': {'true': p, 'false': 1 - p}},
    }
    ev.update(over)
    return ev


def test_parse_full_event():
    s = parse_revert_risk(rr_event())
    assert s['rev_id'] == 2345678901
    assert s['item_qid'] == 'Q42'
    assert s['probability'] == pytest.approx(0.91)
    assert s['model_version'] == '3'
    assert s['event_ts'] == datetime(2026, 12, 16, 20, 0, tzinfo=timezone.utc)
    assert s['user'] == 'NewUser'
    assert s['edit_count'] == 3
    assert s['registered_at'] == datetime(2026, 12, 16, 8, 0, tzinfo=timezone.utc)
    assert s['user_groups'] == ['*', 'user']
    assert s['is_bot'] is False and s['is_temp'] is False


def test_parse_ip_editor_has_no_account_fields():
    ev = rr_event(performer={'user_text': '192.0.2.4'})
    s = parse_revert_risk(ev)
    assert s['user'] == '192.0.2.4'
    assert s['edit_count'] is None and s['registered_at'] is None
    assert s['user_groups'] is None and s['is_bot'] is None


@pytest.mark.parametrize('probs,expected', [
    ({'true': 0.25, 'false': 0.75}, 0.25),
    ({'True': 0.4, 'False': 0.6}, 0.4),
    ({'false': 0.9}, pytest.approx(0.1)),
    ({'maybe': 0.5}, None),
    ({'true': 'high'}, None),
    ({'true': True}, None),
    (None, None),
])
def test_revert_probability(probs, expected):
    assert revert_probability({'probabilities': probs}) == expected


@pytest.mark.parametrize('change', [
    {'wiki_id': 'enwiki'},
    {'revision': {}},
    {'revision': {'rev_id': '12'}},
    {'predicted_classification': {'probabilities': {}}},
    {'predicted_classification': {'probabilities': {'true': 1.5}}},
])
def test_unusable_events_are_skipped(change):
    assert parse_revert_risk(rr_event(**change)) is None


def test_event_time_falls_back_to_meta():
    ev = rr_event()
    del ev['revision']['rev_dt']
    assert parse_revert_risk(ev)['event_ts'] == datetime(
        2026, 12, 16, 20, 0, 5, tzinfo=timezone.utc)


@pytest.mark.parametrize('p,flagged,kind', [
    (0.95, False, 'model_only'),
    (0.8, False, 'model_only'),
    (0.95, True, None),
    (0.5, False, None),
    (0.1, True, 'wdemon_only'),
    (0.2, True, 'wdemon_only'),
    (0.1, False, None),
    (None, True, None),
])
def test_disagreement(p, flagged, kind):
    assert disagreement(p, flagged) == kind


def test_record_without_pool_or_below_minimum():
    s = parse_revert_risk(rr_event(p=0.1))
    assert revert_risk.record_revert_risk(None, s) == 0
    assert revert_risk.record_revert_risk(object(), s, store_min=0.5) == 0


def test_format_bands_and_examples():
    rows = [('high', True, 4, 3, 2, 0), ('high', False, 10, 8, 4, 0),
            ('low', True, 5, 5, 1, 1), (None, True, 2, 2, 0, 0)]
    text = '\n'.join(format_bands(rows, '7 days', '1 day', 0.8, 0.2))
    assert 'Flagged revisions: 11, of which scored: 9 (81.8%)' in text
    assert 'Scored edits: 19.' in text
    assert any(l.startswith('high') and 'no flag' in l and '50.0%' in l
               for l in text.splitlines())
    ex = format_examples([(5, 'Q1', 'U', None, 0.93, None, True, False)],
                         'model_only')
    assert 'p=0.93' in ex[1] and 'reverted' in ex[1]
