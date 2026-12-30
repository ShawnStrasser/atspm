"""conn mode: SignalDataProcessor on an app's own DuckDB connection.

The processor works on a cursor of the app's connection, in an in-memory database of its own that it attaches under a unique
name and USEs, so its tables never meet the app's and the app's connection keeps its default database. It reads the raw events
and the detector config where they are in the app's database, and the state it left there the run before. save() appends the
outputs (to output_schema, by default the state's schema) and replaces the state in its schema, in one transaction: a failed run
writes nothing. close() detaches what the run attached and closes the cursor, never the app's connection.

Each device goes on from its own position: where its last read ended (device_positions; for a state from before 3.2, the bin of its
last event in unmatched_events or sf_unmatched, else detector_health's last bin). A run reads each device's events from its position up to the last bin its own
events reach (its last event, a second on, floored to the bin), and never at or after end, so a device that reports late goes on
from where it was at a later run, and one that is silent waits. A device with no state starts at start, or at its first event.
Devices with nothing new are not touched. With max_hours each device reads at most that much, up to the next edge of a fixed grid of
max_hours (so devices at different positions are read together), and run() goes on in further parts, which reuse what the first part
found of the devices and their last events.

Outputs go into a table of the output schema by name, cast to its column types, so an app's own existing tables can take them: a
float NaN goes in as NULL, a row with NULL in a NOT NULL column is left out (counted in the processor's dropped_rows and printed),
and an app's table is never altered: output columns it lacks are left out and named. A table atspm makes is made with all the
output's columns, and a table of the state's schema is given any it lacks."""
import os
import re

import pandas as pd

from .data_loader import TableSource, _COLUMN_VARIANTS, _normalize_column_name, _quote_identifier
from .utils import STATE_EVENT_IDS, v_print

CONN_SETTINGS = ('start', 'end', 'devices', 'schema', 'output_schema', 'max_hours')
NOT_IN_CONN_MODE = ('output_dir', 'output_to_separate_folders', 'output_format', 'output_file_prefix', 'to_sql')
RESERVED_SCHEMAS = {'main', 'temp', 'information_schema', 'pg_catalog'}
NOT_FOR_OUTPUTS = {'temp', 'information_schema', 'pg_catalog'}
SCHEMA_NAME = re.compile(r'[A-Za-z_][A-Za-z0-9_]*')
FLOAT_TYPES = {'FLOAT', 'DOUBLE', 'REAL', 'FLOAT4', 'FLOAT8'}
# The tables of the work database that are inputs or steps, not outputs
INTERNAL_TABLES = {'raw_data', 'detector_config', 'unmatched_previous', 'sf_unmatched_previous', 'sf_final'}
# State: the rows of this run's devices are replaced. health_rows is history: added to, and kept while the state lists its run for its
# signal. health_ped_history and health_det_history: added to, and kept for their look-back (the button's and the detector's own past).
STATE_TABLES = ('unmatched_events', 'sf_unmatched', 'health_state', 'device_positions')
POSITIONS_TABLE = 'device_positions'    # each device's position: the end of its last read
PROGRESS_TABLE = 'recalc_progress'      # recalculate(): each device's recalculation not finished yet (see recalculate.py)
HISTORY_TABLE = 'health_rows'
PED_HISTORY_TABLE = 'health_ped_history'
DET_HISTORY_TABLE = 'health_det_history'
HISTORY_TABLES = (HISTORY_TABLE, PED_HISTORY_TABLE, DET_HISTORY_TABLE)
HEALTH_RUN_ID = 9605        # atspm-detector's code for a run a signal's health state lists
HEALTH_BINS_THROUGH = 9602  # atspm-detector's code for the end of a signal's last bin
HEALTH_MARKERS = (9602, 9603, 9604, 9605)     # atspm-detector's per-signal markers (a state before 2.2 held them once, DeviceId NULL)
LAST_EVENT = 936            # unmatched_events' row of each device's last event
RAW_COLUMNS = {'TimeStamp', 'DeviceId', 'EventId', 'Parameter'}
CONFIG_COLUMNS = {'deviceid', 'phase', 'parameter', 'function'}
# The in-memory databases runs attach for their work and their raw events, exactly: never the app's tables (an app's own database
# may be named atspm_anything)
STORE_NAMES = r'atspm_(work|raw)_[0-9a-f]{12}'
PATH_LIKE = re.compile(r'[\\/*]|\.(parquet|csv|json)$', re.IGNORECASE)


def check_settings(settings):
    """Raises on settings that do not fit conn mode, before anything is attached. Returns start (None: not given) and end as Timestamps."""
    if settings.get('end') is None:
        raise ValueError("conn mode needs end: each device's events are read up to it, TimeStamp < end")
    start = None if settings.get('start') is None else pd.Timestamp(settings['start'])
    end = pd.Timestamp(settings['end'])
    if start is not None and end <= start:
        raise ValueError(f"end ({end}) must come after start ({start})")
    bin_size = settings.get('bin_size', 15)
    for name, t in (('start', start), ('end', end)):
        if t is not None and (t - t.normalize()) % pd.Timedelta(minutes=bin_size) != pd.Timedelta(0):
            raise ValueError(f"{name} ({t}) must fall on a {bin_size}-minute bin: runs cut inside a bin write it twice")
    max_hours = settings.get('max_hours')
    if max_hours is not None and (not isinstance(max_hours, (int, float)) or isinstance(max_hours, bool) or max_hours <= 0
                                  or (max_hours * 60) % bin_size):
        raise ValueError(f"max_hours must be a number of hours above 0 that is whole bins, not {max_hours!r}")
    for name in NOT_IN_CONN_MODE:
        if settings.get(name):
            raise ValueError(f"{name} does not apply with conn: results go to tables in the schema '{settings.get('schema', 'atspm')}'")
    extra = sorted(set(settings.get('unmatched_event_settings') or {}) - {'max_days_old'})
    if extra:
        raise ValueError(f"With conn the state is kept in the schema's tables and found there: unmatched_event_settings takes only "
                         f"max_days_old, not {extra}")
    schema = settings.get('schema', 'atspm')
    if not isinstance(schema, str) or not SCHEMA_NAME.fullmatch(schema) or schema.lower() in RESERVED_SCHEMAS:
        raise ValueError(f"schema must be a plain name of a schema of its own, not {schema!r}: the run replaces state tables in it")
    output_schema = settings.get('output_schema')
    if output_schema is not None and (not isinstance(output_schema, str) or not SCHEMA_NAME.fullmatch(output_schema)
                                      or output_schema.lower() in NOT_FOR_OUTPUTS):
        raise ValueError(f"output_schema must be a plain name of a schema of the app's database, such as 'main', not {output_schema!r}")
    for agg in settings.get('aggregations') or []:
        if agg['name'] != 'detector_health':
            continue
        given = sorted({'state', 'history', 'ped_history', 'det_history', 'complete_through'} & set(agg.get('params') or {}))
        if given:
            raise ValueError(f"With conn, detector_health's state and history are kept in the schema's tables and each signal goes on "
                             f"from its own: leave out {given}")
    return start, end


def positions_sql(mode, bin_size=15, device_type='BIGINT'):
    """SQL of each device's positions in the state's schema: DeviceId, Position (where the next run reads from: the end of its last
    read, kept in device_positions; for a state from before 3.2, the measures', else detector_health's), Measures_Position (the end
    of the bin of its last event in unmatched_events or sf_unmatched), Health_Position (the end of detector_health's last bin)."""
    b = f"INTERVAL '{int(bin_size)} minutes'"
    held = []
    if mode._exists('unmatched_events'):
        held.append(f"SELECT DeviceId, TimeStamp::TIMESTAMP AS t FROM {mode.target('unmatched_events')} WHERE EventId = {LAST_EVENT} AND DeviceId IS NOT NULL")
    if mode._exists('sf_unmatched'):
        held.append(f"SELECT DeviceId, TimeStamp::TIMESTAMP AS t FROM {mode.target('sf_unmatched')} WHERE DeviceId IS NOT NULL")
    parts = []
    if held:
        parts.append(f"SELECT DeviceId, time_bucket({b}, max(t)) + {b} AS m, NULL::TIMESTAMP AS h, NULL::TIMESTAMP AS r FROM ({' UNION ALL '.join(held)}) GROUP BY 1")
    if mode._exists('health_state'):
        parts.append(f"""SELECT DeviceId, NULL::TIMESTAMP AS m, max(TimeStamp)::TIMESTAMP AS h, NULL::TIMESTAMP AS r FROM {mode.target('health_state')}
                         WHERE EventId = {HEALTH_BINS_THROUGH} AND DeviceId IS NOT NULL GROUP BY 1""")
    if mode._exists(POSITIONS_TABLE):
        parts.append(f"SELECT DeviceId, NULL::TIMESTAMP AS m, NULL::TIMESTAMP AS h, Position::TIMESTAMP AS r FROM {mode.target(POSITIONS_TABLE)} "
                     "WHERE DeviceId IS NOT NULL")
    if not parts:
        return f"SELECT NULL::{device_type} AS DeviceId, NULL::TIMESTAMP AS Position, NULL::TIMESTAMP AS Measures_Position, NULL::TIMESTAMP AS Health_Position WHERE false"
    return f"""SELECT DeviceId, coalesce(max(r), max(m), max(h)) AS Position, max(m) AS Measures_Position, max(h) AS Health_Position
               FROM ({' UNION ALL '.join(parts)}) GROUP BY 1"""


def positions(conn, schema='atspm', bin_size=15):
    """Each device's positions in a schema of the app's database, as a DataFrame: DeviceId, Position (a run reads its events from
    here on), Measures_Position and Health_Position (the measures' and detector_health's). Events inserted later before a device's
    Position are not read by a run: recalculate() that period. No state: no rows."""
    mode = ConnMode.__new__(ConnMode)
    mode.cursor, mode.schema = conn.cursor(), schema
    try:
        mode.app_db = mode.cursor.execute("SELECT current_database()").fetchall()[0][0]
        return mode.cursor.execute(f"{positions_sql(mode, bin_size)} ORDER BY 1").df()
    finally:
        mode.cursor.close()


MOVED_TABLES = ('unmatched_events', 'sf_unmatched', 'health_state', 'health_rows', 'health_ped_history', 'health_det_history')


def move_state(conn, schema='atspm', *, unmatched_events=None, sf_unmatched=None, health_state=None, health_rows=None,
               health_ped_history=None, health_det_history=None, replace=False, verbose=1):
    """Moves state an app kept itself into the schema conn mode keeps it in, once, before the first conn run; conn runs then go on
    as if it had always been there. Each argument is the state that table takes: a DataFrame, a path, glob or folder of Parquet or
    CSV files (detector_health's saved health_rows, one file per run), or the name of a table or view of the app's database (an
    app's own state tables). Leave out what you do not have. A health_state from before atspm-detector 2.2.0 is converted at the
    first run. All in one transaction: a failure moves nothing. A table that already has rows raises unless replace=True.
    Returns the rows moved per table."""
    if not isinstance(schema, str) or not SCHEMA_NAME.fullmatch(schema) or schema.lower() in RESERVED_SCHEMAS:
        raise ValueError(f"schema must be a plain name of a schema of its own, not {schema!r}")
    given = {name: src for name, src in zip(MOVED_TABLES, (unmatched_events, sf_unmatched, health_state, health_rows, health_ped_history,
                                                       health_det_history))
             if src is not None}
    mode = ConnMode.__new__(ConnMode)
    mode.cursor, mode.schema = conn.cursor(), schema
    mode.app_db = mode.cursor.execute("SELECT current_database()").fetchall()[0][0]
    cursor, registered, moved = mode.cursor, [], {}
    try:
        sources = {}
        for name, src in given.items():
            if isinstance(src, str) and (os.path.isdir(src) or PATH_LIKE.search(src)):
                path = os.path.join(src, '*.parquet') if os.path.isdir(src) else src
                path = path.replace(os.sep, '/').replace("'", "''")
                reader = 'read_csv_auto' if path.lower().endswith('.csv') else 'read_parquet'
                sources[name] = f"{reader}('{path}', union_by_name = true)"
            elif isinstance(src, str):
                parts = [p.strip('"') for p in src.split('.')]
                sources[name] = '.'.join(_quote_identifier(p) for p in parts)
            else:
                cursor.register(f'atspm_move_{name}', src)
                registered.append(f'atspm_move_{name}')
                sources[name] = f'atspm_move_{name}'
        cursor.execute(f"CREATE SCHEMA IF NOT EXISTS {mode.schema_ref()}")
        for name, ref in sources.items():
            if mode._exists(name):
                if not replace and cursor.execute(f"SELECT count(*) FROM {mode.target(name)}").fetchall()[0][0]:
                    raise ValueError(f"{schema}.{name} already has rows: pass replace=True to replace them")
            else:       # made before the transaction (see ConnMode.create_missing); a column of files that only ever held NULL is text
                described = cursor.execute(f"DESCRIBE SELECT * FROM {ref}").fetchall()
                columns = ', '.join(_quote_identifier(c) + ' ' + ('VARCHAR' if t.strip('"') == 'NULL' else t) for c, t, *_ in described)
                cursor.execute(f"CREATE TABLE {mode.target(name)} ({columns})")
        cursor.execute("BEGIN TRANSACTION")
        try:
            for name, ref in sources.items():
                cursor.execute(f"DELETE FROM {mode.target(name)}")
                cursor.execute(f"INSERT INTO {mode.target(name)} BY NAME SELECT * FROM {ref}")
                moved[name] = cursor.execute(f"SELECT count(*) FROM {mode.target(name)}").fetchall()[0][0]
            cursor.execute("COMMIT")
        except Exception:
            cursor.execute("ROLLBACK")
            raise
        for name, n in moved.items():
            v_print(f"{schema}.{name}: {n} rows moved", verbose)
        return moved
    finally:
        for name in registered:
            cursor.unregister(name)
        cursor.close()


def forget(conn, devices, schema='atspm', verbose=1):
    """Removes devices' state and position from the schema conn mode keeps them in (a signal deleted), in one transaction: a later
    run starts them again as new. Their outputs stay where they are. Returns the rows removed per table."""
    if not isinstance(schema, str) or not SCHEMA_NAME.fullmatch(schema) or schema.lower() in RESERVED_SCHEMAS:
        raise ValueError(f"schema must be a plain name of a schema of its own, not {schema!r}")
    devices = [str(d) for d in dict.fromkeys(devices)]
    mode = ConnMode.__new__(ConnMode)
    mode.cursor, mode.schema = conn.cursor(), schema
    mode.app_db = mode.cursor.execute("SELECT current_database()").fetchall()[0][0]
    cursor, removed = mode.cursor, {}
    try:
        tables = [t for t in STATE_TABLES + HISTORY_TABLES if mode._exists(t)]
        if not devices or not tables:
            return removed
        cursor.execute("BEGIN TRANSACTION")
        try:
            for table in tables:
                n = cursor.execute(f"DELETE FROM {mode.target(table)} WHERE CAST(DeviceId AS VARCHAR) IN (SELECT unnest(?::VARCHAR[]))",
                                   [devices]).fetchall()[0][0]
                if n:
                    removed[table] = n
            cursor.execute("COMMIT")
        except Exception:
            cursor.execute("ROLLBACK")
            raise
        v_print(f"{schema}: state of devices {devices} removed ({sum(removed.values())} rows)", verbose, 2)
        return removed
    finally:
        cursor.close()


def check_no_conn_settings(settings):
    given = [name for name in CONN_SETTINGS if settings.get(name) is not None]
    if given:
        raise ValueError(f"{given} need conn, the app's DuckDB connection to run on")


class ConnMode:
    """What a processor needs to run on an app's connection: its cursor, the names it attached, and the app's tables."""

    def __init__(self, app, start, end, devices, schema, verbose, output_schema=None, output_names=(), recalc=None, seen=None):
        self.cursor = app.cursor()
        self.app_db = self.cursor.execute("SELECT current_database()").fetchall()[0][0]
        tag = os.urandom(6).hex()
        self.work_db, self.raw_store = f'atspm_work_{tag}', f'atspm_raw_{tag}'
        self.start, self.end, self.devices, self.schema, self.verbose = start, end, devices, schema, verbose
        self.output_schema = output_schema or schema
        self.output_names = {n.lower() for n in output_names}     # atspm's outputs, never read as the raw events or config
        self.devices_table = None
        self.requested = None   # the devices the caller asked for (None: all)
        self.more = False       # a device has more to read than max_hours let this run
        self.dropped = {}       # output table -> rows left out for a NULL in a NOT NULL column
        self.planned = []       # the devices this run reads
        # recalculate(): {'start', 'end': the rows written (end None: on to the end of the read), 'state': True when the read reaches
        # the device's position and its state is rebuilt, 'fresh': the first part, read from 'lo' up to 'caps' (device -> read before)
        # with no state and the app's rows in the window deleted; later parts go on from the state it rebuilt}.
        self.recalc = recalc
        self.fresh = recalc is not None and recalc.get('fresh', True)
        # atspm-detector's live stores have fixed names: close() detaches them only when this run attached them
        self.attached_before = {r[0] for r in self.cursor.execute("SELECT database_name FROM duckdb_databases()").fetchall()}
        self.seen = seen         # run()'s later parts: the devices and last events its first part found (see make_plan)
        self.seen_found = None   # what this part found, for the next
        self.fresh_spec = None
        self.cursor.execute(f"ATTACH ':memory:' AS {self.work_db}; USE {self.work_db}")

    # ---- the app's tables

    def _quoted(self, schema, table):
        return f'{_quote_identifier(self.app_db)}.{_quote_identifier(schema)}.{_quote_identifier(table)}'

    def target(self, table):
        return self._quoted(self.schema, table)

    def schema_ref(self, schema=None):
        return f'{_quote_identifier(self.app_db)}.{_quote_identifier(schema or self.schema)}'

    def _relations(self):
        """(schema, name, columns) of each table and view of the app's database, but for the schemas atspm writes to and atspm's
        outputs in the output schema."""
        rows = self.cursor.execute("""
            SELECT schema_name, table_name, list(column_name ORDER BY column_index)
            FROM duckdb_columns() WHERE database_name = ? GROUP BY ALL""", [self.app_db]).fetchall()
        ours = {s for s, t, cols in rows if t == 'unmatched_events' and 'IsValid' in cols}
        return [(s, t, cols) for s, t, cols in rows if s not in ours and s != self.schema
                and not (s == self.output_schema and t.lower() in self.output_names)]

    def _named(self, name):
        """A table or view of the app's database by its name, as a TableSource; None if there is none."""
        parts = [p.strip('"') for p in name.split('.')]
        if not 1 <= len(parts) <= 3:
            return None
        rows = self.cursor.execute("""
            SELECT database_name, schema_name, table_name FROM duckdb_columns()
            WHERE table_name = ? AND (? IS NULL OR schema_name = ?) AND (? IS NULL OR database_name = ?)
              AND database_name NOT IN ('system', 'temp') AND NOT regexp_full_match(database_name, ?) GROUP BY ALL""",
            [parts[-1], *([parts[-2]] * 2 if len(parts) > 1 else [None] * 2), *([parts[0]] * 2 if len(parts) == 3 else [None] * 2),
             STORE_NAMES]).fetchall()
        if len(parts) < 3:
            rows = [r for r in rows if r[0] == self.app_db] or rows
        if len(rows) > 1 and len(parts) == 1:
            rows = [r for r in rows if r[1] == 'main'] or rows
        if len(rows) != 1:
            return None
        database, schema, table = rows[0]
        return TableSource(f'{_quote_identifier(database)}.{_quote_identifier(schema)}.{_quote_identifier(table)}', f'{schema}.{table}')

    def source(self, given, kind):
        """raw_data or detector_config: a DataFrame or path as without conn, a name of the app's table, or None to find it."""
        if given is not None and not isinstance(given, str):
            return given
        if isinstance(given, str):
            named = self._named(given)
            if named is not None:
                return named
            if PATH_LIKE.search(given):
                return given
            raise ValueError(f"{kind}: no table or view named {given!r} in the app's database")
        return self._find(kind)

    def _find(self, kind):
        """The app's table of raw events or of detector config: one named raw_data or detector_config with the columns, else the only
        one with the columns. Several raise: name the one to read."""
        def fits(columns):
            names = {_normalize_column_name(c) for c in columns}
            if kind == 'raw_data':
                return RAW_COLUMNS <= {_COLUMN_VARIANTS[n] for n in names if n in _COLUMN_VARIANTS} and 'function' not in names
            return CONFIG_COLUMNS <= names
        fitting = [(s, t) for s, t, cols in self._relations() if fits(cols)]
        exact = [(s, t) for s, t in fitting if t.lower() == kind]
        chosen = exact if exact else fitting
        if len(chosen) == 1:
            schema, table = chosen[0]
            return TableSource(self._quoted(schema, table), f'{schema}.{table}')
        names = ', '.join(f'{s}.{t}' for s, t in chosen)
        if chosen:
            raise ValueError(f"Several tables could be the {'raw events' if kind == 'raw_data' else 'detector config'}: {names}. "
                             f"Name one with {kind}=")
        if kind == 'raw_data':
            raise ValueError("No table of raw events in the app's database (columns TimeStamp, DeviceId, EventId, Parameter): "
                             "name one with raw_data=")
        return None

    def make_devices_table(self, raw):
        """The devices the caller asked for (temp.atspm_requested, None: every device), and the name of the table of the devices this
        run reads, made by make_plan at load()."""
        self.devices_table = 'temp.atspm_devices'
        if self.devices is None:
            return self.devices_table
        if isinstance(raw, TableSource):
            columns = self.cursor.execute(f"DESCRIBE SELECT * FROM {raw.ref}").fetchall()
            device_type = next(t for c, t, *_ in columns if _COLUMN_VARIANTS.get(_normalize_column_name(c)) == 'DeviceId')
        else:
            device_type = 'VARCHAR' if isinstance(list(self.devices)[0], str) else 'BIGINT'
        self.cursor.execute(f"CREATE OR REPLACE TEMP TABLE atspm_requested AS SELECT DISTINCT unnest(?::{device_type}[]) AS DeviceId",
                            [list(self.devices)])
        self.requested = 'temp.atspm_requested'
        return self.devices_table

    def _raw_columns(self, raw):
        """The raw events' source as SQL and its DeviceId and TimeStamp columns, quoted."""
        from .data_loader import (_get_columns_from_dataframe_like, _get_columns_from_path, _get_columns_from_relation, _quote_path,
                                  _resolve_canonical_columns, _strip_wrapping_quotes)
        if isinstance(raw, TableSource):
            ref, columns = raw.ref, _get_columns_from_relation(self.cursor, raw.ref)
        elif isinstance(raw, str):
            path = _strip_wrapping_quotes(raw)
            ref, columns = _quote_path(path), _get_columns_from_path(self.cursor, path)
        else:
            self.cursor.register('atspm_raw_frame', raw)
            ref, columns = 'atspm_raw_frame', _get_columns_from_dataframe_like(raw)
        self.raw_found = _resolve_canonical_columns(columns, 'raw_data')
        return ref, _quote_identifier(self.raw_found['DeviceId']), _quote_identifier(self.raw_found['TimeStamp'])

    def make_plan(self, raw, start, end, bin_size, max_hours=None, new_days=14):
        """temp.atspm_plan (atspm_dev, atspm_lo, atspm_hi, atspm_more): each device's events to read, atspm_lo <= TimeStamp < atspm_hi,
        and temp.atspm_devices of those devices. Returns (lowest atspm_lo, highest atspm_hi), None when no device has anything new."""
        ref, dev, stamp = self._raw_columns(raw)
        self.convert_legacy_health_state()
        b = f"INTERVAL '{int(bin_size)} minutes'"
        # no state yet: the positions take the events' DeviceId type, to compare with them and the caller's devices
        device_type = self.cursor.execute(f"DESCRIBE SELECT {dev} FROM {ref}").fetchall()[0][1]
        self.cursor.execute(f"CREATE OR REPLACE TEMP TABLE atspm_positions AS {positions_sql(self, bin_size, device_type)}")
        asked = f" AND {dev} IN (SELECT DeviceId FROM {self.requested})" if self.requested else ''
        asked_p = f" WHERE DeviceId IN (SELECT DeviceId FROM {self.requested})" if self.requested else ''
        known = self.cursor.execute(f"SELECT min(Position) FROM temp.atspm_positions{asked_p}").fetchall()[0][0]
        known = None if known is None else pd.Timestamp(known)
        floor = min([t for t in (start, known) if t is not None], default=None)
        if self.fresh:     # every device read from its own lead-in before the recalculation's start, with no state
            self._fresh_positions(ref, dev, stamp, bin_size, new_days)
            floor = pd.Timestamp(self.cursor.execute("SELECT min(Position) FROM temp.atspm_positions").fetchall()[0][0])
        if self.seen is not None and not self.fresh:
            # a later part of run(): the devices and their last events as the first part found them (new devices have positions now)
            self.cursor.register('atspm_seen_in', self.seen)
            self.cursor.execute("CREATE OR REPLACE TEMP TABLE atspm_seen AS SELECT * FROM atspm_seen_in")
            self.cursor.unregister('atspm_seen_in')
            self.seen_found = self.seen     # and for the part after this one
        else:
            self._scan_seen(ref, dev, stamp, start, end, floor, asked, new_days)
            if not self.fresh:
                self.seen_found = self.cursor.execute("SELECT * FROM temp.atspm_seen").df()
        if self.recalc is None and self._exists(PROGRESS_TABLE):
            # a recalculation of theirs was cut short: they wait until it is finished (run() and recalculate() finish it first)
            self.cursor.execute(f"""DELETE FROM temp.atspm_seen WHERE CAST(DeviceId AS VARCHAR) IN
                                    (SELECT DeviceId FROM {self.target(PROGRESS_TABLE)})""")
        # Parts on a fixed grid of max_hours: devices at different positions end their reads at the same edge and are read together.
        # A recalculation's first read (from its lead-in) goes on to the first edge past its start.
        minutes = None if max_hours is None else int(max_hours * 60)
        base = 'lo'
        if self.fresh and self.recalc.get('start') is not None:
            base = f"greatest(lo, TIMESTAMP '{pd.Timestamp(self.recalc['start'])}')"
        edge = '' if minutes is None else f"time_bucket(INTERVAL ({minutes}) MINUTE, {base}) + INTERVAL ({minutes}) MINUTE"
        hi = f"least(hi0, {edge})" if edge else 'hi0'
        more = f"hi0 > {edge}" if edge else 'false'
        start_sql = 'NULL::TIMESTAMP' if start is None else f"TIMESTAMP '{start}'"
        self.cursor.execute(f"""CREATE OR REPLACE TEMP TABLE atspm_plan AS
            WITH d AS (SELECT s.DeviceId, coalesce(p.Position, {start_sql}, time_bucket({b}, s.a)) AS lo,
                              least(TIMESTAMP '{end}', time_bucket({b}, s.z + INTERVAL 1 SECOND)) AS hi0
                       FROM temp.atspm_seen s LEFT JOIN temp.atspm_positions p ON p.DeviceId = s.DeviceId)
            SELECT DeviceId AS atspm_dev, lo AS atspm_lo, {hi} AS atspm_hi, {more} AS atspm_more FROM d WHERE lo < hi0""")
        if self.recalc is not None and self.recalc.get('caps'):     # each device's read stops at its cap (ids as the caller gave them)
            caps = pd.DataFrame({'DeviceId': [str(d) for d in self.recalc['caps']], 'Cap': [pd.Timestamp(t) for t in self.recalc['caps'].values()]})
            self.cursor.register('atspm_caps_in', caps)
            self.cursor.execute("""UPDATE temp.atspm_plan p SET atspm_hi = least(p.atspm_hi, c.Cap) FROM atspm_caps_in c
                                    WHERE c.DeviceId = CAST(p.atspm_dev AS VARCHAR)""")
            self.cursor.unregister('atspm_caps_in')
            self.cursor.execute("DELETE FROM temp.atspm_plan WHERE atspm_hi <= atspm_lo")
        # One part reads the devices whose reads end at the same bin, the earliest first: every device of a part has its events up to
        # that bin, where its results stop (results_end.sql). The others are read by run()'s next parts.
        groups = self.cursor.execute("SELECT count(DISTINCT atspm_hi) FROM temp.atspm_plan").fetchall()[0][0]
        self.cursor.execute("DELETE FROM temp.atspm_plan WHERE atspm_hi > (SELECT min(atspm_hi) FROM temp.atspm_plan)")
        self.cursor.execute("CREATE OR REPLACE TEMP TABLE atspm_devices AS SELECT atspm_dev AS DeviceId FROM temp.atspm_plan")
        lo, hi, n, more = self.cursor.execute("SELECT min(atspm_lo), max(atspm_hi), count(*), bool_or(atspm_more) FROM temp.atspm_plan").fetchall()[0]
        self.more = bool(more) or groups > 1
        self.planned = [r[0] for r in self.cursor.execute("SELECT DeviceId FROM temp.atspm_devices").fetchall()]
        if self.fresh and self.fresh_spec is not None:
            if n:
                self._make_fresh_state(ref, dev, stamp, bin_size)
            else:
                self.cursor.execute(f"""CREATE OR REPLACE TEMP TABLE atspm_fresh_state (TimeStamp TIMESTAMP, DeviceId {device_type},
                                        EventId SMALLINT, Parameter SMALLINT, IsValid BOOLEAN)""")
        v_print(f"{n} devices with new events", self.verbose, 2)
        return None if n == 0 else (pd.Timestamp(lo), pd.Timestamp(hi))

    def _scan_seen(self, ref, dev, stamp, start, end, floor, asked, new_days):
        """temp.atspm_seen (DeviceId, a, z): each device's first and last event to read. run() scans once, in its first part; its
        later parts reuse what it found (see make_plan)."""
        # Each device's last event, looked for from its own position however old (and from start for devices with no state): one
        # scan from the oldest position, which the TimeStamp zone maps prune to, up to an hour past end (an event at or after end is
        # all a device needs to have reached end). A device found there with no state starts at its first event, however old.
        since = ('' if floor is None else f" AND {stamp} >= TIMESTAMP '{floor}'") + f" AND {stamp} < TIMESTAMP '{end + pd.Timedelta(hours=1)}'"
        self.cursor.execute(f"""CREATE OR REPLACE TEMP TABLE atspm_seen AS SELECT {dev} AS DeviceId, min({stamp})::TIMESTAMP AS a,
            max({stamp})::TIMESTAMP AS z FROM {ref} WHERE {stamp} IS NOT NULL AND {dev} IS NOT NULL{since}{asked} GROUP BY 1""")
        if start is None and floor is not None and not self.fresh:
            # devices with no state start at their first event, however old: those seen above, and those with events in the new_days
            # (max_days_old) before end that lie before the oldest position (a signal offline at the first run, its history late)
            older = end - pd.Timedelta(days=new_days)
            extra = '' if older >= floor else f"""UNION SELECT DISTINCT {dev} FROM {ref} WHERE {stamp} >= TIMESTAMP '{older}'
                AND {stamp} < TIMESTAMP '{floor}' AND {dev} IS NOT NULL{asked}"""
            self.cursor.execute(f"""CREATE OR REPLACE TEMP TABLE atspm_new AS SELECT * FROM (SELECT DeviceId FROM temp.atspm_seen {extra})
                n WHERE NOT EXISTS (SELECT 1 FROM temp.atspm_positions p WHERE p.DeviceId = n.DeviceId)""")
            if self.cursor.execute("SELECT count(*) FROM temp.atspm_new").fetchall()[0][0]:
                self.cursor.execute("DELETE FROM temp.atspm_seen WHERE DeviceId IN (SELECT DeviceId FROM temp.atspm_new)")
                self.cursor.execute(f"""INSERT INTO temp.atspm_seen SELECT {dev}, min({stamp})::TIMESTAMP, max({stamp})::TIMESTAMP FROM {ref}
                    WHERE {stamp} IS NOT NULL AND {stamp} < TIMESTAMP '{end + pd.Timedelta(hours=1)}'
                      AND {dev} IN (SELECT DeviceId FROM temp.atspm_new) GROUP BY 1""")

    def _fresh_positions(self, ref, dev, stamp, bin_size, days):
        """recalculate()'s first read of each device: from its lead-in before start (recalc['lo']), or earlier, from its fifth-last bin
        with events (EventId <= 218, as has_data counts them) before start, so has_data remembers four whole bins with events as one
        run would (the fifth holds the event a gap into the fourth runs from), however long the device was silent before start, up to
        the days (max_days_old) a run keeps a signal. Looked for in widening spans: most devices are found in the first."""
        b = f"INTERVAL '{int(bin_size)} minutes'"
        lo, start = pd.Timestamp(self.recalc['lo']), pd.Timestamp(self.recalc['start'])
        self.cursor.execute(f"""CREATE OR REPLACE TEMP TABLE atspm_fresh_lo AS
            SELECT DeviceId, TIMESTAMP '{lo}' AS Lo, NULL::TIMESTAMP AS Earliest, false AS Found FROM {self.requested}""")
        event = _quote_identifier(self.raw_found['EventId'])
        spans = [lo - pd.Timedelta(minutes=5 * bin_size), start - pd.Timedelta(days=1), start - pd.Timedelta(days=days)]
        for since in sorted({t for t in spans if t < start}, reverse=True):
            if not self.cursor.execute("SELECT count(*) FROM temp.atspm_fresh_lo WHERE NOT Found").fetchall()[0][0]:
                break
            self.cursor.execute(f"""UPDATE temp.atspm_fresh_lo f SET Lo = least(f.Lo, c.Bin5), Earliest = c.First, Found = c.Bin5 IS NOT NULL
                FROM (SELECT DeviceId, max(Bin) FILTER (WHERE K = 5) AS Bin5, min(Bin) AS First FROM (
                        SELECT DeviceId, Bin, row_number() OVER (PARTITION BY DeviceId ORDER BY Bin DESC) AS K FROM (
                            SELECT DISTINCT {dev} AS DeviceId, time_bucket({b}, {stamp}) AS Bin FROM {ref}
                            WHERE {stamp} >= TIMESTAMP '{since}' AND {stamp} < TIMESTAMP '{start}' AND {event} <= 218
                              AND {dev} IN (SELECT DeviceId FROM temp.atspm_fresh_lo WHERE NOT Found)))
                      GROUP BY 1) c
                WHERE c.DeviceId = f.DeviceId AND NOT f.Found""")
        # fewer than five bins with events in the days: from the first of them
        self.cursor.execute("UPDATE temp.atspm_fresh_lo SET Lo = least(Lo, Earliest) WHERE NOT Found AND Earliest IS NOT NULL")
        self.cursor.execute("""CREATE OR REPLACE TEMP TABLE atspm_positions AS
            SELECT f.DeviceId, f.Lo AS Position, p.Measures_Position, p.Health_Position
            FROM temp.atspm_fresh_lo f LEFT JOIN temp.atspm_positions p ON p.DeviceId = f.DeviceId""")

    def convert_legacy_health_state(self):
        """A health_state written by atspm-detector before 2.2.0 holds one set of markers for all signals (rows with no DeviceId): each
        of its signals takes them, which is where each one was, as atspm-detector converts a state it is given."""
        if not self._exists('health_state'):
            return
        hs = self.target('health_state')
        if not self.cursor.execute(f"SELECT count(*) FROM {hs} WHERE DeviceId IS NULL").fetchall()[0][0]:
            return
        markers = ', '.join(str(m) for m in HEALTH_MARKERS)
        self.cursor.execute("BEGIN TRANSACTION")
        try:
            self.cursor.execute(f"""INSERT INTO {hs} BY NAME SELECT g.TimeStamp, d.DeviceId, g.EventId,
                    CASE WHEN g.EventId = {HEALTH_MARKERS[3]} THEN 1 ELSE 0 END AS Parameter, g.Value
                FROM (SELECT * FROM {hs} WHERE DeviceId IS NULL AND EventId IN ({markers})) g
                CROSS JOIN (SELECT DISTINCT DeviceId FROM {hs} WHERE DeviceId IS NOT NULL) d
                WHERE g.EventId = {HEALTH_MARKERS[3]}
                   OR d.DeviceId NOT IN (SELECT DeviceId FROM {hs} WHERE EventId = g.EventId AND DeviceId IS NOT NULL)""")
            self.cursor.execute(f"DELETE FROM {hs} WHERE DeviceId IS NULL")
            self.cursor.execute("COMMIT")
        except Exception:
            self.cursor.execute("ROLLBACK")
            raise
        v_print("health_state from before atspm-detector 2.2.0 converted to one state per signal", self.verbose)

    def _exists(self, table, schema=None):
        return self.cursor.execute("SELECT count(*) FROM duckdb_tables() WHERE database_name = ? AND schema_name = ? AND table_name = ?",
                                   [self.app_db, schema or self.schema, table]).fetchall()[0][0] > 0

    def state(self, table):
        """Last run's state of the devices to run, or '' for a first run."""
        if not self._exists(table) or self.fresh:
            return ''
        devices = f" WHERE DeviceId IN (SELECT DeviceId FROM {self.devices_table})" if self.devices_table else ''
        return TableSource(f"(SELECT * FROM {self.target(table)}{devices})", f'{self.schema}.{table}')

    def relation(self, table):
        """A relation on the cursor of the rows of the devices to run in a table of the schema, for atspm-detector; None if there is none."""
        if not self._exists(table) or self.fresh:
            return None
        devices = f" WHERE DeviceId IN (SELECT DeviceId FROM {self.devices_table})" if self.devices_table else ''
        return self.cursor.sql(f"SELECT * FROM {self.target(table)}{devices}")

    def det_past(self):
        """health_det_history of the devices to run, for a recalculation too, which else starts with no state: the counts of the days
        before it are what its checks judge the detectors against. A chain (recalculate()) reads the live schema's and its own."""
        schemas = [s for s in dict.fromkeys(((self.recalc or {}).get('past'), self.schema)) if s and self._exists(DET_HISTORY_TABLE, s)]
        if not schemas:
            return None
        devices = f" WHERE DeviceId IN (SELECT DeviceId FROM {self.devices_table})" if self.devices_table else ''
        return self.cursor.sql(' UNION ALL BY NAME '.join(f"SELECT * FROM {self._quoted(s, DET_HISTORY_TABLE)}{devices}" for s in schemas))

    def fresh_state(self, detector_days=None, coordination_days=None, ped_days=None, open_before=False, marker=False):
        """recalculate(): the state a read with no state starts from, as the runs that wrote the rows had it, each device's from before
        its own read (its atspm_lo, see make_plan): each detector's last actuation (956) in the detector_days before, for actuations'
        fill_in_missing; each device's last pattern, cycle length, actual cycle length and actual offset (931 to 934, from events 131,
        132, 316 and 318) in the coordination_days before, for coordination_agg and phase_wait; each ped input active in the ped_days
        before, with its last activity (945), its next bin at the read's start (944) and its last press (937), so ped goes on through
        its quiet bins and counts its first press as it did; with open_before (a read that rebuilds the devices' state), the rows of
        their state from before the read still open, so an interval that started before the lead-in is not lost; with marker
        (timeline), the bin before the read as the last bin with data (935), so timeline's gap check starts where the device's read
        does. None or False: left out. Made by make_plan, once the reads are known; '' when there is nothing."""
        self.fresh_spec = dict(detector_days=detector_days, coordination_days=coordination_days, ped_days=ped_days,
                               open_before=open_before and self._exists('unmatched_events'), marker=marker)
        if not any(v not in (None, False) for v in self.fresh_spec.values()):
            self.fresh_spec = None
            return ''
        return TableSource('(SELECT * FROM temp.atspm_fresh_state)', 'state before the read')

    def _make_fresh_state(self, ref, dev, stamp, bin_size):
        """temp.atspm_fresh_state, from fresh_state's spec and the plan's reads."""
        spec = self.fresh_spec
        event, parameter = _quote_identifier(self.raw_found['EventId']), _quote_identifier(self.raw_found['Parameter'])
        lo_min, lo_max = self.cursor.execute("SELECT min(atspm_lo), max(atspm_lo) FROM temp.atspm_plan").fetchall()[0]
        parts = []

        def before(days, events):
            """The raw events of these ids of each planned device in the days before its read (the TimeStamp bounds for the zone maps)."""
            a = pd.Timestamp(lo_min) - pd.Timedelta(days=days)
            return f"""(SELECT r.* FROM {ref} r JOIN temp.atspm_plan p ON p.atspm_dev = r.{dev}
                WHERE r.{event} IN ({events}) AND r.{stamp} >= TIMESTAMP '{a}' AND r.{stamp} < TIMESTAMP '{pd.Timestamp(lo_max)}'
                  AND r.{stamp} >= p.atspm_lo - INTERVAL ({int(days * 1440)}) MINUTE AND r.{stamp} < p.atspm_lo)"""
        if spec['detector_days'] is not None:
            parts.append(f"""SELECT max({stamp})::TIMESTAMP AS TimeStamp, {dev} AS DeviceId, 956::SMALLINT AS EventId, {parameter}::SMALLINT AS Parameter,
                TRUE AS IsValid FROM {before(spec['detector_days'], '82')} GROUP BY {dev}, {parameter}""")
        if spec['coordination_days'] is not None:
            # as coordination_agg keeps them: the last value of each, by time and then the highest (a 0 too)
            parts.append(f"""SELECT max({stamp})::TIMESTAMP AS TimeStamp, {dev} AS DeviceId,
                       (CASE {event} WHEN 131 THEN 931 WHEN 132 THEN 932 WHEN 316 THEN 933 ELSE 934 END)::SMALLINT AS EventId,
                       arg_max({parameter}, ({stamp}, {parameter}))::SMALLINT AS Parameter, TRUE AS IsValid
                FROM {before(spec['coordination_days'], '131, 132, 318')} GROUP BY {dev}, {event}""")
            # The actual cycle (933): MAXTIME logs no 316 while free, so a programmed cycle of 0 (132) sets it to 0, and wins over
            # a 316 at the same time.
            parts.append(f"""SELECT max({stamp})::TIMESTAMP AS TimeStamp, {dev} AS DeviceId, 933::SMALLINT AS EventId,
                       arg_max(CASE WHEN {event} = 316 THEN {parameter} ELSE 0 END, ({stamp}, {event} = 132))::SMALLINT AS Parameter,
                       TRUE AS IsValid
                FROM {before(spec['coordination_days'], '132, 316')} WHERE {event} = 316 OR {parameter} = 0 GROUP BY {dev}
                HAVING bool_or({event} = 316)""")
        if spec['ped_days'] is not None:
            ped = before(spec['ped_days'], '21, 67, 90')
            inputs = f"SELECT max({stamp})::TIMESTAMP AS TimeStamp, {dev} AS DeviceId, {parameter}::SMALLINT AS Parameter FROM {ped} GROUP BY {dev}, {parameter}"
            parts.append(f"""SELECT TimeStamp, DeviceId, 945::SMALLINT AS EventId, Parameter, TRUE AS IsValid FROM ({inputs})
                UNION ALL SELECT p.atspm_lo, i.DeviceId, 944::SMALLINT, i.Parameter, TRUE FROM ({inputs}) i JOIN temp.atspm_plan p ON p.atspm_dev = i.DeviceId
                UNION ALL SELECT max({stamp})::TIMESTAMP, {dev}, 937::SMALLINT, {parameter}::SMALLINT, TRUE FROM {ped} WHERE {event} = 90
                GROUP BY {dev}, {parameter}""")
        if spec['open_before']:
            parts.append(f"""SELECT s.TimeStamp, s.DeviceId, s.EventId, s.Parameter, s.IsValid FROM {self.target('unmatched_events')} s
                JOIN temp.atspm_plan p ON p.atspm_dev = s.DeviceId WHERE s.TimeStamp < p.atspm_lo AND s.EventId NOT {STATE_EVENT_IDS}""")
        if spec['marker']:
            parts.append(f"""SELECT atspm_lo - INTERVAL '{int(bin_size)} minutes', atspm_dev, 935::SMALLINT, 0::SMALLINT, TRUE FROM temp.atspm_plan""")
        self.cursor.execute("CREATE OR REPLACE TEMP TABLE atspm_fresh_state AS " + ' UNION ALL '.join(f'({q})' for q in parts))

    def open_before(self, table):
        """recalculate() rebuilding the devices' state: the rows of their state in this table from before each one's read (an interval
        or cycle still open that started before the lead-in, which the read cannot see start), carried into the rebuilt state as one
        run would have them; '' when there is no such table."""
        if not self._exists(table):
            return ''
        return TableSource(f"""(SELECT s.* FROM {self.target(table)} s JOIN temp.atspm_plan p ON p.atspm_dev = s.DeviceId
            WHERE s.TimeStamp < p.atspm_lo)""", f'{self.schema}.{table} before the read')

    def health_through(self):
        """Each device's events are all in up to the end of its read (atspm_hi), for detector_health's complete_through."""
        return self.cursor.sql("SELECT atspm_dev AS DeviceId, atspm_hi AS Through FROM temp.atspm_plan")

    # ---- the commit

    def work_tables(self):
        return [r[0] for r in self.cursor.execute(
            "SELECT table_name FROM duckdb_tables() WHERE database_name = current_database() AND schema_name = 'main'").fetchall()]

    def _ensure(self, table):
        """The schema's table for a work table, made with its columns, or given the columns it lacks."""
        target = self.target(table)
        if not self._exists(table):
            self.cursor.execute(f"CREATE TABLE {target} AS SELECT * FROM {_quote_identifier(table)} LIMIT 0")
            return target
        have = {r[0].lower() for r in self.cursor.execute(f"DESCRIBE SELECT * FROM {target}").fetchall()}
        for column, column_type, *_ in self.cursor.execute(f"DESCRIBE {_quote_identifier(table)}").fetchall():
            if column.lower() not in have:
                self.cursor.execute(f"ALTER TABLE {target} ADD COLUMN {_quote_identifier(column)} {column_type}")
        return target

    def create_missing(self, state_tables, outputs=()):
        """The schemas and the tables the run will write, made empty before the run's transaction. DuckDB 2.0.0 reads a table created and
        filled with a row group or more (122,880 rows) in one transaction as empty on that connection until a CHECKPOINT; a table made
        beforehand and filled in the transaction reads right. A run that then fails leaves such a table empty, which reads as none."""
        for schema, tables in ((self.schema, state_tables), (self.output_schema, outputs)):
            self.cursor.execute(f"CREATE SCHEMA IF NOT EXISTS {self.schema_ref(schema)}")
            for table in tables:
                if not self._exists(table, schema):
                    self.cursor.execute(f"CREATE TABLE {self._quoted(schema, table)} AS SELECT * FROM {_quote_identifier(table)} LIMIT 0")

    def create_progress(self, schema):
        """The table of recalculations in progress in the devices' own schema (a chain's parts have one of their own), made before the
        run's transaction (see create_missing)."""
        self.cursor.execute(f"CREATE SCHEMA IF NOT EXISTS {self.schema_ref(schema)}")
        self.cursor.execute(f"""CREATE TABLE IF NOT EXISTS {self._quoted(schema, PROGRESS_TABLE)} (DeviceId VARCHAR, Start TIMESTAMP, "End" TIMESTAMP,
            Mode VARCHAR, LeadIn DOUBLE, LeadOut DOUBLE, MaxHours DOUBLE, Token VARCHAR)""")

    def write_progress(self, record):
        """recalculate(): this part's devices are being recalculated (record: token, start, end, mode, lead_in, lead_out, max_hours),
        on the run's transaction, so the first rows it replaces and the record are committed together."""
        target = self._quoted(record['schema'], PROGRESS_TABLE)
        self.cursor.execute(f"""DELETE FROM {target} WHERE DeviceId IN (SELECT CAST(DeviceId AS VARCHAR) FROM {self.devices_table})""")
        self.cursor.execute(f"""INSERT INTO {target} SELECT CAST(DeviceId AS VARCHAR), ?, ?, ?, ?, ?, ?, ? FROM {self.devices_table}""",
                            [pd.Timestamp(record['start']).to_pydatetime(), pd.Timestamp(record['end']).to_pydatetime(), record['mode'],
                             float(record['lead_in']), float(record['lead_out']),
                             None if record['max_hours'] is None else float(record['max_hours']), record['token']])

    def append(self, table, state=False):
        """An output into its table of the output schema, by name and cast to the table's types (see the module docstring); state=True:
        history into the state's schema."""
        schema = self.schema if state else self.output_schema
        target = self._ensure(table) if schema == self.schema else self._quoted(schema, table)
        mine = self.cursor.execute(f"DESCRIBE {_quote_identifier(table)}").fetchall()
        theirs = self.cursor.execute("""SELECT column_name, data_type, is_nullable, column_default IS NOT NULL FROM duckdb_columns()
            WHERE database_name = ? AND schema_name = ? AND table_name = ? ORDER BY column_index""", [self.app_db, schema, table]).fetchall()
        types = {c.lower(): t for c, t, *_ in mine}
        have = {c.lower(): (c, t, nullable, default) for c, t, nullable, default in theirs}
        left_out = [c for c, *_ in mine if c.lower() not in have]
        if left_out:
            v_print(f"{schema}.{table} has no columns {left_out}: they are not written", self.verbose)
        needed = [c for c, _, nullable, default in theirs if not nullable and not default and c.lower() not in types]
        if needed:
            raise ValueError(f"{schema}.{table} needs columns {needed} that atspm's {table} does not have")
        columns, values = [], []
        for c, _, *_ in mine:
            if c.lower() not in have:
                continue
            name, target_type, _, _ = have[c.lower()]
            value = _quote_identifier(c)
            if types[c.lower()].upper() in FLOAT_TYPES:
                value = f"CASE WHEN isnan({value}) THEN NULL ELSE {value} END"
            columns.append(_quote_identifier(name))
            values.append(f"CAST({value} AS {target_type}) AS {_quote_identifier(name)}")
        if not columns:
            return
        order = next((f' ORDER BY {_quote_identifier(have[c.lower()][0])}' for c in ('TimeStamp', 'StartTime') if c.lower() in types and c.lower() in have), '')
        rows = f"SELECT {', '.join(values)} FROM {_quote_identifier(table)}"
        not_null = [_quote_identifier(have[c.lower()][0]) for c, *_ in mine if c.lower() in have and not have[c.lower()][2]]
        if not_null:
            ok = ' AND '.join(f"{c} IS NOT NULL" for c in not_null)
            dropped = self.cursor.execute(f"SELECT count(*) FROM ({rows}) WHERE NOT ({ok})").fetchall()[0][0]
            if dropped:
                self.dropped[table] = self.dropped.get(table, 0) + dropped
                v_print(f"{schema}.{table}: {dropped} rows left out with NULL in a NOT NULL column", self.verbose)
            rows = f"SELECT * FROM ({rows}) WHERE {ok}"
        self.cursor.execute(f"INSERT INTO {target} ({', '.join(columns)}) SELECT * FROM ({rows}){order}")

    def replace_state(self, table):
        target = self._ensure(table)
        devices = f" WHERE DeviceId IN (SELECT DeviceId FROM {self.devices_table})" if self.devices_table else ''
        self.cursor.execute(f"DELETE FROM {target}{devices}")
        self.cursor.execute(f"INSERT INTO {target} BY NAME SELECT * FROM {_quote_identifier(table)}")

    def _recalc_time(self, table):
        """A table's time column for recalculate(): its TimeStamp, else its StartTime (timeline's intervals by their start)."""
        columns = {r[0].lower(): r[0] for r in self.cursor.execute(f"DESCRIBE {_quote_identifier(table)}").fetchall()}
        time = next((columns[c] for c in ('timestamp', 'starttime') if c in columns), None)
        return time if time is not None and 'deviceid' in columns else None

    def _window(self, column):
        start, end = self.recalc['start'], self.recalc['end']
        return f"{column} >= TIMESTAMP '{start}'" + ('' if end is None else f" AND {column} < TIMESTAMP '{end}'")

    def recalc_keep_window(self, tables):
        """recalculate(): the outputs keep only rows in the recalculation's window (before the transaction: it writes the work database)."""
        for table in tables:
            time = self._recalc_time(table)
            if time is not None:
                t = _quote_identifier(time)
                self.cursor.execute(f"DELETE FROM {_quote_identifier(table)} WHERE {t} IS NULL OR NOT ({self._window(t)})")

    def recalc_clear_window(self, tables):
        """recalculate(): the app's rows of its devices that this part replaces are deleted from these output tables, on the run's
        transaction. recalc['clear'] = (from, to): the rows of a table with a TimeStamp (or a StartTime and no EndTime) in that span
        (to None: on), within the recalculation's window. A table of intervals (an EndTime: timeline) loses its rows in the window
        that end inside this part's read (see below); an interval that ends past the last read keeps its row, as the read cannot
        know its end."""
        lo, hi = self.recalc['clear']
        for table in tables:
            if not self._exists(table, self.output_schema):
                continue
            theirs = {r[0].lower(): (r[0], r[1]) for r in self.cursor.execute("""SELECT column_name, data_type FROM duckdb_columns()
                WHERE database_name = ? AND schema_name = ? AND table_name = ?""", [self.app_db, self.output_schema, table]).fetchall()}
            time = next((theirs[c][0] for c in ('timestamp', 'starttime') if c in theirs), None)
            if time is None or 'deviceid' not in theirs:
                continue
            target = self._quoted(self.output_schema, table)
            t, d = _quote_identifier(time), _quote_identifier(theirs['deviceid'][0])
            mine = f"{d} IN (SELECT DeviceId FROM {self.devices_table})"
            if 'endtime' in theirs:
                # Intervals by their end (an instant by its stamp): each part takes the rows that end inside its read (after the device's atspm_lo, the end
                # of the part before; the first part, all) and keeps those ending past it, which a later part writes again or, past
                # the last read, the read cannot know. A part's own rows end by its read, so no later part deletes them.
                # 'open_after': a read that goes on to the state (reaching the position) deletes every row up to there at once,
                # so the app's rows match the state it commits at each part.
                e = _quote_identifier(theirs['endtime'][0])
                if 'eventclass' in theirs:      # an instant's end is only its cushion: the part that reads its stamp writes it
                    from .signal_data_processor import INSTANT_EVENT_CLASSES
                    e = f"(CASE WHEN {_quote_identifier(theirs['eventclass'][0])} IN {INSTANT_EVENT_CLASSES} THEN {t} ELSE {e} END)"
                plan = f"(SELECT p.{{}} FROM temp.atspm_plan p WHERE p.atspm_dev = {d})"
                upto = (f"TIMESTAMP '{self.recalc['open_after']}'" if self.recalc.get('open_after') is not None
                        else plan.format('atspm_hi'))
                after = '' if self.fresh else f" AND coalesce({e} > {plan.format('atspm_lo')}, false)"
                self.cursor.execute(f"""DELETE FROM {target} WHERE {self._window(t)} AND {mine}{after}
                    AND NOT coalesce({e} > {upto}, false)""")
                continue
            span = f"{t} >= TIMESTAMP '{lo}'" + ('' if hi is None else f" AND {t} < TIMESTAMP '{hi}'")
            self.cursor.execute(f"DELETE FROM {target} WHERE {self._window(t)} AND {span} AND {mine}")

    def drop_device_history(self, tables):
        """recalculate() rebuilding a state: the devices' old detector_health history goes, on the run's transaction."""
        for table in tables:
            if self._exists(table):
                self.cursor.execute(f"DELETE FROM {self.target(table)} WHERE DeviceId IN (SELECT DeviceId FROM {self.devices_table})")

    def keep_listed_history(self):
        """health_rows of the runs health_state lists for their signal, as a whole-day check reads only those."""
        self.cursor.execute(f"""DELETE FROM {self.target(HISTORY_TABLE)}
            WHERE (DeviceId, Run) NOT IN (SELECT DeviceId, Value::BIGINT FROM {self.target('health_state')} WHERE EventId = {HEALTH_RUN_ID})""")

    def keep_recent_history(self, table, days):
        """The rows of health_ped_history or health_det_history of the last `days` before each signal's last bin (the look-back and
        the window); the rest is deleted."""
        self.cursor.execute(f"""DELETE FROM {self.target(table)} USING (
            SELECT DeviceId, max(TimeStamp) - INTERVAL ({int(days)}) DAY AS cut FROM {self.target('health_state')}
            WHERE EventId = {HEALTH_BINS_THROUGH} GROUP BY 1) c
            WHERE {table}.DeviceId = c.DeviceId AND {table}.TimeStamp < c.cut""")

    # ---- leaving

    def close(self):
        """Back to the app's database, everything attached detached, the cursor closed. The app's connection stays open."""
        cursor, self.cursor = self.cursor, None
        if cursor is None:
            return
        try:
            try:
                cursor.execute("ROLLBACK")
            except Exception:
                pass
            cursor.execute(f"USE {_quote_identifier(self.app_db)}")
            attached = {r[0] for r in cursor.execute("SELECT database_name FROM duckdb_databases()").fetchall()}
            # atspm-detector's live stores (fixed names), should this run's failed detector_health have left them; a store another
            # run attached before this one began stays
            live = {'health_store', 'health_check'} - getattr(self, 'attached_before', set())
            for name in (self.work_db, self.raw_store, *sorted(live)):
                if name in attached:
                    cursor.execute(f"DETACH {_quote_identifier(name)}")
        finally:
            cursor.close()
