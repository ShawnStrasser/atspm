"""conn mode and recalculate(): recalculations cut short, lead-ins near data gaps, catch-up parts, and the smaller edges."""
import sys

import duckdb
import pandas as pd
import pytest

from src.atspm import SignalDataProcessor
from tests.test_conn_mode import (CONFIG, DEVICES, END, HEALTH_AGGS, RAW, SETTINGS, START, _aggregations, _arrived_app, _health_app,
                                  _on_time, _one_run_app, _same, _two_signals, _with_gap, _with_plans, app_database, app_tables)


class Cut(Exception):
    pass


def _cut_at_commit(monkeypatch, n):
    """The n-th commit from here on raises, as a shutdown there would leave things."""
    real, seen = SignalDataProcessor._commit, [0]

    def commit(self):
        seen[0] += 1
        if seen[0] == n:
            raise Cut(f'cut at commit {n}')
        return real(self)
    monkeypatch.setattr(SignalDataProcessor, '_commit', commit)
    return lambda: monkeypatch.setattr(SignalDataProcessor, '_commit', real)


def _no_duplicates(tables):
    for name, frame in tables.items():
        if name in ('unmatched_events', 'sf_unmatched', 'device_positions', 'health_state', 'health_rows', 'health_ped_history'):
            continue
        assert not frame.duplicated().any(), name


# ---- 1 and 2: a recalculation cut short is finished by the next run or recalculate()

@pytest.mark.parametrize('then', ['run', 'recalculate'])
@pytest.mark.parametrize('period', ['reaching', 'inside'])
def test_a_recalculation_cut_short_is_finished_by_the_next_run_or_recalculation(monkeypatch, period, then, one_run_tables):
    """Reaching: its first part used to read only lead-in and commit a state there, so the next plain run wrote the lead-in's rows
    again. Inside: the rows at the last finished part's edge were missing for good."""
    from src.atspm import positions, recalculate
    app = _one_run_app()
    device = DEVICES[1]
    a, b = {'reaching': (START + pd.Timedelta(hours=1, minutes=30), END),
            'inside': (START + pd.Timedelta(minutes=30), START + pd.Timedelta(hours=2, minutes=30))}[period]
    restore = _cut_at_commit(monkeypatch, 2)
    with pytest.raises(Cut):
        recalculate(app, [device], a, b, aggregations=_aggregations(), max_hours=0.5, lead_in_hours=1, **SETTINGS)
    restore()
    if period == 'reaching':     # the first part read past start, though max_hours is shorter than the lead-in
        assert positions(app).set_index('DeviceId')['Position'][device] > a
    if then == 'run':
        SignalDataProcessor(conn=app, end=END, aggregations=_aggregations(), **SETTINGS).run()
    else:
        recalculate(app, [device], START + pd.Timedelta(hours=2), END, aggregations=_aggregations(), max_hours=0.5, **SETTINGS)
    got = app_tables(app)
    _no_duplicates(got)
    for name, frame in one_run_tables.items():
        _same(got[name], frame, name)
    assert 'recalc_progress' not in got
    assert positions(app).set_index('DeviceId')['Position'][device] == END


@pytest.fixture(scope='module')
def one_run_tables():
    return app_tables(_one_run_app())


def test_a_run_while_a_recalculation_is_cut_short_and_cannot_finish_leaves_its_devices_waiting(monkeypatch, one_run_tables):
    from src.atspm import recalculate
    app = _one_run_app()
    device = DEVICES[1]
    restore = _cut_at_commit(monkeypatch, 2)
    with pytest.raises(Cut):
        recalculate(app, [device], START + pd.Timedelta(hours=1, minutes=30), END, aggregations=_aggregations(), max_hours=0.5, **SETTINGS)
    restore()
    held = app.execute("SELECT * FROM atspm.recalc_progress").df()
    assert held.DeviceId.tolist() == [str(device)] and held.Mode.tolist() == ['reaching']

    R = sys.modules['src.atspm.recalculate']
    monkeypatch.setattr(R, 'recalculate', lambda *a, **k: (_ for _ in ()).throw(RuntimeError('still failing')))
    run = SignalDataProcessor(conn=app, end=END, aggregations=_aggregations(), **SETTINGS)
    with pytest.warns(RuntimeWarning, match='still failing'):
        run.run()
    assert isinstance(run.recalculation_error, RuntimeError)
    assert app.execute("SELECT count(*) FROM atspm.recalc_progress").fetchall() == [(1,)]
    monkeypatch.undo()
    SignalDataProcessor(conn=app, end=END, aggregations=_aggregations(), **SETTINGS).run()
    got = app_tables(app)
    for name, frame in one_run_tables.items():
        _same(got[name], frame, name)


def test_a_failed_recalculation_that_changed_nothing_leaves_no_record():
    from src.atspm import recalculate
    app = _one_run_app()
    with pytest.raises(Exception):
        recalculate(app, [DEVICES[1]], START + pd.Timedelta(hours=1), END, aggregations=_aggregations() + [{'name': 'no_such', 'params': {}}],
                    **SETTINGS)
    assert 'recalc_progress' not in app_tables(app)


def test_a_device_being_recalculated_is_refused_and_a_run_skips_it():
    from src.atspm import recalculate
    R = sys.modules['src.atspm.recalculate']
    app = _one_run_app()
    app.execute("""CREATE TABLE atspm.recalc_progress (DeviceId VARCHAR, Start TIMESTAMP, "End" TIMESTAMP, Mode VARCHAR, LeadIn DOUBLE,
                   LeadOut DOUBLE, MaxHours DOUBLE, Token VARCHAR)""")
    app.execute("INSERT INTO atspm.recalc_progress VALUES (?, ?, ?, 'reaching', 1, 0.5, 24, 'cafe0001')", [str(DEVICES[0]), START, END])
    R._ACTIVE.add('cafe0001')
    try:
        with pytest.raises(RuntimeError, match='being recalculated'):
            recalculate(app, [DEVICES[0]], START, END, aggregations=_aggregations(), **SETTINGS)
        before = app.execute("SELECT count(*) FROM atspm.actuations").fetchall()
        app.execute("DELETE FROM atspm.device_positions WHERE DeviceId = ?", [DEVICES[0]])     # it would be read again from its start
        SignalDataProcessor(conn=app, end=END, start=START, aggregations=_aggregations(), **SETTINGS).run()
        assert app.execute("SELECT count(*) FROM atspm.actuations").fetchall() == before
    finally:
        R._ACTIVE.discard('cafe0001')


@pytest.mark.parametrize('period', ['reaching', 'inside'])
def test_an_interrupted_recalculation_with_detector_health_is_finished_by_the_next_run(tmp_path, monkeypatch, period):
    from tests.test_detector_health_bins import MIDNIGHT
    from src.atspm import positions, recalculate
    raw = _two_signals()
    until = MIDNIGHT + pd.Timedelta(hours=1)
    (tmp_path / 'ref').mkdir()
    reference = app_tables(_on_time(tmp_path / 'ref', raw, until))
    app = _on_time(tmp_path, raw, until)
    a, b = MIDNIGHT - pd.Timedelta(hours=3), (until if period == 'reaching' else MIDNIGHT - pd.Timedelta(hours=1))
    for table in ('actuations', 'has_data', 'detector_health'):      # the rows the recalculation is for (a detector config fixed)
        app.execute(f"DELETE FROM atspm.{table} WHERE TimeStamp >= ? AND TimeStamp < ?", [a, b])
    aggs = lambda: [{**a, 'params': dict(a['params'])} for a in HEALTH_AGGS]
    restore = _cut_at_commit(monkeypatch, 2)
    with pytest.raises(Cut):
        recalculate(app, [1, 2], a, b, aggregations=aggs(), bin_size=15, verbose=0, max_hours=1)
    restore()
    if period == 'reaching':     # the first part read its two days of lead-in and on past start
        assert (positions(app).Position > a).all()
    SignalDataProcessor(conn=app, end=until, bin_size=15, verbose=0, aggregations=aggs()).run()
    got = app_tables(app)
    for name in ('detector_health', 'detector_health_findings', 'actuations', 'has_data'):
        _same(got[name], reference[name], name)
    assert 'recalc_progress' not in got


def test_a_chain_schema_left_by_a_recalculation_cut_short_is_dropped_by_the_next_run():
    app = _one_run_app()
    app.execute("CREATE SCHEMA atspm_recalc_0badf00d; CREATE TABLE atspm_recalc_0badf00d.unmatched_events AS SELECT 1 AS x")
    SignalDataProcessor(conn=app, end=END, aggregations=_aggregations(), **SETTINGS).run()
    assert app.execute("SELECT count(*) FROM duckdb_schemas() WHERE schema_name LIKE 'atspm_recalc_%'").fetchall() == [(0,)]


# ---- 3: the lead-in reaches back over a data gap

@pytest.mark.parametrize('period', ['reaching', 'inside'])
@pytest.mark.parametrize('gap', ['start inside it', 'four bins after it'])
def test_a_recalculation_just_after_or_inside_a_data_gap_equals_one_run(period, gap):
    """With a fixed hour of lead-in, has_data remembered fewer than four bins with events and wrote a silent bin as whole (Score 1),
    and the measures their rows for it."""
    from src.atspm import recalculate
    if gap == 'start inside it':
        raw, a = _with_gap(), START + pd.Timedelta(hours=1, minutes=30)     # device 0 is silent from 15:30 to 17:00
    else:
        silent = (RAW.DeviceId == DEVICES[0]) & (RAW.TimeStamp >= START + pd.Timedelta(minutes=65)) & (RAW.TimeStamp < START + pd.Timedelta(minutes=110))
        raw, a = RAW[~silent], START + pd.Timedelta(hours=2)
    app = _arrived_app(raw)
    SignalDataProcessor(conn=app, start=START, end=END, aggregations=_aggregations(), **SETTINGS).run()
    before = app_tables(app)
    b = END if period == 'reaching' else a + pd.Timedelta(minutes=30)
    recalculate(app, [DEVICES[0]], a, b, aggregations=_aggregations(), max_hours=0.5, **SETTINGS)
    got = app_tables(app)
    for name, frame in before.items():
        _same(got[name], frame, name)
    # and no bin has_data does not finish has rows (one run and the recalculation could both write them and still agree)
    assert app.execute("""SELECT count(*) FROM atspm.coordination_agg c WHERE NOT EXISTS (SELECT 1 FROM atspm.has_data h
                          WHERE h.DeviceId = c.DeviceId AND h.TimeStamp = c.TimeStamp AND h.Score >= 0.5)""").fetchall() == [(0,)]


def test_a_plan_change_in_a_bin_mostly_in_a_data_gap_holds_after_it_however_the_runs_are_cut():
    """coordination_agg filled forward only from bins it wrote: one run left out the cycle length set in a bin it did not write (a
    data gap from five minutes in), where runs cut there carried it on."""
    from tests.test_conn_mode import dataframe_runs, windows
    silent = (RAW.DeviceId == DEVICES[0]) & (RAW.TimeStamp >= START + pd.Timedelta(minutes=65)) & (RAW.TimeStamp < START + pd.Timedelta(minutes=110))
    raw = RAW[~silent]
    one, cut = dataframe_runs([(START, END)], raw=raw), dataframe_runs(windows(15), raw=raw)
    _same(cut['coordination_agg'], one['coordination_agg'], 'coordination_agg')
    row = one['coordination_agg'][(one['coordination_agg'].DeviceId == DEVICES[0]) & (one['coordination_agg'].TimeStamp == START + pd.Timedelta(hours=2))]
    assert row.CycleLength.tolist() == [140]     # set at 16:00, in the bin the gap from 16:05 leaves out


# ---- 4: an app database file named atspm_*

def test_raw_data_named_in_an_app_database_file_named_atspm(tmp_path):
    app = duckdb.connect(str(tmp_path / 'atspm_signals.duckdb'))
    app.register('raw_frame', RAW)
    app.register('config_frame', CONFIG)
    app.execute("CREATE TABLE events AS SELECT * FROM raw_frame ORDER BY TimeStamp; CREATE TABLE signal_detectors AS SELECT * FROM config_frame")
    SignalDataProcessor(conn=app, start=START, end=END, raw_data='events', detector_config='signal_detectors',
                        aggregations=_aggregations(), **SETTINGS).run()
    assert app.execute("SELECT count(*) FROM atspm.actuations").fetchall()[0][0] > 0
    app.close()


# ---- 5: catch-up parts on a fixed grid

def test_devices_at_scattered_positions_catch_up_in_the_parts_of_a_fixed_grid(monkeypatch):
    """Parts used to group by each device's position plus max_hours, so devices at different positions were never read together."""
    app = app_database(decoys=False)
    for i, d in enumerate(DEVICES):     # each device up to its own bin
        SignalDataProcessor(conn=app, start=START, end=START + pd.Timedelta(minutes=15 * (i + 1)), devices=[d],
                            aggregations=_aggregations(), **SETTINGS).run()
    parts = []
    real = SignalDataProcessor._run_once

    def counted(self):
        parts.append(1)
        return real(self)
    monkeypatch.setattr(SignalDataProcessor, '_run_once', counted)
    SignalDataProcessor(conn=app, end=END, max_hours=1, aggregations=_aggregations(), **SETTINGS).run()
    assert len(parts) == 3      # 15:00 to 16:00, 16:00 to 17:00, 17:00 to 18:00
    monkeypatch.undo()
    clean = _one_run_app()
    for name, frame in app_tables(clean).items():
        if name in ('device_positions',):
            continue
        _same(app_tables(app)[name], frame, name)


def test_a_catch_up_scans_for_the_devices_and_their_last_events_once(monkeypatch):
    """Every part of a catch-up used to scan the events again for each device's last event, and for new devices back to max_days_old."""
    from src.atspm.conn_mode import ConnMode
    app = app_database(decoys=False)
    SignalDataProcessor(conn=app, start=START, end=START + pd.Timedelta(minutes=15), aggregations=_aggregations(), **SETTINGS).run()
    scans, parts = [], []
    real_scan, real_run = ConnMode._scan_seen, SignalDataProcessor._run_once
    monkeypatch.setattr(ConnMode, '_scan_seen', lambda self, *a: (scans.append(1), real_scan(self, *a))[1])
    monkeypatch.setattr(SignalDataProcessor, '_run_once', lambda self: (parts.append(1), real_run(self))[1])
    SignalDataProcessor(conn=app, end=END, max_hours=0.5, aggregations=_aggregations(), **SETTINGS).run()
    monkeypatch.undo()
    assert len(parts) == 6 and len(scans) == 1      # 15:15 to 15:30, then five half hours on the grid
    for name, frame in app_tables(_one_run_app()).items():
        _same(app_tables(app)[name], frame, name)


# ---- 6: NULL DeviceId

def test_a_null_device_id_in_the_events_or_the_positions_does_not_cost_a_new_device_its_backlog():
    app = _arrived_app(RAW)
    SignalDataProcessor(conn=app, start=START, end=END, devices=DEVICES[:1], aggregations=_aggregations(), **SETTINGS).run()
    app.execute("INSERT INTO events (TimeStamp, DeviceId, EventId, Parameter) VALUES (?, NULL, 1, 1)", [START + pd.Timedelta(minutes=5)])
    app.execute("INSERT INTO atspm.device_positions VALUES (NULL, ?)", [END])
    SignalDataProcessor(conn=app, end=END, aggregations=_aggregations(), **SETTINGS).run()
    got = app_tables(app)
    clean = app_tables(_one_run_app())
    for name in ('actuations', 'has_data', 'timeline'):
        _same(got[name], clean[name], name)


# ---- 7: the smaller edges

def test_positions_leaves_the_callers_pending_result_alone():
    from src.atspm import positions
    app = _one_run_app()
    pending = app.execute("SELECT 42")
    assert len(positions(app)) == len(DEVICES)
    assert pending.fetchall() == [(42,)]


def test_a_run_leaves_a_database_named_health_store_attached():
    app = app_database(decoys=False)
    app.execute("ATTACH ':memory:' AS health_store")
    SignalDataProcessor(conn=app, start=START, end=START + pd.Timedelta(minutes=15), aggregations=_aggregations(), **SETTINGS).run()
    assert 'health_store' in {r[0] for r in app.execute("SELECT database_name FROM duckdb_databases()").fetchall()}


def test_last_bin_with_data_and_written_unique_actuations_are_not_held_open():
    from src.atspm.recalculate import _still_open
    app = duckdb.connect()
    app.execute("CREATE SCHEMA s; CREATE TABLE s.unmatched_events (TimeStamp TIMESTAMP, DeviceId BIGINT, EventId SMALLINT, Parameter SMALLINT, IsValid BOOLEAN)")
    app.execute("INSERT INTO s.unmatched_events VALUES (?, 1, 935, 0, true), (?, 1, 943, 2, true)", [START, START])
    assert _still_open(app, 's', [1], START, END) == []


def test_a_reaching_device_with_no_events_is_not_reported_as_moved():
    from src.atspm import recalculate
    app = _one_run_app()
    assert recalculate(app, [DEVICES[0], 9999], START + pd.Timedelta(hours=2), END, aggregations=_aggregations(), **SETTINGS) == [DEVICES[0]]


# ---- 8: paths the review did not reach

def test_a_text_device_id_column_recalculated_cut_short_and_finished_equals_one_run(monkeypatch):
    from src.atspm import recalculate
    raw = RAW.assign(DeviceId=RAW.DeviceId.astype(str))
    config = CONFIG.assign(DeviceId=CONFIG.DeviceId.astype(str))

    def app_of():
        app = duckdb.connect()
        app.register('raw_frame', raw)
        app.register('config_frame', config)
        app.execute("CREATE TABLE events AS SELECT * FROM raw_frame ORDER BY TimeStamp; CREATE TABLE signal_detectors AS SELECT * FROM config_frame")
        SignalDataProcessor(conn=app, start=START, end=END, aggregations=_aggregations(), **SETTINGS).run()
        return app
    clean, app = app_tables(app_of()), app_of()
    device = str(DEVICES[2])
    for a, b in ((START + pd.Timedelta(minutes=30), START + pd.Timedelta(hours=2)), (START + pd.Timedelta(hours=1, minutes=30), END)):
        restore = _cut_at_commit(monkeypatch, 2)
        with pytest.raises(Cut):
            recalculate(app, [device], a, b, aggregations=_aggregations(), max_hours=0.5, **SETTINGS)
        restore()
        SignalDataProcessor(conn=app, end=END, aggregations=_aggregations(), **SETTINGS).run()
    got = app_tables(app)
    for name, frame in clean.items():
        _same(got[name], frame, name)


def test_an_instant_at_an_inner_part_edge_of_a_chain_is_written_once():
    """The new pattern of _with_plans is stamped a tenth of a second before 16:30, an edge of the parts of max_hours 0.5."""
    from src.atspm import recalculate
    app = _arrived_app(_with_plans())
    SignalDataProcessor(conn=app, start=START, end=END, aggregations=_aggregations(), **SETTINGS).run()
    before = app_tables(app)
    recalculate(app, DEVICES, START + pd.Timedelta(minutes=30), START + pd.Timedelta(hours=2, minutes=30), aggregations=_aggregations(),
                max_hours=0.5, **SETTINGS)
    got = app_tables(app)
    for name, frame in before.items():
        _same(got[name], frame, name)


def test_detector_health_judge_pass_in_batches_reach_to_midnight_and_history_dropped(tmp_path):
    """A short upload judged at its end in batches (max_hours a fraction of the period); inside the history with health reads on to
    the check at the next midnight, which judges the period's bins; a reaching rebuild drops the device's old health history and
    writes it again, and leaves the other signal's."""
    from src.atspm import recalculate
    from tests.test_detector_health_bins import END as H_END, MIDNIGHT, RAW as H_RAW, REAL_DETECTORS, START as H_START, _params, _run
    from tests.test_conn_mode import _health_events_app
    health = {'name': 'detector_health', 'params': {'detectors': 'health_detectors', 'findings': True, 'workers': 1}}
    aggs = lambda: [{'name': 'has_data', 'params': {}}, {**health, 'params': dict(health['params'])}]
    window = _run(H_RAW, _params(findings=True, workers=1))
    app = _health_events_app(H_RAW, REAL_DETECTORS)
    devices = sorted(H_RAW.DeviceId.unique().tolist())
    hours = (H_END - H_START) / pd.Timedelta(hours=1)
    assert len(devices) > 1
    recalculate(app, devices, H_START, H_END, aggregations=aggs(), bin_size=15, verbose=0, max_hours=max(0.25, (hours / len(devices)) // 0.25 * 0.25))
    got = app_tables(app)
    _same(got['detector_health'], window['detector_health'][window['detector_health'].TimeStamp >= H_START], 'detector_health')
    _same(got['detector_health_findings'], window['detector_health_findings'], 'detector_health_findings')

    raw = _two_signals()
    until = MIDNIGHT + pd.Timedelta(hours=1)
    on_time = _on_time(tmp_path, raw, until)
    reference = app_tables(on_time)
    a, b = MIDNIGHT - pd.Timedelta(hours=3), MIDNIGHT - pd.Timedelta(hours=1)
    on_time.execute("DELETE FROM atspm.detector_health WHERE TimeStamp >= ? AND TimeStamp < ?", [a, b])
    recalculate(on_time, [1, 2], a, b, aggregations=[{**x, 'params': dict(x['params'])} for x in HEALTH_AGGS], bin_size=15, verbose=0)
    got = app_tables(on_time)
    # inside the history: the bins of [a, b), which the check at the next midnight judges, read on to it; that check's findings stay
    for name in ('detector_health', 'detector_health_findings'):
        _same(got[name], reference[name], name)
    history = got['health_rows']
    recalculate(on_time, [1], MIDNIGHT, until, aggregations=[{**x, 'params': dict(x['params'])} for x in HEALTH_AGGS], bin_size=15, verbose=0)
    after = app_tables(on_time)
    assert len(after['health_rows'][after['health_rows'].DeviceId == 1]) > 0
    _same(after['health_rows'][after['health_rows'].DeviceId == 2], history[history.DeviceId == 2], 'health_rows of the other signal')
