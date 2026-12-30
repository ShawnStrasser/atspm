# Integrating atspm into an app

This guide is for apps that keep their signal data in DuckDB. You pass `atspm` your connection and an end time, and it reads the events and detector config from your tables. It writes the results to your tables or its own, keeps its state in a schema of its own, and goes on from that state, device by device, on the next run. Your app only needs to call it.

Apps that hold data in pandas can keep passing DataFrames as before. See the README's [Usage Example](../README.md#usage-example).

## What your database needs

**Raw events:** a table or view with these columns:

| Column | Type | Notes |
|---|---|---|
| `TimeStamp` | TIMESTAMP | Local controller time |
| `DeviceId` | any | The same type everywhere, including in the config |
| `EventId` | integer | Indiana hi-res event code |
| `Parameter` | integer | |

`atspm` also accepts common variants of these names, such as `SignalId`, `EventCode` and `EventParam`. Extra columns are ignored.

**Detector config:** a table or view with `DeviceId`, `Phase`, `Parameter` (the detector channel) and `Function` (`Advance`, `Presence`, `Count`, `Yellow_Red`, ...). The optional columns are:
- `DistanceFromStopBar`, `MPH` and `LatencyCorrection`;
- `Lanes`, `TravelTime` and `RedDepartures`, which the Queue Model reads. [atspm-detector](https://github.com/ShawnStrasser/atspm-detector) can export all three.

**How atspm finds them:** it uses the table or view named `raw_data` or `detector_config` if one has these columns, and otherwise the only one that does. If several fit, the run raises and names them; pass `raw_data='my_events'` or `detector_config='main.my_config'`. With no config table, a run with measures that need one raises and names them.

## One run

```python
import duckdb
from atspm import SignalDataProcessor

AGGREGATIONS = [
    {'name': 'has_data', 'params': {}},
    {'name': 'actuations', 'params': {'fill_in_missing': True}},
    {'name': 'arrival_on_green', 'params': {'queue_model': True}},   # Queue Model: recommended
    {'name': 'platoon_ratio', 'params': {}},
    {'name': 'approach_delay', 'params': {'queue_model': True}},     # Queue Model delay: recommended
    {'name': 'split_failures', 'params': {'red_time': 5, 'red_occupancy_threshold': 0.80,
                                          'green_occupancy_threshold': 0.70, 'by_approach': True, 'by_cycle': False}},
    {'name': 'timeline', 'params': {'min_duration': 0.2, 'cushion_time': 60}},
    {'name': 'ped', 'params': {'seconds_between_actuations': 15}},
    # ... any others, as in the README
]

app = duckdb.connect('app.duckdb')     # your app's connection

SignalDataProcessor(
    conn=app,
    end='2026-11-19 08:15',            # each device's events before end, from where it was
    bin_size=15,
    remove_incomplete=True,
    controller_type='maxtime',
    aggregations=AGGREGATIONS,
    # start='2026-11-01',              # where a device with no state starts; default: its first event
    # devices=['1001', '1002'],        # default: every device
    # schema='atspm',                  # the state (default)
    # output_schema='main',            # the results; default: schema
    # max_hours=24,                    # a long catch-up in parts, each committed on its own
    # unmatched_event_settings={'max_days_old': 14},   # default
).run()
```

`run()` reads each device's new events, runs every measure, commits the results and the new state, and cleans up. It raises on any error. In that case nothing was written, and you can call it again.

## Scheduling

Call it every `bin_size` minutes, or whenever new events are in, with the time now on the controllers' clock floored to the bin:

```python
import pandas as pd

def run_now(app, bin_minutes=15):
    end = pd.Timestamp.now().floor(f'{bin_minutes}min')
    SignalDataProcessor(conn=app, end=end, bin_size=bin_minutes, remove_incomplete=True,
                        aggregations=AGGREGATIONS, max_hours=24, verbose=0).run()
```

- **Each device on its own:** a device's position is where its last read ended. A run reads its events from there up to the last bin its own events reach (its last event, a second on, floored to the bin), and never at or after `end`. There is no window to plan and no ingest lag to wait out: a device whose events come in late, or after an outage with the controller's buffered history, goes on from where it was when they arrive, and is worked out exactly as if they had come on time. A silent device waits; nothing but its own events moves it on.
- **Clocks:** nothing stamped at or after `end` is read, so a controller clock running ahead moves nothing.
- **On the bin:** `start` and `end` must fall on bin boundaries counted from midnight. Anything else raises.
- **Catch-up:** with `max_hours`, a device reads at most that many hours per part and `run()` goes on part by part, each committed on its own, so memory stays bounded however long the backlog. Parts end on a fixed grid of `max_hours` (24: at midnights), so devices at different positions after an outage are read together, and `run()` looks for the devices and their last events once, in its first part. `run(max_parts=n)` stops after `n` parts and returns whether more remains (also `processor.more`); call `run()` again to go on from the state the last part committed, so your app can take uploads, detector changes or a shutdown between parts. `processor.dropped_rows` sums every part's. Every measure gives the same rows however the runs are cut, so a live run, a catch-up and a recalculation of the same period agree.
- **New devices, old backlogs:** a device with no state starts at `start`, or at its first event, however old. Without `start` it is found when it has events since the oldest position or in the `max_days_old` (14) days before `end` (a signal offline at the first run whose history comes in later); pass `start` for one whose events are all older. Each device is read from its own position however old, so a controller's buffered history fetched days after an outage is read and worked out in full. The run looks for each device's last event from the oldest position on (the `TimeStamp` zone maps skip older row groups); a device whose position stays far back (a controller removed for good) keeps that scan long, so once it is retired call `atspm.forget(app, devices, schema='atspm')`: it removes the devices' state and position in one transaction (their outputs stay), and a later run starts them again as new.
- **Calling twice** reads nothing new the second time and writes nothing.
- **One run at a time per database.** Your app can keep reading and writing its own tables during a run.

## Events added later, and recalculating

A run reads each device's events from its position on, so events your app inserts before a device's position (an upload of older data, a re-poll) are not read. Compare what you insert with `atspm.positions(app)` (`DeviceId`, `Position`, `Measures_Position`, `Health_Position`) and work the period out again:

```python
from atspm import positions, recalculate

recalculate(app, devices=['1001'], start='2026-11-02', end='2026-11-03', aggregations=AGGREGATIONS,
            bin_size=15, remove_incomplete=True, controller_type='maxtime')   # the same settings as your runs
```

Do the same after a detector config change. `recalculate` reads each device from `start` less a lead-in, with no state, and replaces only those devices' rows in `[start, end)`. The lead-in is `lead_in_hours` (default 1; with `detector_health` its `horizon_days` and a day), or longer for a device that was quiet before `start`: back to its fifth-last bin with events, up to `max_days_old`, so `has_data` remembers four bins with events as the runs did.
- **A period that reaches a device's position** (`end` at or after it): the device is read on to `end`, its rows from `start` on are replaced (the first part deletes them, so at each part the rows match the state it commits) and its state is rebuilt there, so the next runs go on from it.
- **A period inside the history:** the device is read `lead_out_hours` (default 0.5) past `end`, so the period's last bins are whole, and on (a lead-out twice as long each time) while a cycle, interval or bin that started in the period is still open, up to its position: the period's rows equal those of one unsplit run. Its state stays as it is. A `timeline` interval that started in the period but ends after the read keeps its row, as does one that started before `start`.
- **Short uploads and `detector_health`:** live health writes nothing before a signal's first whole day. A device with no such check after the period (an upload under a day with no events before it) is judged as one window at its end, as a run without `conn` judges it: its bins in the period and the window's findings. Its health then starts again at its next run, so no later check judges the period again.
- **Parts:** a long period goes in parts of `max_hours` (default 24) that carry a state of their own from one to the next (in a schema of the run's, dropped at the end), so the lead-in is read once before the first part and the lead-out once after the last. The first part reads its lead-in and on past `start`, to the first edge of the grid of `max_hours`.
- **Cut short:** a recalculation stopped by an error or a shutdown is recorded in `recalc_progress` with its first part. The next `run()` finishes it first (does it again whole, which is safe: it replaces its window), and so does a `recalculate()` of those devices. If finishing it fails, `run()` warns (`RuntimeWarning`, also `processor.recalculation_error`) and reads none of its devices until it is finished; the other devices run. A recalculation still running in this process refuses its devices to another.
- **All or nothing:** each part deletes the old rows it replaces, adds the new ones and replaces the state where it is rebuilt in one transaction. The list it returns has `dropped_rows`, summed over every part.

## The schema

The state goes to one schema in your database, `atspm` by default, and the results there too unless you pass `output_schema`. `atspm` creates the schemas and tables it needs on the first run.

**Output tables**, one per measure, such as `atspm.arrival_on_green`, `atspm.approach_delay` and `atspm.timeline`:
- Each run adds its new rows.
- **Into your own tables:** with `output_schema='main'`, a table of yours with a measure's name takes its rows by column name, cast to your column types. A float NaN goes in as NULL. A row with NULL in a NOT NULL column is left out, printed and counted in `processor.dropped_rows`, so one bad row does not stop the run. Output columns your table lacks are left out and named; your table is never altered. A NOT NULL column with no default that `atspm` does not write raises before anything is written.
- **Inputs only:** give an aggregation run only as another's input `'keep': False`, for example `{'name': 'arrival_on_green', 'params': {...}, 'keep': False}` for `platoon_ratio`, and its table is not written.
- A bin is written once, by the first run that has all its data, so you never update or deduplicate rows.
- Columns and types are those in the README's [Output Schemas](../README.md#output-schemas). A table is created on the first run that writes it.
- A column added in a newer version is added to the existing table, and older rows read NULL.

**State tables.** `atspm` reads and replaces these itself; your app should not change them:

| Table | Holds |
|---|---|
| `unmatched_events` | Events waiting for a partner, and every measure's unfinished work |
| `sf_unmatched` | `split_failures`' unfinished cycles |
| `health_state` | `detector_health`'s state |
| `health_rows` | `detector_health`'s rows for its whole-day check. Rows the state no longer needs are deleted each run |
| `health_ped_history` | `detector_health`'s ped press counts for the sudden stop against the button's own weeks, kept `horizon_days + ped_history_days + 1` days |
| `health_det_history` | `detector_health`'s hourly counts of each detector, for its rules that judge a detector against its own past, kept `horizon_days + det_history_days + 1` days |
| `device_positions` | Each device's position: the end of its last read |
| `recalc_progress` | Recalculations cut short, until a run or `recalculate()` finishes them; dropped when empty |

- **First run:** with no state tables, a run is a first run.
- **Device subsets:** each run replaces only the state rows of its own devices, so separate runs over separate subsets equal one run over all of them.
- **Two measure lists:** keep each in its own schema. A run raises if its schema's state holds rows of a measure it does not run.

**Reading results:** query the tables as you would any other, for example:

```sql
SELECT DeviceId, Phase, date_trunc('hour', TimeStamp) AS Hour,
       sum(Percent_AOG * Total_Actuations) / sum(Total_Actuations) AS Percent_AOG
FROM atspm.arrival_on_green
GROUP BY ALL;
```

## Atomic runs and your connection

- **All or nothing:** a run (each part, with `max_hours`) adds its outputs and replaces its state in one transaction. A run that fails, or a process that dies, leaves everything as it was before the run.
- **Your connection is left as it was:** the run works on a cursor of your connection, in a private in-memory database, and detaches it at the end. Your tables, default database and settings are untouched, and the connection stays open.
- **Memory and threads:** the run uses your connection's DuckDB settings (`memory_limit`, `threads`, `temp_directory`). Set them there if you need limits.

## detector_health

- **Detectors table:** name your table of [atspm-detector](https://github.com/ShawnStrasser/atspm-detector) answers in `detectors`, for example `'detectors': 'main.detector_answers'`. Leave it out to fall back to `detector_config`.
- **State and history:** they are kept in the schema (`health_state`, `health_rows`, `health_ped_history`, `health_det_history`), so leave the `state`, `history`, `ped_history`, `det_history` and `complete_through` parameters out. Your app needs no state tables or history files of its own.
- **Each signal on its own:** its bins and whole-day checks move on with its own events, as the measures do, so `devices` works, and a signal that reports late gets the rows it would have had on time.
- **The whole-day check** runs by itself at the first run a signal's events pass midnight. `workers` sets how many processes it uses.

## Moving from state your app kept

If your app kept the state itself (DataFrames, files, or tables of its own), move it into the schema once, before the first `conn` run:

```python
from atspm import move_state

move_state(app, schema='atspm',
           unmatched_events='AtspmStateUnmatchedEvents',    # a table of yours, a DataFrame, or a file path
           sf_unmatched='AtspmStateSfUnmatched',
           health_state='DetectorHealthState',
           health_rows='detector_health_history')           # the folder of saved health_rows, one file per run
```

Leave out what you do not have. It moves everything in one transaction, and raises if a table there already has rows (`replace=True` replaces them). A `health_state` from before `atspm-detector` 2.2.0 is converted at the first run. Then drop your own state tables and files, and call runs with `end` only: each device goes on from the state it had.

## Limits

- One `atspm` run at a time per database.
- One measure list per schema.
- `output_dir`, `to_sql` and the file paths of `unmatched_event_settings` do not apply with `conn`, and raise.
