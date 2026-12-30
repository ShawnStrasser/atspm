"""
A long phase wait is a skip only when the phase was called, its call on for no more than 12 hours, and the signal passed it by: a phase
across the barrier or of its own ring green, then green again, or its ring held green for 3 cycles.

A signal whose detectors all failed ran every phase to its max, so each round took 145-200 s on a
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


def skips(events, cuts=(), carried_rows=None, column="TotalSkips", pattern=1):
    """Phase -> skips (or another phase_wait count), in one run or in runs cut at these seconds."""
    last = int(max((e[0] - T0).total_seconds() for e in events))
    heartbeat = [(at(s), 82 if s % 20 else 81, 5) for s in range(0, last + 10, 10)]      # the log never falls silent
    raw = pd.DataFrame(events + heartbeat + [(at(0), 132, 100), (at(-1), 131, pattern)], columns=["TimeStamp", "EventId", "Parameter"]).assign(DeviceId=1)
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
            for phase, n in processor.conn.query(f"SELECT Phase, SUM({column})::INT FROM phase_wait GROUP BY 1").fetchall():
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


def test_a_phase_called_during_a_green_that_comes_round_again_is_skipped():
    assert skips([(at(-40), 1, 2), (at(30), 7, 2), (at(30), 8, 2), (at(34), 9, 2), (at(34), 10, 2), (at(35), 11, 2)] + CALL
                 + green(1, 40, 30) + green(2, 80, 100) + green(4, 190, 20))[4] == 1


def test_a_phase_served_next_after_one_long_green_is_not_skipped():
    """Phase 2 green 97 s on a 90 s cycle, then 4, then 1 again; 5 and 6 each ran twice."""
    events = [(at(1), 43, 1)] + green(1, 5, 45) + green(2, 56, 117) + green(4, 180, 25) + green(1, 210, 45)
    events += green(5, 5, 20) + green(6, 31, 45) + green(5, 82, 20) + green(6, 108, 65) + green(5, 210, 20)
    assert skips(events)[1] == 0


def test_one_long_round_that_serves_every_phase_skips_none():
    events = [(at(1), 43, phase) for phase in (1, 2, 3, 4)]      # called once, and the calls never end
    for round_start in range(0, 1800, 180):
        for n, phase in enumerate((1, 2, 3, 4)):
            events += green(phase, round_start + 5 + 45 * n, 10 if phase in (1, 3) else 40)
    assert set(skips(events).values()) == {0}


def called_green(phase, start, seconds):
    """A green its own call brought: the device keeps logging calls, as every real one does."""
    return [(at(start - 2), 43, phase), (at(start + 1), 44, phase)] + green(phase, start, seconds)


def held_call(call_second):
    """Phase 4 called at call_second and served at 2450 s, after its ring ran phase 2 twice."""
    events = [(at(call_second), 43, 4)] + green(4, 20, 20)
    for second in range(100, 2400, 90):
        events += called_green(2, second, 30) + (green(4, second + 40, 20) if second < 2200 else [])
    return events + green(4, 2450, 20)


def test_a_call_held_on_for_40_minutes_is_skipped():
    assert skips(held_call(10))[4] == 1


def test_a_call_ended_before_the_wait_is_not_skipped():
    assert skips(held_call(10) + [(at(2230), 44, 4)])[4] == 0


def test_a_call_held_on_for_more_than_12_hours_is_not_skipped():
    assert skips(held_call(-13 * 3600))[4] == 0


@pytest.mark.parametrize("hours, expected", [(11, 1), (13, 0)])
def test_a_call_carried_between_runs_counts_for_12_hours(hours, expected):
    events = [(at(10), 43, 4)]
    for second in range(20, hours * 3600, 100):
        events += called_green(2, second, 60)
    events += green(4, hours * 3600 + 30, 20)
    assert skips(events, cuts=range(3600, hours * 3600, 3600))[4] == expected


def test_a_call_ended_in_an_earlier_run_is_not_skipped():
    events = [(at(10), 43, 4), (at(950), 44, 4)]
    for second in range(20, 3 * 3600, 100):
        events += called_green(2, second, 60)
    events += green(4, 3 * 3600 + 30, 20)
    assert skips(events, cuts=range(900, 3 * 3600, 900)).get(4, 0) == 0


def test_a_phase_waiting_while_its_ring_is_held_green_is_skipped():
    """Phase 2 held green 400 s, 4 cycles of 100 s, while phase 4 was called: the ring never came round, and 4 was not served."""
    events = [(at(30), 43, 4), (at(520), 44, 4)] + green(4, 0, 20) + green(2, 40, 400) + green(4, 500, 20)
    assert skips(events)[4] == 1


def test_a_green_with_no_logged_end_is_not_taken_as_held():
    events = [(at(30), 43, 4), (at(520), 44, 4)] + green(4, 0, 20) + [(at(40), 1, 2)] + green(4, 500, 20)
    assert skips(events)[4] == 0


def test_a_green_whose_end_was_lost_counts_at_its_start_only():
    """A phase 4 green with no end logged days earlier made every later wait look passed by."""
    events = [(at(5), 1, 2)] + called_green(1, 300, 10) + [(at(330), 43, 1), (at(565), 44, 1)]
    events += green(2, 320, 60) + green(3, 390, 20) + green(1, 560, 10)
    assert skips(events)[1] == 0
    assert skips(events + green(2, 420, 60))[1] == 1


def test_a_left_turn_passed_by_while_its_arrow_flashes_is_skipped():
    """Phases 2 and 4 both ran twice before phase 1 did."""
    served = [(at(10), 43, 1), (at(220), 44, 1)] + green(2, 20, 60) + green(4, 90, 20) + green(2, 120, 60) + green(4, 190, 15)
    served += green(6, 20, 60) + green(6, 120, 60) + green(1, 215, 20) + overlap(1, 215, 20)
    assert skips(served)[1] == 1
    assert skips(served + overlap(1, 23, 57) + overlap(1, 123, 57))[1] == 1


def test_a_call_never_served_keeps_two_hours_of_greens_between_runs():
    events = [(at(10), 43, 4)]
    for second in range(20, 6 * 3600, 100):
        events += green(2, second, 60)
    carried = []
    skips(events, cuts=range(900, 6 * 3600, 900), carried_rows=carried)
    assert max(carried[-8:]) <= 2 * 2 * 3600 / 100 + 5


@pytest.mark.parametrize("ring_phase, expected", [(2, 1), (6, 0)])
def test_a_wait_cut_by_two_runs_is_judged_the_same(ring_phase, expected):
    events = [(at(810), 43, 1), (at(1055), 44, 1)] + green(ring_phase, 20, 40) + green(ring_phase, 820, 40) + green(ring_phase, 910, 40)
    events += green(1, 1050, 20)
    assert skips(events)[1] == expected
    assert skips(events, cuts=(900,))[1] == expected


def test_a_preempt_in_the_run_before_leaves_out_a_wait_that_ends_in_the_next():
    """Preempt 1 two minutes before, phase 1's wait ended just after the run's end."""
    events = [(at(850), 43, 4), (at(1110), 44, 4), (at(860), 102, 1), (at(890), 104, 1)]
    events += called_green(2, 870, 40) + called_green(2, 960, 40) + green(4, 1100, 20)
    assert skips(events).get(4, 0) == 0
    assert skips(events, cuts=(900,)).get(4, 0) == 0


def test_a_wait_across_a_cut_is_judged_by_the_cycle_on_file():
    """Over 1.5 cycles of 100 s but under 1.5 x the assumed 140 s: a skip in one run and in two."""
    events = [(at(875), 43, 4), (at(1065), 44, 4)] + called_green(2, 880, 40) + called_green(2, 960, 40) + green(4, 1055, 20)
    assert skips(events)[4] == 1
    assert skips(events, cuts=(900,))[4] == 1


def long_rounds():
    """Every phase called and served once a round of 300 s on a 100 s cycle: no skips, each wait about 2.5 cycles."""
    events = [(at(1), 43, phase) for phase in (1, 2, 3, 4)]
    for round_start in range(0, 3000, 300):
        for n, phase in enumerate((1, 2, 3, 4)):
            events += green(phase, round_start + 5 + 60 * n, 50)
    return events


def test_a_called_wait_over_two_cycles_that_is_not_skipped_is_a_long_wait():
    events = long_rounds()
    assert set(skips(events).values()) == {0}
    long = skips(events, column="TotalLongWaits")
    assert len(long) == 4 and all(n >= 2 for n in long.values())


def test_a_wait_while_free_is_not_a_long_wait():
    assert set(skips(long_rounds(), column="TotalLongWaits", pattern=254).values()) == {0}


def test_a_wait_while_free_since_an_earlier_run_is_not_a_long_wait():
    assert set(skips(long_rounds(), cuts=(900, 1800), column="TotalLongWaits", pattern=254).values()) == {0}


def test_a_skipped_wait_is_not_also_a_long_wait():
    events = held_call(10)
    assert skips(events)[4] == 1 and skips(events, column="TotalLongWaits")[4] == 0


def cut_at(events, second):
    """The skips of events in one run, and in two cut `second` after the scene begins (runs are cut on a bin: the scene moves)."""
    moved = [(t + pd.Timedelta(seconds=900 - second), e, p) for t, e, p in events] + [(at(1), 81, 5)]
    one, two = skips(moved), skips(moved, cuts=(900,))
    assert {k: n for k, n in one.items() if n} == {k: n for k, n in two.items() if n}
    return one


@pytest.mark.parametrize("cut", [15, 100, 170])
@pytest.mark.parametrize("waiting, across, beside", [(8, 2, 4), (4, 6, 8), (1, 8, 6), (6, 3, 1), (12, 10, 16)])
def test_a_phase_the_signal_went_round_without_is_skipped(waiting, across, beside, cut):
    """One across the barrier runs twice: a skip, though none of its own ring did. One beside it, on its own side: none."""
    called = [(at(10), 43, waiting), (at(195), 44, waiting)]
    for passing, expected in ((across, 1), (beside, 0)):
        events = called + green(passing, 20, 40) + green(passing, 110, 40) + green(waiting, 190, 20)
        assert cut_at(events, cut).get(waiting, 0) == expected


@pytest.mark.parametrize("cut", [15, 100, 170])
@pytest.mark.parametrize("change, expected", [(30, 0), (-100, 0), (-200, 1), (None, 1)])
def test_a_turn_moved_by_a_plan_change_is_not_a_skip(change, expected, cut):
    """Phase 1 waits while its own ring's phase 2 runs twice: a skip, unless the plan changed in the wait or just before it."""
    events = [(at(10), 43, 1), (at(195), 44, 1)] + green(1, -30, 25) + green(2, 20, 40) + green(2, 110, 40) + green(1, 190, 20)
    events += [] if change is None else [(at(change), 131, 2)]
    assert cut_at(events, cut).get(1, 0) == expected


def test_the_plan_change_makes_no_difference_across_the_barrier():
    events = CALL + [(at(30), 131, 2)] + green(2, 20, 40) + green(2, 110, 40) + green(4, 190, 20)
    assert skips(events)[4] == 1
