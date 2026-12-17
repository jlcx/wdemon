"""The monitor's handling of the revert-risk stream (no database)."""
import pytest

pytest.importorskip('pywikibot')

import main  # noqa: E402
import revert_risk  # noqa: E402
from tests.test_revert_risk import rr_event  # noqa: E402


def test_stream_names():
    streams, positions = main.stream_names(True)
    assert revert_risk.STREAM in streams and revert_risk.STREAM in positions
    assert main.stream_names(False) == (main.STREAMS, main.POSITION_STREAMS)


def test_wikidata_filter_accepts_prediction_events():
    assert main.is_wikidata_event(rr_event())
    assert not main.is_wikidata_event(rr_event(wiki_id='enwiki'))


def test_disagreements_are_reported(monkeypatch):
    out = []
    monkeypatch.setattr(main.pywikibot, 'output', out.append)
    flags = main.RecentFlags()
    assert main.handle_revert_risk(rr_event(rev_id=10, p=0.93), None, None,
                                   flags) == 'model_only'
    flags.add(11, 'large_removal')
    assert main.handle_revert_risk(rr_event(rev_id=11, p=0.05), None, None,
                                   flags) == 'wdemon_only'
    flags.add(12, 'bad_description')
    assert main.handle_revert_risk(rr_event(rev_id=12, p=0.9), None, None,
                                   flags) is None
    assert len(out) == 2
    assert 'with no flag' in out[0] and 'large_removal' in out[1]


def test_recent_flags_is_bounded():
    flags = main.RecentFlags(max_size=2)
    for rev in (1, 2, 3):
        flags.add(rev, 'x')
    assert flags.get(1) is None and flags.get(3) == {'x'}
    flags.add('?', 'x')  # handle_recentchange's placeholder revision
    assert flags.get('?') is None


class _Rejected(OSError):
    status_code = 400


@pytest.mark.parametrize('error,second_has_optional', [
    (_Rejected('unknown stream'), False), (OSError('network down'), True)])
def test_monitor_goes_on_without_a_rejected_stream(monkeypatch, error,
                                                   second_has_optional):
    asked = []

    class FakeStreams:
        def __init__(self, streams, since=None):
            asked.append(revert_risk.STREAM in streams)

        def register_filter(self, f):
            pass

        def __iter__(self):
            raise error if len(asked) == 1 else KeyboardInterrupt

    monkeypatch.setattr(main, 'EventStreams', FakeStreams)
    monkeypatch.setattr(main.time, 'sleep', lambda s: None)
    main.run_wikidata_monitor(with_revert_risk=True)
    assert asked == [True, second_has_optional]
