"""recalculate(): a past period of some devices worked out again in conn mode, after their detector config changed or older events
were added.

Each device is read with no state from the period's start less a lead-in, which rebuilds what the measures carry across bins
(lead_in_hours, 1: has_data's four bins of memory; with detector_health, its horizon and a day). Only rows in [start, end) are written, in place of the app's rows
of those devices there, with the state in the same transaction:
- A device whose position is at or before start: it goes on from its state to end, as a run does.
- A period that reaches a device's position (end at or after it, or a device with no state): the read goes on to end, the rows from
  start on are replaced (all deleted by the first part, so the rows match the state each part commits) and the device's state is
  rebuilt there, so later runs go on from it.
- A period inside the history: the read goes lead_out_hours (0.5) past end, so the period's last bins are whole, and on, a lead-out
  twice as long each time, while the chain's state holds a cycle, interval or bin from the period still open (never past the
  device's position, where its live state holds what is open). The state stays as it is. The parts form one chain with a state of its own (a schema of the run's, dropped at the end), as a catch-up does, so the
  lead-in is read once before the first part and the lead-out once after the last. Each part replaces the bins it writes, and the
  intervals (timeline) that end inside its read; an interval that has not ended where the last read stops keeps its row.
- detector_health: live health writes nothing before a signal's first whole day (since its first event). A device the period reaches
  that has had no such check (an upload under a day with no events before it) is judged as one window with no state at its end,
  as a run without conn judges it: its bins in the period and the findings of the window. Its health state is then removed, so its
  health starts again at the next run and no later check judges the period again. Each window is read whole (not in parts of
  max_hours): with max_hours, in batches of as many devices as would read max_hours each.
Intervals that started before start keep their rows. Each part reads at most max_hours (the first also its lead-in, the last its
lead-out) and is committed on its own."""
import os

import pandas as pd

from .conn_mode import positions
from .signal_data_processor import SignalDataProcessor
from .utils import v_print


def recalculate(conn, devices, start, end, *, aggregations, schema='atspm', output_schema=None, raw_data=None, detector_config=None,
                bin_size=15, lead_in_hours=1, lead_out_hours=0.5, max_hours=24, verbose=1, **settings):
    """Works out [start, end) again for these devices on the app's connection, replacing their rows there in the output tables and,
    where the period reaches a device's position, its state (see the module docstring). The other settings are the run's: the same
    aggregations, schema and output_schema as the runs that wrote the rows. Returns the devices whose state moved (rebuilt, or
    carried on to end), a list whose dropped_rows sums every part's rows left out (see SignalDataProcessor.dropped_rows)."""
    start, end = pd.Timestamp(start), pd.Timestamp(end)
    step = pd.Timedelta(minutes=bin_size)
    if end <= start:
        raise ValueError(f"end ({end}) must come after start ({start})")
    for name, t in (('start', start), ('end', end)):
        if (t - t.normalize()) % step:
            raise ValueError(f"{name} ({t}) must fall on a {bin_size}-minute bin")
    devices = list(dict.fromkeys(devices))
    if not devices:
        raise ValueError("recalculate needs the devices to work out again")
    health = next((a.get('params') or {} for a in aggregations if a['name'] == 'detector_health'), None)
    lead_in = pd.Timedelta(hours=lead_in_hours)
    if health is not None:
        lead_in = max(lead_in, pd.Timedelta(days=health.get('horizon_days', 3) + 1))
    common = dict(conn=conn, aggregations=aggregations, schema=schema, output_schema=output_schema, raw_data=raw_data,
                  detector_config=detector_config, bin_size=bin_size, verbose=verbose, **settings)
    pos = {str(d): pd.Timestamp(p) for d, p in positions(conn, schema, bin_size)[['DeviceId', 'Position']].itertuples(index=False)
           if not pd.isna(p)}
    behind = [d for d in devices if str(d) in pos and pos[str(d)] <= start]
    reaching = [d for d in devices if d not in behind and (str(d) not in pos or pos[str(d)] <= end)]
    inside = [d for d in devices if d not in reaching and d not in behind]

    # not yet at start: nothing of the period was written, so the devices simply go on from their state to end
    dropped = {}

    def part(processor):
        done, more, rows = _part(processor)
        for table, n in rows.items():
            dropped[table] = dropped.get(table, 0) + n
        return done, more

    if behind:
        carried = SignalDataProcessor(**common, devices=behind, end=end, max_hours=max_hours)
        carried.run()
        for table, n in carried.dropped_rows.items():
            dropped[table] = dropped.get(table, 0) + n

    # reaching the position: rebuilt from start less the lead-in on to end, the state with it
    left = list(reaching)
    while left:
        processor = SignalDataProcessor(**common, devices=left, end=end, max_hours=max_hours,
                                   _recalc={'lo': start - lead_in, 'caps': {d: end for d in left}, 'start': start, 'end': None, 'state': True,
                                            'clear': (start, None), 'open_after': end, 'drop_history': True})
        done, more = part(processor)
        if not done:
            break
        while more:     # the rest of their way to end goes on from the state just rebuilt, still writing only rows from start on
            more = part(SignalDataProcessor(**common, devices=done, end=end, max_hours=max_hours,
                                             _recalc={'start': start, 'end': None, 'state': True, 'fresh': False}))[1]
        left = _without(left, done)
        v_print(f"recalculate: devices {done} rebuilt from {start}", verbose)

    # live health writes nothing before a signal's first whole day: a short period with no events before it (an upload under a day)
    # is judged instead as one window with no state, at its end, as a run without conn judges it; its health starts again at the
    # next run, so no later check judges that period again
    if health is not None and reaching:
        unjudged = _not_yet_judged(conn, schema, reaching)
        judge = dict(common, aggregations=[a for a in aggregations if a['name'] == 'detector_health'])
        # each window is judged whole, in one read: with max_hours, as many devices at once as read max_hours each (signals are
        # judged each on its own, so the batches do not change the rows)
        hours = (end - start) / pd.Timedelta(hours=1)
        size = max(1, len(unjudged) if not max_hours or hours <= max_hours else int(len(unjudged) * max_hours // hours))
        for at in range(0, len(unjudged), size):
            left = unjudged[at:at + size]
            while left:
                done, _ = part(SignalDataProcessor(**judge, devices=left, end=end, _recalc={
                    'lo': start - lead_in, 'caps': {d: end for d in left}, 'start': start, 'end': None, 'state': False,
                    'clear': (start, None), 'judge': True}))
                if not done:
                    break
                left = _without(left, done)

    # inside the history: one chain of parts carrying a state of their own (a schema dropped at the end), so the lead-in is read once
    # before the first part and the lead-out once after the last; the devices' own state is left alone
    if inside:
        reach = end + pd.Timedelta(hours=lead_out_hours)
        if health is not None:      # the whole-day check of the day the period ends in, at the next midnight
            reach = max(reach, end.ceil('D') + step)
        width = pd.Timedelta(hours=max_hours).ceil(step) if max_hours else reach - start
        edges = sorted(set([e for e in pd.date_range(start, reach, freq=width) if e < reach] + [reach]))
        chain = dict(common, schema=f"atspm_recalc_{os.urandom(4).hex()}", output_schema=output_schema or schema)
        # no part reads past a device's position: what is still open there, its live state holds and a later run writes
        held = {str(d): pos[str(d)] for d in inside}
        try:
            left, first = list(inside), edges[1]
            while left:     # the first part, from start less the lead-in, with no state
                done, _ = part(SignalDataProcessor(**chain, devices=left, end=first, _recalc={
                    'lo': start - lead_in, 'caps': {d: min(first, held[str(d)]) for d in left}, 'start': start, 'end': end, 'state': True,
                    'clear': (start, first)}))
                if not done:
                    break
                left = _without(left, done)
            spans = list(zip(edges[1:-1], edges[2:]))
            out = pd.Timedelta(hours=lead_out_hours).ceil(step) or step
            while True:
                for a, b in spans:      # the next parts go on from the chain's state
                    more = True
                    while more:
                        done, more = part(SignalDataProcessor(**chain, devices=inside, end=b, _recalc={
                            'start': start, 'end': end, 'state': True, 'fresh': False, 'clear': (a, b),
                            'caps': {d: min(b, held[str(d)]) for d in inside}}))
                        if not done:
                            break
                # a cycle or interval that started in the period and is still open at the lead-out writes its rows when it closes:
                # read on, a lead-out twice as long each time, to its close or the device's position
                a = spans[-1][1] if spans else first
                waiting = [d for d in _still_open(conn, chain['schema'], inside, start, end) if held[str(d)] > a]
                if not waiting:
                    break
                inside = waiting
                b = min(a + out, max(held[str(d)] for d in waiting))
                spans, out = [(a, b)], min(out * 2, width) if max_hours else out * 2
        finally:
            with conn.cursor() as cursor:
                cursor.execute(f'DROP SCHEMA IF EXISTS "{chain["schema"]}" CASCADE')
    return Recalculated(reaching + behind, dropped)


# What the chain's state keeps that is not a cycle, interval or bin still to write: each device's last event (936), ped press (937),
# next ped bin and last activity (944, 945), last phase call (955), each detector's last actuation (956), each phase's last green,
# yellow and red end (966 to 968), coordination's plan, cycle and offset (931 to 934) and has_data's memory (970 to 999)
MEMORY = (936, 937, 944, 945, 955, 956, 966, 967, 968, 931, 932, 933, 934)


def _still_open(conn, schema, devices, start, end):
    """The devices whose chain state holds something from the period still open: a cycle, interval or bin a later read writes."""
    with conn.cursor() as cursor:
        tables = [r[0] for r in cursor.execute("""SELECT table_name FROM duckdb_tables() WHERE database_name = current_database()
            AND schema_name = ? AND table_name IN ('unmatched_events', 'sf_unmatched')""", [schema]).fetchall()]
        if not tables:
            return []
        rows = ' UNION '.join(f"""SELECT CAST(DeviceId AS VARCHAR) FROM "{schema}"."{t}" WHERE TimeStamp >= TIMESTAMP '{start}'
            AND TimeStamp < TIMESTAMP '{end}' AND EventId NOT IN ({', '.join(map(str, MEMORY))}) AND NOT (EventId BETWEEN 970 AND 999)"""
                              for t in tables)
        found = {r[0] for r in cursor.execute(rows).fetchall()}
    return [d for d in devices if str(d) in found]


def _without(devices, done):
    """The devices not read yet: those read come back in the app's DeviceId type, which a caller's ids need not have ('1001', 1001)."""
    read = {str(d) for d in done}
    return [d for d in devices if str(d) not in read]


def _not_yet_judged(conn, schema, devices):
    """The devices whose health_state has had no whole-day check that could judge a day: the first needs a whole day since the
    signal's first event (9604), so it is the midnight a day after the first midnight at or after it (9603: the last check)."""
    with conn.cursor() as cursor:
        if not cursor.execute("SELECT count(*) FROM duckdb_tables() WHERE database_name = current_database() AND schema_name = ? "
                              "AND table_name = 'health_state'", [schema]).fetchall()[0][0]:
            return []
        rows = cursor.execute(f"""SELECT CAST(DeviceId AS VARCHAR) FROM "{schema}".health_state
            WHERE CAST(DeviceId AS VARCHAR) IN (SELECT unnest(?::VARCHAR[])) GROUP BY 1
            HAVING max(TimeStamp) FILTER (WHERE EventId = 9603)
                 < date_trunc('day', max(TimeStamp) FILTER (WHERE EventId = 9604) + INTERVAL 1 DAY - INTERVAL 1 MICROSECOND) + INTERVAL 1 DAY""",
            [[str(d) for d in devices]]).fetchall()
    found = {r[0] for r in rows}
    return [d for d in devices if str(d) in found]


class Recalculated(list):
    """The devices whose state moved, with dropped_rows: output table -> rows left out over every part."""

    def __init__(self, devices, dropped_rows):
        super().__init__(devices)
        self.dropped_rows = dropped_rows


def _part(part):
    """One part of a recalculation: (the devices it read, whether more remains, its dropped_rows)."""
    try:
        part.load()
        if part._plan is None:
            return [], False, {}
        done = list(part._conn_mode.planned)
        part.aggregate()
        part.save()
        return done, part._conn_mode.more, dict(part.dropped_rows)
    finally:
        part.close()
