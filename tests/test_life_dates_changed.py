"""Tests for life_dates_changed: changes to existing dates only."""
import pytest

from indicators import life_dates_changed


def _fires(comment):
    return life_dates_changed({'title': 'Q42', 'comment': comment}) is not None


@pytest.mark.parametrize('comment', [
    '/* wbsetclaim-update:2||1|1 */ [[Property:P569]]: 7 July 1920',
    '/* wbsetclaimvalue:1| */ [[Property:P570]]: 15 April 1812, Refine death date',
    '/* wbremoveclaims-remove:1| */ [[Property:P569]]: 1935',
])
def test_fires_on_existing_statement(comment):
    assert _fires(comment)


@pytest.mark.parametrize('comment', [
    '/* wbsetclaim-create:1||1 */ [[Property:P569]]: 16 March 1794, Add date of birth',
    '/* wbcreateclaim-create:1| */ [[Property:P570]]: 1947',
    '/* wbsetreference-add:2| */ [[Property:P569]]: 1947',
    '/* wbremovereferences-remove:1| */ [[Property:P569]]: 1947',
    '/* wbsetclaim-update-references:1||1|1 */ [[Property:P570]]: 1986, source',
    '/* wbsetclaim-update-rank:1||1 */ [[Property:P569]]: 1878',
    '/* wbsetclaim-update:2||1 */ [[Property:P577]]: 1947',
])
def test_silent_when_no_existing_life_date_changes(comment):
    assert not _fires(comment)
