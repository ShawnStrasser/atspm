"""A green whose end (7) was not logged, nor the start (1) of the phase's next green, is drawn to the end of that next green. When the phase
logged the end of its yellow (9) or its red clearance (10, 11) in between, the green was over: its row is invalid, in one run and in runs cut
anywhere. Seen at ODOT signal 2C055 on 12/23/2026, where it read as phase 8 green against phases 2 and 6."""
import pandas as pd
import pytest
from src.atspm import SignalDataProcessor

T0 = pd.Timestamp('2026-09-01 08:00:00')
CONFIG = pd.DataFrame({'DeviceId': 'A', 'Phase': [2], 'Parameter': [3], 'Function': ['Count']})
STEP = ((0, 1), (20, 7), (20, 8), (24, 9), (24, 10), (25, 11), (40, 43))


def events(lost=()):
    """A minute a cycle on phase 2 and, half a minute later, phase 4. lost: (minute, phase, event ids) not logged."""
    rows = []
    for minute in range(30):
        for phase, shift in ((2, 0), (4, 30)):
            gone = {e for m, p, ids in lost if (m, p) == (minute, phase) for e in ids}
            rows += [(T0 + pd.Timedelta(minutes=minute, seconds=shift + s), 'A', e, phase) for s, e in STEP if e not in gone]
    return pd.DataFrame(rows, columns=['TimeStamp', 'DeviceId', 'EventId', 'Parameter']).sort_values('TimeStamp', ignore_index=True)


def timeline(raw, state=None):
    settings = None if state is None else {'df_or_path': state, 'max_days_old': 14, 'first_run': True}
    with SignalDataProcessor(raw_data=raw, detector_config=CONFIG, bin_size=15, verbose=0, unmatched_event_settings=settings,
                             aggregations=[{'name': 'has_data', 'params': {}},
                                           {'name': 'timeline', 'params': {'min_duration': 0.0, 'cushion_time': 60}}]) as p:
        p.load()
        p.aggregate()
        out = p.conn.execute("SELECT * FROM timeline").df()
        if state is not None:
            p.conn.execute(f"COPY unmatched_events TO '{state}' (FORMAT PARQUET)")
        return out


def cut(raw, seconds, tmp_path):
    state = str(tmp_path / 'state.parquet')
    edges = [T0, *(T0 + pd.Timedelta(seconds=s) for s in seconds), T0 + pd.Timedelta(hours=1)]
    return pd.concat([timeline(raw[(raw.TimeStamp >= a) & (raw.TimeStamp < b)].reset_index(drop=True), state) for a, b in zip(edges, edges[1:])])


def invalid_greens(rows):
    r = rows[(rows.EventClass == 'Green') & ~rows.IsValid]
    return [((s - T0).total_seconds(), v) for s, v in zip(r.StartTime, r.EventValue)]


@pytest.mark.parametrize('gone', [(7,), (7, 8), (7, 8, 9), (7, 8, 10), (7, 8, 9, 10)])
def test_a_green_past_its_own_clearance_is_invalid(gone):
    assert invalid_greens(timeline(events([(10, 4, gone), (11, 4, (1,))]))) == [(630.0, 4)]


def test_whole_cycles_stay_valid():
    assert invalid_greens(timeline(events())) == []


def test_a_long_green_with_no_clearance_logged_stays_valid():
    """A phase resting in green: nothing says it ended."""
    assert invalid_greens(timeline(events([(10, 4, (7, 8, 9, 10, 11)), (11, 4, (1,))]))) == []


@pytest.mark.parametrize('gone', [(7, 8), (7, 8, 9), (7, 8, 10)])
@pytest.mark.parametrize('seconds', [(652,), (654.5,), (656,), (700,), (652, 656, 700), (640, 654.5, 680, 709)])
def test_runs_cut_anywhere_say_the_same(seconds, gone, tmp_path):
    raw = events([(10, 4, gone), (11, 4, (1,))])
    columns = ['StartTime', 'EndTime', 'EventClass', 'EventValue', 'IsValid']
    one, many = (r[r.EventClass.isin(['Green', 'Yellow', 'Red', 'Phase Wait'])][columns].sort_values(columns, ignore_index=True)
                 for r in (timeline(raw), cut(raw, seconds, tmp_path)))
    pd.testing.assert_frame_equal(one, many, check_dtype=False)
    assert invalid_greens(many) == [(630.0, 4)]
