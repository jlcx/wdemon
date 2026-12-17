"""triage.py scoring, without a database."""
from datetime import datetime, timedelta, timezone

import pytest

from editor_context import parse_users_response
from triage import (PRIOR_RATE, auc, format_reasons, indicator_rate,
                    score_flag)

T = datetime(2026, 12, 16, 12, tzinfo=timezone.utc)


def test_no_context_gives_the_base_rate():
    score, reasons = score_flag({}, base_rate=0.4)
    assert score == pytest.approx(40)
    assert reasons == []


def test_indicator_rate_is_smoothed():
    assert indicator_rate(0, 0) == pytest.approx(PRIOR_RATE)
    assert indicator_rate(1000, 900) == pytest.approx(903 / 1010)
    assert PRIOR_RATE < indicator_rate(10, 10) < 1


def test_new_unpatrolled_account_outranks_patrolled_veteran():
    newbie = {'editor_type': 'registered', 'editor_patrolled': False,
              'edit_count': 2, 'registered_at': T - timedelta(hours=3),
              'edit_ts': T}
    veteran = {'editor_type': 'registered', 'editor_patrolled': True,
               'edit_count': 50000, 'registered_at': T - timedelta(days=4000),
               'edit_ts': T, 'user_groups': ['autopatrolled', 'user']}
    s_new, r_new = score_flag(newbie)
    s_vet, r_vet = score_flag(veteran)
    assert s_new > 50 > s_vet
    labels = [l for l, _ in r_new]
    assert '<10 edits' in labels and 'account <1 day' in labels
    # Patrolled already covers the trusted group; it isn't counted twice.
    assert [l for l, _ in r_vet] == ['patrolled', '10k+ edits']


def test_trusted_group_counts_when_patrolled_unknown():
    _, reasons = score_flag({'editor_type': 'registered',
                             'user_groups': ['rollbacker']})
    assert reasons == [('trusted group', -0.8)]


def test_ip_editor_ignores_account_fields():
    _, reasons = score_flag({'editor_type': 'ip', 'edit_count': 1,
                             'registered_at': T, 'edit_ts': T})
    assert [l for l, _ in reasons] == ['ip']


def test_bot_goes_down():
    s, _ = score_flag({'editor_type': 'bot', 'user_groups': ['bot']})
    assert s < 100 * PRIOR_RATE


def test_prior_flags():
    s_rev, r = score_flag({'n_prior': 5, 'n_prior_reverted': 5})
    assert r == [('5 earlier reverted', pytest.approx(1.2))]
    s_clean, r = score_flag({'n_prior': 4, 'n_prior_settled': 4,
                             'n_prior_reverted': 0})
    assert r[0][0] == '4 earlier flags, none reverted'
    assert s_rev > 100 * PRIOR_RATE > s_clean


@pytest.mark.parametrize('ctx', [
    {'n_prior': 9, 'n_prior_settled': 2},                         # a burst
    {'n_prior': 4, 'n_prior_settled': 4, 'n_prior_corrected': 1},
])
def test_prior_flags_not_clean(ctx):
    assert score_flag(ctx)[1] == []


def test_revert_risk_moves_the_score_both_ways():
    hi, _ = score_flag({'probability': 0.95})
    lo, _ = score_flag({'probability': 0.02})
    mid, _ = score_flag({'probability': 0.5})
    assert hi > mid > lo
    assert mid == pytest.approx(100 * PRIOR_RATE)


def test_more_indicators_on_one_revision():
    one, _ = score_flag({'n_indicators': 1})
    three, r = score_flag({'n_indicators': 3})
    assert three > one and r == [('3 indicators', pytest.approx(0.6))]


def test_naive_datetimes_are_treated_as_utc():
    score_flag({'editor_type': 'temp', 'registered_at': datetime(2026, 1, 1),
                'edit_ts': T})


def test_format_reasons_takes_the_largest():
    text = format_reasons([('a', 0.1), ('b', -1.0), ('c', 0.5), ('d', 0.2)], top=2)
    assert text == 'b -1.0, c +0.5'


def test_auc():
    assert auc([(0.9, True), (0.1, False)]) == 1.0
    assert auc([(0.1, True), (0.9, False)]) == 0.0
    assert auc([(0.5, True), (0.5, False)]) == 0.5
    assert auc([(0.5, True)]) is None
    assert auc([(3, True), (2, False), (1, True), (0, False)]) == pytest.approx(0.75)


def test_parse_users_response():
    data = {'query': {'users': [
        {'userid': 1, 'name': 'Jamie7687', 'editcount': 12345,
         'registration': '2015-03-01T10:00:00Z',
         'groups': ['*', 'user', 'autoconfirmed']},
        {'name': 'Nobody here', 'missing': True},
        {'name': '~2026-10001-01', 'userid': 7, 'editcount': 4,
         'registration': None, 'groups': ['*', 'temp']},
    ]}}
    out = parse_users_response(data)
    assert out['Jamie7687']['edit_count'] == 12345
    assert out['Jamie7687']['user_groups'] == ['user', 'autoconfirmed']
    assert out['Jamie7687']['registered_at'].year == 2015
    assert out['Nobody here']['missing'] is True
    assert out['~2026-10001-01']['registered_at'] is None
