"""
A long phase wait is a skip only when the phase was called, the signal passed it by (another phase served twice, or green for
a whole cycle), and no flashing yellow arrow let its left turns go meanwhile.

Bryan, TX, December 2026: a signal whose detectors all failed ran every phase to its max, so each round took 145-200 s on a
90 s cycle, and each phase counted about 450 skips in 14 days while it was served every round.
"""
import pandas as pd
import pytest

from src.atspm import SignalDataProcessor

T0 = pd.Timestamp("2026-12-08 08:00:00")


def at(seconds):
    return T0 + pd.Timedelta(seconds=seconds)


def green(phase, start, seconds):
    end = start + seconds
    return [(at(start), 1, phase), (at(end), 7, phase), (at(end), 8, phase), (at(end + 4), 9, phase), (at(end + 4), 10, phase), (at(end + 5), 11, phase)]


def overlap(number, start, seconds):
    return [(at(start), 61, number), (at(start + seconds), 63, number), (at(start + seconds + 4), 64, number)]


def skips(events, cuts=(), carried_rows=None):
    """Phase -> skips, in one run or in runs cut at these seconds."""
    last = int(max((e[0] - T0).total_seconds() for e in events))
    heartbeat = [(at(s), 82 if s % 20 else 81, 5) for s in range(0, last + 10, 10)]      # the log never falls silent
    raw = pd.DataFrame(events + heartbeat + [(at(0), 132, 100), (at(-1), 131, 1)], columns=["TimeStamp", "EventId", "Parameter"]).assign(DeviceId=1)
    raw = raw.astype({"DeviceId": "int64", "EventId": "int16", "Parameter": "int16"}).sort_values("TimeStamp", ignore_index=True)
    edges = [raw["TimeStamp"].min(), *[at(c) for c in cuts], raw["TimeStamp"].max() + pd.Timedelta(seconds=1)]
    unmatched = pd.DataFrame(columns=["TimeStamp", "DeviceId", "EventId", "Parameter", "IsValid"])
    found = {}
    for start, end in zip(edges, edges[1:]):
        carried = {"unmatched_event_settings": {"df_or_path": unmatched, "max_days_old": 14}} if cuts else {}
        with SignalDataProcessor(
                raw_data=raw[(raw["TimeStamp"] >= start) & (raw["TimeStamp"] < end)], bin_size=15, verbose=0, remove_incomplete=False,
                aggregations=[{"name": "has_data", "params": {}},
                              {"name": "timeline", "params": {"min_duration": 0.1, "cushion_time": 60, "max_event_gap_seconds": None}},
                              {"name": "coordination_agg", "params": {}},      # carries the cycle from run to run
                              {"name": "phase_wait", "params": {"preempt_recovery_seconds": 120, "assumed_cycle_length": 140,
                                                                "skip_multiplier": 1.5}}], **carried) as processor:
            processor.load()
            processor.aggregate()
            for phase, n in processor.conn.query("SELECT Phase, SUM(TotalSkips)::INT FROM phase_wait GROUP BY 1").fetchall():
                found[phase] = found.get(phase, 0) + n
            if cuts:
                unmatched = processor.conn.query("SELECT * FROM unmatched_events").df()
                if carried_rows is not None:
                    carried_rows.append(int((unmatched["EventId"] == 969).sum()))
    return found


CALL = [(at(10), 43, 4), (at(195), 44, 4)]


def test_a_phase_passed_by_twice_is_skipped():
    events = CALL + green(2, 20, 40) + green(2, 110, 40) + green(4, 190, 20)
    assert skips(events)[4] == 1


def test_a_phase_waiting_while_another_holds_green_a_whole_cycle_is_skipped():
    assert skips(CALL + green(2, 20, 160) + green(4, 190, 20))[4] == 1


def test_one_long_round_that_serves_every_phase_skips_none():
    events = [(at(1), 43, phase) for phase in (1, 2, 3, 4)]      # called once, and the calls never end
    for round_start in range(0, 1800, 180):
        for n, phase in enumerate((1, 2, 3, 4)):
            events += green(phase, round_start + 5 + 45 * n, 10 if phase in (1, 3) else 40)
    assert set(skips(events).values()) == {0}


def test_a_phase_with_no_call_logged_for_long_is_not_skipped():
    events = [(at(10), 43, 4)] + green(4, 20, 20)                # its call never ends, 40 minutes before the long wait
    for second in range(100, 2400, 90):
        events += green(2, second, 30) + (green(4, second + 40, 20) if second < 2200 else [])
    events += green(4, 2450, 20)
    assert skips(events)[4] == 0


def test_a_left_turn_shown_its_flashing_arrow_is_not_skipped():
    served = [(at(10), 43, 1), (at(195), 44, 1)] + green(6, 20, 40) + green(6, 110, 40) + green(1, 190, 20) + overlap(1, 190, 20)
    assert skips(served)[1] == 1
    assert skips(served + overlap(1, 23, 37))[1] == 0            # flashing from 3 s into the opposing through
    assert skips(served + overlap(1, 20, 40))[1] == 1            # starts with it: the through phase's own overlap


def test_a_call_never_served_keeps_two_hours_of_greens_between_runs():
    events = [(at(10), 43, 4)]
    for second in range(20, 6 * 3600, 100):
        events += green(2, second, 60)
    carried = []
    skips(events, cuts=range(900, 6 * 3600, 900), carried_rows=carried)
    assert max(carried[-8:]) <= 2 * 2 * 3600 / 100 + 5


@pytest.mark.parametrize("shown, expected", [(False, 1), (True, 0)])
def test_a_wait_cut_by_two_runs_is_judged_the_same(shown, expected):
    events = [(at(810), 43, 1), (at(1055), 44, 1)] + green(6, 20, 40) + green(6, 820, 40) + green(6, 910, 40)
    events += green(1, 1050, 20) + overlap(1, 1050, 20) + (overlap(1, 823, 37) if shown else [])
    assert skips(events)[1] == expected
    assert skips(events, cuts=(900,))[1] == expected
