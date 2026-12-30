"""detector_health judges each detector against its own last 28 days (atspm-detector's history=) in incremental runs too: atspm carries the counts
in health_det_history, with conn in the schema, else as a table or folder the caller keeps. Whatever carries them, and however the runs are cut,
the findings are those of atspm-detector's health() over the window given the same past."""
import os

import duckdb
import numpy as np
import pandas as pd
import pytest
from atspm_detector import health

from src.atspm import SignalDataProcessor, move_state, recalculate

DAY, HOUR = pd.Timedelta(days=1), pd.Timedelta(hours=1)
T0 = pd.Timestamp('2026-10-06')     # the window's first midnight, a Tuesday
END = T0 + 3 * DAY
AWKWARD = [T0 + x for x in (DAY - pd.Timedelta(seconds=1), DAY + pd.Timedelta(minutes=7), 2 * DAY + pd.Timedelta(hours=11, minutes=2))]
HOURS = (0, 9, 10, 11, 12, 13, 14)     # the hours the signals log: a run takes a step for each quarter-hour with events, so whole days take long
COLUMNS = ['DeviceId', 'DetectorType', 'Detector', 'Start', 'End', 'Label', 'Confidence', 'Detail']


def usual(t):
    """The vehicles of the hour starting at t."""
    return 120 if 7 <= t.hour < 19 else 12 if t.hour < 5 else 30


def quiet(days=None):
    """No vehicles from 10:00 to 14:00 (days: only on these dates)."""
    return lambda t: 0 if 10 <= t.hour < 14 and (days is None or t.normalize() in days) else usual(t)


def _log(device, rates=None, dets=range(1, 7), a=T0, b=END):
    """Phases 2 and 6 green every two minutes and each detector's vehicles, evenly spread (rates: detector -> vehicles of an hour)."""
    greens = pd.date_range(a, b, freq='120s', inclusive='left').to_numpy()
    parts = [(greens + np.timedelta64(s, 's'), e, p) for p in (2, 6) for s, e in ((0, 1), (40, 8), (44, 10))]
    for d in dets:
        for t in pd.date_range(a, b, freq='h', inclusive='left'):
            n = (rates or {}).get(d, usual)(t)
            if n:
                on = t.to_datetime64() + (((np.arange(n) + 0.5) * 36000 / n + 3 * d).astype('int64') * 100).astype('timedelta64[ms]')
                parts += [(on, 82, d), (on + np.timedelta64(300, 'ms'), 81, d)]
    f = pd.concat([pd.DataFrame({'TimeStamp': np.asarray(t, 'datetime64[ns]'), 'EventId': e, 'Parameter': p}) for t, e, p in parts], ignore_index=True)
    f.insert(1, 'DeviceId', device)
    f = f[f['TimeStamp'].dt.hour.isin(HOURS) | (f['TimeStamp'] >= b - pd.Timedelta(minutes=2))]     # and to the end: a run is judged there
    return f.astype({'EventId': 'int16', 'Parameter': 'int16'}).sort_values('TimeStamp', kind='stable').reset_index(drop=True)


def _past(device, rates=None, dets=range(1, 7), before=T0, days=28):
    """health_det_history of the days before, in full: hourly counts, and with no Detector the quarter-hours the signal logged."""
    hours = pd.date_range(before - days * DAY, before, freq='h', inclusive='left')
    rows = [(t, device, d, (rates or {}).get(d, usual)(t)) for d in dets for t in hours] + [(t, device, None, 4) for t in hours]
    f = pd.DataFrame(rows, columns=['TimeStamp', 'DeviceId', 'Detector', 'Total']).astype({'Detector': 'Int32', 'Total': 'Int32'})
    return f[f['Total'] > 0].reset_index(drop=True)


def _detectors(devices, dets=range(1, 7)):
    return pd.concat([pd.DataFrame({'DeviceId': d, 'Detector': list(dets), 'phase': [2.0 if (i - 1) % 6 < 3 else 6.0 for i in dets], 'function': 'Advance', 'lanes': 1.0})
                      for d in devices], ignore_index=True)


@pytest.fixture(scope='module')
def scenes():
    """1: quiet at midday as it always was. 2: quiet at midday as it never was. 3: quiet on what the caller calls a holiday, as on weekends.
    4: its detectors 1 to 6 replaced by 11 to 16. Events, past, detectors."""
    last, swap = T0 + 2 * DAY, T0 + DAY + 9 * HOUR
    office = lambda t: quiet()(t) if t.weekday() >= 5 else usual(t)
    raw = pd.concat([_log(1, {1: quiet()}), _log(2, {1: quiet()}), _log(3, {1: quiet([last])}), _log(4, b=swap), _log(4, dets=range(11, 17), a=swap)], ignore_index=True)
    past = pd.concat([_past(1, {1: quiet()}), _past(2), _past(3, {1: office}), _past(4)], ignore_index=True)
    detectors = pd.concat([_detectors([1, 2, 3]), _detectors([4], [*range(1, 7), *range(11, 17)]).assign(phase=[2.0, 2.0, 2.0, 6.0, 6.0, 6.0] * 2)], ignore_index=True)
    return raw.sort_values('TimeStamp', kind='stable').reset_index(drop=True), past, detectors, [last]


@pytest.fixture(scope='module')
def wanted(scenes):
    """health() of the window, given the past."""
    raw, past, detectors, holidays = scenes
    con = duckdb.connect()
    con.register('raw', raw)
    con.execute('CREATE TABLE events AS SELECT DeviceId, TimeStamp AS Timestamp, EventId, Parameter FROM raw')
    con.register('detectors', detectors)
    con.register('p', past)
    con.execute("""CREATE TABLE counts AS SELECT DeviceId, Detector, TimeStamp, Total FROM p WHERE Detector IS NOT NULL;
                   CREATE TABLE logged AS SELECT DeviceId, TimeStamp + q * INTERVAL 15 MINUTE AS TimeStamp FROM p, range(4) u(q) WHERE Detector IS NULL""")
    found = health(con, 'events', 'detectors', T0, END, bin_origin='clock', history=('counts', 'logged'), holidays=holidays)
    told = {d: set(f[f['Confidence'].isna() | (f['Confidence'] >= 0.5)]['Label']) for d, f in found.groupby('DeviceId')}
    assert 'silent' in told[2] and 'silent' not in told.get(1, set()) | told.get(3, set()) and 'detection replaced' in told[4]
    return found


def _same(got, want):
    a, b = (x[COLUMNS].astype({'Detector': 'float64', 'Confidence': 'float64'}).sort_values(COLUMNS).reset_index(drop=True) for x in (got, want))
    pd.testing.assert_frame_equal(a, b, check_dtype=False)


def _app(raw, detectors):
    app = duckdb.connect()
    for name, f in (('events', raw), ('health_detectors', detectors)):
        app.register('f', f)
        app.execute(f'CREATE TABLE {name} AS SELECT * FROM f')
        app.unregister('f')
    return app


def _aggs(**params):
    return [{'name': 'detector_health', 'params': {'detectors': 'health_detectors', 'findings': True, 'workers': 1, **params}}]


def _conn_runs(app, cuts, start=T0, devices=None, **params):
    for a, b in zip([start, *cuts[:-1]], cuts):
        SignalDataProcessor(conn=app, start=a, end=b, bin_size=15, verbose=0, devices=devices, aggregations=_aggs(**params)).run()


def _findings(app, at=END):
    return app.execute('SELECT * FROM atspm.detector_health_findings WHERE TimeStamp = ?', [at]).df()


# the check of END runs at the signal's first event past it
def _with_next(raw):
    return pd.concat([raw, *(_log(d, a=END, b=END + HOUR) for d in sorted(raw['DeviceId'].unique()))], ignore_index=True)


def test_conn_runs_equal_health_of_the_window(scenes, wanted):
    cuts = [*(t.floor('15min') for t in AWKWARD), END + HOUR]
    raw, past, detectors, holidays = scenes
    app = _app(_with_next(raw), detectors)
    move_state(app, health_det_history=past, verbose=0)
    _conn_runs(app, cuts, holidays=holidays)
    _same(_findings(app), wanted)


def test_runs_that_carry_files_equal_health_of_the_window(scenes, wanted, tmp_path):
    raw, past, detectors, holidays = scenes
    raw, folders = _with_next(raw), {k: tmp_path / k for k in ('rows', 'det', 'out')}
    folders['det'].mkdir()
    past.to_parquet(folders['det'] / 'before.parquet')
    state, edges, found = str(tmp_path / 'state.parquet'), [T0, *AWKWARD, END + HOUR], []
    for i, (a, b) in enumerate(zip(edges, edges[1:])):
        params = dict(state=state if i else '', history=str(folders['rows']), det_history=str(folders['det']), detectors=detectors, holidays=holidays)
        with SignalDataProcessor(raw_data=raw[(raw['TimeStamp'] >= a) & (raw['TimeStamp'] < b)], bin_size=15, verbose=0, aggregations=_aggs(**params),
                                 output_dir=str(folders['out']), output_format='parquet', output_file_prefix=f'{i}_', output_to_separate_folders=False) as p:
            p.run()
        if not i:
            os.replace(folders['out'] / '0_health_state.parquet', state)
        if os.path.exists(folders['out'] / f'{i}_detector_health_findings.parquet'):
            found.append(pd.read_parquet(folders['out'] / f'{i}_detector_health_findings.parquet'))
    assert len(os.listdir(folders['det'])) > 1 and not [f for f in os.listdir(folders['out']) if 'det_history' in f]
    found = pd.concat(found)
    _same(found[found['TimeStamp'] == END], wanted)


def test_one_run_with_no_state_equals_health_of_the_window(scenes, wanted):
    raw, past, detectors, holidays = scenes
    with SignalDataProcessor(raw_data=raw, bin_size=15, verbose=0, aggregations=_aggs(detectors=detectors, det_history=past, holidays=holidays)) as p:
        p.load()
        p.aggregate()
        found = p.conn.execute('SELECT * FROM detector_health_findings').df()
        left = {r[0] for r in p.conn.execute("SELECT table_name FROM information_schema.tables WHERE table_name LIKE '%det%'").fetchall()}
    _same(found[found['TimeStamp'] == END], wanted)
    assert left == {'detector_health', 'detector_health_findings'}


@pytest.fixture(scope='module')
def grown():
    """An app that began with no past at all: detector 1 quiet at every midday, detector 4 at the last day's only, one run a day, a
    window of one day. Three weekdays before the last window, the fewest that make a usual."""
    first = T0 - DAY        # a Monday
    raw = _log(1, {1: quiet(), 4: quiet([T0 + 2 * DAY])}, a=first, b=END + HOUR)
    app = _app(raw, _detectors([1]))
    _conn_runs(app, [*pd.date_range(first + DAY, END, freq='D'), END + HOUR], start=first, horizon_days=1)
    return app, raw


def _too_low(findings):
    return set(findings[findings['Label'].isin(['silent', 'counts dropped']) & (findings['Confidence'] >= 0.5)]['Detector'])


def test_the_past_the_runs_saved_themselves_ends_the_false_alert_and_keeps_the_real_one(grown):
    app, raw = grown
    assert _too_low(_findings(app, T0)) == {1}      # no past yet: told, as before
    assert _too_low(_findings(app)) == {4}
    kept = app.execute('SELECT min(TimeStamp), max(TimeStamp), count(*), count(DISTINCT (TimeStamp, Detector)) FROM atspm.health_det_history').fetchall()[0]
    assert kept[0] == T0 - DAY and kept[1] == END - DAY + HOURS[-1] * HOUR and kept[2] == kept[3]
    without = _app(raw[raw['TimeStamp'] >= END - DAY], _detectors([1]))
    _conn_runs(without, [END, END + HOUR], start=END - DAY, det_history_days=0, horizon_days=1)
    assert _too_low(_findings(without)) == {1, 4}
    assert not without.execute("SELECT 1 FROM duckdb_tables() WHERE table_name = 'health_det_history'").fetchall()


@pytest.mark.parametrize('period', [(T0 + 2 * DAY, END), (T0 + 2 * DAY, END + HOUR)], ids=['inside', 'reaching'])
def test_a_recalculation_judges_against_the_same_past(grown, period):
    app, raw = grown
    before = {t: app.execute(f'SELECT * FROM atspm.{t} ORDER BY ALL').df() for t in ('detector_health', 'detector_health_findings')}
    counts = 'SELECT TimeStamp, DeviceId, Detector, max(Total) AS Total FROM atspm.health_det_history GROUP BY ALL ORDER BY ALL'
    past = app.execute(counts).df()
    recalculate(app, [1], *period, aggregations=_aggs(horizon_days=1), bin_size=15, verbose=0)
    for t, f in before.items():
        pd.testing.assert_frame_equal(app.execute(f'SELECT * FROM atspm.{t} ORDER BY ALL').df(), f)
    pd.testing.assert_frame_equal(app.execute(counts).df(), past)


def test_the_days_kept():
    raw, past = _with_next(_log(1, a=END - DAY)), _past(1, before=END - DAY, days=60)
    app = _app(raw, _detectors([1]))
    move_state(app, health_det_history=past, verbose=0)
    _conn_runs(app, [END + HOUR], start=END - DAY)
    kept = app.execute('SELECT min(TimeStamp), max(TimeStamp) FROM atspm.health_det_history').fetchall()[0]
    assert kept == (END + HOUR - (3 + 28 + 1) * DAY, END - HOUR)


@pytest.mark.parametrize('days', [-1, 2.5])
def test_the_days_must_be_whole(days):
    with pytest.raises(ValueError, match='det_history_days'):
        SignalDataProcessor(raw_data=pd.DataFrame(), aggregations=_aggs(det_history_days=days))
