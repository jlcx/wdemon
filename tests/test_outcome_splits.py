"""Tests for the language and editor-type splits of report.py's outcomes."""
import argparse
import re

import pytest

from db import flag_context
from report import _parse_split, format_split_outcomes
from utils import IPV4_USER_RE, IPV6_USER_RE, TEMP_USER_RE, editor_type


@pytest.mark.parametrize('user,bot,expected', [
    ('192.0.2.17', False, 'ip'),
    ('2001:DB8:0:0:8:800:200C:417A', False, 'ip'),
    ('2001:db8::1', False, 'ip'),
    ('~2025-31140-08', False, 'temp'),
    ('Jamie7687', False, 'registered'),
    ('Mr. 192.0.2.17', False, 'registered'),
    ('~Tilde', False, 'registered'),
    ('KrBot', True, 'bot'),
    ('192.0.2.17', True, 'bot'),
    (None, False, 'unknown'),
    ('', False, 'unknown'),
])
def test_editor_type(user, bot, expected):
    assert editor_type(user, bot) == expected


def test_patterns_avoid_python_only_syntax():
    # report.py hands these to PostgreSQL's `~`, which lacks some Python
    # escapes; keep to bracket classes and plain quantifiers.
    for pat in (IPV4_USER_RE, IPV6_USER_RE, TEMP_USER_RE):
        assert not re.search(r'\\[dwsDWSbB]|\(\?', pat), pat


@pytest.mark.parametrize('comment,user,bot,lang,etype', [
    ('/* wbsetdescription-add:1|de */ deutscher Maler', '192.0.2.1', False,
     'de', 'ip'),
    ('/* wbsetlabel-set:1|zh-hant */ x', '~2026-10001-01', False,
     'zh-hant', 'temp'),
    ('/* wbsetclaim-update:2||1 */ [[Property:P31]]: [[Q5]]', 'Someone', False,
     None, 'registered'),
    ('/* wbsetsitelink-add:1|enwiki */ Foo', 'SomeBot', True, None, 'bot'),
    (None, None, False, None, 'unknown'),
])
def test_flag_context(comment, user, bot, lang, etype):
    ev = {'comment': comment, 'user': user, 'bot': bot}
    assert flag_context(ev) == {'edit_lang': lang, 'editor_type': etype,
                                'editor_patrolled': None}


def test_flag_context_drops_language_too_long_for_column():
    for action in ('wbsetlabel-set', 'wbsetaliases-add'):
        for n, kept in ((40, True), (41, False)):
            ev = {'comment': f"/* {action}:1|{'a' * n} */ x", 'user': 'U'}
            assert flag_context(ev)['edit_lang'] == ('a' * n if kept else None)


def test_parse_split():
    assert _parse_split('editor,language') == ['editor', 'language']
    assert _parse_split('language, editor, language') == ['language', 'editor']
    assert _parse_split('none') == []
    with pytest.raises(argparse.ArgumentTypeError):
        _parse_split('wiki')


# (group, indicator|None, judged, reverted, corrected, standing, fresh, median, inferred)
EDITOR_ROWS = [
    ('registered', None, 20, 2, 1, 17, 0, 7200.0, 20),
    ('registered', 'bad_description', 20, 2, 1, 17, 0, 7200.0, 20),
    ('ip', None, 10, 6, 1, 3, 2, 600.0, 4),
    ('ip', 'large_removal', 4, 4, 0, 0, 1, 300.0, 1),
    ('ip', 'bad_description', 6, 2, 1, 3, 1, 900.0, 3),
]


def test_editor_split_order_nesting_and_note():
    lines = format_split_outcomes(EDITOR_ROWS, 'editor', '7 days', '1 day')
    body = [ln for ln in lines if ln and not ln.startswith(('=', '-', 'editor type'))]
    labels = [ln[:32].rstrip() for ln in body[:5]]
    assert labels == ['ip', '  bad_description', '  large_removal',
                      'registered', '  bad_description']
    ip = body[0].split()
    assert ip[1:6] == ['10', '6', '1', '3', '70.0%']
    assert '10m' in body[0]
    assert any('24 flag(s) predate stored editor types' in ln for ln in lines)


def test_editor_split_no_note_when_all_stored():
    rows = [r[:-1] + (0,) for r in EDITOR_ROWS]
    lines = format_split_outcomes(rows, 'editor', '7 days', '1 day', user='X')
    assert 'user=X' in lines[0]
    assert not any('predate' in ln for ln in lines)


LANG_ROWS = [
    (None, None, 50, 10, 0, 40, 5, None, 0),
    (None, 'large_removal', 50, 10, 0, 40, 5, None, 0),
    ('en', None, 30, 3, 3, 24, 0, 60.0, 0),
    ('en', 'bad_description', 30, 3, 3, 24, 0, 60.0, 0),
    ('de', None, 8, 4, 0, 4, 0, None, 0),
    ('de', 'labels_less_consistent', 8, 4, 0, 4, 0, None, 0),
    ('fr', None, 8, 0, 0, 8, 0, None, 0),
    ('fr', 'bad_description', 8, 0, 0, 8, 0, None, 0),
]


def test_language_split_limit_order_and_no_language_last():
    lines = format_split_outcomes(LANG_ROWS, 'language', '7 days', '1 day',
                                  limit=2)
    groups = [ln.split()[0] for ln in lines
              if ln and ln[0] not in '=- ' and not ln.startswith(('language', '1 more', 'Only'))]
    # Most judged first; ties by code; fr dropped by the limit; no-language last.
    assert groups == ['en', 'de', '(no']
    assert any(ln.startswith('1 more language(s) not shown') for ln in lines)
    assert lines[-1].startswith("Only edits to one language's label")


def test_split_empty():
    assert format_split_outcomes([], 'language', '7 days', '1 day')[-1] == '(none)'
