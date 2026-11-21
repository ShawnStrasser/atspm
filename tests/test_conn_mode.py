"""conn= mode: the package runs on an app's own DuckDB connection, reads the raw events and detector config from its tables,
and writes outputs and state to tables in one schema there, in one transaction per run. Here it must equal the DataFrame mode
row for row, keep device subsets apart, leave the app's connection as it found it and write nothing when a run fails."""
from collections import defaultdict

import duckdb
import pandas as pd
import pytest

from src.atspm import SignalDataProcessor

RAW = duckdb.query("select * from 'tests/hires_test_data.parquet'").df()
CONFIG = duckdb.query("select * from 'tests/configs_test_data.parquet'").df()
START, END = pd.Timestamp('2024-05-13 15:00:00'), pd.Timestamp('2024-05-13 18:00:00')
DEVICES = sorted(RAW['DeviceId'].unique().tolist())

# ODOT's list, but for detector_health (tested on its own below)
AGGREGATIONS = [
    {'name': 'has_data', 'params': {}},
    {'name': 'actuations', 'params': {'fill_in_missing': True, 'known_detectors_max_days_old': 2}},
    {'name': 'arrival_on_green', 'params': {'latency_offset_seconds': 0}},
    {'name': 'platoon_ratio', 'params': {}},
    {'name': 'approach_delay', 'params': {'latency_offset_seconds': 0}},
    {'name': 'arrival_pattern', 'params': {'offset_slice_seconds': 5}},
    {'name': 'left_turn_gaps', 'params': {}},
    {'name': 'coordination', 'params': {}},
    {'name': 'coordination_agg', 'params': {}},
    {'name': 'split_failures', 'params': {'red_time': 5, 'red_occupancy_threshold': 0.80, 'green_occupancy_threshold': 0.70,
                                          'by_approach': True, 'by_cycle': False}},
    {'name': 'splits', 'params': {}},
    {'name': 'terminations', 'params': {}},
    {'name': 'yellow_red', 'params': {'latency_offset_seconds': 1.5, 'min_red_offset': -8}},
    {'name': 'timeline', 'params': {'min_duration': 0.2, 'cushion_time': 60}},
    {'name': 'ped', 'params': {'seconds_between_actuations': 15}},
    {'name': 'ped_delay', 'params': {}},
    {'name': 'phase_wait', 'params': {'preempt_recovery_seconds': 120, 'assumed_cycle_length': 150, 'skip_multiplier': 1.5,
                                      'tsp_skip_multiplier': 2.0}},
]
SETTINGS = {'bin_size': 15, 'remove_incomplete': True, 'controller_type': 'maxtime', 'verbose': 0}
INTERNAL = {'raw_data', 'detector_config', 'unmatched_previous', 'sf_unmatched_previous', 'sf_final'}
STATE = ('unmatched_events', 'sf_unmatched')


def windows(minutes, start=START, end=END):
    edges = list(pd.date_range(start, end, freq=f'{minutes}min'))
    return list(zip(edges[:-1], edges[1:]))


def _aggregations():
    return [{**a, 'params': dict(a['params'])} for a in AGGREGATIONS]


def _ordered(frame):
    return frame.sort_values(list(frame.columns)).reset_index(drop=True)


def _same(a, b, label=''):
    a, b = a.copy(), b.copy()
    assert set(a.columns) == set(b.columns), label
    b = b[list(a.columns)]
    pd.testing.assert_frame_equal(_ordered(a), _ordered(b), check_dtype=False, obj=label)


def dataframe_runs(cuts, raw=RAW):
    """As ODOT runs it: DataFrames in, every table read back off processor.conn, state handed to the next run as DataFrames."""
    unmatched, sf, outputs = '', '', defaultdict(list)
    for a, b in cuts:
        chunk = raw[(raw['TimeStamp'] >= a) & (raw['TimeStamp'] < b)]
        with SignalDataProcessor(raw_data=chunk, detector_config=CONFIG, aggregations=_aggregations(), **SETTINGS,
                                 unmatched_event_settings={'df_or_path': unmatched, 'split_fail_df_or_path': sf, 'max_days_old': 14}) as p:
            p.load()
            p.aggregate()
            names = [r[0] for r in p.conn.sql("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()]
            tables = {n: p.conn.sql(f'SELECT * FROM "{n}"').df() for n in names if n not in INTERNAL}
        unmatched, sf = tables.pop('unmatched_events'), tables.pop('sf_unmatched')
        for name, frame in tables.items():
            outputs[name].append(frame)
    out = {name: pd.concat(frames, ignore_index=True) for name, frames in outputs.items()}
    out['unmatched_events'], out['sf_unmatched'] = unmatched, sf
    return out


def app_database(path=None, decoys=True):
    """An app's database: its events and config under its own names, and tables of its own that share the package's names."""
    app = duckdb.connect(str(path) if path else ':memory:')
    app.register('raw_frame', RAW.assign(Source='feed'))
    app.register('config_frame', CONFIG)
    app.execute("CREATE TABLE events AS SELECT * FROM raw_frame ORDER BY TimeStamp")
    app.execute("CREATE TABLE signal_detectors AS SELECT * FROM config_frame")
    app.unregister('raw_frame')
    app.unregister('config_frame')
    if decoys:
        for name in ('timeline', 'unmatched_events', 'has_data', 'raw_store', 'health_store', 'sf_final'):
            app.execute(f"CREATE TABLE {name} (app_column INTEGER); INSERT INTO {name} VALUES (42)")
    return app


def conn_runs(app, cuts, schema='atspm', **kwargs):
    for a, b in cuts:
        SignalDataProcessor(conn=app, start=a, end=b, aggregations=_aggregations(), schema=schema, **SETTINGS, **kwargs).run()


def app_tables(app, schema='atspm'):
    names = [r[0] for r in app.execute("SELECT table_name FROM duckdb_tables() WHERE schema_name = ? AND database_name = current_database()",
                                       [schema]).fetchall()]
    return {n: app.execute(f'SELECT * FROM "{schema}"."{n}"').df() for n in names}


@pytest.fixture(scope='module')
def reference():
    return dataframe_runs(windows(15))


@pytest.fixture(scope='module')
def conn_result():
    app = app_database()
    before = _snapshot(app)
    conn_runs(app, windows(15))
    return app, before


def _snapshot(app):
    return {
        'database': app.execute("SELECT current_database()").fetchall(),
        'databases': app.execute("SELECT database_name FROM duckdb_databases() ORDER BY 1").fetchall(),
        'main': {n: app.execute(f'SELECT * FROM main."{n}"').fetchall()
                 for (n,) in app.execute("SELECT table_name FROM duckdb_tables() WHERE schema_name = 'main' AND database_name = current_database()").fetchall()},
        'settings': app.execute("SELECT name, value FROM duckdb_settings() WHERE name IN ('memory_limit', 'threads', 'temp_directory', 'search_path')").fetchall(),
    }


# ---- equals the DataFrame mode

def test_fifteen_minute_runs_equal_the_dataframe_mode_on_every_output_and_the_state(reference, conn_result):
    app, _ = conn_result
    got = app_tables(app)
    assert (got.pop('device_positions')['Position'] == END).all()
    assert set(got) == set(reference), (sorted(got), sorted(reference))
    for name, frame in reference.items():
        assert len(frame) > 0 or name in ('splits', 'terminations', 'sf_unmatched'), name
        _same(got[name], frame, name)


def test_one_run_equals_the_dataframe_mode():
    app = app_database()
    conn_runs(app, [(START, END)])
    got, reference = app_tables(app), dataframe_runs([(START, END)])
    assert (got.pop('device_positions')['Position'] == END).all()
    assert set(got) == set(reference)
    for name, frame in reference.items():
        _same(got[name], frame, name)


def test_outputs_carry_the_dataframe_modes_column_types(reference, conn_result):
    app, _ = conn_result
    for name in ('arrival_on_green', 'approach_delay', 'unmatched_events', 'timeline'):
        types = dict(app.execute(f"SELECT column_name, data_type FROM duckdb_columns() WHERE schema_name = 'atspm' AND table_name = ?", [name]).fetchall())
        with SignalDataProcessor(raw_data=RAW.head(1000), detector_config=CONFIG, aggregations=_aggregations(), **SETTINGS,
                                 unmatched_event_settings={'df_or_path': '', 'max_days_old': 14}) as p:
            p.load()
            p.aggregate()
            expected = {c: t for c, t, *_ in p.conn.execute(f'DESCRIBE "{name}"').fetchall()}
        assert types == expected, name


# ---- the app's connection is left as it was

def test_the_apps_connection_tables_and_settings_are_untouched(conn_result):
    app, before = conn_result
    after = _snapshot(app)
    assert after == before
    assert app.execute("SELECT count(*) FROM duckdb_tables() WHERE temporary").fetchall()[0][0] == 0
    assert app.execute("SELECT count(*) FROM events").fetchall()[0][0] == len(RAW)


def test_only_the_schema_gets_new_tables(conn_result):
    app, before = conn_result
    schemas = {r[0] for r in app.execute("SELECT DISTINCT schema_name FROM duckdb_tables() WHERE database_name = current_database()").fetchall()}
    assert schemas == {'main', 'atspm'}
    assert set(before['main']) == {r[0] for r in app.execute(
        "SELECT table_name FROM duckdb_tables() WHERE schema_name = 'main' AND database_name = current_database()").fetchall()}


def test_a_file_database_stays_usable_and_open(tmp_path):
    app = app_database(tmp_path / 'app.duckdb')
    conn_runs(app, windows(60)[:1])
    app.execute("CHECKPOINT")
    app.execute("INSERT INTO main.timeline VALUES (7)")
    assert app.execute("SELECT count(*) FROM atspm.arrival_on_green").fetchall()[0][0] > 0
    app.close()
    again = duckdb.connect(str(tmp_path / 'app.duckdb'))
    assert again.execute("SELECT count(*) FROM atspm.unmatched_events").fetchall()[0][0] > 0


# ---- state: found, saved, and kept apart by device

def test_the_first_run_finds_no_state_and_the_next_finds_it():
    app = app_database()
    conn_runs(app, windows(15)[:1])
    first = app.execute("SELECT count(*) FROM atspm.unmatched_events").fetchall()[0][0]
    assert first > 0
    conn_runs(app, windows(15)[1:2])
    assert app.execute("SELECT count(*) FROM atspm.arrival_on_green").fetchall()[0][0] > 0


def test_a_window_already_run_reads_nothing_and_writes_nothing():
    # each device goes on from its own position, so a window it has passed has nothing new for it
    app = app_database()
    conn_runs(app, windows(15)[:2])
    before = app_tables(app)
    conn_runs(app, windows(15)[1:2])
    for name, frame in app_tables(app).items():
        _same(frame, before[name], name)


def test_device_subsets_run_apart_equal_all_devices_at_once():
    app = app_database()
    cuts = windows(30)
    conn_runs(app, cuts, schema='together')
    groups = [DEVICES[:1], DEVICES[1:]]
    for a, b in cuts:
        for group in groups:
            SignalDataProcessor(conn=app, start=a, end=b, devices=group, aggregations=_aggregations(), schema='apart', **SETTINGS).run()
    together, apart = app_tables(app, 'together'), app_tables(app, 'apart')
    assert set(together) == set(apart)
    for name, frame in together.items():
        _same(apart[name], frame, name)


def test_a_device_subset_leaves_the_other_devices_state_alone():
    app = app_database()
    conn_runs(app, windows(30)[:1])
    others = app.execute("SELECT * FROM atspm.unmatched_events WHERE DeviceId <> ? ORDER BY ALL", [DEVICES[0]]).fetchall()
    assert others
    a, b = windows(30)[1]
    SignalDataProcessor(conn=app, start=a, end=b, devices=DEVICES[:1], aggregations=_aggregations(), **SETTINGS).run()
    assert app.execute("SELECT * FROM atspm.unmatched_events WHERE DeviceId <> ? ORDER BY ALL", [DEVICES[0]]).fetchall() == others
    assert app.execute("SELECT DISTINCT DeviceId FROM atspm.arrival_on_green WHERE TimeStamp >= ?", [a]).fetchall() == [(DEVICES[0],)]


# ---- a failed run writes nothing, and its retry equals a clean run

def test_a_failure_while_saving_writes_nothing_and_the_retry_writes_no_duplicates(monkeypatch):
    app = app_database()
    cuts = windows(15)[:3]
    conn_runs(app, cuts[:1])
    before = app_tables(app)
    calls = {'n': 0}
    original = SignalDataProcessor._write_state

    def fail_on_state(self, *args, **kwargs):
        calls['n'] += 1
        raise RuntimeError('disk full')
    monkeypatch.setattr(SignalDataProcessor, '_write_state', fail_on_state)
    with pytest.raises(RuntimeError, match='disk full'):
        conn_runs(app, cuts[1:2])
    assert calls['n'] == 1
    after = app_tables(app)
    assert set(after) == set(before)
    for name, frame in after.items():
        _same(frame, before[name], name)
    assert app.execute("SELECT count(*) FROM duckdb_databases()").fetchall() == [(len(_snapshot(app)['databases']),)]
    monkeypatch.setattr(SignalDataProcessor, '_write_state', original)
    conn_runs(app, cuts[1:])
    clean = app_database()
    conn_runs(clean, cuts)
    for name, frame in app_tables(clean).items():
        _same(app_tables(app)[name], frame, name)


def test_a_failure_while_aggregating_leaves_nothing_attached(monkeypatch):
    app = app_database()
    databases = _snapshot(app)['databases']
    monkeypatch.setattr(SignalDataProcessor, 'aggregate', lambda self: (_ for _ in ()).throw(RuntimeError('boom')))
    with pytest.raises(RuntimeError, match='boom'):
        conn_runs(app, windows(15)[:1])
    assert _snapshot(app)['databases'] == databases
    assert app.execute("SELECT count(*) FROM duckdb_tables() WHERE schema_name = 'atspm'").fetchall()[0][0] == 0


# ---- finding the tables

def test_named_tables_and_sql_work_as_well_as_found_ones():
    found, named = app_database(), app_database()
    conn_runs(found, windows(60)[:1])
    a, b = windows(60)[0]
    SignalDataProcessor(conn=named, start=a, end=b, raw_data='events', detector_config='main.signal_detectors',
                        aggregations=_aggregations(), **SETTINGS).run()
    for name, frame in app_tables(found).items():
        _same(app_tables(named)[name], frame, name)


def test_a_table_named_raw_data_is_taken_first():
    app = app_database(decoys=False)
    app.execute("CREATE TABLE raw_data AS SELECT * FROM events WHERE DeviceId = ?", [DEVICES[0]])
    conn_runs(app, windows(60)[:1])
    assert app.execute("SELECT DISTINCT DeviceId FROM atspm.actuations").fetchall() == [(DEVICES[0],)]


def test_several_candidates_raise_with_their_names():
    app = app_database()
    app.execute("CREATE TABLE events_copy AS SELECT * FROM events")
    with pytest.raises(ValueError, match='events_copy'):
        conn_runs(app, windows(60)[:1])


def test_no_events_table_raises():
    app = duckdb.connect()
    app.execute("CREATE TABLE something (a INTEGER)")
    with pytest.raises(ValueError, match='raw events'):
        conn_runs(app, windows(60)[:1])


def test_the_window_and_devices_filter_the_events():
    app = app_database()
    a, b = windows(15)[2]
    with SignalDataProcessor(conn=app, start=a, end=b, devices=DEVICES[1:], aggregations=[], bin_size=15, verbose=0) as p:
        p.load()
        lo, hi, devices = p.conn.execute("SELECT min(TimeStamp), max(TimeStamp), list(DISTINCT DeviceId ORDER BY DeviceId) FROM raw_data").fetchall()[0]
    assert a <= lo and hi < b and devices == DEVICES[1:]


def test_an_empty_window_writes_its_state_and_no_error():
    app = app_database()
    conn_runs(app, windows(15)[:1])
    late = END + pd.Timedelta(hours=1)
    SignalDataProcessor(conn=app, start=late, end=late + pd.Timedelta(minutes=15), aggregations=_aggregations(), **SETTINGS).run()
    assert app.execute("SELECT count(*) FROM atspm.unmatched_events").fetchall()[0][0] > 0


def test_a_setting_that_raises_after_the_attach_leaves_nothing_attached():
    app = app_database()
    databases = _snapshot(app)['databases']
    with pytest.raises(ValueError, match='unknown parameters'):
        SignalDataProcessor(conn=app, start=START, end=END, verbose=0, aggregations=[{'name': 'detector_health', 'params': {'nope': 1}}])
    with pytest.raises(AssertionError, match='has_data'):
        SignalDataProcessor(conn=app, start=START, end=END, verbose=0, remove_incomplete=True, aggregations=[])
    with pytest.raises(ValueError, match='raw events'):
        SignalDataProcessor(conn=duckdb.connect(), start=START, end=END, verbose=0, aggregations=[])
    assert _snapshot(app)['databases'] == databases


# ---- settings that do not fit conn mode

@pytest.mark.parametrize('settings, message', [
    ({}, 'needs end'),
    ({'start': START}, 'needs end'),
    ({'end': END, 'max_hours': 0}, 'max_hours'),
    ({'end': END, 'max_hours': 0.1}, 'max_hours'),
    ({'start': START, 'end': START}, 'after start'),
    ({'start': START + pd.Timedelta(minutes=7), 'end': END}, 'bin'),
    ({'start': START, 'end': END, 'output_dir': 'x'}, 'output_dir'),
    ({'start': START, 'end': END, 'to_sql': True}, 'to_sql'),
    ({'start': START, 'end': END, 'unmatched_event_settings': {'df_or_path': ''}}, 'df_or_path'),
    ({'start': START, 'end': END, 'schema': 'main'}, 'schema'),
])
def test_settings_that_do_not_fit_raise(settings, message):
    with pytest.raises(ValueError, match=message):
        SignalDataProcessor(conn=duckdb.connect(), aggregations=_aggregations(), bin_size=15, verbose=0, **settings)


@pytest.mark.parametrize('settings', [{'start': START}, {'devices': [1]}, {'schema': 'x'}])
def test_conn_settings_without_conn_raise(settings):
    with pytest.raises(ValueError, match='conn'):
        SignalDataProcessor(raw_data=RAW, aggregations=[], verbose=0, **settings)


def test_max_days_old_can_be_set():
    app = app_database()
    a, b = windows(15)[0]
    SignalDataProcessor(conn=app, start=a, end=b, aggregations=_aggregations(), unmatched_event_settings={'max_days_old': 3}, **SETTINGS).run()
    assert app.execute("SELECT count(*) FROM atspm.unmatched_events").fetchall()[0][0] > 0


# ---- detector_health: its state and its rows kept in the app's tables

def test_detector_health_across_midnight_with_workers_equals_the_dataframe_mode(tmp_path):
    from tests.test_detector_health_bins import DETECTORS as STUCK, MIDNIGHT, T0, _all_rows, _runs, _stuck_raw
    raw = _stuck_raw(3)
    raw = raw[raw['TimeStamp'] < MIDNIGHT + pd.Timedelta(minutes=45)]
    cuts = [MIDNIGHT - pd.Timedelta(minutes=15), MIDNIGHT, MIDNIGHT + pd.Timedelta(minutes=15)]
    reference = _runs(raw, cuts, STUCK, tmp_path, 'r', findings=True, workers=2)
    app = duckdb.connect(str(tmp_path / 'app.duckdb'))
    app.register('raw_frame', raw)
    app.register('detectors_frame', STUCK)
    app.execute("CREATE TABLE events AS SELECT * FROM raw_frame; CREATE TABLE health_detectors AS SELECT * FROM detectors_frame")
    edges = [T0] + cuts + [MIDNIGHT + pd.Timedelta(minutes=45)]
    for a, b in zip(edges[:-1], edges[1:]):
        SignalDataProcessor(conn=app, start=a, end=b, bin_size=15, verbose=0, aggregations=[
            {'name': 'detector_health', 'params': {'detectors': 'health_detectors', 'findings': True, 'workers': 2}}]).run()
    got = app_tables(app)
    assert {'detector_health', 'detector_health_findings', 'health_state', 'health_rows'} <= set(got)
    assert len(got['detector_health']) > 0
    _same(got['detector_health'], _all_rows(reference), 'detector_health')
    findings = pd.concat([t['detector_health_findings'] for t in reference if 'detector_health_findings' in t], ignore_index=True)
    _same(got['detector_health_findings'], findings, 'detector_health_findings')
    # the rows kept are those of the runs the state lists, which the next whole-day check needs
    listed = set(app.execute("SELECT Value::BIGINT FROM atspm.health_state WHERE EventId = 9605").fetchall())
    assert set(app.execute("SELECT DISTINCT Run FROM atspm.health_rows").fetchall()) <= listed


def _health_runs(app, cuts, schema, devices=None, **params):
    for a, b in cuts:
        SignalDataProcessor(conn=app, start=a, end=b, bin_size=15, verbose=0, devices=devices, schema=schema, aggregations=[
            {'name': 'detector_health', 'params': {'detectors': 'health_detectors', 'findings': True, 'workers': 1, 'horizon_days': 1, **params}}]).run()


def _health_app(tmp_path, raw):
    from tests.test_detector_health_bins import DETECTORS as STUCK
    app = duckdb.connect(str(tmp_path / 'app.duckdb'))
    app.register('raw_frame', raw)
    app.register('detectors_frame', pd.concat([STUCK, STUCK.assign(DeviceId=2)], ignore_index=True))
    app.execute("CREATE TABLE events AS SELECT * FROM raw_frame; CREATE TABLE health_detectors AS SELECT * FROM detectors_frame")
    app.unregister('raw_frame')
    app.unregister('detectors_frame')
    return app


def test_detector_health_device_subsets_with_their_own_cuts_equal_all_devices_at_once(tmp_path):
    from tests.test_detector_health_bins import MIDNIGHT, T0, _stuck_raw
    one = _stuck_raw(2)
    raw = pd.concat([one, one.assign(DeviceId=2, TimeStamp=one['TimeStamp'] + pd.Timedelta(seconds=7))], ignore_index=True)
    raw = raw[raw['TimeStamp'] < MIDNIGHT + pd.Timedelta(hours=1)]
    app = _health_app(tmp_path, raw)
    _health_runs(app, [(T0, MIDNIGHT - pd.Timedelta(minutes=30))] + windows(15, MIDNIGHT - pd.Timedelta(minutes=30), MIDNIGHT + pd.Timedelta(hours=1)), 'together')
    _health_runs(app, [(T0, MIDNIGHT - pd.Timedelta(minutes=30))] + windows(15, MIDNIGHT - pd.Timedelta(minutes=30), MIDNIGHT + pd.Timedelta(hours=1)), 'apart', devices=[1])
    _health_runs(app, [(T0, MIDNIGHT - pd.Timedelta(hours=2))] + windows(60, MIDNIGHT - pd.Timedelta(hours=2), MIDNIGHT + pd.Timedelta(hours=1)), 'apart', devices=[2])
    together, apart = app_tables(app, 'together'), app_tables(app, 'apart')
    assert {'detector_health', 'detector_health_findings', 'health_state', 'health_rows', 'health_ped_history'} <= set(together)
    assert len(together['detector_health']) > 0 and set(together['detector_health']['DeviceId']) == {1, 2}
    for name in ('detector_health', 'detector_health_findings', 'health_ped_history'):
        _same(apart[name], together[name], name)
    state = lambda t: t[t['EventId'] != 9605].drop(columns=[]).sort_values(list(t.columns)).reset_index(drop=True)
    pd.testing.assert_frame_equal(state(apart['health_state']), state(together['health_state']), check_dtype=False)
    assert apart['health_state']['DeviceId'].notna().all()


def test_a_health_state_from_before_2_2_is_converted_to_one_per_signal_even_for_a_subset(tmp_path):
    from tests.test_detector_health_bins import T0, _stuck_raw
    app = _health_app(tmp_path, _stuck_raw(1))
    app.execute("""CREATE SCHEMA atspm; CREATE TABLE atspm.health_state (TimeStamp TIMESTAMP, DeviceId BIGINT, EventId INTEGER, Parameter INTEGER, Value DOUBLE);
                   INSERT INTO atspm.health_state VALUES ('2026-09-28 06:00', NULL, 9602, 0, NULL), ('2026-09-28 00:00', NULL, 9603, 0, NULL),
                       ('2026-09-28 00:00', NULL, 9604, 0, NULL), ('2026-09-28 06:00', 1, 9402, 0, NULL), ('2026-09-28 06:00', 2, 9402, 0, NULL)""")
    from src.atspm import positions
    _health_runs(app, [(T0 + pd.Timedelta(hours=6), T0 + pd.Timedelta(hours=7))], 'atspm', devices=[1])
    assert app.execute("SELECT count(*) FROM atspm.health_state WHERE DeviceId IS NULL").fetchall() == [(0,)]
    # signal 2 keeps the shared markers it had; signal 1 went on from them
    pos = positions(app).set_index('DeviceId')['Health_Position']
    assert pos[2] == pd.Timestamp('2026-09-28 06:00') and pos[1] > pd.Timestamp('2026-09-28 06:00')


# ---- as docs/APP_INTEGRATION.md tells apps to use it

def test_state_moved_from_files_carries_on_as_if_never_moved(tmp_path, reference):
    cuts = windows(15)
    first = dataframe_runs(cuts[:4])
    first['unmatched_events'].to_parquet(tmp_path / 'unmatched_events.parquet')
    first['sf_unmatched'].to_parquet(tmp_path / 'sf_unmatched.parquet')
    app = app_database()
    app.execute(f"""CREATE SCHEMA atspm;
        CREATE TABLE atspm.unmatched_events AS SELECT * FROM '{(tmp_path / 'unmatched_events.parquet').as_posix()}';
        CREATE TABLE atspm.sf_unmatched AS SELECT * FROM '{(tmp_path / 'sf_unmatched.parquet').as_posix()}'""")
    conn_runs(app, cuts[4:])
    got = app_tables(app)
    for name in ('arrival_on_green', 'approach_delay', 'timeline', 'split_failures', 'ped'):
        _same(pd.concat([first[name], got[name]], ignore_index=True), reference[name], name)
    _same(got['unmatched_events'], reference['unmatched_events'], 'unmatched_events')


def test_the_queue_model_runs_the_same_with_conn():
    aggregations = [{'name': 'arrival_on_green', 'params': {'queue_model': True}}, {'name': 'platoon_ratio', 'params': {}},
                    {'name': 'approach_delay', 'params': {'queue_model': True}}]
    unmatched, outputs = '', defaultdict(list)
    for a, b in windows(15):
        chunk = RAW[(RAW['TimeStamp'] >= a) & (RAW['TimeStamp'] < b)]
        with SignalDataProcessor(raw_data=chunk, detector_config=CONFIG, bin_size=15, verbose=0, aggregations=aggregations,
                                 unmatched_event_settings={'df_or_path': unmatched, 'max_days_old': 14}) as p:
            p.load()
            p.aggregate()
            for name in ('arrival_on_green', 'platoon_ratio', 'approach_delay'):
                outputs[name].append(p.conn.sql(f'SELECT * FROM {name}').df())
            unmatched = p.conn.sql('SELECT * FROM unmatched_events').df()
    app = app_database()
    for a, b in windows(15):
        SignalDataProcessor(conn=app, start=a, end=b, bin_size=15, verbose=0, aggregations=aggregations).run()
    got = app_tables(app)
    assert 'Queue_Delay_Seconds' in got['approach_delay']
    for name, frames in outputs.items():
        _same(got[name], pd.concat(frames, ignore_index=True), name)


# ---- fixes found running conn mode on an app's database

def test_a_table_the_first_run_creates_large_reads_back_on_the_same_connection(tmp_path):
    """DuckDB 2.0.0 read a table created and filled with a row group or more in one transaction as empty on that connection until a
    CHECKPOINT: the run makes its tables before its transaction."""
    app = duckdb.connect(str(tmp_path / 'app.duckdb'))
    app.register('raw_frame', RAW)
    app.execute("CREATE TABLE events AS SELECT * FROM raw_frame")
    app.unregister('raw_frame')
    p = SignalDataProcessor(conn=app, start=START, end=END, raw_data='events', verbose=0, aggregations=[])
    p.conn.execute("CREATE TABLE big AS SELECT i AS x, 42::BIGINT AS Run FROM range(130000) r(i)")
    p.save()
    p.close()
    assert app.execute("SELECT Run, count(*) FROM atspm.big GROUP BY 1").fetchall() == [(42, 130000)]
    assert app.execute("SELECT count(*) FROM atspm.big WHERE Run IN (SELECT Run FROM atspm.big)").fetchall() == [(130000,)]


def test_no_detector_config_raises_clearly_for_the_measures_that_need_one():
    app = app_database(decoys=False)
    app.execute("DROP TABLE signal_detectors")
    databases = _snapshot(app)['databases']
    with pytest.raises(ValueError, match='need a detector config'):
        SignalDataProcessor(conn=app, start=START, end=END, raw_data='events', aggregations=_aggregations(), **SETTINGS)
    assert _snapshot(app)['databases'] == databases
    with pytest.raises(ValueError, match='need a detector config'):
        SignalDataProcessor(raw_data=RAW, aggregations=_aggregations(), **SETTINGS)
    SignalDataProcessor(conn=app, start=START, end=END, raw_data='events', aggregations=[{'name': 'has_data', 'params': {}}], **SETTINGS).run()


def test_remove_incomplete_does_not_apply_to_detector_health():
    from tests.test_detector_health_bins import DETECTORS as STUCK
    with SignalDataProcessor(raw_data=RAW.head(10), bin_size=15, verbose=0, remove_incomplete=True,
                             aggregations=[{'name': 'detector_health', 'params': {'detectors': STUCK}}]) as p:
        assert p.remove_incomplete is False


# ---- output_schema: outputs into the app's own tables; keep=False

def test_outputs_go_to_the_output_schema_and_fit_the_apps_existing_tables(reference):
    app = app_database(decoys=False)
    # the app's own table: other types, its own column with a default, no Total column of atspm's width
    app.execute("CREATE TABLE main.actuations (TimeStamp TIMESTAMP NOT NULL, DeviceId VARCHAR NOT NULL, Detector INTEGER, Total DOUBLE, "
                "Source VARCHAR DEFAULT 'atspm')")
    before = _snapshot(app)['databases']
    conn_runs(app, windows(15), output_schema='main')
    got = app.execute("SELECT TimeStamp, DeviceId::BIGINT AS DeviceId, Detector, Total FROM main.actuations").df()
    _same(got, reference['actuations'], 'actuations')
    assert app.execute("SELECT DISTINCT Source FROM main.actuations").fetchall() == [('atspm',)]
    assert [r[1] for r in app.execute("DESCRIBE main.actuations").fetchall()] == ['TIMESTAMP', 'VARCHAR', 'INTEGER', 'DOUBLE', 'VARCHAR']
    state = set(app_tables(app))
    assert set(STATE) <= state and 'actuations' not in state and 'timeline' not in state
    _same(app.execute("SELECT * FROM main.timeline").df(), reference['timeline'], 'timeline')
    _same(app_tables(app)['unmatched_events'], reference['unmatched_events'], 'unmatched_events')
    assert _snapshot(app)['databases'] == before


def test_nan_and_null_in_a_not_null_column_are_left_out_and_counted():
    app = app_database(decoys=False)
    app.execute("CREATE TABLE main.out_t (k INTEGER NOT NULL, v FLOAT NOT NULL, note VARCHAR DEFAULT 'app')")
    p = SignalDataProcessor(conn=app, start=START, end=END, raw_data='events', verbose=0, aggregations=[], output_schema='main')
    p.conn.execute("CREATE TABLE out_t AS SELECT * FROM (VALUES (1, 1.5::DOUBLE, 7), (2, 'NaN'::DOUBLE, 8), (3, NULL, 9)) t(k, v, z)")
    p.save()
    p.close()
    assert app.execute("SELECT * FROM main.out_t").fetchall() == [(1, 1.5, 'app')]
    assert p.dropped_rows == {'out_t': 2}


def test_nan_in_a_nullable_column_goes_in_as_null():
    app = app_database(decoys=False)
    p = SignalDataProcessor(conn=app, start=START, end=END, raw_data='events', verbose=0, aggregations=[], output_schema='main')
    p.conn.execute("CREATE TABLE out_n AS SELECT * FROM (VALUES (1, 'NaN'::DOUBLE)) t(k, v)")
    p.save()
    p.close()
    assert app.execute("SELECT k, v IS NULL FROM main.out_n").fetchall() == [(1, True)]


def test_an_apps_table_needing_a_column_atspm_lacks_raises_and_writes_nothing():
    app = app_database(decoys=False)
    app.execute("CREATE TABLE main.actuations (TimeStamp TIMESTAMP, DeviceId BIGINT, Detector INTEGER, Total INTEGER, Lane INTEGER NOT NULL)")
    with pytest.raises(ValueError, match='Lane'):
        conn_runs(app, windows(15)[:1], output_schema='main')
    assert app.execute("SELECT count(*) FROM main.actuations").fetchall() == [(0,)]
    assert app_tables(app) == {} or all(len(f) == 0 for f in app_tables(app).values())


def test_with_an_output_schema_outputs_and_state_still_commit_together(monkeypatch):
    app = app_database(decoys=False)
    cuts = windows(15)[:2]
    conn_runs(app, cuts[:1], output_schema='main')
    main_before = {n: app.execute(f'SELECT * FROM main."{n}"').df() for n in ('actuations', 'timeline', 'has_data')}
    state_before = app_tables(app)

    def fail_on_state(self, *args, **kwargs):
        raise RuntimeError('disk full')
    monkeypatch.setattr(SignalDataProcessor, '_write_state', fail_on_state)
    with pytest.raises(RuntimeError, match='disk full'):
        conn_runs(app, cuts[1:], output_schema='main')
    for name, frame in main_before.items():
        _same(app.execute(f'SELECT * FROM main."{name}"').df(), frame, name)
    after = app_tables(app)
    assert set(after) == set(state_before)
    for name, frame in after.items():
        _same(frame, state_before[name], name)


def test_an_aggregation_kept_only_as_an_input_is_not_written(reference):
    app = app_database(decoys=False)
    aggregations = [{**a, 'keep': False} if a['name'] == 'arrival_on_green' else a for a in _aggregations()]
    for a, b in windows(15):
        SignalDataProcessor(conn=app, start=a, end=b, aggregations=aggregations, output_schema='main', **SETTINGS).run()
    names = {r[0] for r in app.execute("SELECT table_name FROM duckdb_tables() WHERE database_name = current_database()").fetchall()}
    assert 'arrival_on_green' not in names and 'platoon_ratio' in names
    _same(app.execute("SELECT * FROM main.platoon_ratio").df(), reference['platoon_ratio'], 'platoon_ratio')
    _same(app_tables(app)['unmatched_events'], reference['unmatched_events'], 'unmatched_events')
    # without conn the table is gone before save()
    with SignalDataProcessor(raw_data=RAW, detector_config=CONFIG, aggregations=aggregations, **SETTINGS) as p:
        p.load()
        p.aggregate()
        assert not p._table_exists('arrival_on_green') and p._table_exists('platoon_ratio')


@pytest.mark.parametrize('aggregation, message', [
    ({'name': 'actuations', 'params': {}, 'keep': False}, 'leave it out'),
    ({'name': 'actuations', 'params': {}, 'keep': 'no'}, 'True or False'),
    ({'name': 'actuations', 'params': {}, 'write': False}, 'unknown keys'),
])
def test_keep_false_needs_an_aggregation_that_reads_it(aggregation, message):
    with pytest.raises(ValueError, match=message):
        SignalDataProcessor(raw_data=RAW, aggregations=[aggregation], verbose=0)


def test_output_schema_needs_a_plain_name():
    with pytest.raises(ValueError, match='output_schema'):
        SignalDataProcessor(conn=duckdb.connect(), start=START, end=END, aggregations=[], verbose=0, output_schema='temp')
    with pytest.raises(ValueError, match='conn'):
        SignalDataProcessor(raw_data=RAW, aggregations=[], verbose=0, output_schema='main')


# ---- each device goes on from its own position

def _arrived_app(rows):
    app = app_database(decoys=False)
    app.execute("DELETE FROM events")
    _insert(app, rows)
    return app


def _insert(app, rows):
    app.register('arrived', rows)
    app.execute("INSERT INTO events SELECT *, 'feed' AS Source FROM arrived")
    app.unregister('arrived')


def test_a_device_reporting_late_goes_on_from_its_own_position_and_ends_equal_to_on_time(reference):
    late = DEVICES[1]
    lag = pd.Timedelta(minutes=50)
    sent = lambda d, b: b - lag if d == late else b
    edges = list(pd.date_range(START, END, freq='15min'))
    app = _arrived_app(RAW.iloc[0:0])
    have = pd.Series(START, index=DEVICES)
    for i, b in enumerate(edges[1:]):
        rows = pd.concat([RAW[(RAW.DeviceId == d) & (RAW.TimeStamp >= have[d]) & (RAW.TimeStamp < sent(d, b))] for d in DEVICES])
        _insert(app, rows)
        have = pd.Series({d: max(have[d], sent(d, b)) for d in DEVICES})
        SignalDataProcessor(conn=app, end=b, aggregations=_aggregations(), **SETTINGS, **({'start': START} if i == 0 else {})).run()
        from src.atspm import positions
        pos = positions(app).set_index('DeviceId')['Position']
        assert pos[DEVICES[0]] == b
        if late in pos:      # the late device is where its own events reached
            assert pos[late] <= (b - lag).floor('15min')
    # the rest of the late device's events arrive: it catches up, 15 minutes a part, so its cuts are those of the reference
    _insert(app, RAW[(RAW.DeviceId == late) & (RAW.TimeStamp >= have[late])])
    SignalDataProcessor(conn=app, end=END, aggregations=_aggregations(), max_hours=0.25, **SETTINGS).run()
    got = app_tables(app)
    for name, frame in reference.items():
        _same(got[name], frame, name)


def test_max_hours_parts_equal_runs_cut_there():
    one, parts = app_database(decoys=False), app_database(decoys=False)
    conn_runs(one, windows(45))
    SignalDataProcessor(conn=parts, start=START, end=END, aggregations=_aggregations(), max_hours=0.75, **SETTINGS).run()
    a, b = app_tables(one), app_tables(parts)
    assert set(a) == set(b)
    for name, frame in a.items():
        _same(b[name], frame, name)


def _strict_timeline(app, one_run):
    """main.timeline of the app's own with EventValue NOT NULL: the rows with none are left out and counted."""
    app.register('timeline_frame', one_run['timeline'].iloc[0:0])
    app.execute("CREATE TABLE main.timeline AS SELECT * FROM timeline_frame; ALTER TABLE main.timeline ALTER COLUMN EventValue SET NOT NULL")
    app.unregister('timeline_frame')


def test_max_parts_stops_between_parts_and_run_again_goes_on(one_run):
    from src.atspm import positions
    app = app_database(decoys=False)
    _strict_timeline(app, one_run)
    p = SignalDataProcessor(conn=app, start=START, end=END, aggregations=_aggregations(), max_hours=1, output_schema='main', **SETTINGS)
    assert p.run(max_parts=1) is True and p.more
    assert (positions(app)['Position'] == START + pd.Timedelta(hours=1)).all()
    first = dict(p.dropped_rows)
    assert p.run() is False and not p.more
    # every part's rows left out are counted, by the run that left them out
    nulls = one_run['timeline']['EventValue'].isna()
    assert first['timeline'] + p.dropped_rows['timeline'] == nulls.sum()
    assert len(app.execute("SELECT * FROM main.timeline").df()) == (~nulls).sum()
    whole = app_database(decoys=False)
    _strict_timeline(whole, one_run)
    q = SignalDataProcessor(conn=whole, start=START, end=END, aggregations=_aggregations(), max_hours=1, output_schema='main', **SETTINGS)
    assert q.run() is False
    assert q.dropped_rows == {'timeline': nulls.sum()}
    for name in ('timeline', 'actuations', 'arrival_on_green', 'split_failures', 'has_data'):
        _same(app.execute(f"SELECT * FROM main.{name}").df(), whole.execute(f"SELECT * FROM main.{name}").df(), name)
    with pytest.raises(ValueError, match='max_parts'):
        SignalDataProcessor(conn=whole, end=END, raw_data='events', aggregations=_aggregations(), **SETTINGS).run(max_parts=0)


def test_forget_removes_a_devices_state_and_position_and_a_later_run_starts_it_again():
    from src.atspm import forget, positions
    app = _one_run_app()
    before = app_tables(app)
    gone = DEVICES[0]
    removed = forget(app, [gone])
    assert removed['device_positions'] == 1 and removed['unmatched_events'] > 0
    assert gone not in set(positions(app)['DeviceId'])
    after = app_tables(app)
    for name, frame in before.items():
        if name in STATE + ('device_positions',):
            _same(after[name], frame[frame.DeviceId != gone], name)
        else:
            _same(after[name], frame, name)
    assert forget(app, [gone]) == {}
    # a later run starts it again as new, at its first event, and leaves the others where they were
    app.execute("DELETE FROM atspm.timeline WHERE DeviceId = ?", [gone])
    SignalDataProcessor(conn=app, end=END, aggregations=_aggregations(), **SETTINGS).run()
    assert (positions(app).set_index('DeviceId')['Position'] == END).all()
    _same(app.execute("SELECT * FROM atspm.timeline WHERE DeviceId = ?", [gone]).df(), before['timeline'][before['timeline'].DeviceId == gone], 'timeline')


def test_a_device_with_no_state_starts_at_its_first_event_and_the_others_wait():
    app = _arrived_app(RAW[RAW.DeviceId != DEVICES[2]])
    SignalDataProcessor(conn=app, start=START, end=START + pd.Timedelta(hours=1), aggregations=_aggregations(), **SETTINGS).run()
    from src.atspm import positions
    assert set(positions(app)['DeviceId']) == set(DEVICES[:2])
    # the new device has no state: it starts at start or its first event, the others go on from theirs
    _insert(app, RAW[RAW.DeviceId == DEVICES[2]])
    SignalDataProcessor(conn=app, start=START, end=START + pd.Timedelta(hours=2), aggregations=_aggregations(), **SETTINGS).run()
    pos = positions(app).set_index('DeviceId')
    assert (pos['Position'] == START + pd.Timedelta(hours=2)).all() and len(pos) == 3
    # the new device's rows are those of a run over its two hours
    clean = app_database(decoys=False)
    SignalDataProcessor(conn=clean, start=START, end=START + pd.Timedelta(hours=2), aggregations=_aggregations(), **SETTINGS).run()
    new = DEVICES[2]
    for name in ('actuations', 'arrival_on_green', 'timeline', 'split_failures', 'has_data'):
        _same(app.execute(f"SELECT * FROM atspm.{name} WHERE DeviceId = ?", [new]).df(),
              clean.execute(f"SELECT * FROM atspm.{name} WHERE DeviceId = ?", [new]).df(), name)


# ---- move_state: state an app kept itself, moved into the schema once

def test_move_state_from_frames_files_and_the_apps_tables_carries_on_as_if_never_moved(tmp_path, reference):
    from src.atspm import move_state
    cuts = windows(15)
    first = dataframe_runs(cuts[:4])
    first['sf_unmatched'].to_parquet(tmp_path / 'sf_unmatched.parquet')
    app = app_database(decoys=False)
    app.register('ue', first['unmatched_events'])
    app.execute("CREATE TABLE AtspmStateUnmatchedEvents AS SELECT * FROM ue")
    app.unregister('ue')
    moved = move_state(app, unmatched_events='AtspmStateUnmatchedEvents', sf_unmatched=str(tmp_path / 'sf_unmatched.parquet'), verbose=0)
    assert moved == {'unmatched_events': len(first['unmatched_events']), 'sf_unmatched': len(first['sf_unmatched'])}
    with pytest.raises(ValueError, match='replace=True'):
        move_state(app, unmatched_events=first['unmatched_events'], verbose=0)
    app.execute("DROP TABLE AtspmStateUnmatchedEvents")     # the app's own state table is no longer needed
    for a, b in cuts[4:]:
        SignalDataProcessor(conn=app, end=b, aggregations=_aggregations(), **SETTINGS).run()
    got = app_tables(app)
    for name in ('arrival_on_green', 'approach_delay', 'timeline', 'split_failures', 'ped'):
        _same(pd.concat([first[name], got[name]], ignore_index=True), reference[name], name)
    _same(got['unmatched_events'], reference['unmatched_events'], 'unmatched_events')


def test_move_state_of_detector_health_from_its_files_carries_on_as_if_never_moved(tmp_path):
    from src.atspm import move_state
    from tests.test_detector_health_bins import DETECTORS as STUCK, MIDNIGHT, T0, _all_rows, _runs, _stuck_raw
    raw = _stuck_raw(2)
    raw = raw[raw['TimeStamp'] < MIDNIGHT + pd.Timedelta(hours=1)]
    cuts = [MIDNIGHT - pd.Timedelta(minutes=30), MIDNIGHT - pd.Timedelta(minutes=15), MIDNIGHT, MIDNIGHT + pd.Timedelta(minutes=15)]
    reference = _runs(raw, cuts, STUCK, tmp_path, 'all', findings=True, workers=1)
    before = raw[raw['TimeStamp'] < cuts[1]]
    first = _runs(before, cuts[:1], STUCK, tmp_path, 'first', findings=True, workers=1)
    app = duckdb.connect(str(tmp_path / 'app.duckdb'))
    app.register('raw_frame', raw)
    app.register('detectors_frame', STUCK)
    app.execute("CREATE TABLE events AS SELECT * FROM raw_frame; CREATE TABLE health_detectors AS SELECT * FROM detectors_frame")
    app.unregister('raw_frame')
    app.unregister('detectors_frame')
    move_state(app, health_state=first[-1]['health_state'], health_rows=str(tmp_path / 'first'), verbose=0)
    for b in cuts[2:] + [raw['TimeStamp'].max() + pd.Timedelta(seconds=1)]:
        SignalDataProcessor(conn=app, end=b.ceil('15min'), bin_size=15, verbose=0, aggregations=[
            {'name': 'detector_health', 'params': {'detectors': 'health_detectors', 'findings': True, 'workers': 1}}]).run()
    got = app_tables(app)
    _same(pd.concat([_all_rows(first), got['detector_health']], ignore_index=True), _all_rows(reference), 'detector_health')


# ---- recalculate: a past period of some devices worked out again

@pytest.fixture(scope='module')
def one_run():
    app = app_database(decoys=False)
    SignalDataProcessor(conn=app, start=START, end=END, aggregations=_aggregations(), **SETTINGS).run()
    return app_tables(app)


def _one_run_app(output_schema=None):
    app = app_database(decoys=False)
    SignalDataProcessor(conn=app, start=START, end=END, aggregations=_aggregations(), output_schema=output_schema, **SETTINGS).run()
    return app


def _spoil(app, device, a, b, schema='atspm'):
    """Rows of a device in [a, b) gone or wrong, as after a detector config fix or events added later."""
    app.execute(f"DELETE FROM {schema}.actuations WHERE DeviceId = ? AND TimeStamp >= ? AND TimeStamp < ? AND Detector % 2 = 0", [device, a, b])
    app.execute(f"UPDATE {schema}.arrival_on_green SET Percent_AOG = -1 WHERE DeviceId = ? AND TimeStamp >= ? AND TimeStamp < ?", [device, a, b])
    # an interval that ends past the recalculation's read keeps its row, so only those ending in the period are spoiled
    app.execute(f"DELETE FROM {schema}.timeline WHERE DeviceId = ? AND StartTime >= ? AND EndTime < ?", [device, a, b])


def test_recalculating_a_period_inside_the_history_replaces_its_rows_and_leaves_the_state(one_run):
    from src.atspm import recalculate
    app = _one_run_app()
    device, a, b = DEVICES[0], START + pd.Timedelta(hours=1), START + pd.Timedelta(hours=2)
    _spoil(app, device, a, b)
    state = {t: app_tables(app)[t] for t in STATE}
    rebuilt = recalculate(app, [device], a, b, aggregations=_aggregations(), lead_out_hours=0.25, **SETTINGS)
    assert rebuilt == []
    got = app_tables(app)
    for name, frame in one_run.items():
        _same(got[name], frame, name)
    for t in STATE:
        _same(got[t], state[t], t)


def test_recalculating_a_period_that_reaches_the_position_rebuilds_the_state(one_run):
    from src.atspm import positions, recalculate
    app = _one_run_app()
    device, a = DEVICES[1], END - pd.Timedelta(hours=1)
    _spoil(app, device, a, END)
    app.execute("DELETE FROM atspm.unmatched_events WHERE DeviceId = ? AND EventId <> 936", [device])     # its state spoiled too
    assert recalculate(app, [device], a, END, aggregations=_aggregations(), **SETTINGS) == [device]
    got = app_tables(app)
    for name, frame in one_run.items():
        _same(got[name], frame, name)
    assert positions(app).set_index('DeviceId')['Position'][device] == END


def test_recalculating_into_the_apps_own_tables_and_in_parts():
    from src.atspm import recalculate
    app, clean = _one_run_app('main'), _one_run_app('main')
    device, a, b = DEVICES[2], START + pd.Timedelta(minutes=30), START + pd.Timedelta(hours=2, minutes=30)
    _spoil(app, device, a, b, schema='main')
    recalculate(app, [device], a, b, aggregations=_aggregations(), output_schema='main', max_hours=0.5, **SETTINGS)
    # the chain's own state is gone
    assert app.execute("SELECT count(*) FROM duckdb_schemas() WHERE schema_name LIKE 'atspm_recalc_%'").fetchall() == [(0,)]
    for name in ('actuations', 'arrival_on_green', 'timeline', 'split_failures', 'has_data', 'ped'):
        _same(app.execute(f"SELECT * FROM main.{name}").df(), clean.execute(f"SELECT * FROM main.{name}").df(), name)


@pytest.mark.parametrize('period', ['reaching', 'inside', 'all', 'text ids', 'open at the lead-out'])
def test_a_recalculation_in_parts_writes_every_table_once(one_run, period):
    """A recalculation in parts equals one run, every table. Parts reaching the position used to write the later parts' intervals
    (timeline) a second time; ids as text for a numeric DeviceId used to run the first part over and over."""
    from src.atspm import recalculate
    app = _one_run_app()
    device = str(DEVICES[0]) if period == 'text ids' else DEVICES[0]
    a, b = {'reaching': (START + pd.Timedelta(hours=1), END), 'inside': (START + pd.Timedelta(minutes=30), END - pd.Timedelta(minutes=30)),
            'all': (START, END), 'text ids': (START + pd.Timedelta(minutes=30), END),
            'open at the lead-out': (START + pd.Timedelta(minutes=30), END - pd.Timedelta(hours=1))}[period]
    # with no lead-out every cycle and interval open at the period's end used to lose its row: the read goes on to its close
    lead_out = 0 if period == 'open at the lead-out' else 0.25
    result = recalculate(app, [device], a, b, aggregations=_aggregations(), max_hours=0.5, lead_out_hours=lead_out, **SETTINGS)
    assert result.dropped_rows == {}
    got = app_tables(app)
    assert set(got) == set(one_run)
    for name, frame in one_run.items():
        _same(got[name], frame, name)


def _with_plans():
    """The test log with timing plans: a pattern, cycle length and offset set ten minutes in, and a new pattern and cycle length
    stamped a tenth of a second before 16:30 (an instant whose 60 s cushion runs past a period ending there)."""
    rows = []
    for device in DEVICES:
        rows += [(START + pd.Timedelta(minutes=10), device, 131, 5), (START + pd.Timedelta(minutes=10), device, 132, 110),
                 (START + pd.Timedelta(minutes=10), device, 133, 7),
                 (START + pd.Timedelta(minutes=90, seconds=-0.1), device, 131, 6), (START + pd.Timedelta(minutes=90, seconds=-0.1), device, 132, 120)]
    plans = pd.DataFrame(rows, columns=['TimeStamp', 'DeviceId', 'EventId', 'Parameter']).astype(RAW.dtypes.to_dict())
    return pd.concat([RAW, plans], ignore_index=True).sort_values('TimeStamp', kind='stable').reset_index(drop=True)


@pytest.mark.parametrize('period', ['hours after the last pattern', 'reaching the end', 'ending at a pattern change'])
def test_a_recalculation_at_timing_plan_edges_equals_one_run(period):
    """A period starting more than the lead-in after the last pattern and cycle length events used to read them as 0 in
    coordination_agg (and phase_wait), and ped lost its quiet inputs; one reaching the end also lost an interval still open that
    started before the lead-in (227's ped clearance at 16:25); one ending a tenth of a second after a pattern change lost the
    change in timeline."""
    from src.atspm import recalculate
    raw = _with_plans()
    app = _arrived_app(raw)
    SignalDataProcessor(conn=app, start=START, end=END, aggregations=_aggregations(), **SETTINGS).run()
    before = app_tables(app)
    t = before['timeline']
    assert len(t[t.EventClass == 'Pattern Change']) == 2 * len(DEVICES)
    a, b = {'hours after the last pattern': (START + pd.Timedelta(minutes=150), START + pd.Timedelta(minutes=165)),
            'reaching the end': (START + pd.Timedelta(minutes=165), END),
            'ending at a pattern change': (START + pd.Timedelta(minutes=30), START + pd.Timedelta(minutes=90))}[period]
    recalculate(app, DEVICES[:2], a, b, aggregations=_aggregations(), max_hours=0.5, **SETTINGS)
    got = app_tables(app)
    for name, frame in before.items():
        _same(got[name], frame, name)


def test_a_cycle_length_not_known_yet_is_null():
    """Before a device's first cycle length event (here or carried) its CycleLength is NULL, not 0; with no 316 at all, so is
    ActualCycleLength. A cycle length of 0 that is known stays 0."""
    raw = RAW[~RAW.EventId.isin([132, 316])]
    plans = [(START + pd.Timedelta(minutes=50), d, 132, 110) for d in DEVICES] + [(START + pd.Timedelta(minutes=95), d, 132, 0) for d in DEVICES]
    raw = pd.concat([raw, pd.DataFrame(plans, columns=['TimeStamp', 'DeviceId', 'EventId', 'Parameter']).astype(RAW.dtypes.to_dict())])
    app = _arrived_app(raw)
    SignalDataProcessor(conn=app, start=START, end=END, aggregations=_aggregations(), **SETTINGS).run()
    c = app.execute("SELECT * FROM atspm.coordination_agg").df()
    early, late = c.TimeStamp < START + pd.Timedelta(minutes=45), c.TimeStamp >= START + pd.Timedelta(minutes=105)
    assert early.any() and late.any() and c[early].CycleLength.isna().all() and c.ActualCycleLength.isna().all()
    assert (c[(c.TimeStamp >= START + pd.Timedelta(minutes=60)) & (c.TimeStamp < START + pd.Timedelta(minutes=90))].CycleLength == 110).all()
    assert (c[late].CycleLength == 0).all()


def test_a_recalculation_in_parts_sums_the_rows_left_out(one_run):
    from src.atspm import recalculate
    app = app_database(decoys=False)
    _strict_timeline(app, one_run)
    SignalDataProcessor(conn=app, start=START, end=END, aggregations=_aggregations(), output_schema='main', **SETTINGS).run()
    device, a = DEVICES[0], START + pd.Timedelta(minutes=30)
    t = one_run['timeline']
    nulls = (t.DeviceId == device) & (t.StartTime >= a) & t.EventValue.isna()
    assert nulls.sum() > 0
    result = recalculate(app, [device], a, END, aggregations=_aggregations(), output_schema='main', max_hours=0.5, **SETTINGS)
    assert result == [device] and result.dropped_rows == {'timeline': nulls.sum()}


def test_a_failed_recalculation_changes_nothing(monkeypatch):
    from src.atspm import recalculate
    app = _one_run_app()
    device = DEVICES[1]
    _spoil(app, device, END - pd.Timedelta(hours=1), END)
    before = app_tables(app)

    def fail_on_state(self, *args, **kwargs):
        raise RuntimeError('disk full')
    monkeypatch.setattr(SignalDataProcessor, '_write_state', fail_on_state)
    with pytest.raises(RuntimeError, match='disk full'):
        recalculate(app, [device], END - pd.Timedelta(hours=1), END, aggregations=_aggregations(), **SETTINGS)
    after = app_tables(app)
    for name, frame in before.items():
        _same(after[name], frame, name)


def test_detector_health_into_the_apps_tables_keeps_its_state_and_history_in_the_schema(tmp_path):
    from tests.test_detector_health_bins import MIDNIGHT, T0, _stuck_raw
    one = _stuck_raw(2)
    raw = one[one['TimeStamp'] < MIDNIGHT + pd.Timedelta(hours=1)]
    app = _health_app(tmp_path, raw)
    app.execute("CREATE TABLE main.detector_health (TimeStamp TIMESTAMP NOT NULL, DeviceId BIGINT NOT NULL, DetectorType VARCHAR, "
                "Detector BIGINT, Label VARCHAR, Score DOUBLE)")
    _health_runs(app, [(T0, MIDNIGHT - pd.Timedelta(minutes=30))] + windows(15, MIDNIGHT - pd.Timedelta(minutes=30), MIDNIGHT + pd.Timedelta(hours=1)), 'atspm')
    reference = app_tables(app)
    (tmp_path / 'b').mkdir()
    app2 = _health_app(tmp_path / 'b', raw)
    app2.execute("CREATE TABLE main.detector_health (TimeStamp TIMESTAMP NOT NULL, DeviceId BIGINT NOT NULL, DetectorType VARCHAR, "
                 "Detector BIGINT, Label VARCHAR, Score DOUBLE)")
    for a, b in [(T0, MIDNIGHT - pd.Timedelta(minutes=30))] + windows(15, MIDNIGHT - pd.Timedelta(minutes=30), MIDNIGHT + pd.Timedelta(hours=1)):
        SignalDataProcessor(conn=app2, start=a, end=b, bin_size=15, verbose=0, output_schema='main', aggregations=[
            {'name': 'detector_health', 'params': {'detectors': 'health_detectors', 'findings': True, 'workers': 1, 'horizon_days': 1}}]).run()
    state = app_tables(app2)
    assert {'health_state', 'health_rows', 'health_ped_history'} <= set(state) and 'detector_health' not in state
    assert len(app2.execute("SELECT * FROM main.detector_health").df()) > 0
    _same(app2.execute("SELECT * FROM main.detector_health").df(), reference['detector_health'], 'detector_health')
    _same(app2.execute("SELECT * FROM main.detector_health_findings").df(), reference['detector_health_findings'], 'detector_health_findings')


def test_a_device_with_a_hole_longer_than_max_hours_does_not_stall_and_reaches_end():
    hole = (RAW.DeviceId == DEVICES[0]) & (RAW.TimeStamp >= START + pd.Timedelta(minutes=30)) & (RAW.TimeStamp < START + pd.Timedelta(hours=2))
    app = _arrived_app(RAW[~hole])
    SignalDataProcessor(conn=app, start=START, end=END, aggregations=_aggregations(), max_hours=0.5, **SETTINGS).run()
    from src.atspm import positions
    assert (positions(app).set_index('DeviceId')['Position'] == END).all()
    clean = _arrived_app(RAW[~hole])
    conn_runs(clean, windows(30))
    for name, frame in app_tables(clean).items():
        _same(app_tables(app)[name], frame, name)


# ---- measures and detector_health together, per device

HEALTH_AGGS = [{'name': 'has_data', 'params': {}}, {'name': 'actuations', 'params': {}},
               {'name': 'detector_health', 'params': {'detectors': 'health_detectors', 'findings': True, 'workers': 1, 'horizon_days': 1}}]


def _two_signals():
    from tests.test_detector_health_bins import MIDNIGHT, _stuck_raw
    one = _stuck_raw(2)
    raw = pd.concat([one, one.assign(DeviceId=2, TimeStamp=one['TimeStamp'] + pd.Timedelta(seconds=7))], ignore_index=True)
    return raw[raw['TimeStamp'] < MIDNIGHT + pd.Timedelta(hours=1)].reset_index(drop=True)


def _health_conn(app, end, **kw):
    SignalDataProcessor(conn=app, end=end, bin_size=15, verbose=0, aggregations=[{**a, 'params': dict(a['params'])} for a in HEALTH_AGGS], **kw).run()


def _on_time(tmp_path, raw, until):
    from tests.test_detector_health_bins import MIDNIGHT, T0
    app = _health_app(tmp_path, raw)
    _health_conn(app, MIDNIGHT - pd.Timedelta(hours=2), start=T0)
    for _, b in windows(15, MIDNIGHT - pd.Timedelta(hours=2), until):
        _health_conn(app, b)
    return app


def test_measures_and_detector_health_of_a_late_signal_end_equal_to_on_time(tmp_path):
    from tests.test_detector_health_bins import MIDNIGHT, T0
    raw = _two_signals()
    until = MIDNIGHT + pd.Timedelta(hours=1)
    (tmp_path / 'ref').mkdir()
    reference = app_tables(_on_time(tmp_path / 'ref', raw, until))
    lag = pd.Timedelta(minutes=50)
    app = _health_app(tmp_path, raw.iloc[0:0])

    def add(rows):
        app.register('arrived', rows)
        app.execute("INSERT INTO events SELECT * FROM arrived")
        app.unregister('arrived')
    have = {1: T0, 2: T0}
    for i, b in enumerate([MIDNIGHT - pd.Timedelta(hours=2)] + [w[1] for w in windows(15, MIDNIGHT - pd.Timedelta(hours=2), until)]):
        sent = {1: b, 2: b - lag}
        add(pd.concat([raw[(raw.DeviceId == d) & (raw.TimeStamp >= have[d]) & (raw.TimeStamp < sent[d])] for d in (1, 2)]))
        have = {d: max(have[d], sent[d]) for d in (1, 2)}
        _health_conn(app, b, **({'start': T0} if i == 0 else {}))
    add(raw[(raw.DeviceId == 2) & (raw.TimeStamp >= have[2])])
    _health_conn(app, until, max_hours=0.25)
    got = app_tables(app)
    for name in ('detector_health', 'detector_health_findings', 'has_data', 'health_ped_history'):
        _same(got[name], reference[name], name)
    _same(got['actuations'], reference['actuations'], 'actuations')


def test_recalculating_with_detector_health_inside_the_history_and_reaching_the_position(tmp_path):
    from src.atspm import recalculate
    from tests.test_detector_health_bins import MIDNIGHT
    raw = _two_signals()
    until = MIDNIGHT + pd.Timedelta(hours=1)
    app = _on_time(tmp_path, raw, until)
    before = app_tables(app)
    assert len(before['detector_health'][before['detector_health'].DeviceId == 1]) > 0
    a, b = MIDNIGHT - pd.Timedelta(hours=6), MIDNIGHT - pd.Timedelta(hours=2)
    app.execute("DELETE FROM atspm.detector_health WHERE DeviceId = 1 AND TimeStamp >= ? AND TimeStamp < ?", [a, b])
    app.execute("DELETE FROM atspm.actuations WHERE DeviceId = 1 AND TimeStamp >= ? AND TimeStamp < ?", [a, b])
    assert recalculate(app, [1], a, b, aggregations=HEALTH_AGGS, bin_size=15, verbose=0) == []
    app.execute("DELETE FROM atspm.detector_health WHERE DeviceId = 2 AND TimeStamp >= ?", [MIDNIGHT])
    app.execute("DELETE FROM atspm.health_state WHERE DeviceId = 2 AND EventId = 9404")
    assert recalculate(app, [2], MIDNIGHT, until, aggregations=HEALTH_AGGS, bin_size=15, verbose=0) == [2]
    got = app_tables(app)
    for name in ('detector_health', 'detector_health_findings', 'actuations', 'has_data'):
        _same(got[name], before[name], name)
    no_runs = lambda t: t[t.EventId != 9605]
    _same(no_runs(got['health_state']), no_runs(before['health_state']), 'health_state')


def _health_events_app(raw, detectors):
    app = duckdb.connect()
    app.register('raw_frame', raw)
    app.register('detectors_frame', detectors)
    app.execute("CREATE TABLE events AS SELECT * FROM raw_frame; CREATE TABLE health_detectors AS SELECT * FROM detectors_frame")
    app.unregister('raw_frame')
    app.unregister('detectors_frame')
    return app


def test_a_short_recalculation_with_no_events_before_it_is_judged_at_its_end():
    """Live health writes nothing before a signal's first whole day: an upload under a day gets what a window run gives, judged at
    its end (bins in the period, the findings of its end), in parts too, and the same again when recalculated again."""
    from src.atspm import positions, recalculate
    from tests.test_detector_health_bins import END as H_END, RAW as H_RAW, REAL_DETECTORS, START as H_START, _params, _run
    health = {'name': 'detector_health', 'params': {'detectors': 'health_detectors', 'findings': True, 'workers': 1}}
    aggs = lambda: [{'name': 'has_data', 'params': {}}, {**health, 'params': dict(health['params'])}]
    window = _run(H_RAW, _params(findings=True, workers=1))
    bins = window['detector_health'][window['detector_health'].TimeStamp >= H_START]
    findings = window['detector_health_findings']
    assert len(bins) > 20 and len(findings) > 0
    app = _health_events_app(H_RAW, REAL_DETECTORS)
    devices = sorted(H_RAW.DeviceId.unique().tolist())
    for _ in range(2):
        assert recalculate(app, devices, H_START, H_END, aggregations=aggs(), bin_size=15, verbose=0, max_hours=1) == devices
        got = app_tables(app)
        _same(got['detector_health'], bins, 'detector_health')
        _same(got['detector_health_findings'], findings, 'detector_health_findings')
        assert len(got.get('health_state', [])) == 0 and (positions(app)['Position'] == H_END).all()


def test_a_short_recalculation_from_midnight_then_live_runs_judge_no_bin_twice():
    from src.atspm import recalculate
    from tests.test_detector_health_bins import DETECTORS, KEY, T0, _stuck_raw
    raw = _stuck_raw(3)
    app = _health_events_app(raw, DETECTORS)
    end = T0 + pd.Timedelta(hours=16)
    aggs = lambda: [{'name': 'has_data', 'params': {}},
                    {'name': 'detector_health', 'params': {'detectors': 'health_detectors', 'findings': True, 'workers': 1, 'horizon_days': 1}}]
    recalculate(app, [1], T0, end, aggregations=aggs(), bin_size=15, verbose=0)
    judged = app.execute("SELECT * FROM atspm.detector_health").df()
    assert len(judged) > 0
    for b in (T0 + pd.Timedelta(days=1, hours=1), T0 + pd.Timedelta(days=2, hours=1)):
        SignalDataProcessor(conn=app, end=b, aggregations=aggs(), bin_size=15, verbose=0).run()
    rows = app.execute("SELECT * FROM atspm.detector_health").df()
    assert len(rows) > len(judged) and not rows.duplicated(KEY).any()
    _same(rows[rows.TimeStamp < end], judged, 'detector_health')


def test_recalculating_a_device_not_yet_at_start_carries_it_on():
    from src.atspm import positions, recalculate
    app = app_database(decoys=False)
    conn_runs(app, windows(60)[:1])
    recalculate(app, [DEVICES[0]], START + pd.Timedelta(hours=2), END, aggregations=_aggregations(), **SETTINGS)
    assert positions(app).set_index('DeviceId')['Position'][DEVICES[0]] == END
    clean = app_database(decoys=False)
    conn_runs(clean, windows(60)[:1])
    SignalDataProcessor(conn=clean, end=END, devices=DEVICES[:1], aggregations=_aggregations(), **SETTINGS).run()
    for name, frame in app_tables(clean).items():
        _same(app_tables(app)[name], frame, name)


def test_buffered_history_of_a_signal_offline_ten_days_is_read_when_it_arrives():
    from src.atspm import positions
    ten = pd.Timedelta(days=10)
    hour = START + pd.Timedelta(hours=1)
    app = _arrived_app(RAW[RAW.TimeStamp < hour])
    SignalDataProcessor(conn=app, start=START, end=hour, aggregations=_aggregations(), **SETTINGS).run()
    # ten days on: one signal reports, the other two are offline
    _insert(app, RAW[RAW.DeviceId == DEVICES[0]].assign(TimeStamp=lambda f: f.TimeStamp + ten))
    SignalDataProcessor(conn=app, end=END + ten, aggregations=_aggregations(), **SETTINGS).run()
    assert positions(app).set_index('DeviceId')['Position'][DEVICES[1]] == hour
    # then their buffered history comes in, ten days old
    _insert(app, RAW[(RAW.DeviceId != DEVICES[0]) & (RAW.TimeStamp >= hour)])
    SignalDataProcessor(conn=app, end=END + ten, aggregations=_aggregations(), **SETTINGS).run()
    pos = positions(app).set_index('DeviceId')['Position']
    assert pos[DEVICES[1]] == END and pos[DEVICES[2]] == END and pos[DEVICES[0]] == END + ten
    clean = app_database(decoys=False)
    conn_runs(clean, [(START, hour), (hour, END)])
    for name in ('arrival_on_green', 'timeline', 'split_failures', 'has_data', 'ped', 'approach_delay'):
        q = f"SELECT * FROM atspm.{name} WHERE DeviceId <> ?"
        _same(app.execute(q, [DEVICES[0]]).df(), clean.execute(q, [DEVICES[0]]).df(), name)



# ---- every measure the same wherever runs are cut

CUT_MEASURES = ('actuations', 'phase_wait', 'timeline', 'coordination_agg')


def _with_gap():
    gap = (RAW.DeviceId == DEVICES[0]) & (RAW.TimeStamp >= START + pd.Timedelta(minutes=30)) & (RAW.TimeStamp < START + pd.Timedelta(hours=2))
    return RAW[~gap]


@pytest.mark.parametrize('cuts', [15, 45, 'uneven'])
@pytest.mark.parametrize('gap', [False, True])
def test_measures_once_cut_dependent_equal_one_run_however_cut(cuts, gap):
    """actuations' fill_in_missing zeros, phase_wait, timeline and coordination_agg used to follow where runs were cut."""
    raw = _with_gap() if gap else RAW
    edges = ([START, START + pd.Timedelta(minutes=15), START + pd.Timedelta(minutes=75), START + pd.Timedelta(minutes=90), END]
             if cuts == 'uneven' else None)
    split = dataframe_runs(list(zip(edges[:-1], edges[1:])) if edges else windows(cuts), raw=raw)
    one = dataframe_runs([(START, END)], raw=raw)
    for name in CUT_MEASURES:
        assert len(one[name]) > 0, name
        _same(split[name], one[name], name)
