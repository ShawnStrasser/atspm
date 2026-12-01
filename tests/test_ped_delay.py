"""Ped delay: from the ped call to the walk of its phase. The call is the Ped Call Registered event (45), or with ped
buttons in detector_config (Function 'Ped') the press (90) on a button configured to the phase."""
import pandas as pd

from src.atspm import SignalDataProcessor

T0 = pd.Timestamp('2026-11-08 07:15:00')
NO_DETECTORS = pd.DataFrame(columns=['DeviceId', 'Phase', 'Parameter', 'Function'])
HAS_DATA = {'name': 'has_data', 'params': {}}
NO_CARRY = pd.DataFrame(columns=['TimeStamp', 'DeviceId', 'EventId', 'Parameter', 'IsValid'])


def events(rows):
    """rows: (seconds after T0, EventId, Parameter)."""
    df = pd.DataFrame(rows, columns=['s', 'EventId', 'Parameter'])
    df['TimeStamp'] = T0 + pd.to_timedelta(df.pop('s'), unit='s')
    df['DeviceId'] = 'A'
    return df[['TimeStamp', 'DeviceId', 'EventId', 'Parameter']]


def run(rows, config=NO_DETECTORS, carry=NO_CARRY, live=False):
    timeline = {'name': 'timeline', 'params': {'min_duration': 0.1, 'cushion_time': 60, 'max_event_gap_seconds': None,
                                               'live': live}}
    with SignalDataProcessor(raw_data=events(rows), detector_config=config, bin_size=15, verbose=0, remove_incomplete=False,
                             unmatched_event_settings={'df_or_path': carry, 'max_days_old': 14},
                             aggregations=[HAS_DATA, timeline]) as p:
        p.load()
        p.aggregate()
        return p.conn.query('SELECT * FROM timeline').df(), p.conn.query('SELECT * FROM unmatched_events').df()


def delays(timeline):
    df = timeline[timeline.EventClass == 'Ped Delay'].sort_values(['StartTime', 'EventValue'])
    return [(round((a - T0).total_seconds(), 1), round((b - T0).total_seconds(), 1), int(v), bool(ok))
            for a, b, v, ok in zip(df.StartTime, df.EndTime, df.EventValue, df.IsValid)]


# 06003 on 11-08: one press on button 8, its call, the walk, flashing don't walk and solid don't walk, then nothing
# more on phase 8 before the data ends
ONE_PRESS = [(292.3, 90, 8), (292.4, 45, 8), (292.6, 89, 8), (334.0, 21, 8), (342.0, 22, 8), (353.0, 23, 8),
             (1798.8, 47, 1)]


def test_one_press_is_one_wait_from_its_call():
    timeline, carry = run(ONE_PRESS)
    assert delays(timeline) == [(292.4, 334.0, 8, True)]
    # the flashing don't walk with no walk after it is kept for the next run
    assert carry[carry.EventId == 22].Parameter.tolist() == [8]


def test_live_does_not_show_the_flashing_dont_walk_kept_for_the_next_run():
    timeline, carry = run(ONE_PRESS, live=True)
    assert delays(timeline) == [(292.4, 334.0, 8, True)]
    assert carry[carry.EventId == 22].Parameter.tolist() == [8]


def test_live_shows_a_call_still_waiting():
    waits = delays(run(ONE_PRESS + [(1500.0, 45, 8)], live=True)[0])
    assert waits == [(292.4, 334.0, 8, True), (1500.0, 1800.0, 8, False)]


def test_repeat_calls_and_calls_during_the_walk_add_nothing():
    rows = [(10, 45, 2), (20, 45, 2), (30, 21, 2), (33, 45, 2), (37, 22, 2), (50, 45, 2), (90, 21, 2)]
    assert delays(run(rows)[0]) == [(10, 30, 2, True), (50, 90, 2, True)]


def test_presses_are_not_calls_without_ped_buttons_in_the_config():
    rows = [(10, 90, 4), (10.1, 45, 2), (30, 21, 2)]
    assert delays(run(rows)[0]) == [(10.1, 30, 2, True)]


TWO_PHASE_BUTTON = pd.DataFrame({'DeviceId': 'A', 'Phase': [4, 8], 'Parameter': 8, 'Function': 'Ped'})


def test_with_ped_buttons_the_press_is_the_call_on_each_configured_phase():
    rows = [(10, 90, 8), (10.1, 45, 4), (10.1, 45, 8), (20, 21, 4), (40, 21, 8), (50, 90, 3), (50.1, 45, 3), (70, 21, 3)]
    # button 3 is not configured, so its press is not a call, and 45 is not read on a signal with ped buttons
    assert delays(run(rows, config=TWO_PHASE_BUTTON)[0]) == [(10, 20, 4, True), (10, 40, 8, True)]


def test_a_press_waiting_at_the_end_of_a_run_carries_its_phase():
    timeline, carry = run([(10, 90, 8), (20, 21, 4), (25, 22, 4)], config=TWO_PHASE_BUTTON)
    assert delays(timeline) == [(10, 20, 4, True)]
    assert carry[carry.EventId == 905].Parameter.tolist() == [8]
    timeline, _ = run([(40, 21, 8), (45, 22, 8), (60, 21, 4)], config=TWO_PHASE_BUTTON, carry=carry)
    # phase 4 has already walked for this press, so its next walk ends no wait
    assert delays(timeline) == [(10, 40, 8, True)]


def test_ped_overlap_buttons_and_vehicle_detectors_do_not_make_ped_buttons():
    config = pd.DataFrame({'DeviceId': 'A', 'Phase': [2, 1], 'Parameter': [2, 2], 'Function': ['Presence', 'Ped_Overlap']})
    rows = [(10, 90, 2), (10.1, 45, 2), (30, 21, 2)]
    assert delays(run(rows, config=config)[0]) == [(10.1, 30, 2, True)]
