"""The detector_health aggregation: atspm-detector's vehicle and ped health in time bins, each signal on its own.

With state given, each signal's bins are written by the run its own events reach them, and its whole-day check runs at the first run
its own events pass a midnight (or complete_through or now says the day is over for it); the check writes what it finds in the
previous day. What the next run needs is on the connection: health_state, health_rows, health_ped_history and health_det_history.
With no state, one run over this run's raw_data: each signal judged at each midnight its events pass and at its own end. Every
temporary table is dropped before save(), which writes every table it can see."""
import os

import pandas as pd

from .data_loader import _quote_path, _strip_wrapping_quotes
from .utils import v_print

STORE = 'health_store'     # with a run's own tag: two runs on one database never share a store
DETECTORS = 'health_detectors'
DEFAULTS = {
    'detectors': None,              # DataFrame or path: DeviceId, Detector, phase, function, lanes [, p_*]
                                    # [, configured_function]; None: detector_config, as the agency set it
    'state': None,                  # last run's health_state, or a path to it; '': first run; None: one run over this raw_data
    'history': None,                # folder or glob of saved health_rows, or a function giving one; read only by a whole-day check
    'horizon_days': 3,              # how far back a whole-day check looks
    'findings': False,              # also write detector_health_findings, at runs with a whole-day check
    'ped': True,
    'ped_assign': False,            # ped movement model (onnxruntime)
    'options': None,                # atspm-detector vehicle health overrides
    'ped_options': None,            # atspm-detector ped health overrides
    'workers': 4,
    'clock_ahead_minutes': 60,      # with now: events this far past now are a clock running ahead; a midnight this far behind now is over for every signal
    'now': None,                    # the time now on the controllers' clock; with conn: end
    'complete_through': None,       # a time, or a table (DeviceId, Through): each signal's events are all in up to then; with conn: end
    'ped_history': None,            # folder or glob of saved health_ped_history, or a function giving one: the ped sudden stop's press counts
    'ped_history_days': 28,         # days of ped press counts read before a whole-day check's window (0: none)
    'det_history': None,            # folder or glob of saved health_det_history, or a function giving one: the detectors' own past counts
    'det_history_days': 28,         # days of them read before a whole-day check's window (0: none, and no health_det_history)
    'holidays': None,               # dates read as holidays; None: atspm-detector's list (US), []: none
}
REPLACED = {
    'judge': "the whole-day check now comes by itself at the first run past midnight, and every run writes its own bins: leave it out",
    'store': "use 'state' (the last run's health_state) and 'history' (the folder of saved health_rows)",
    'restart_old_store': "pass 'state': '' to start again",
}
REMOVED = ('data', 'device_groups', 'decompose_params', 'anomaly_params', 'return_last_n_days')
BINS = 'TimeStamp TIMESTAMP, DeviceId {device}, DetectorType VARCHAR, Detector BIGINT, Label VARCHAR, Score DOUBLE'
FINDINGS = ('TimeStamp TIMESTAMP, DeviceId {device}, DetectorType VARCHAR, Detector INTEGER, Start TIMESTAMP, '
            '"End" TIMESTAMP, Label VARCHAR, Confidence DOUBLE, Detail VARCHAR')


def detector_health_params(params):
    """The parameters with the defaults filled in, checked before any work starts."""
    removed = [k for k in REMOVED if k in params]
    if removed:
        raise ValueError(f"detector_health parameters {removed} no longer exist: traffic-anomaly was removed in atspm "
                         "3.0.0 and detector_health is now atspm-detector's health. See the README.")
    replaced = [k for k in REPLACED if k in params]
    if replaced:
        raise ValueError("detector_health: " + "; ".join(f"{k} is gone: {REPLACED[k]}" for k in replaced))
    unknown = sorted(set(params) - set(DEFAULTS))
    if unknown:
        raise ValueError(f"detector_health: unknown parameters {unknown}; it takes {sorted(DEFAULTS)}")
    full = {**DEFAULTS, **params}
    if full['state'] is not None and full['history'] is None:
        raise ValueError("detector_health: a state needs history, the folder of saved health_rows")
    if not isinstance(full['clock_ahead_minutes'], int) or full['clock_ahead_minutes'] < 0:
        raise ValueError("detector_health clock_ahead_minutes must be a whole number of minutes, 0 or more")
    if not isinstance(full['ped_history_days'], int) or full['ped_history_days'] < 0:
        raise ValueError("detector_health ped_history_days must be a whole number of days, 0 or more")
    if not isinstance(full['det_history_days'], int) or full['det_history_days'] < 0:
        raise ValueError("detector_health det_history_days must be a whole number of days, 0 or more")
    return full


def _load_package():
    from atspm_detector import incremental
    return incremental


def _has_table(conn, name):
    return conn.execute("SELECT count(*) FROM information_schema.tables WHERE table_name = ? AND table_catalog IN (current_database(), 'temp')",
                        [name]).fetchall()[0][0] > 0


def _register_detectors(conn, detectors):
    """The temp table the health code reads: the given detectors, else detector_config in the same columns."""
    if detectors is None:
        if not _has_table(conn, 'detector_config'):
            raise ValueError("detector_health needs a 'detectors' parameter or a detector_config")
        # A detector with several rows takes its lowest phase. Ped buttons ('Ped', 'Ped_Overlap') are ped inputs, whose numbers
        # may equal a vehicle detector's, so they are left out.
        conn.execute(f"""
            CREATE OR REPLACE TEMP TABLE {DETECTORS} AS
            SELECT DeviceId, Detector, phase,
                   CASE configured_function WHEN 'Stopbar Count' THEN 'Count' ELSE configured_function END AS function,
                   1 AS lanes, configured_function
            FROM (SELECT DeviceId, Parameter AS Detector, min(Phase) AS phase,
                         arg_min(Function, (Phase, Function)) AS configured_function
                  FROM detector_config
                  WHERE COALESCE(Function, '') NOT IN ('Ped', 'Ped_Overlap')
                  GROUP BY DeviceId, Parameter)
        """)
        return
    if isinstance(detectors, str):
        source = _quote_path(_strip_wrapping_quotes(detectors))
        conn.execute(f"CREATE OR REPLACE TEMP TABLE {DETECTORS} AS SELECT * FROM {source}")
    else:
        conn.register(f'{DETECTORS}_input', detectors)
        conn.execute(f"CREATE OR REPLACE TEMP TABLE {DETECTORS} AS SELECT * FROM {DETECTORS}_input")
        conn.unregister(f'{DETECTORS}_input')
    columns = {r[0].lower() for r in conn.execute(f"DESCRIBE SELECT * FROM {DETECTORS}").fetchall()}
    missing = [c for c in ('DeviceId', 'Detector', 'phase', 'function', 'lanes') if c.lower() not in columns]
    if missing:
        raise ValueError(f"detector_health detectors table is missing columns {missing}")


def _next_quarter(t):
    return t.floor('15min') + pd.Timedelta(minutes=15)


def _bound(params):
    """Events stamped at or after this are a clock running ahead (None without now)."""
    return None if params['now'] is None else pd.Timestamp(params['now']) + pd.Timedelta(minutes=params['clock_ahead_minutes'])


def _verdict_times(first_event, last_event):
    """The midnights a signal's events reach: as for the bins of the other aggregations, events within a second of one reached it."""
    day = pd.Timedelta(days=1)
    return list(pd.date_range(first_event.floor(day) + day, last_event + pd.Timedelta(seconds=1), freq=day))


def _schedules(conn, bound):
    """The signals by schedule, each signal's own: its midnights and the end of its last 15-minute bin."""
    where = '' if bound is None else f" WHERE TimeStamp < TIMESTAMP '{bound}'"
    groups = {}
    for device, first, last in conn.execute(f"SELECT DeviceId, min(TimeStamp), max(TimeStamp) FROM raw_data{where} GROUP BY 1 ORDER BY 1").fetchall():
        first, last = pd.Timestamp(first), pd.Timestamp(last)
        groups.setdefault((tuple(_verdict_times(first, last)), _next_quarter(last)), []).append(device)
    return groups


def _log_held_back(stats, upto, verbose):
    """These counts are the only sign of a wrong clock. upto None: a later part of the same run takes the rows held back."""
    for what, rows in (('stamped at or after ' + str(upto), stats.events_after_upto if upto is not None else {}),
                       ('with an impossible or long-past time', stats.events_bad_stamp),
                       ('at or before what the store already holds', stats.events_late)):
        for device, n in rows.items():
            v_print(f"detector_health: signal {device}: {n} events {what}, not processed", verbose)


def _log_ahead(held, bound, verbose):
    """Events left out as stamped at or after now + clock_ahead_minutes: a clock running ahead."""
    for device, n in sorted(held.items(), key=lambda x: str(x[0])):
        v_print(f"detector_health: signal {device}: {n} events stamped at or after {bound}, not processed", verbose)


def _write_table(conn, name, columns, frame, end, device_type):
    """The output table in fixed types, so a judge with no rows looks like any other, with TimeStamp for save(): the
    frame's own, else the time of the verdict."""
    conn.execute(f"CREATE OR REPLACE TABLE {name} ({columns.format(device=device_type)})")
    if frame is None:
        return
    conn.register(f'{name}_input', frame)
    if 'TimeStamp' in frame.columns:
        conn.execute(f"INSERT INTO {name} BY NAME SELECT * FROM {name}_input")
    else:
        conn.execute(f"INSERT INTO {name} BY NAME SELECT ?::TIMESTAMP AS TimeStamp, * FROM {name}_input", [end])
    conn.unregister(f'{name}_input')


def _ped_history(conn, params, device_type):
    """The saved ped history for a run with no state, each key once (a retried run's rows count once); False without one."""
    if not params['ped'] or not params['ped_history_days'] or params['ped_history'] is None:
        return False
    from atspm_detector import live
    src = live._source(conn, params['ped_history'], f'{DETECTORS}_ped_in')
    if src is None:
        return False
    conn.execute(f"""CREATE OR REPLACE TEMP TABLE {DETECTORS}_ped AS SELECT TimeStamp::TIMESTAMP AS TimeStamp, DeviceId::{device_type} AS DeviceId,
                     Input::INTEGER AS Input, max(Presses::INTEGER) AS Presses FROM {src} GROUP BY ALL""")
    return True


def _det_history(conn, params, device_type):
    """The saved counts of the detectors' own past for a run with no state, each key once, as _ped_history; False without any."""
    if not params['det_history_days'] or params['det_history'] is None:
        return False
    from atspm_detector import live
    src = live._source(conn, params['det_history'], f'{DETECTORS}_det_in')
    if src is None:
        return False
    conn.execute(f"""CREATE OR REPLACE TEMP TABLE {DETECTORS}_det AS SELECT TimeStamp::TIMESTAMP AS TimeStamp, DeviceId::{device_type} AS DeviceId,
                     Detector::INTEGER AS Detector, max(Total::INTEGER) AS Total FROM {src} GROUP BY ALL""")
    return True


def _judge(H, conn, params, end, bin_size, ped_history, det_history, store):
    history = past = None
    if det_history:     # the det_history_days before the window; a row with no Detector: how many quarter-hours of the hour the signal logged
        hi = end - pd.Timedelta(days=params['horizon_days'])
        span = f"TimeStamp >= TIMESTAMP '{hi - pd.Timedelta(days=params['det_history_days'])}' AND TimeStamp < TIMESTAMP '{hi}'"
        conn.execute(f"CREATE OR REPLACE TEMP VIEW {DETECTORS}_det_counts AS SELECT DeviceId, Detector, TimeStamp, Total FROM {DETECTORS}_det WHERE Detector IS NOT NULL AND {span}")
        conn.execute(f"""CREATE OR REPLACE TEMP VIEW {DETECTORS}_det_logged AS SELECT DeviceId, TimeStamp + q * INTERVAL 15 MINUTE AS TimeStamp
                         FROM {DETECTORS}_det, unnest(range(Total)) u(q) WHERE Detector IS NULL AND {span}""")
        past = (f'{DETECTORS}_det_counts', f'{DETECTORS}_det_logged')
    if ped_history:     # the ped_history_days before the window
        lo = end - pd.Timedelta(days=params['horizon_days']) - pd.Timedelta(days=params['ped_history_days'])
        conn.execute(f"""CREATE OR REPLACE TEMP VIEW {DETECTORS}_ped_counts AS SELECT DeviceId, Input, TimeStamp, Presses AS presses FROM {DETECTORS}_ped
                         WHERE Input IS NOT NULL AND TimeStamp >= TIMESTAMP '{lo}'""")
        conn.execute(f"CREATE OR REPLACE TEMP VIEW {DETECTORS}_ped_logged AS SELECT DeviceId, TimeStamp FROM {DETECTORS}_ped WHERE Input IS NULL AND TimeStamp >= TIMESTAMP '{lo}'")
        history = (f'{DETECTORS}_ped_counts', f'{DETECTORS}_ped_logged')
    return H.judge(conn, DETECTORS, store=store, end=end, options=params['options'], ped=params['ped'],
                   ped_options=params['ped_options'], ped_assign=params['ped_assign'], workers=params['workers'],
                   outputs=('tables', 'bins'), bin_minutes=bin_size, ped_history=history, history=past, holidays=params['holidays'])


def _output_tables(params, bins=None, findings=None):
    """The tables a run with a verdict writes: name, columns, rows."""
    yield 'detector_health', BINS, bins
    if params['findings']:
        yield 'detector_health_findings', FINDINGS, findings


def _update_to(H, conn, params, source, upto, after, store):
    """Add the source's rows before upto (from after on: the earlier ones went in before the verdict at after)."""
    if after is not None:
        conn.execute(f"CREATE OR REPLACE TEMP VIEW {DETECTORS}_rows AS SELECT * FROM {source} WHERE TimeStamp >= TIMESTAMP '{after}'")
        source = f'{DETECTORS}_rows'
    return H.update(conn, source, DETECTORS, store=store, upto=upto, options=params['options'], ped=params['ped'])


def _run_live(conn, params, bin_size, device_type, verbose):
    """A run with state as tables: detector_health, health_state, health_rows, health_ped_history, health_det_history, and
    detector_health_findings at a whole-day check when asked."""
    if bin_size != 15:
        raise ValueError(f"detector_health with a state writes 15-minute bins; this run has bin_size {bin_size}")
    from atspm_detector import live
    result, keep_det = None, params['det_history_days'] > 0
    empty = conn.execute("SELECT count(*) FROM raw_data").fetchall()[0][0] == 0
    if empty and ((isinstance(params['state'], str) and params['state'] == '') or (params['now'] is None and params['complete_through'] is None)):
        live.empty_run(conn, params['state'], det=keep_det)       # the state stays as it is, and the run writes no rows
    else:       # with no events, now or complete_through may still close a midnight of a signal in the state
        try:
            _register_detectors(conn, params['detectors'])
            temp = conn.execute("SELECT current_setting('temp_directory')").fetchall()[0][0]
            result = live.live_run(conn, 'raw_data', DETECTORS, state=params['state'], history=params['history'], ped_history=params['ped_history'],
                                   horizon_days=params['horizon_days'], ped=params['ped'], options=params['options'], ped_options=params['ped_options'],
                                   ped_assign=params['ped_assign'], workers=params['workers'], clock_ahead_minutes=params['clock_ahead_minutes'],
                                   now=params['now'], complete_through=params['complete_through'], ped_history_days=params['ped_history_days'],
                                   det_history=('' if params['det_history'] is None else params['det_history']) if keep_det else None,
                                   det_history_days=params['det_history_days'], holidays=params['holidays'], temp_dir=temp or None)
            _log_ahead(result.held_back, _bound(params), verbose)
        finally:
            conn.execute(f"DROP TABLE IF EXISTS {DETECTORS}")
    for name, table in (('detector_health', 'hl_final'), ('health_state', 'hl_state'), ('health_rows', 'hl_rows'), ('health_ped_history', 'hl_ped'),
                        *([('health_det_history', 'hl_det')] if keep_det else [])):
        conn.execute(f"CREATE OR REPLACE TABLE {name} AS SELECT * FROM {table}")
        conn.execute(f"DROP TABLE {table}")
    if params['findings'] and result is not None and result.checked is not None:
        _write_table(conn, 'detector_health_findings', FINDINGS, result.findings, result.checked, device_type)


def run_detector_health(conn, params, verbose=1, bin_size=15):
    """With a state: _run_live. With none: judge each signal of this run's raw_data at each midnight its events pass and at its own end,
    and write detector_health and, when its findings param is True, detector_health_findings."""
    H = _load_package()
    if not _has_table(conn, 'raw_data'):
        raise ValueError("detector_health reads raw_data: give raw_data and call load() first")
    device_type = next(r[1] for r in conn.execute("DESCRIBE SELECT DeviceId FROM raw_data").fetchall())
    if params['state'] is not None:
        return _run_live(conn, params, bin_size, device_type, verbose)
    bound = _bound(params)
    if bound is not None:
        _log_ahead(dict(conn.execute(f"SELECT DeviceId, count(*) FROM raw_data WHERE TimeStamp >= TIMESTAMP '{bound}' GROUP BY 1").fetchall()), bound, verbose)
    groups = _schedules(conn, bound)
    if not groups:                  # nothing to add, and a new store would take its DeviceId type from no data
        for name, columns, frame in _output_tables(params):
            _write_table(conn, name, columns, frame, None, device_type)
        v_print("detector_health: no raw data in this run", verbose)
        return
    bins, findings, judged = [], [], None
    store = f'{STORE}_{os.urandom(6).hex()}'
    try:
        _register_detectors(conn, params['detectors'])
        ped_history = _ped_history(conn, params, device_type)
        det_history = _det_history(conn, params, device_type)
        for (times, end), devices in groups.items():
            # each schedule's signals in a store of their own: no signal's events move another's verdict times
            conn.register(f'{DETECTORS}_devices_in', pd.DataFrame({'DeviceId': devices}))
            conn.execute(f"""CREATE OR REPLACE TEMP VIEW {DETECTORS}_raw AS SELECT * FROM raw_data
                             WHERE DeviceId IN (SELECT DeviceId::{device_type} FROM {DETECTORS}_devices_in)"""
                         + ('' if bound is None else f" AND TimeStamp < TIMESTAMP '{bound}'"))
            H.attach_store(conn, None, name=store, horizon_days=params['horizon_days'], options=params['options'], ped=params['ped'])
            try:
                got, found, at = _judge_group(H, conn, params, bin_size, times, end, verbose, ped_history, det_history, store)
            finally:
                H.detach_store(conn, store)
                conn.execute(f"DROP VIEW IF EXISTS {DETECTORS}_raw")
                conn.unregister(f'{DETECTORS}_devices_in')
            bins += got
            if found is not None:
                findings.append(found.assign(TimeStamp=at))
                judged = at if judged is None else max(judged, at)
        rows = [b for b in bins if len(b)]
        found = pd.concat(findings, ignore_index=True) if findings else None
        for name, columns, frame in _output_tables(params, pd.concat(rows, ignore_index=True) if rows else None, found):
            _write_table(conn, name, columns, frame, judged, device_type)
    finally:
        conn.execute(f"DROP TABLE IF EXISTS {DETECTORS}")
        for view in (f'{DETECTORS}_rows', *(f'{DETECTORS}_{kind}_{part}' for kind in ('ped', 'det') for part in ('counts', 'logged'))):
            conn.execute(f"DROP VIEW IF EXISTS {view}")
        for kind in ('ped', 'det'):
            conn.execute(f"DROP TABLE IF EXISTS {DETECTORS}_{kind}")
            try:
                conn.execute(f"DROP VIEW IF EXISTS {DETECTORS}_{kind}_in")
            except Exception:       # a frame given as ped_history or det_history
                conn.unregister(f'{DETECTORS}_{kind}_in')
        if len(conn.execute("SELECT 1 FROM duckdb_databases() WHERE database_name = ?", [store]).fetchall()):
            H.detach_store(conn, store)


def _judge_group(H, conn, params, bin_size, times, end, verbose, ped_history, det_history, store):
    """The signals of one schedule: (their bins, the findings of their last judge, its time)."""
    source = f'{DETECTORS}_raw'
    bins, findings, judged, after = [], None, None, None
    for time in times:
        stats = _update_to(H, conn, params, source, time, after, store)
        _log_held_back(stats, None, verbose)
        after = time
        if stats.through is not None and stats.through < time:
            result = _judge(H, conn, params, time, bin_size, ped_history, det_history, store)
            bins, findings, judged = bins + [result.bins], result.findings, time
    stats = _update_to(H, conn, params, source, end, after, store)
    _log_held_back(stats, end, verbose)
    if stats.through is None:
        return bins, findings, judged
    if stats.through >= end:    # the store is already past this run: its rows were late
        end = _next_quarter(stats.through)
    if judged != end:
        result = _judge(H, conn, params, end, bin_size, ped_history, det_history, store)
        bins, findings, judged = bins + [result.bins], result.findings, end
    return bins, findings, judged
