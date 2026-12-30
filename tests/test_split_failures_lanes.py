"""split_failures judges each lane by itself, and a gap-out only fails where the lane stayed on into the start of red."""
import pandas as pd
import pytest

from src.atspm import SignalDataProcessor
from tests.test_split_failures_incremental import CONFIG, CYCLES, REACHED, T0, at, events, same

# The cycle with its green at 300 s: yellow at 330 s, red clearance at 334 s, red barrier at 339 s. Each lane has an event
# before that green, so its state is known all through the cycle.


def run(rows, by_cycle=True, **params):
    agg = {'name': 'split_failures', 'params': {'by_cycle': by_cycle, **params}}
    p = SignalDataProcessor(raw_data=events(rows), detector_config=CONFIG, bin_size=15, remove_incomplete=False, verbose=0, aggregations=[agg])
    p.load()
    p.aggregate()
    out = p.conn.sql('SELECT * FROM split_failures').df().sort_values('TimeStamp').reset_index(drop=True)
    p.conn.close()
    return out, None


def failed(rows, **params):
    return int(at(run(CYCLES + REACHED + rows, **params)[0], 339).Split_Failure.iloc[0])


def test_two_lanes_that_each_fill_half_the_test_do_not_fail():
    # Lane 5 fills the green and goes off at yellow; lane 6 arrives in yellow and fills the red. Together the phase's
    # detection is on all through green and red, but neither lane is.
    rows = [(250, 82, 6), (255, 81, 6), (299, 82, 5), (330, 81, 5), (333, 82, 6), (345, 81, 6)]
    assert failed(rows) == 0
    out = run(CYCLES + REACHED + rows)[0]
    assert at(out, 339).Green_Occupancy.iloc[0] == pytest.approx(1.0)  # the phase's occupancy is still all its lanes together
    assert at(out, 339).Red_Occupancy.iloc[0] == pytest.approx(1.0)


def test_one_lane_failing_fails_the_phase():
    assert failed([(299, 82, 5), (345, 81, 5)]) == 1
    assert failed([(299, 82, 5), (345, 81, 5), (299, 82, 6), (345, 81, 6)]) == 1  # two lanes failing is still one cycle


def test_a_gap_out_with_a_car_arriving_after_yellow_does_not_fail():
    # The lane goes off a second into yellow and a new car stops on it: green and red both full
    rows = [(299, 82, 5), (331, 81, 5), (332, 82, 5), (345, 81, 5)]
    assert failed(rows + [(330, 4, 2)]) == 0
    assert failed(rows + [(330, 5, 2)]) == 1  # the same lane at a max-out
    assert failed(rows + [(330, 6, 2)]) == 1  # and at a force-off
    assert failed(rows + [(330, 4, 2)], gap_out_on_seconds=None) == 1  # the test turned off


def test_a_gap_out_with_the_lane_on_from_yellow_fails():
    # On through yellow and red to past the end of the cycle
    assert failed([(299, 82, 5), (345, 81, 5), (330, 4, 2)]) == 1
    # On for 8 s from yellow, to 338 s: enough (red 4 of 5 s). Off at 337 s: not (and red too short)
    assert failed([(299, 82, 5), (338, 81, 5), (330, 4, 2)]) == 1
    assert failed([(299, 82, 5), (337, 81, 5), (330, 4, 2)]) == 0
    # A break at 336 s, 6 s after yellow, with red still full: fails the 8 s test, passes a 6 s one
    brk = [(299, 82, 5), (336, 81, 5), (336.3, 82, 5), (345, 81, 5), (330, 4, 2)]
    assert failed(brk) == 0
    assert failed(brk, gap_out_on_seconds=6) == 1


@pytest.mark.parametrize('cuts', [[320, 1801], [331, 1801], [336, 900, 1801]])
def test_a_gap_out_across_a_cut_is_judged_as_in_one_run(cuts):
    # The gap-out at 330 s is in the run before the red barrier, or the green is
    rows = CYCLES + REACHED + [(299, 82, 5), (331, 81, 5), (332, 82, 5), (345, 81, 5), (330, 4, 2),
                               (999, 82, 5), (1045, 81, 5), (1030, 4, 2)]
    one = run(rows)[0]
    parts, last = [], T0 - pd.Timedelta(days=1)
    raw = events(rows)
    for cut in cuts:
        end = T0 + pd.Timedelta(seconds=cut)
        keep = raw[(raw.TimeStamp >= last) & (raw.TimeStamp < end)]
        settings = dict(raw_data=keep, detector_config=CONFIG, bin_size=15, remove_incomplete=False, verbose=0,
                        aggregations=[{'name': 'split_failures', 'params': {'by_cycle': True}}],
                        unmatched_event_settings={'split_fail_df_or_path': parts[-1][1] if parts else '', 'max_days_old': 14})
        p = SignalDataProcessor(**settings)
        p.load()
        p.aggregate()
        parts.append((p.conn.sql('SELECT * FROM split_failures').df(), p.conn.sql('SELECT * FROM sf_unmatched').df()))
        p.conn.close()
        last = end
    runs = pd.concat([o for o, _ in parts]).sort_values('TimeStamp').reset_index(drop=True)
    pd.testing.assert_frame_equal(one, runs, check_dtype=False)
    assert at(one, 339).Split_Failure.iloc[0] == 0 and at(one, 1039).Split_Failure.iloc[0] == 1


def test_gap_out_on_seconds_is_checked():
    for value in (0, -1, 'eight', True):
        with pytest.raises(ValueError, match='gap_out_on_seconds'):
            run(CYCLES + REACHED, gap_out_on_seconds=value)


GAP_OUTS = [(299, 82, 5), (345, 81, 5), (330, 4, 2),  # a gap-out that fails
            (499, 82, 5), (531, 81, 5), (530, 4, 2),  # a gap-out that does not
            (699, 82, 5), (745, 81, 5), (730, 5, 2)]  # a max-out that fails


def test_gap_outs_and_the_failures_among_them_are_counted():
    out = run(CYCLES + REACHED + GAP_OUTS, by_cycle=False)[0]
    assert out[['Split_Failure', 'Gap_Outs', 'Gap_Out_Failures']].sum().tolist() == [2, 2, 1]
    cycles = run(CYCLES + REACHED + GAP_OUTS)[0]
    assert at(cycles, 339).Gap_Out.iloc[0] == 1 and at(cycles, 739).Gap_Out.iloc[0] == 0
    # The gap-out test turned off: not measured, never 0
    assert run(CYCLES + REACHED + GAP_OUTS, by_cycle=False, gap_out_on_seconds=None)[0].Gap_Outs.isna().all()


@pytest.mark.parametrize('cuts', [[320, 1801], [331, 531, 1801], [336, 900, 1801]])
def test_gap_out_counts_are_the_same_wherever_runs_are_cut(cuts):
    one = same(CYCLES + REACHED + GAP_OUTS, cuts, by_cycle=False)
    assert one[['Gap_Outs', 'Gap_Out_Failures']].sum().tolist() == [2, 1]
