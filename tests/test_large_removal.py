"""Tests for large_removal: merges are not removals."""
from indicators import large_removal


def _flag(comment):
    return large_removal({'title': 'Q42', 'comment': comment,
                          'length': {'old': 12000, 'new': 300}})


def test_fires_on_large_removal():
    assert _flag('/* wbremoveclaims-remove:1| */ [[Property:P2302]]: [[Q1]]')
    assert _flag('')


def test_silent_on_merge_source():
    assert _flag('/* wbmergeitems-to:0||Q112452448 */ duplicates') is None
    assert _flag('/* wbmergeitems-to:0||Q111576750 */') is None
