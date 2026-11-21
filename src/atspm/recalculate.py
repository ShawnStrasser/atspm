"""recalculate(): a past period of some devices worked out again in conn mode, after their detector config changed or older events
were added.

Each device is read with no state from the period's start less a lead-in, which rebuilds what the measures carry across bins
(lead_in_hours; with detector_health, also its horizon and a day). Only rows in [start, end) are written, in place of the app's rows
of those devices there, with the state in the same transaction:
- A device whose position is at or before start: it goes on from its state to end, as a run does.
- A period that reaches a device's position (end at or after it, or a device with no state): the read goes on to end, the rows from
  start on are replaced and the device's state is rebuilt there, so later runs go on from it.
- A period inside the history: the read goes lead_out_hours past end, so the period's last bins are whole, and further while an
  interval that started in the period (timeline) is still open, up to the device's position. The state stays as it is.
Intervals that started before start keep their rows. Long periods go in parts of max_hours, each committed on its own."""
import pandas as pd

from .conn_mode import positions
from .signal_data_processor import SignalDataProcessor
from .utils import STATE_EVENT_IDS, v_print


def recalculate(conn, devices, start, end, *, aggregations, schema='atspm', output_schema=None, raw_data=None, detector_config=None,
                bin_size=15, lead_in_hours=2, lead_out_hours=2, max_hours=24, verbose=1, **settings):
    """Works out [start, end) again for these devices on the app's connection, replacing their rows there in the output tables and,
    where the period reaches a device's position, its state (see the module docstring). The other settings are the run's: the same
    aggregations, schema and output_schema as the runs that wrote the rows. Returns the devices whose state moved (rebuilt, or
    carried on to end)."""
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
    if behind:
        SignalDataProcessor(**common, devices=behind, end=end, max_hours=max_hours).run()

    # reaching the position: rebuilt from start less the lead-in on to end, the state with it
    left = list(reaching)
    while left:
        part = SignalDataProcessor(**common, devices=left, end=end, max_hours=max_hours,
                                   _recalc={'lo': start - lead_in, 'caps': {d: end for d in left}, 'start': start, 'end': None, 'state': True})
        done, more = _part(part)
        if not done:
            break
        while more:     # the rest of their way to end goes on from the state just rebuilt, still writing only rows from start on
            more = _part(SignalDataProcessor(**common, devices=done, end=end, max_hours=max_hours,
                                             _recalc={'start': start, 'end': None, 'state': True, 'fresh': False}))[1]
        left = [d for d in left if d not in done]
        v_print(f"recalculate: devices {done} rebuilt from {start}", verbose)

    # inside the history: the period in parts of max_hours, the state left alone
    edges = list(pd.date_range(start, end, freq=pd.Timedelta(hours=max_hours))) if max_hours else [start]
    edges = sorted(set([e for e in edges if e < end] + [end]))
    for a, b in zip(edges[:-1], edges[1:]):
        left, lead_out = list(inside), pd.Timedelta(hours=lead_out_hours)
        while left:
            reach = b + lead_out
            if health is not None:      # the whole-day check of the day the period ends in, at the next midnight
                reach = max(reach, b.ceil('D') + step)
            caps = {d: min(reach, pos[str(d)]) for d in left}
            part = SignalDataProcessor(**common, devices=left, end=max(caps.values()),
                                       _recalc={'lo': a - lead_in, 'caps': caps, 'start': a, 'end': b, 'state': False})
            done, open_ = _part(part, open_from=(a, b), keep_open=lambda ds: all(caps[d] >= pos[str(d)] for d in ds))
            if open_:       # an interval that started in the period is still open: read further
                lead_out *= 2
                continue
            if not done:
                break
            left = [d for d in left if d not in done]
    return reaching + behind


def _part(part, open_from=None, keep_open=None):
    """One part of a recalculation: (the devices it read, whether more remains); with open_from (start, end) it is not saved while
    an interval that started then is still open at the end of its read, unless keep_open says every device's read is at its position."""
    try:
        part.load()
        if part._plan is None:
            return [], False
        done = list(part._conn_mode.planned)
        part.aggregate()
        if open_from is not None and part._table_exists('unmatched_events'):
            a, b = open_from
            n = part.conn.execute(f"""SELECT count(*) FROM unmatched_events WHERE NOT (EventId {STATE_EVENT_IDS})
                                      AND TimeStamp >= TIMESTAMP '{a}' AND TimeStamp < TIMESTAMP '{b}'""").fetchall()[0][0]
            if n and not keep_open(done):
                return done, True
        part.save()
        return done, part._conn_mode.more if open_from is None else False
    finally:
        part.close()
