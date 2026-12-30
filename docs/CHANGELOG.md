# Release Notes

### Unreleased

#### New Features:

- **`split_failures` counts gap-outs and the ones that failed** (new columns `Gap_Outs` and `Gap_Out_Failures`; `Gap_Out` with `by_cycle`), so a premature gap-out is read from its own green, not guessed from the shares of a bin. Needs events 4, 5 and 6 in `raw_data`.
- **`coordination_agg` names the coordinated phases** (new column `CoordPhases`, as `2,6`) from event 152.
- **`detector_health` judges each detector against its own last 28 days in incremental runs** (new table `health_det_history`, new params `det_history`, `det_history_days` and `holidays`). `atspm-detector`'s rules that need a detector's past (counts usual for it at those hours, the lower usual on a holiday, no daily pattern, detection replaced) were off in every run of `atspm`, as nothing carried that past. With conn it is kept in the schema with no change to your app; else append the table to a folder, as `health_ped_history`. `recalculate()` judges against it too. The rules start as the days add up (3 past days of the same kind, 14 for replaced detection). `move_state` takes `health_det_history`. Needs `atspm-detector` 2.4.0.

- **`phase_wait` counts long waits** (new column `TotalLongWaits`, new param `long_wait_multiplier`, default 1.5): a wait of a called phase that was not passed by (not a skip), over `long_wait_multiplier` cycles (never under `skip_multiplier`, the TSP multiplier where a TSP adjustment landed in it). A wait running free (plan 254 at its start or end, or a cycle of 0) is not judged, as a stale cycle length is kept through free running. An app's own `phase_wait` table without the column is left as it is.

#### Breaking Changes:

- **`split_failures` judges each lane by itself, and a phase's cycle fails when any of its lanes fails.** The lanes were judged together, on whenever any lane was on, so one lane could fill the green and another the red, and failures climbed with the number of lanes: at 626 ODOT phases over five weekdays, two lanes failed 4.0% of cycles judged together and 2.4% by lane, three or more 9.5% and 3.8%, with one lane 2.5% either way. `Green_Occupancy` and `Red_Occupancy` are unchanged, still those of all the lanes together.
- **A green that gapped out only fails where the lane stayed on, without a break, for the first `gap_out_on_seconds` after yellow began** (new param, default 8; None turns the test off). A car arriving in yellow after a gap-out made a failure of a green that had room to spare. On 49 ODOT one-lane phases with a 20 to 75 ft zone behind the stop bar, the share of flags whose queue had not cleared went from 72.5% to 89.7%, and 99.9% of those were kept. The test reads events 4, 5 and 6 (a green with none of them is judged like any other); `sf_unmatched` now also holds them for a cycle still open. The split_failures params now have defaults: `red_time` 5, both thresholds 0.80, `by_cycle` False.

- **Ped delay starts at the ped call (45) instead of the button press (90).** The press's `Parameter` is the ped input, which was read as the phase, so where a button calls a phase of another number its presses never met a walk, and a button that calls two phases gave a wait on one. 45 is logged by the controller with the phase, about a tenth of a second after a press that places a new call. Over 7 days of 990 ODOT signals the two agree within a second on 478,504 waits; 45 adds the second phase of a button on two (16,351 waits at 47 signals) and the waits of buttons numbered apart from their phase (4,799 at 28 signals), and 90 had 727 waits a week where the controller placed a call with no press, and 150 where no call was logged. Raw data must now include 45.
- **Ped buttons in `detector_config` keep the press as the call.** A signal with rows of `Function` `Ped` times its waits from the press on each phase its button is configured to, and reads no 45. A press still waiting at the end of a run is carried as synthetic `EventId` 905 with its phase. `detector_health` without `detectors` leaves `Ped` and `Ped_Overlap` rows out, since a ped input's number may equal a detector's.

#### Fixes:

- **`phase_wait` counts a long wait as a skip only when the phase was passed by.** Any wait over 1.5 cycles was a skip, so a signal whose round is longer than the cycle on file counted every phase as skipped while it served each one every round. A skip now also needs the phase's call on during the wait (its last call event a 43, or one within the wait) and come on at most `skip_call_hours` before the wait ends (new param, default 12: a call held on longer is recall, a stuck detector or a lost call end), and another phase of the same ring (1-4, 5-8) green, then green again, meanwhile. A green held at least 3 cycles (and 5 minutes) passes the phase by alone, and a wait during or just after a preempt is not judged. A green whose end was never logged counts at its start only (it made every later wait look passed by). At one agency's 63 signals over 14 days, 3,045 skips became 16; at one signal, 3,687 became 8. Waits and samples are unchanged. The greens, calls and preempts an open wait is judged by are carried as synthetic `EventId` 969, and the cycle in effect as 932.
- **`phase_wait` also counts a skip across the barrier.** The same-ring rule missed a phase passed over while its own ring stayed on the other side of the barrier: a phase on the far side (1, 2, 5, 6 against 3, 4, 7, 8, and so on by eights) green, then green again, during the wait is now a skip too. Two greens in the phase's own ring are not one when a pattern change fell in the wait or the 150 s before it, as the new plan can move the turn to the other side of the main street phase. The change is carried as synthetic `EventId` 969 (`Parameter` 700), so runs cut inside the wait judge it the same.
- **MAXTIME controllers running free no longer keep their last coordinated cycle.** MAXTIME logs its actual cycle (316) only while coordinated, so with `controller_type='maxtime'` `phase_wait` judged skips, and `coordination_agg` filled `ActualCycleLength`, with the last 316 all through free running; `assumed_cycle_length` never applied. A programmed cycle of 0 (132) now starts free running in both, and in the actual cycle carried to the next run (933) and `conn=` mode's state: `phase_wait` uses `assumed_cycle_length`, and `ActualCycleLength` is 0 (it stays NULL where no 316 is ever logged). At one ODOT signal, free overnight after an 88 s cycle, waits of 132 to 138 s, each one free cycle, were counted as skips.
- **`live=True` no longer shows a flashing don't walk with no walk after it as an invalid ped delay.** That row is kept for the next run only; it was shown as a `Ped Delay` from the flashing don't walk to the end of the data.
- **A green whose end was not logged is no longer a valid `Green` row in `timeline`.** With its end (7) and the start of the phase's next green (1) missing it was drawn to the end of that next green, through its own red clearance and the conflicting phases' greens, which read as a phase conflict. It is now invalid when the phase logged the end of its yellow (9) or its red clearance (10, 11) before that end, the same wherever runs are cut.
- **A silent signal is forgotten all at once after `max_days_old`.** Its rows of `has_data`'s memory are older than its last event and were dropped a run or more earlier; the hours in between then read as Score 1 with no events in them. At ODOT 10 signals in December got up to 3 hours too many.

### Version 3.2.0 (November 20, 2026)

Every measure's rows are unchanged, but for `has_data`'s and `coordination_agg`'s fixes below. Needs `atspm-detector` 2.2.0.

#### Breaking Changes:

- **conn mode: each device goes on from its own position, and `start` is optional.** A run reads each device's events from the end of the last bin its state holds up to the last bin its own events reach, never at or after `end`. A device that reports late goes on from where it was at a later run: nothing is skipped, and no run fails with `raw_data is older than the state` because another device is behind. A silent device waits. A device with no state starts at `start`, or at its first event. A window already run writes nothing instead of raising. Devices with nothing new are not touched. Each device's position (where its last read ended) is kept in the new state table `device_positions`; a state from before is read from its last events. Each device is read from its own position however old, so buffered history fetched after a long outage is read too. Your scheduler only needs `end`.
- **`detector_health` tracks each signal on its own** (`atspm-detector` 2.2.0): its bins and whole-day checks move on with each signal's own events. With conn it runs with `devices` too, and a state from before (one set of markers for all signals) is converted in place at the first run. New params `now`, `complete_through`, `ped_history` and `ped_history_days`; with conn, `complete_through` is each signal's read and `state`, `history`, `ped_history` and `complete_through` are not taken. The new table `health_ped_history` feeds the ped sudden stop against the button's own weeks.
- **A measure that reads the detector config raises without one**, before anything runs, naming the measures (with conn it used to print a line and write no rows).

#### New Features:

- **`output_schema`** (conn): the outputs go to another schema than the state, for example `'main'` to add to your own tables. Rows go in by column name, cast to your column types; a float NaN goes in as NULL; a row with NULL in a NOT NULL column is left out, printed and counted in `processor.dropped_rows` rather than failing the run; output columns your table lacks are left out and named; your table is never altered. Outputs and state still commit in one transaction.
- **`'keep': False`** on an aggregation run only as another's input (`arrival_on_green` for `platoon_ratio`): its table is not written, with or without conn. On an aggregation nothing listed reads, it raises.
- **`max_hours`** (conn): a long catch-up reads at most that many hours a device per part, each part committed on its own; `run()` goes on until every device reaches `end`. Parts end on a fixed grid of `max_hours` (24: at midnights), so devices at different positions are read together, and `run()` scans for the devices and their last events once, in its first part. Catching up 80 signals at 16 scattered positions by 28 to 47 hours each with `max_hours=3` took 16 parts instead of 154 and 78 seconds instead of 245, with the same rows; peak memory went from 0.84 to 1.27 GB, as a part now reads every signal. `run(max_parts=n)` stops after `n` parts and returns whether more remains (also `processor.more`); `run()` again goes on. `processor.dropped_rows` sums every part's.
- **`atspm.positions(app, schema='atspm')`**: each device's position (`Position`, `Measures_Position`, `Health_Position`), to compare with events your app inserts.
- **`atspm.recalculate(app, devices, start, end, aggregations=...)`**: works a past period of some devices out again (detector config changed, older events added); its parts carry a state of their own from one to the next. It reads each device from `start` less a lead-in (1 hour; with `detector_health` its horizon and a day; longer where needed: back to the device's fifth-last bin with events before `start`, up to `max_days_old`, so `has_data` remembers four bins with events however long the device was silent before) and replaces only their rows in `[start, end)`. Its first part reads on past `start` to the first edge of the grid of `max_hours`. A period that reaches a device's position rebuilds its state there; one inside the history reads 30 minutes past `end`, and on while a cycle, interval or bin that started in the period is still open (up to the device's position), and leaves the state alone; a `timeline` interval that ends past the read keeps its row. In one transaction per part; the list it returns has `dropped_rows`, summed over every part. A device with no whole-day health check after the period (an upload under a day with no events before it) gets `detector_health` judged as one window at its end, as without conn, and its health starts again at its next run. A recalculation cut short (an error, a shutdown) is recorded in the new state table `recalc_progress`, committed with its first part, and finished by the next `run()` or `recalculate()` of its devices, which does it again whole; a run reads none of its devices until then.
- **`atspm.forget(app, devices, schema='atspm')`**: removes devices' state and position (a signal deleted) in one transaction; their outputs stay, and a later run starts them again as new.
- **`atspm.move_state(app, unmatched_events=..., sf_unmatched=..., health_state=..., health_rows=..., health_ped_history=...)`**: moves state your app kept (DataFrames, files, or your own tables) into the schema once, in one transaction.

#### Every measure the same wherever runs are cut:

A live run, a catch-up and a recalculation of the same period now give the same rows. Four measures used to follow where runs were cut; tested now for one run against 15-minute, 45-minute and uneven cuts, with and without a gap in a signal's events:
- **`actuations` with `fill_in_missing`:** a detector gets zero counts from the bin after its first actuation to `known_detectors_max_days_old` days after its last, in bins where its signal logged anything. It used to get them back to the start of the run that first saw it, and for as long as that run's start was within the days.
- **`timeline`'s Phase Wait and so `phase_wait`:** a wait's validity takes only what is known when it ends: an invalid green, yellow or red interval that overlaps it and has ended by its end, the device logging calls, and data gaps. Two changes follow, both because the old rule read events after the wait: an invalid interval still running when the wait ends no longer counts (on the test sample 58 of 1,013 waits were invalid only through one), and whether the call is ended by a 44 before the next 43 (rule 6) is no longer read (1 wait). An invalid interval that ends in one run while a wait is open marks the wait's carried start, which the wait inherits, and each phase's last green, yellow and red end event is carried (966 to 968) so two end events in a row pair across runs.
- **`coordination_agg`:** a bin is written by the run in which `has_data` finishes it (Score 0.5 or more), each signal's own, never earlier. The carried plan, cycle and offset are the last over every event, not just finished bins, and one run now fills forward from every event too: a plan or cycle length set in a bin it does not write (mostly in a data gap) holds after it, as it did across runs cut there.

#### Fixes:

- **conn mode: a table the run creates and fills with 122,880 rows or more reads back.** DuckDB 2.0.0 reads such a table as empty on that connection until a CHECKPOINT; the run now makes its tables before its transaction.
- **`split_failures`' `Green_Occupancy` is NULL, not NaN, for a cycle with no green time**, so a NOT NULL column takes the row.
- **`remove_incomplete` no longer applies to a run of `detector_health` alone**, which reads raw events, not bins.
- **`recalculate` cut short no longer leaves duplicates or holes.** Its first part used to read only lead-in when `max_hours` was shorter (always with `detector_health`'s days of lead-in), commit a state there and delete the rows from `start`; a plain run after an error went on from that state and wrote the lead-in's rows again (16:00 to 17:45 twice in every table, recalculating 18:00 to 21:00 with `max_hours=1` and a 3-hour lead-in). A period inside the history cut short lost the rows at its last finished part's edge. Now see `recalc_progress` above; a recalculation still running in this process refuses its devices, and the state schemas of chains cut short are dropped at the next `run()` or `recalculate()`.
- **`recalculate` near a data gap wrote rows for silent bins** (`has_data` Score 1, and `coordination_agg`, `ped` and `left_turn_gaps` rows with it): its hour of lead-in could hold fewer than four bins with events. See the lead-in above.
- **`recalculate` and `positions()` take a text `DeviceId` column** on a database with no state yet, and a reaching device with no events is no longer returned as moved. The chain's own memory (last bin with data, unique actuations written) no longer reads as a bin still open, which made extra lead-outs.
- **`raw_data='events'` works when the app's database file is named `atspm_*`**: only the run's own work and raw-event databases are passed over when finding tables.
- **A NULL `DeviceId` in the events or the positions** no longer gives a NULL position that cost new devices their backlog.
- **`positions()` reads on a cursor of its own**, leaving a result pending on the caller's connection. `detector_health`'s judging store has a name of its own each run, and a run detaches atspm-detector's live stores only if it attached them.
- **`has_data` counts each signal's events from its own first bin not written**, not the latest of any signal's: a signal behind the others in an incremental run lost its events before the others' bin.
- **The Queue Model no longer runs a nested loop over every car and green.** DuckDB ran its ASOF join of each car to its green as a nested loop when it expected few cars, often for one signal: `arrival_on_green` and `approach_delay` took 17 s each on a week of a busy signal (2.2 million events), now 0.5 s and 1.2 s, with the same rows.

### Version 3.1.0 (November 19, 2026)

#### Breaking Changes:

- **`Percent_AOG`, `Platoon_Ratio` and `Queued_Delay_Seconds` change: the actuation that trips the spillback flag now counts as under it.** A car on an advance detector for more than `spillback_on_seconds` was stopped, so it is an arrival on red, like the actuations after it. It used to keep its own reading. In `approach_delay` it gets the estimate when it crosses on green or yellow, with the flag starting at its own on. An actuation on for more than 360 seconds is a detector fault more than a car, and keeps its own reading. On the test sample (2 signals, 3 hours), 49 of 96 bins read lower, and none higher.
- **`spillback_gap_seconds` now defaults to 4, not 5.** A study of 57 lanes, with a second detector upstream as ground truth, found that 5 seconds keeps the flag on free-flowing cars behind the queue, and 4 seconds did as well or better in every case. On the test sample, 34 of 96 bins read higher. Pass `spillback_gap_seconds=5` for the old setting.
- **Incremental runs still equal one big run.** Whether a vehicle whose detector is still on trips the flag is known only once the detector turns off, so that vehicle waits for the run that sees its off, or whose data reach 360 seconds past its on. It is carried as its detector's 950 plus 1000 (959 plus 4000 for `approach_delay`). Where it reaches the stop bar on green before results stop, its phase's bin comes out one run later, with the same values: 4 of 210 bins on 9 hours of two signals, one with queues, cut every 15 minutes, and none of 96 on the test sample. An unmatched file from before keeps working, and its vehicles are not counted twice.

#### New Features:

- **`queue_model=True` in `arrival_on_green` counts vehicles that stop behind a queue short of the advance detector as arrivals on red.** It is off by default and recommended on, and needs the spillback flag on. Each detector's vehicles are queued at the stop bar in arrival order. Service runs from 5 seconds after green begins to 3 seconds after it ends, at 2 seconds a car per lane: the standard 2n + 5. A car that waits 4 seconds or more is queued.
  - **Arrival time.** A car's arrival is its on plus the new optional `detector_config` column `TravelTime` (seconds to the stop line, measured), with no latency taken off, since a measured time already holds it. Without one, it is at least 2 seconds plus the distance at 70 feet a second after its on, a line fitted to the free-flow travel time measured from detector to stop bar. 35 MPH puts cars at the stop bar too early at detectors under 250 feet, by 1.6 seconds at 75 feet.
  - **Storage.** Of the cars arriving before service, only as many as fit between the detector and the stop bar join: the lanes counted from the new optional `detector_config` column `Lanes` (lane numbers as atspm-detector writes them: "1,2" is two lanes, "2" is one) times `DistanceFromStopBar`, at 25 feet a car. A car the queue would put past the detector, but that did not sit on it, is not queued.
  - **Lanes where cars leave on red.** The new optional `detector_config` column `RedDepartures` (share of the offs of the stop bar count zones in the detector's lanes that come 2 seconds or more after red starts, from atspm-detector) turns the Queue Model off for a detector over 0.25; the Spillback Flag still runs. At 438 advance detectors (184 over two or three lanes) it turns it off at 7, 6 better and 1 worse, and takes wrong calls from 43.3 to 43.1 per 1,000.
  - **Results.** Against stop bar counts at 277 ODOT lanes, wrong calls fall from 74 to 41.2 per 1,000 vehicles counted on green, with left turns at 100 to 149 feet from 166 to 95, and under 100 feet from 76 to 46 at six lanes (71 to 71 with a seventh, where 58% of the vehicles left on red). 24 lanes come out worse than with no model, 14 by under 10 per 1,000; 6 of the 7 worse by more than 20 have more than a tenth of their vehicles leaving on red. A measured travel time per lane gives 40.6. In cycles where a queue reaches the detector, the flag still does the work. On 100 signals over one day, `Percent_AOG` goes from 56.0% with the flag alone to 50.5% with both, with lane counts from atspm-detector.
  - **Incremental runs.** They equal one big run: on that day cut every hour, every 15 minutes (with and without `remove_incomplete`) and every 5 minutes, every row matched. A vehicle the model has not finished waits as synthetic `EventId` 965, with the cars ahead of it, and 964 carries a queued vehicle past results end.
  - **Cost.** On one day of 100 signals, run as 96 runs of 15 minutes with 12 measures, the run time goes from 112–113 to 119–123 seconds (+5% to +10%, three runs each), and the longest run from 1.5–1.6 to 1.7 seconds; run once, from 14 to 19 seconds.
- **`queue_model=True` in `approach_delay` adds `Queue_Delay_Seconds`, the delay by the Queue Model.** Off by default and recommended on; without it the table is as before. Each vehicle waits from its arrival at the stop bar to its departure from the Queue Model's queue, or to the start of the next green's service if service ends before its turn. A vehicle under the Spillback Flag, at a detector whose `RedDepartures` is over 0.25, one the model drops or calls in an impossible queue, or one that would wait over 360 seconds takes `Delay_Seconds` plus `Queued_Delay_Seconds` instead. It is the whole delay: seconds per vehicle are `SUM(Queue_Delay_Seconds) / SUM(Total_Actuations)`. `Delay_Seconds` and `Queued_Delay_Seconds` are unchanged.
  - **Results.** At 438 ODOT advance detectors (254 over one lane, 184 over two or three) on 3 days, against 1.57 million cars matched from the advance detector to the stop bar count zone, the error in a 15-minute bin's delay falls from 39.8% with UDOT's method and the estimate to 20.1%, and the bias from −33.9% to +3.1%. It was closer at 398 of the 438 detectors. The matched cars lean to light traffic (71% matched in the quietest quarter of bins, 17% in the busiest); in the busiest quarter the error falls from 48.3% to 20.9%.
  - **Incremental runs.** They equal one big run: on one day of 100 signals, 96 runs of 15 minutes match one run on all 36,134 bins they write, and on 12 advance detectors runs cut every hour and every 15 minutes match one run and the study (`tests/test_queue_delay_research.py`). A vehicle whose wait is not known yet is carried whole, with the cars ahead of it, as synthetic `EventId` 959 plus 5000 and up, and every vehicle whose detector is still on waits. Turning the setting on or off between runs keeps `Delay_Seconds` and `Queued_Delay_Seconds` whole.
  - **Cost.** `approach_delay` alone on that day: 54–56 seconds of aggregation over 96 runs, from 30–32 without the setting, and 3.8 seconds in one run, from 2.1.
- **`approach_delay` runs faster, with the same results.** Its chain sorts and joins on a number for each signal instead of its `DeviceId` text, as `arrival_on_green`'s does: one run on that day takes 2.1 seconds, from 2.4 (20 CPU-seconds, from 29), and a 15-minute run at noon 0.24 seconds, from 0.28. Every row of the four tables and of what is carried matched the earlier code, run once and in 96 runs.
- **`arrival_on_green` runs faster, with the same results.** A run that also writes what it carries to the next run builds the arrival chain once instead of twice (`arrival_shared.sql`), the chain sorts and joins on a number for each signal instead of its `DeviceId` text, the Queue Model works in one window order with no joins back, and the Spillback Flag finds its groups in the detector's own order. On that day the `arrival_on_green` query with the Queue Model takes 2.1 seconds in one run, from 5.5 (0.8 from 1.7 with the Spillback Flag alone), and 16 runs of 15 minutes with `arrival_on_green` and `platoon_ratio`, loading included, take 4.9 seconds, from 10.7. Every row of `arrival_on_green`, `platoon_ratio`, `approach_delay` and what is carried matched the earlier code, run once and in 96 runs, and the Queue Model's result for each of 2.1 million vehicles matched too.
- **`conn=`: run on an app's own DuckDB connection.** Pass the connection, `start` and `end` (on bin boundaries), and optionally `devices` and `schema` (default `atspm`):
  - **Inputs:** the raw events and detector config are read where they are, found by name (`raw_data`, `detector_config`) or by their columns, or named.
  - **Outputs and state:** outputs are added to tables in the schema, and the state (`unmatched_events`, `sf_unmatched`, `health_state`, with `health_rows`) is kept there and found again the next run. A missing state table means a first run.
  - **Transactions:** each run commits its outputs and replaces its devices' state in one transaction, so a failed run writes nothing.
  - **Isolation:** the run works in an in-memory database of its own on a cursor, so the app's tables, settings, default database and connection are left as they were.
  - **Tests:** on the test data (3 signals, 3 hours, 17 measures), 12 runs of 15 minutes equal the DataFrame mode row for row on every output and on the state. Device subsets run apart equal all devices at once. `detector_health` equals the DataFrame mode across a midnight with `workers=2`.
  - **Speed:** about the same as DataFrames. On 16 busy 15-minute runs of 100 signals with 17 measures, it took 28.5 s against 28.9 s when the app pulls each window into pandas and writes back itself. The measures run about 12% slower in a long-lived DuckDB instance than in a fresh one, and skipping the copy and the new connection each run makes that up.
  - **Guide:** [docs/APP_INTEGRATION.md](APP_INTEGRATION.md) covers scheduling, the schema, retries, `detector_health` and moving from file state.
  - **The DataFrame mode is unchanged:** on the 100-signal bench day, every output and the carried state are identical to before, run once and as 96 runs.

#### Bug Fixes:

- **`split_failures` no longer fails when `unmatched_event_settings` has `df_or_path` but no `split_fail_df_or_path`**: it read a state table that was never loaded. The same holds the other way round. Each state is now read only when it is given.
- **Table checks see only the run's own tables**: a table of the same name in another database attached to the connection no longer counts.
- **A data gap now drops every phase call, so a call from before an outage no longer makes waits and false skips after it.** The event that ends a call (44) can be lost in a gap. `timeline` carried the call across the gap anyway, and every green-to-green interval of that phase afterwards became a `Phase Wait`. In incremental runs the call's own invalidity was not known yet when the first waits were written, so they counted in `phase_wait`. On ODOT data of Nov 5 2026, after a 9.5-hour outage, this reported phase 4 or 8 skipped at 11 signals resting in main-street green overnight. Rerun in 15-minute windows, 46 signals with skips that day went from 65 skips to 23 between midnight and noon, and the one skip left in the 3:45 to 5:00 am cluster had calls of its own. A wait spanning a gap is still written, as invalid. A phase whose call is held on without call events, as on recall, has no waits after a gap until its call drops and returns.

### Version 3.0.0 (October 29, 2026)

#### Breaking Changes:

- **`has_data` is now a `Score`, and `no_data_min` and `min_data_points` are removed.** It has `TimeStamp`, `DeviceId` and `Score` (FLOAT, above 0 and up to 1): 1 - minutes of the bin in an unexpected gap / minutes of the bin, where a gap is a run of minutes with no event at all (`EventId` up to 218), unexpected over 4 times the longest gap of the signal's last 4 bins with events and over 2 minutes. A lack of detector calls is not data loss. No row reads as 0, and a quiet bin reads 1. `remove_incomplete` keeps a bin at Score 0.5 or more, and the bins `timeline` and `coordination_agg` read are the same. A bin is written once, by the first run reaching its end.
- **`timeline` writes an alarm or flash twice across runs**: at once with 60 seconds and `EventValue` 0 when it is open at the end of a run, then with its true length and `EventValue` NULL when the next alarm event arrives. Count alarms as distinct `DeviceId`, `EventClass`, `StartTime`.
- **`split_failures` with `by_approach=False` raises**: only `by_approach=True` works.
- **DuckDB 2 and Python 3.11+**: `atspm` now requires `duckdb>=2.0.0` (declared directly; it used to arrive through Ibis) and Python 3.11 or newer, and is tested on Python 3.11 to 3.14. Queries that read a single row now use `fetchall()`, since DuckDB 2.0 relations no longer have `fetchone()`.
- **No more Ibis**: `ibis-framework` and `pyarrow_hotfix` are no longer dependencies.
- **`detector_health` is now `atspm-detector`'s health; `traffic-anomaly` is removed**: the aggregation no longer scores binned actuations. It reads `raw_data` and finds failing vehicle detectors and ped buttons in the same pass, using `atspm-detector>=2.0.0`, now a required dependency. Every 15-minute run writes its own bins, and the first run past midnight also writes the whole-day checks and late finds, for the previous day only, with midnight read from the event stamps alone. What the next run needs is two tables on `processor.conn`, `health_state` (loaded back every run) and `health_rows` (appended to the `history` folder, read only by a whole-day check). With `state: None`, one run is judged on its own. The output is `detector_health`, in `bin_size` bins: one row per bin per problem with `TimeStamp`, `DeviceId`, `DetectorType`, `Detector`, `Label` and `Score`, each bin, detector and label written once and never changed, a problem first found late being a new row with a past `TimeStamp`, and no row meaning no problem found. `Score` is about 1 for a complete failure over the whole bin; the sum of `Score` divided by 4 is the hours of complete failure in a period. `detector_health_findings`, with `'findings': True` (default False), holds the findings of the last whole-day check. The bins equal one big run wherever runs are cut. A button or detector rated stuck ON keeps its bins for as long as it stays ON, past `horizon_days`, in the state. The release candidate's `store`, `judge` and `restart_old_store` raise an error naming the replacement. The old parameters (`data`, `device_groups`, `decompose_params`, `anomaly_params`, `return_last_n_days`) raise an error. No other aggregation changes: their outputs, `unmatched_events` and `known_detectors` were compared across incremental runs with and without `detector_health`, under DuckDB 1.5 and 2.0. See the README's Detector health section.
- **`communications` is removed**: it averaged MaxView's vendor event codes (400, 502, 503), and MaxView is retired. Its name in `aggregations` now fails like any name that is no table. MaxTime, the controller firmware, is a different thing and is unchanged: `controller_type='maxtime'`, `maxtime=True` in `timeline`, and `ActualCycleLength` in `phase_wait` work as before.
- **One ped table: `ped`.** The old `ped` and `unique_ped` are removed and `full_ped` is renamed `ped`, with its file names and `tests/precalculated` file. An old name in `aggregations` now fails like any name that is no table. Every count in the two old tables is in `ped`, with the same values: on 40 ODOT signals over 4 hours (Nov 3 2026), one big run, 15-minute runs and 7-minute runs all had the same 2,334 services, 6,421 presses and 2,476 unique presses in the same bins as the old tables, once the old rows of a bin cut by a run were added up. `ped` also has a row for an input's quiet bins, all zeros but for the intercept in `Estimated_Volumes` (812 of 2,050 rows there), and `return_volumes=False` leaves those out, giving the old table's 1,238 rows. Two things only the old `ped` did are gone: it wrote an unfinished bin at once, where `ped` waits for the run that reaches the end of the bin (the rows are not lost, they come one run later), and it gave a press stamped in a bin already written a second row of that bin, where `ped` does not count it, as the old `unique_ped` and `full_ped` already did not.
- **`Percent_AOG` and `Platoon_Ratio` change for every user: arrivals are now projected to the stop bar.** `arrival_on_green` used the time a vehicle crossed the advance detector, as if the detector were at the stop bar. It now follows the UDOT method (ATSPM Methods and Assumptions Manual 4.3, Purdue Coordination Diagram, Step 1): `arrival = detector on + distance / (speed * 1.467) - latency`. The arrival decides both whether the vehicle is on green and which bin it counts in, so `Total_Actuations` moves too. `detector_config` gains three optional columns, `DistanceFromStopBar` (feet), `MPH` and `LatencyCorrection` (seconds), and each value that is missing from a row takes its default: 35 MPH, 220 feet for phases 2 and 6, 120 feet for all others, and `latency_offset_seconds` for the latency, which now defaults to 0. Old configs keep working and take the defaults. On two days of 60 ODOT signals with the defaults, `Percent_AOG` over all bins goes from 67.2% to 68.0% on phases 2 and 6 and from 38.6% to 37.3% on the others, and `Platoon_Ratio` from 1.01 to 1.02 and from 2.13 to 2.08. Single phases with 500 or more vehicles move by up to 7 points. Values already stored are not comparable with new ones. With `to_sql=True`, your own `detector_config` table needs all three columns.
- **`arrival_on_green` and `platoon_ratio` write each bin once, whole**: a bin is written by the first run whose data reaches its end, so the rows equal one big run wherever runs are cut. A run whose last event is more than a second short of the end of a bin leaves that bin for the next run instead of writing part of it. Incremental runs carry what is not written yet in `unmatched_events` (synthetic `EventId` 938 to 942, see the README's table). They no longer need `timeline` in the run, and no longer read the green `timeline` carries. The first run from an older unmatched file has no carried green, so a phase green across that one cut counts as not green until its next green. A green now ends at red clearance begin (10) in `platoon_ratio` when the yellow begin was lost, as it already did in `arrival_on_green`, rather than running on to the next green.
- **A bin with vehicles and none on green now reads 0 in `arrival_on_green`**, where it used to have no row, so an unweighted average of `Percent_AOG` was too high. `platoon_ratio` reads 0 in such a bin too if the phase had any green. On about 2 days of 60 ODOT signals, 21% of rows read 0, holding 2% of the vehicles, with a median of 3 vehicles a bin. `Percent_AOG` weighted by vehicles goes from 63.9% to 62.6%, and unweighted from 57.3% to 45.1%. Weighting by `Total_Actuations` is how to roll these up.
- **`Unique_Actuations` and `Estimated_Volumes` change meaning**: `seconds_between_actuations` had no default, so without it the unique count only removed presses at the same instant, and now it defaults to 15. The first press of every run was dropped because it had no earlier press, and now a press with no earlier one known counts. Incremental runs carry each input's last press in `unmatched_events` (synthetic `EventId` 937, one row per input), so these counts equal one big run wherever the runs are cut. Older unmatched files still load: their first press on each input counts. `seconds_between_actuations` may now be a decimal. On one day of ODOT data run in 3-hour windows that gave no setting, `Unique_Actuations` falls from 95% to 41% of presses and `Estimated_Volumes` falls to about a quarter. Values already stored cannot be repaired from the old counts.
- **`ped` writes each bin once, whole**, by the same rule as `arrival_on_green`: with a main unmatched file, a run whose last event is more than a second short of the end of a bin leaves that bin for the next run, where a bin cut by a run used to get two rows that had to be added up. A press in a bin already written is too late to count. It carries what it needs in `unmatched_events` (synthetic `EventId` 943 to 947, see the README's table). A run that reaches the end of its last bin holds nothing back.
- **`Estimated_Volumes` now reads a bin and the 3 bins before it, not the 3 after it**: the last 3 bins of every run counted the bins past its end as zero and were never corrected. On 758 ODOT signals over 2 days run in 3-hour windows, the last 3 bins of a window read 8%, 16% and 24% low and the day's total 4% low. Now the rows equal one big run wherever the runs are cut, and no past row changes. The formula is otherwise the same, and against the forward-looking values on the same counts, day totals move by at most 0.02% across the network and 0.3% for 99% of inputs, the peak hour keeps its size on average and starts within 15 minutes 77% of the time, the middle of an input's day comes a median of 3.7 minutes later, and 95% of bins with peds move by 1 ped or less. See the README's Pedestrian counts and volumes section. **Rows change too**: an input now has rows from its first activity, not the start of the run, and through runs where it does nothing until `max_days_old` passes, so `ped` has more zero rows, 40% more rows on the same data in 3-hour windows. `Estimated_Volumes` already stored is not comparable with new values. The first run from an older unmatched file reads the bins before it as quiet.
- **`Percent_AOG` and `Platoon_Ratio` change again: a queue over the advance detector now counts as arriving on red.** UDOT's method has no step for this. Vehicles that stop on the detector on red begin actuating it when the queue moves, on green, and read as arriving on green. An advance detector ON for more than the new `spillback_on_seconds` (default 6) now gets a flag, and every actuation that begins while it holds the flag is an arrival on red, until the detector has been OFF for the new `spillback_gap_seconds` (default 5). `Total_Actuations` does not change. `spillback_on_seconds=None` gives the old values, exactly. On three days of 846 ODOT signals (Oct 26-28 2026, 50.8 million vehicles), `Percent_AOG` weighted by vehicles goes from 61.2% to 56.4%: phases 2 and 6 from about 69% to 65%, phases 4 and 8 from 35% to 27%, left turns from about 28% to 21%. From 3 to 6 pm the move is about 7 points and from midnight to 5 am about 1. Across settings from 4 to 10 seconds the network move runs from 3.3 to 7.7 points. Incremental runs carry the flag in `unmatched_events` (synthetic `EventId` 948 to 950, see the README's table) and equal one big run.
- **`yellow_red` now gives the same rows in incremental runs as in one big run, and follows `bin_size`.** It used to lose the actuations of any cycle cut by a run: on 12 signals over one day cut every 15 minutes it lost 7.9% of its actuations, and with cuts inside a bin it wrote rows twice. Its bins were also always 15 minutes. A bin is now written once the last cycle with a red in it has finished, and the unfinished cycles wait in `unmatched_events` (synthetic `EventId` 951 to 954), so with runs cut on the bin each one comes out a run later. It no longer reads the open rows `timeline` carries. A run with no unmatched settings gives the same rows as before at 15-minute bins.
- **`drop_fall_back_hour`, on by default, drops events in 1:00-2:00 am on the first Sunday of November before anything is computed**, in every aggregation, and `has_data` has no row for that hour. Clocks repeat that hour, the two passes cannot be separated, and ODOT's staging data of Nov 1 2026 had about 100 copies of each event in it, with false phase conflicts following. It assumes US rules and local timestamps, and `drop_fall_back_hour=False` turns it off. See the README's The fall clock change section.

#### New Features:

- **`approach_delay` gives the seconds vehicles wait, by phase and bin.** `Delay_Seconds` is measured by UDOT's Approach Delay method (ATSPM Methods and Assumptions Manual 4.3): from arrival on red to the next green, including vehicles under the spillback flag. `Queued_Delay_Seconds` is an estimate with no published method, for vehicles crossing on green or yellow under the flag: half the time from the later of red start and flag start to their green. A vehicle with no green within 360 seconds, or an estimate over 360 seconds, is in neither. Only `Advance` detectors count, and each vehicle is in the same bin as `arrival_on_green`'s `Total_Actuations`, so seconds per vehicle are `(SUM(Delay_Seconds) + SUM(Queued_Delay_Seconds)) / SUM(Total_Actuations)` at any roll-up. End of yellow (9) starts red as well as red clearance begin (10), since a signal may log no 10. A bin is written once, by the first run whose data reach 360 seconds past its end, which with 15-minute runs is one run after `arrival_on_green`. Incremental runs carry sums and waiting vehicles in `unmatched_events` (synthetic `EventId` 957 to 959). On 146 signals on Oct 27 2026, 96 separate 15-minute runs equal one big run on all 51,448 rows they write and on the state they leave, and the 15-minute run at 17:00 keeps 3,185 state rows and takes 0.98 seconds, against 0.82 for `arrival_on_green`. The day reads 33,751,948 seconds measured and 2,439,674 estimated over 3,191,945 vehicles, or 11.34 seconds per vehicle. See the README's Approach Delay section.
- **`arrival_pattern` is `yellow_red` for advance detectors.** It has the same columns, with each vehicle moved forward to the stop bar as `arrival_on_green` does, and no spillback handling. `Red_Offset` is rounded to `offset_slice_seconds`, 5 by default: on 150 ODOT signals over one day that is 809,327 rows, 1,445 per phase, against 3,963 per phase at half a second. Cut every 15 minutes in separate processes, those signals give the same rows as one big run.
- **`left_turn_gaps` gives the gaps in the traffic on each through phase, by length, for the left turn across it.** A gap runs from the last occupied lane going off to any lane coming on, cut to green and yellow, on `Count` zones, or `Presence` where a phase has none, on phases 2, 4, 6 and 8. UDOT's tool measures off to off. There is one row per bin, phase and 0.1-second slice of gap length from 3 to 10 seconds, with `Gaps` and `Seconds`, and a row at `Gap_Length` 0 with the rest of the green and yellow, so the share at a critical gap is `SUM(Seconds) FILTER (WHERE Gap_Length >= 5.3) / SUM(Seconds)` at any roll-up. The dashboard picks the critical gap, with no rerun and one for each approach if wanted, and 5.3 seconds is the one to use unless you have a reason not to. A bin is written once, by the first run whose data for its signal reach 10 seconds past its end, which with 15-minute runs is one run after `arrival_on_green`. Incremental runs carry sums, lanes on and open stretches in `unmatched_events` (synthetic `EventId` 927 to 930). On 148 signals on Oct 27 2026, 96 separate 15-minute runs equal one big run on all 365,798 rows they write and on the state they leave. The table is 367,549 rows and 1.73 MB for the day, about a sixth of the rows of `yellow_red` on the same signals, and the 15-minute run at 17:00 keeps 9,982 state rows and takes 1.18 seconds, against 1.12 for `arrival_on_green`. At 5.3 seconds the day reads 430,527 gaps holding 67.6% of 11,162,241 seconds of green and yellow, and 43.9% from 4 to 6 pm. See the README's Left-Turn Gaps section.

#### Bug Fixes / Improvements:

- **A reversed or sliced `raw_data` DataFrame loads under pandas 3**: DuckDB 2.0 raised 'bad cast' on numeric or time columns that are views with negative strides (such as `df.iloc[::-1]`). Such a frame is now copied before it is read.
- **The test suite is cut from 926 tests to 627**: real-data, random-cut and repeated-option runs are removed, keeping one small test per table and behaviour, the comparison of every table with `tests/precalculated`, and one incremental run equal to one big run.
- **`phase_wait` has `Samples`**, the waits averaged in the bin, so `AvgPhaseWait` rolls up exactly as `SUM(AvgPhaseWait * Samples) / SUM(Samples)`. Existing columns do not change.
- **`split_failures` has `Cycles`**, the cycles finished in the bin, so the averages and the share of failures roll up exactly from the one table. Existing columns do not change. With `by_cycle=True` each row is one cycle, so there is no such column. On 40 ODOT signals over 4 hours (Nov 3 2026), `Cycles` equals the per-cycle rows in every one of 2,684 bins (21,937 cycles), is the same in every bin in 15-minute runs as in one big run, and adds no measurable time to the query (median 0.38 seconds either way). Green time rolled up with it is 26.279 seconds, equal to the average over the cycles, where a plain average of the bins reads 26.270 seconds.
- **pandas 3**: `pytz` is now a dependency. pandas 3 no longer installs it, and DuckDB needs it to return time zone aware timestamps, so `SignalDataProcessor()` failed on creation without it.
- The error for `to_sql=True` with `detector_health` now says it is not supported (it read "is  supported").
- Removed the misspelled `[tools.setuptools]` section from `pyproject.toml`, which setuptools always ignored; the package contents are unchanged.
- **Faster and lighter, with the same results**: on 60 real signals over 3 hours, a run with all aggregations went from 2.2 to 1.5 seconds and from 670 to 390 MB at its peak. On all 664 signals it went from 30 to 16 seconds and spills much less to disk. `raw_data` is now a view of a table in a compressed in-memory database, so it can be read as before but not written to or dropped as a table.
- **Settings are checked at the start**: a misspelled setting or aggregation parameter now raises. `seconds_between_actuation=60` used to give the same rows as no setting, with no message.
- **`splits` and `coordination` are written when listed**, whatever `controller_type` is. They used to vanish with no message unless it was `'maxtime'`. `controller_type` now only sets `phase_wait`'s cycle length source and the Siemens hourly restart in `timeline`.
- **Your settings dicts are left alone**: a run took `max_days_old` out of the dict it was given, so a warm worker reusing one dict lost its state on its third run.
- **`remove_incomplete` works with `has_data` anywhere in the list**. It failed when `has_data` came later.
- **A missing state file raises**: a path that did not exist read as a first run, with no message at `verbose=0`, and on 20 signals `ped` had 301 of 2,593 rows wrong or missing and `timeline` 113 rows missing. On a first run add `'first_run': True` to `unmatched_event_settings`, or pass `''` or `None` in place of the path, and the run says so at `verbose=1`.
- **Input older than the state raises**: the same window delivered twice was written again, with `actuations` on all 8,784 rows and `has_data` on all 480 on 20 signals, and only `ped` refused. A device's input must now start after the last event the state holds for it (synthetic `EventId` 936, or the newest row in `sf_unmatched`). To run a window again, start from the state saved before it.
- **A retry against a health store loses no bins**: the store moves on during `aggregate()`, so a worker that died before its files got out wrote 0 rows on the retry, not 110 (20 signals), and those bins were gone. It now keeps what the last run wrote and writes it again.
- **A state file with rows of a table not in the list raises**: a run replaces the file, so one run with a shorter list lost the other tables' rows. On 20 signals the next run's `ped` fell from 779 to 532 rows, and `coordination_agg` had 98 of 240 rows wrong and `arrival_on_green` 35 of 862. List them, or give that list its own file.
- **A signal silent for a whole run keeps its pattern**: `coordination_agg` saved state only for signals with a bin in the run, so on 20 signals all 12 later bins read Pattern 0, and a window with no events at all put 202 of 960 rows wrong.
- **A cut inside a bin raises for the tables it would write twice**: with `actuations`, `terminations`, `splits`, `coordination_agg`, `phase_wait` or `ped_delay` listed, runs must be cut on the bin. Cut inside one, on 20 signals they wrote 366, 80, 20 and 9 extra rows in `actuations`, `phase_wait`, `coordination_agg` and `ped_delay`, with no check. `arrival_on_green`, `approach_delay`, `platoon_ratio`, `ped`, `yellow_red`, `split_failures` and `timeline` still take any cut.
- **Alarm and flash rows carry across a cut**: the last one of a run ended at the cushion, so a run read `Flash - Not Flash` as 60 s where one big run reads up to 86,400 s, 20 rows on 20 signals cut at midnight, and with runs every 15 minutes any flash longer than a run was cut short. With unmatched settings the row now waits in `unmatched_events` for the device's next 173, 174 or 175, whatever `max_days_old` says, and is written then with its true length. An instant event's cushion no longer makes it invalid when it reaches a bin the run has not seen, which flipped 19 `Pattern Change` rows at that cut.
- **`known_detectors` moved into `unmatched_events`**: `known_detectors_df_or_path` and the table are gone, so there is one state file fewer. `actuations` with `fill_in_missing` and a main unmatched file keeps each detector's last on event there (synthetic `EventId` 956), for `known_detectors_max_days_old`. On 150 signals over a day in 15-minute runs, each a separate process, all 317,678 `actuations` rows are the same as before, 38,736 of them zero rows.
- **`split_failures` gives the same rows in incremental runs as in one big run**: each run restarted the count of lanes occupied at zero, and saved a detector state a millisecond early, so failures and occupancy moved with the cuts. On 40 signals over 4 hours, one big run has 1,067 failures, 15-minute runs had 1,034 with 596 of 2,762 bins differing, and 3-hour runs had 1,079 with 30 differing. Now `sf_unmatched` holds real events, each detector's last event and the events of a phase's unfinished cycle, and a later run works them out again as one big run would. Runs cut inside a bin no longer write that bin twice: as in `arrival_on_green`, a bin is written by the first run that reaches its end. The first run from a file saved by atspm 2 reads what it can: the combined detector state in it is left out, so it starts with no state for that one cut. One big run moves in two small ways so that a run never needs an event it has not seen: a missing detector off is filled in half way to its next on but no earlier than the start of that on's bin, and a cycle is done at its first red barrier, so one whose next green event was lost still counts. On a full day of 150 signals, one big run goes from 14,143 to 14,466 failures and from 403,910 to 404,163 cycles, and 15-minute runs, which read 14,453 failures before these two rules, now equal it on every cycle. A detector with a lost off reads on for longer, and those added failures come from that.
- **Phase waits with no calls being logged (false phase skips)**: a phase with a call open when a controller stopped logging calls stayed "called" until the next call event. Device 10075 came back from an outage logging greens but no calls or detectors for five days, so phases its timing plan left out overnight "waited" 6 and 10 hours and counted as skips, three nights running. A `Phase Wait` is now invalid when the device logged no call on any phase during it or in the 15 minutes before it ended. A phase with its own call held on, by a stuck detector say, keeps its waits as long as other phases log calls. Incremental runs carry each device's last phase call event (synthetic `EventId` 955), so the result matches a single pass. On 9 days of 1,135 ODOT signals this marks 43,662 of 12.4 million waits invalid, 97 % of them at 3 signals.
- **Two runs of the same data now give the same rows**: events stamped in the same tenth of a second sorted either way from run to run, and on main about 1 or 2 of 9,533 `ped_delay` rows on 60 signals over 2 days, the same `timeline` rows and 7 or 8 `sf_unmatched` rows differed between runs. Ties now break on `EventId`, or `Parameter` for on and off toggles. A press in the tenth of a walk (21) or of flashing don't walk (22) sorts after it, so it is a press during that service and not a delay of zero. That is measured: over 2 days of 758 signals, the walk that answered a press came 2 or 3 tenths after it about 19,000 times, 1 tenth after it 620 times and in the same tenth 9 times. A start sorts before its end in the same tenth, a detector off before an on and a restore before a fault; those are inferred, since they did not tie in the 2-day sample. Cycle lengths stamped together use the longer, a detector on two phases no longer reads its copies as two events in a row, and `platoon_ratio` adds green time in whole milliseconds, which moves 5 of 39,153 `Platoon_Ratio` values by about 0.0000002. Repeated runs at 6 threads and runs with the input in a different order are identical.

### Version 2.6.1 (October 12, 2026)

#### Bug Fixes / Improvements:

- **Timeline intervals across a device silence (false phase skips)**: an interval paired across a stretch where the device logged nothing kept `IsValid=True` unless the stretch emptied a whole `has_data` sub-bin. With `has_data` at `no_data_min=15, min_data_points=1`, outages under 15 minutes were never caught. On 2026-10-07 one signal logged nothing for 11.5 minutes; Green 2/6, Overlap Green, Phase Call and a 794.6 s Phase Wait 4 bridged the outage, and `phase_wait` reported a skip with `MaxPhaseWait=794.6`. Across 19 days of one agency's data, about 18% of reported skips were outages like this. The timeline now marks any interval that overlaps a device silence as `IsValid=False`. A silence is two consecutive events from a device, of any `EventId`, further apart than the new timeline parameter `max_event_gap_seconds`. The threshold depends on the time of day the silence starts, because controllers resting in green overnight can log nothing for minutes. The default is 120 s from 06:00, 300 s from 21:00, 900 s from 23:00 and 300 s from 05:00. It takes a dict of `'HH:MM'` to seconds, a single number for all day, or `None` to turn it off. Incremental runs carry each device's last event time in the unmatched events (synthetic `EventId` 936), so results match a single pass. `phase_wait` already ignores invalid waits, so these no longer count as skips or inflate `AvgPhaseWait`/`MaxPhaseWait`. `has_data` is unchanged.
- **`actuations` zero-fill during data outages**: `fill_in_missing` filled every known detector with 0 for every bin from the earliest to the latest actuation across all devices, without checking whether the device sent anything in that bin. A device with a feed outage got zero counts on all its detectors, which `detector_health` then flagged as failed. Detectors are now zero-filled only in bins where their device has at least one raw event; bins with no events for a device produce no rows for it. Detectors known only from `known_detectors` are still zero-filled while their device reports.

### Version 2.6.0 (October 6, 2026)

#### New Features:

- **Siemens controller type (`controller_type='siemens'`)**: Siemens controllers write a new log each hour. Logging stops at the top of the hour and resumes a few seconds later (sometimes 30 or more) with EventId 1000 and a snapshot of the current state, all stamped with the restart time. Events in between are lost, so an interval running across the hour had its true start or end replaced by the snapshot time, showing up as short or long yellow and red clearances every hour. With the Siemens controller type, the timeline marks any interval overlapping the window from the device's last event before the restart (no earlier than the top of the hour) through the restart itself as `IsValid=False`, including still-open intervals carried into the next incremental run. Event 1000 is vendor-specific, so nothing changes for other controller types.

### Version 2.5.1 (September 28, 2026)

#### Bug Fixes / Improvements:

- **Detector health out of memory on large inputs**: `detector_health` passed every step (decompose, the `device_groups` join, anomaly) back through pandas, making several full copies with string columns as Python objects, and ran out of memory at around 70M rows. The traffic-anomaly steps are now compiled to SQL and run in the processor's DuckDB connection, which can spill to disk. Output is unchanged. `data` also accepts a file path (e.g. parquet), and the processor no longer holds its own reference to the input DataFrame.
- **Empty raw data with carried-over state**: a run with no raw data failed with a timestamp conversion error when loading unmatched events or known detectors. It now falls back to the epoch, as `SignalDataProcessor` already did for an empty run.
- **DuckDB relations as input**: relations such as `sample_data.data` belong to DuckDB's default connection and failed to load. They are now converted to Arrow first, and Arrow tables report their column names correctly.
- **Less sorting and scanning**: removed `ORDER BY`s when tables are created (exports still sort) and combined the raw data MIN/MAX lookups into one query.
- Declared `ibis-framework[duckdb]` as a dependency, now imported directly.

### Version 2.5.0 (September 17, 2026)

#### New Features:

- **Platoon Ratio (`platoon_ratio`)**: New aggregation implementing the HCM platoon ratio, `Rp = Percent_AOG / (g/C)`, by phase and bin, plus the HCM arrival type (1–6). The green ratio is measured from phase green intervals (EventId 1 → 8) clipped to bin boundaries, with open intervals at the edges of the data extended to the bin boundary so results are exact under bin-aligned incremental processing. Depends on `arrival_on_green` (registered in `AGGREGATION_DEPENDENCIES`). Contributed by @Abimbola08 in #26, closes #6.
- **Raw counts in `platoon_ratio` output**: Added `Green_Actuations` and `Green_Seconds` columns. `Platoon_Ratio` is a ratio of two ratios and cannot be averaged across bins, so rolling it up to an hour, a day or a time of day requires summing the raw parts and dividing once. Those two columns plus `Total_Actuations` make that possible without hardcoding the bin size downstream, and because greens are clipped at bin boundaries, `Green_Seconds` sums exactly across consecutive bins. See the `platoon_ratio` schema in the README for the aggregation query.
- **Timeline clock update, offset change and ped detector failure**: Controller Clock Updated (181) is now a timeline event, Clock Update, shown as a point-in-time event lasting `cushion_time` with `EventValue` holding the reported correction in seconds. Because the controller stamps every event with its own clock, any interval overlapping a window from 5 seconds before to 5 seconds after a clock update is marked `IsValid=False`. Offset change and ped detector failure were added as timeline events as well.

#### Bug Fixes / Improvements:

- **Timeline validity across data gaps in incremental runs**: A timeline interval should be invalid when the device has no `has_data` row for any bin it spans. Single-pass runs checked every bin, but incremental runs only checked the bins the interval started and ended in, so a device that dropped out mid-window and returned hours later produced a valid interval with a duration of hours, and `phase_wait` counted the Phase Wait as a skipped phase. The opposite case is also fixed: a still-open event had its start bin re-checked against each new run's `has_data`, where it can never appear, so any interval open across two or more runs was marked invalid even with continuous data.

### Version 2.4.0 (August 2026)

#### Bug Fixes / Improvements:

- **Relaxed phase skip threshold when TSP adjusted the cycle (`tsp_skip_multiplier`)**: Phase waits overlapping a preempt are dropped outright, but TSP delays service without skipping it, so at a signal calling TSP every cycle the 1.5x multiplier reported skips for phases that were actually served. Rather than dropping those waits, which would blind the check at signals that have TSP, the wait is kept and judged against the new `tsp_skip_multiplier`, defaulting to 2.0.

### Version 2.3.3 (2026)

#### Bug Fixes / Improvements:

- **Duration sanity check on phase yellow/red timeline validity**: Phase yellow (8/9) and red (10/11) clearance intervals longer than 10 seconds are implausible and indicate bad data, so they are marked `IsValid=False`. Implemented as an optional `max_duration` argument on the `paired_event` macro; overlap yellow/red (63/64) are unaffected.

### Version 2.3.2 (2026)

#### Bug Fixes / Improvements:

- **Overlap yellow timeline validity**: Fixed validity determination for overlap yellow intervals.

### Version 2.3.1 (2026)

#### Bug Fixes / Improvements:

- **Overlap red timeline validity**: Fixed validity determination for overlap red intervals.

### Version 2.3.0 (February 23, 2026)

#### Bug Fixes / Improvements:

- **Known detector retention fix (`known_detectors_max_days_old`)**: Fixed incremental `actuations` zero-fill behavior so `known_detectors.LastSeen` is correctly updated to the most recent timestamp across current and prior runs. This prevents detectors from aging out early (for example, dropping around 24 hours when configured for 2 days) and restores expected retention for detector health flatline continuity.
- **Timeline live mode**: Added `live` option to `timeline` aggregation. When `live=True`, incomplete timeline events are emitted instead of dropped, marked `IsValid=False`, and assigned one common `EndTime` aligned to the current bin end; they can still be matched in subsequent incremental runs.
- **Tests**: Added regression test for known-detector retention and timeline live-mode tests for incomplete event behavior.

### Version 2.2.0 (January 26, 2026)

#### Bug Fixes / Improvements:

- **Phase Wait ASOF join for accurate skip detection**: `phase_wait` now uses ASOF join on cycle length events instead of binned aggregation. This prevents false positive skip detection when cycle length changes mid-phase-wait by using the `GREATEST` of start and end cycle lengths.
- **MAXTIME ActualCycleLength support**: Added `controller_type` as a global setting. When set to `'maxtime'`, `phase_wait` uses the more accurate `ActualCycleLength` events (EventId 316) directly from raw data via ASOF join. 
- **Incremental processing**: Added support for incremental runs for `phase_wait` and `coordination_agg`, carrying forward previous state via synthetic events in `unmatched_events`.
- **Dependency validation and Sorting**: The processor now automatically validates and sorts aggregations based on their requirements (e.g., `timeline` after `has_data`).
- **Global Settings and Performance**: Added `controller_type` as a global parameter. Non-MAXTIME controllers now automatically skip MAXTIME-specific measures (`splits`, `coordination`).
- **Documentation**: Added aggregation dependencies table and updated README to reflect new global parameters and internal logic improvements.

### Version 2.1.3 (January 20, 2026)

#### Bug Fixes / Improvements:

Fixed bug where phase wait events were marked as valid even when the underlying phase call was not valid.

### Version 2.1.2 (January 15, 2026)

#### Bug Fixes / Improvements:

Bug fix to data processing by adding IsValid column tracking and updating logic for timeline events. This allows marking timeline events as invalid if they span over a missing data period. Introduce tests to validate behavior with and without has_data filtering.

### Version 2.1.1 (January 14, 2026)

#### Bug Fixes / Improvements:
- Fixed crash when an empty dataframe is provided as `raw_data`. The processor now handles empty input gracefully by using epoch timestamps, allowing all aggregations to complete with empty outputs and correct schemas.
- Fixed SQL parser error when `remove_incomplete=True` caused queries with SQL comments to break the `NATURAL JOIN has_data` wrapper.
- Added unit test `test_empty_dataframe_input` covering all aggregations with empty input.

### Version 2.1.0 (January 6, 2026)

#### New Features:
- Added **Coordination Aggregate (`coordination_agg`)**: Binned state for active Pattern, Cycle Length, Actual Cycle Length (MAXTIME), and Actual Offset (MAXTIME). Includes incremental support with fill-forward logic.
- Added **Phase Wait (`phase_wait`)**: Average wait time for green after a phase call. Features configurable preempt recovery time, assumed cycle length for free mode, and skip threshold.
- Added **Cycle Length Change (132)** to the `timeline` aggregation.

### Version 2.0.0 (December 9, 2025)

#### Breaking Changes / Features:
- Timeline now outputs `EventClass`/`EventValue` (bucketed `TimeStamp` removed) and retains `IsValid`; use `maxtime=True` to include MAXTIME-only events (Splits and Alarm event 175).
- The `IsValid` column is true when the data appears complete, but if there are missing events then it is False.
- Removed `splits_only` in favor of the `maxtime` flag for timeline.
- Added `ped_delay` aggregation that averages pedestrian delay from timeline using `EndTime` buckets at the configured `bin_size`.
- Documented the timeline dimension table in this README (previously available via `SignalDataProcessor.timeline_description`).

### Version 1.9.4 (November 24, 2025)

#### Bug Fixes / Improvements:
- Better housekeeping to reduce memory usage and added optional context manager support for `SignalDataProcessor`.

### Version 1.9.3 (November 15, 2025)

#### Bug Fixes / Improvements:
- Added unit test for detector health, fixed a table-name bug, and updated dependencies.

### Version 1.9.2 (November 15, 2025)

#### Bug Fixes / Improvements:
- Bug fix to work with the new `traffic-anomaly` API.

### Version 1.9.1 (March 4, 2025)

#### Bug Fixes / Improvements:

Filling in missing time periods for detectors with zero actuations didn't work for incremental processing, this has been fixed by tracking a list of known detectors between each run, similar to the unmatched event tracking. So how it works is you provide a dataframe or file path of known detectors, it will filter out detectors last seen more than n days ago, and then will fill in missing time periods with zeros for the remaining detectors.

```python
known_detectors_df='path/to/known_detectors.csv'
# or supply Pandas DataFrame directly

from atspm import SignalDataProcessor, sample_data

# Set up all parameters
params = {
    # Global Settings
    'raw_data': sample_data.data,
    'bin_size': 15, 
    # Performance Measures
    'aggregations': [
        {'name': 'actuations', 'params': {
                'fill_in_missing': True,
                'known_detectors_df_or_path': known_detectors_df,
                'known_detectors_max_days_old': 2
        }}
    ]
}
```

After you run the processor, here's how to query the known detectors table:

```python
processor = SignalDataProcessor(**params)
processor.load()
processor.aggregate()
# get all table names from the database
known_detectors_df = processor.conn.query("SELECT * FROM known_detectors;").df()
```

Here's what the known detectors table could look like:

| DeviceId | Detector | LastSeen |
|----------|----------|----------|
| 1        | 1        | 2025-03-04 00:00:00 |
| 1        | 2        | 2025-03-04 00:00:00 |
| 2        | 1        | 2025-03-04 00:00:00 |

### Version 1.9.0 (February 19, 2025)

#### New Features:

Added option to fill in missing time periods for detector actuations with zeros. This makes it clearer when there are no actuations for a detector vs no data due to comm loss. Having zero-value actuation time periods also allows detector health to better identify anomalies due to stuck on/off detectors. 

New timeline events:
- Pedestrian Delay (from button push to walk)
- Overlap Events
- Detector faults including stuck off and other
- Phase Hold
- Phase Omit
- Ped Omit
- Stop Time

Also updated tests to include these new features. This is a lot of new events to process, so be sure to test thoroughly before deploying to production.

### Version 1.8.4 (September 12, 2024)

#### Bug Fixes / Improvements:
Fixed a timestamp conversion issue when reading unmatched events from a csv file. Updated the unit tests to catch this issue in the future. 

### Version 1.8.3 (September 5, 2024)

#### Bug Fixes / Improvements:
- Fixed estimated volumes for full_ped. Previously, it was converting 15-minute ped data to hourly by applying a rolling sum, then applying the quadratic transform to get volumes, and then converted back to 15-minute by undoing the rolling sum. The bug had to do with the data not always being ordered correctly before undoing the rolling sum. However, this update removes the undo rolling sum altogether and replaces it with multiplying hourly volumes by the ratio of 15-minute data to hourly data (more detail coming in the docs eventually). It seems to work much better now.

### Version 1.8.2 (August 29, 2024)

#### Bug Fixes / Improvements:
- Fixed issue when passing unmatched events as a dataframe instead of a file path.
- Added more tests for incremental runs when using dataframes. This is to mimic the ODOT production environment.

### Version 1.8.0 (August 28, 2024)

#### Bug Fixes / Improvements:
- Removed unused code from yellow_red for efficiency, but it's still not passing tests for incremental processing.

#### New Features:
- Added special functions and advance warning to timeline events.

### Version 1.7.0 (August 22, 2024)

#### Bug Fixes / Improvements:
- Fixed issue with incremental processing where cycles at the processing boundary were getting thrown out. This was NOT fixed yet for yellow_red!
- Significant changes to split_failures to make incremental processing more robust. For example, cycle timestamps are now tied to the end of the red period, not the start of the green period. 

#### New Features:
- Support for incremental processing added for split_failures & arrival_on_green. (yellow_red isn't passing tests yet)
- Added phase green, yellow & all red to timeline. 
