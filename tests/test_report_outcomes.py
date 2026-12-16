"""Tests for report.py's outcomes-by-indicator section."""
from report import _duration, format_indicator_outcomes


def test_format_rows_and_totals():
    rows = [
        ('bad_description', 10, 3, 2, 5, 4, 7200.0),
        ('large_removal', 4, 4, 0, 0, 1, 600.0),
    ]
    lines = format_indicator_outcomes(rows, '7 days', '1 day')
    text = '\n'.join(lines)
    assert 'bad_description' in text and ' 50.0%' in text
    assert '100.0%' in text
    assert '2.0h' in text and '10m' in text
    total = [ln for ln in lines if ln.startswith('all ')][0]
    assert total.split()[1:6] == ['14', '7', '2', '5', '64.3%']


def test_format_zero_judged():
    lines = format_indicator_outcomes([('x', 0, 0, 0, 0, 3, None)], '7 days', '1 day')
    row = [ln for ln in lines if ln.startswith('x ')][0]
    assert '–' in row


def test_format_empty():
    assert format_indicator_outcomes([], '7 days', '1 day')[-1] == '(none)'


def test_duration_units():
    assert _duration(None) == '–'
    assert _duration(90) == '2m'
    assert _duration(5400) == '1.5h'
    assert _duration(86400 * 3) == '3.0d'
