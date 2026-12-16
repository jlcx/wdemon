"""Removing a bad value must not be flagged as adding it; language codes."""
import pytest

from indicators import bad_description, dob_first_century, self_reference_added
from utils import parse_edit_comment


def _event(comment):
    return {'title': 'Q42', 'comment': comment}


@pytest.mark.parametrize('indicator,added,removed', [
    (self_reference_added,
     '/* wbsetclaim-create:1||1 */ [[Property:P361]]: [[Q42]]',
     '/* wbremoveclaims-remove:1| */ [[Property:P361]]: [[Q42]]'),
    (dob_first_century,
     '/* wbsetclaim-update:2||1 */ [[Property:P569]]: 67 CE',
     '/* wbremoveclaims-remove:1| */ [[Property:P569]]: 67 CE'),
    (bad_description,
     '/* wbsetdescription-set:1|en */ the best singer.',
     '/* wbsetdescription-remove:1|en */ the best singer.'),
])
def test_fires_on_adding_but_not_on_removing(indicator, added, removed):
    assert indicator(_event(added)) is not None
    assert indicator(_event(removed)) is None


def test_dob_first_century_ignores_editor_note():
    assert dob_first_century(_event(
        '/* wbsetclaim-update:2||1 */ [[Property:P569]]: 1967, was 67 CE')) is None


def test_lcjs_summary_is_not_part_of_the_description():
    desc = 'deutscher Wirtschaftswissenschaftler und Hochschullehrer'
    comment = (f'/* wbsetdescription-add:1|de */ {desc}, description ([de]: {desc}); '
               '[[User:YMS/LC|LC.js]]')
    assert parse_edit_comment(comment)['details']['value_part'] == desc
    assert bad_description(_event(comment)) is None


@pytest.mark.parametrize('lang', [
    'en', 'mul', 'simple', 'en-us', 'be-tarask', 'zh-hant', 'be-x-old'])
def test_language_codes(lang):
    for action in ('wbsetdescription-add', 'wbsetlabel-set'):
        assert parse_edit_comment(f'/* {action}:1|{lang} */ x')['language'] == lang


def test_number_is_not_a_language():
    assert parse_edit_comment('/* wbsetlabel-set:1 */ x')['language'] is None
