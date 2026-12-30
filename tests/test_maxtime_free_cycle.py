"""
A MAXTIME controller logs its actual cycle (316) only while coordinated. When it goes free (pattern change with a
programmed cycle of 0, event 132 = 0) phase_wait must judge skips against assumed_cycle_length, and coordination_agg
must show ActualCycleLength 0, not the last coordinated 316 carried forward.

Reported 2026-12-09 on 2B085: free from 21:00 to 09:00 after an 88 s actual cycle, so overnight and early waits of
132-138 s (a single cycle each, the free cycle running 130-160 s) were counted as skips against 1.5 x 88 = 132 s.
"""

import pandas as pd
import pytest

from src.atspm import SignalDataProcessor

DAY = "2026-12-08"
WINDOW_HOURS = 3
ASSUMED = 140
EMPTY_UNMATCHED = pd.DataFrame(columns=["TimeStamp", "DeviceId", "EventId", "Parameter", "IsValid"])


def _ts(time):
    return pd.Timestamp(f"{DAY} {time}")


def _heartbeat(device, start, end):
    times = pd.date_range(_ts(start), _ts(end), freq="30s", inclusive="left")
    return [(t, device, 82 if i % 2 == 0 else 81, 5) for i, t in enumerate(times)]


def _wait(call_time, seconds):
    """Phase 4 called at call_time and served `seconds` later."""
    call = _ts(call_time)
    green = call + pd.Timedelta(seconds=seconds)
    return [(call, 1, 43, 4), (green, 1, 1, 4), (green + pd.Timedelta(seconds=1), 1, 44, 4),
            (green + pd.Timedelta(seconds=20), 1, 7, 4)]


def _raw():
    events = _heartbeat(1, "06:00:00", "12:00:00") + _heartbeat(2, "06:00:00", "12:00:00")
    # Coordinated (pattern 3, 88 s actual cycles), free from 07:00 (pattern 21, cycle 0), coordinated again at 10:30.
    events += [(_ts("06:00:01"), 1, 131, 3), (_ts("06:00:01"), 1, 132, 100)]
    events += [(t, 1, 316, 88) for t in pd.date_range(_ts("06:01:00"), _ts("07:00:00"), freq="88s")]
    events += [(_ts("07:00:00"), 1, 131, 21), (_ts("07:00:00"), 1, 132, 0)]
    events += [(_ts("10:30:00"), 1, 131, 3), (_ts("10:30:00"), 1, 132, 100)]
    events += [(t, 1, 316, 100) for t in pd.date_range(_ts("10:31:40"), _ts("12:00:00"), freq="100s")]
    # Free: 135 s and 200 s are one free cycle (under 1.5 x 140 = 210 s); 230 s is a skip.
    events += _wait("08:00:00", 135) + _wait("09:15:00", 200) + _wait("09:45:00", 230)
    # Coordinated again: 160 s is over 1.5 x 100 = 150 s, a skip; 120 s is not.
    events += _wait("11:00:00", 160) + _wait("11:30:00", 120)
    # Phase 2 is served again and again meanwhile: the signal passes phase 4 by
    for green in pd.date_range(_ts("07:55:07"), _ts("11:40:00"), freq="50s"):
        events += [(green, 1, 1, 2), (green + pd.Timedelta(seconds=20), 1, 7, 2)]
    df = pd.DataFrame(events, columns=["TimeStamp", "DeviceId", "EventId", "Parameter"])
    df["DeviceId"] = df["DeviceId"].astype("int64")
    df["EventId"] = df["EventId"].astype("int16")
    df["Parameter"] = df["Parameter"].astype("int16")
    return df.sort_values("TimeStamp").reset_index(drop=True)


def _process(raw, unmatched_df=None):
    kwargs = {}
    if unmatched_df is not None:
        kwargs["unmatched_event_settings"] = {"df_or_path": unmatched_df, "max_days_old": 14}
    processor = SignalDataProcessor(
        raw_data=raw,
        detector_config=pd.DataFrame(columns=["DeviceId", "Phase", "Parameter", "Function"]),
        bin_size=15, verbose=0, remove_incomplete=False, controller_type="maxtime",
        aggregations=[
            {"name": "has_data", "params": {}},
            {"name": "timeline", "params": {"maxtime": True, "min_duration": 0.1, "cushion_time": 60}},
            {"name": "phase_wait", "params": {"preempt_recovery_seconds": 120, "assumed_cycle_length": ASSUMED,
                                              "skip_multiplier": 1.5, "tsp_skip_multiplier": 2.0}},
            {"name": "coordination_agg", "params": {}},
        ],
        **kwargs,
    )
    with processor:
        processor.load()
        processor.aggregate()
        phase_wait = processor.conn.query("SELECT * FROM phase_wait").df()
        coordination = processor.conn.query("SELECT * FROM coordination_agg").df()
        unmatched = processor.conn.query("SELECT * FROM unmatched_events").df() if unmatched_df is not None else None
    return phase_wait, coordination, unmatched


def _single(raw):
    phase_wait, coordination, _ = _process(raw)
    return phase_wait, coordination


def _incremental(raw):
    """3-hour windows (06-09, 09-12): the second starts free with no cycle event of its own."""
    waits, coords, unmatched = [], [], EMPTY_UNMATCHED
    for start in pd.date_range(_ts("06:00"), _ts("09:00"), freq=f"{WINDOW_HOURS}h"):
        chunk = raw[(raw["TimeStamp"] >= start) & (raw["TimeStamp"] < start + pd.Timedelta(hours=WINDOW_HOURS))]
        phase_wait, coordination, unmatched = _process(chunk, unmatched)
        waits.append(phase_wait)
        coords.append(coordination)
    return pd.concat(waits, ignore_index=True), pd.concat(coords, ignore_index=True)


@pytest.mark.parametrize("runner", [_single, _incremental], ids=["single_pass", "incremental"])
def test_free_running_uses_assumed_cycle(runner):
    phase_wait, coordination = runner(_raw())
    waits = phase_wait[(phase_wait["DeviceId"] == 1) & (phase_wait["Phase"] == 4)]
    skips = {pd.Timestamp(r.TimeStamp).strftime("%H:%M"): int(r.TotalSkips) for r in waits.itertuples()}
    # bins are by the end of the wait
    assert skips.get("08:00") == 0, skips       # 135 s while free: one cycle, not 1.5 x 88
    assert skips.get("09:15") == 0, skips       # 200 s while free
    assert skips.get("09:45") == 1, skips       # 230 s while free: over 1.5 x 140
    assert skips.get("11:00") == 1, skips       # 160 s coordinated at 100 s: still a skip
    assert skips.get("11:30") == 0, skips

    mine = coordination[coordination["DeviceId"] == 1].set_index("TimeStamp")
    assert mine.loc[_ts("06:30"), "ActualCycleLength"] == 88
    free = mine[(mine.index >= _ts("07:00")) & (mine.index < _ts("10:30"))]
    assert (free["CycleLength"] == 0).all() and (free["ActualCycleLength"] == 0).all(), free
    assert mine.loc[_ts("11:00"), "ActualCycleLength"] == 100


def _with_coordinated_phases():
    """Phases 2 and 6 begin coordination each cycle up to 07:00, phase 4 alone from 10:30."""
    rows = [(t, 1, 152, p) for t in pd.date_range(_ts("06:01:00"), _ts("06:59:00"), freq="88s") for p in (6, 2)]
    rows += [(t, 1, 152, 4) for t in pd.date_range(_ts("10:31:40"), _ts("11:59:00"), freq="100s")]
    more = pd.DataFrame(rows, columns=["TimeStamp", "DeviceId", "EventId", "Parameter"])
    raw = _raw()
    return pd.concat([raw, more.astype(raw.dtypes.to_dict())]).sort_values("TimeStamp").reset_index(drop=True)


def test_coordinated_phases_of_each_bin():
    _, coordination = _single(_with_coordinated_phases())
    mine = coordination[coordination["DeviceId"] == 1].set_index("TimeStamp").CoordPhases
    assert mine[_ts("06:15")] == "2,6" and mine[_ts("11:00")] == "4"
    assert mine[(mine.index >= _ts("07:00")) & (mine.index < _ts("10:30"))].isna().all()  # free: none logged


def _coordination_in_runs(raw, cuts):
    parts, unmatched, start = [], EMPTY_UNMATCHED, _ts("06:00")
    for end in [_ts(c) for c in cuts] + [_ts("12:00")]:
        _, coordination, unmatched = _process(raw[(raw.TimeStamp >= start) & (raw.TimeStamp < end)], unmatched)
        parts.append(coordination)
        start = end
    return pd.concat(parts).sort_values(["TimeStamp", "DeviceId"]).reset_index(drop=True)


@pytest.mark.parametrize("cuts", [["09:00"], ["06:15", "06:45", "10:45"], ["07:00", "10:30"]])
def test_coordinated_phases_are_the_same_wherever_runs_are_cut(cuts):
    raw = _with_coordinated_phases()
    one = _coordination_in_runs(raw, [])
    assert set(one.CoordPhases.dropna()) == {"2,6", "4"}
    pd.testing.assert_frame_equal(_coordination_in_runs(raw, cuts), one, check_dtype=False)
