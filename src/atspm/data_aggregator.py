import os
import threading

from jinja2 import Environment, FileSystemLoader
from .utils import COMPLETE_BINS, WRITE_BINS_AT_ONCE

# Cache the Jinja2 environment at module level to avoid recreating it for every query
# This improves performance and reduces memory churn from repeated Environment instantiation
_template_dir = os.path.join(os.path.dirname(__file__), 'queries')
_jinja_env = Environment(loader=FileSystemLoader(_template_dir))

# conn mode: where this thread's run is known to have all its devices' events up to (results_end.sql, has_data.sql); None: from the data
_run_context = threading.local()


def set_finish_at(finish_at):
    _run_context.finish_at = finish_at


def render_query(query_name, **kwargs):
    # Get the template by name from the cached environment
    template = _jinja_env.get_template(f"{query_name}.sql")
    kwargs.setdefault('finish_at', getattr(_run_context, 'finish_at', None))
    # Render the template with the provided keyword arguments
    return template.render(**kwargs)

def aggregate_data(conn, aggregation_name, to_sql, **kwargs):
    query = render_query(aggregation_name, **kwargs)
    live_mode = bool(kwargs.get('live', False))

    # Option to remove incomplete data (natural join with DeviceId, TimeStamp columns)
    if aggregation_name not in ['has_data', 'unmatched_events', 'timeline', 'split_failures'] and kwargs['remove_incomplete']:
        # Add natural join with has_data table
        # Note: newline before closing paren ensures SQL comments in inner query don't break the wrapper
        complete_bins = COMPLETE_BINS
        # These can write a bin that an earlier run saw in has_data, see complete_bins_carry.sql
        if aggregation_name in ['arrival_on_green', 'platoon_ratio', 'ped', 'yellow_red', 'arrival_pattern', 'approach_delay', 'left_turn_gaps'] and kwargs.get('unmatched', False):
            complete_bins = (f"(SELECT TimeStamp, DeviceId FROM {COMPLETE_BINS} "
                             "UNION SELECT TimeStamp, DeviceId FROM unmatched_previous WHERE EventId = 942)")
        # These write all a run has, with no later run to wait for, so a bin has_data has not finished yet stays
        if aggregation_name in WRITE_BINS_AT_ONCE and not to_sql:
            bin_interval = f"INTERVAL '{kwargs['bin_size']} minutes'"
            complete_bins = (f"(SELECT TimeStamp, DeviceId FROM {COMPLETE_BINS} "
                             f"UNION SELECT DISTINCT TIME_BUCKET({bin_interval}, r.TimeStamp), r.DeviceId FROM raw_data r "
                             "JOIN has_data_state s ON s.DeviceId = r.DeviceId AND s.EventId = 974 "
                             f"WHERE TIME_BUCKET({bin_interval}, r.TimeStamp) >= s.TimeStamp)")
        query = f"SELECT * FROM ({query}\n) main_query NATURAL JOIN {complete_bins} "

    # Split failures are different to allow for saving incomplete cycle data
    if aggregation_name == 'split_failures':
        if kwargs['remove_incomplete']:
            query += f" CREATE TABLE split_failures AS SELECT * FROM sf_final NATURAL JOIN {COMPLETE_BINS}; "
        else:
            query += " CREATE TABLE split_failures AS SELECT * FROM sf_final; "
    elif aggregation_name == 'has_data' and to_sql:
        query = f"CREATE TABLE has_data AS SELECT TimeStamp, DeviceId, Score FROM ({query}\n) WHERE Kind = 'score'; "
    elif aggregation_name == 'has_data':
        # One query gives the scores and what the next run needs, which is added to unmatched_events after the other tables
        query = (f"CREATE TEMP TABLE has_data_all AS {query}\n; "
                 "CREATE TABLE has_data AS SELECT TimeStamp, DeviceId, Score FROM has_data_all WHERE Kind = 'score'; "
                 "CREATE TEMP TABLE has_data_state AS SELECT TimeStamp, DeviceId, EventId::INT16 AS EventId, Parameter::INT16 AS Parameter, TRUE AS IsValid "
                 "FROM has_data_all WHERE Kind = 'state'; DROP TABLE has_data_all; ")
    else:
        query = f"CREATE TABLE {aggregation_name} AS {query}; "

    # For timeline aggregation, get unmatched rows (EndTime is null) and put them into table 'unmatched'
    if aggregation_name == 'timeline':
        # Insert unmatched rows into unmatched_events table if unmatched_event_settings is provided
        # Exclude synthetic EventId 901 (Phase Wait matched output - never unmatched by design)
        # Include 902 (Phase Wait pending) - this is how we track 43s that need Phase Wait matching
        # across chunks without interfering with PhaseCall matching of the same 43
        # Include IsValid column: TRUE by default, will be updated by signal_data_processor if has_data exists
        # DISTINCT: one 174 event is a row per alarm bit in timeline
        query += f""" CREATE TABLE unmatched_events AS
            SELECT DISTINCT
                StartTime AS TimeStamp, 
                DeviceId, 
                EventId, 
                Parameter,
                -- a carried wait start keeps its verdict (timeline.sql); the rest are judged by signal_data_processor
                CASE WHEN EventId IN (902, 903) THEN IsValid ELSE TRUE END AS IsValid
            FROM timeline t
            WHERE EndTime IS NULL AND EventId != 901; """
        if live_mode:
            # In live mode, keep incomplete rows in timeline output by assigning a common EndTime:
            # end of the bin containing max raw_data timestamp (floor + one bin).
            # A flashing don't walk (22) with no walk after it is kept only for the next run's ped delay: it is not a wait,
            # so it is not shown.
            query += f"""
            DELETE FROM timeline WHERE EndTime IS NULL AND EventId = 22;
            WITH live_cutoff AS (
                SELECT
                    TIME_BUCKET(INTERVAL '{kwargs['bin_size']} minutes', MAX(TimeStamp))
                    + INTERVAL '{kwargs['bin_size']} minutes' AS EndTimeCutoff
                FROM raw_data
            )
            UPDATE timeline t
            SET
                EndTime = lc.EndTimeCutoff,
                Duration = DATE_DIFF('millisecond', t.StartTime, lc.EndTimeCutoff)::FLOAT / 1000,
                IsValid = FALSE
            FROM live_cutoff lc
            WHERE t.EndTime IS NULL;
            """
            # Keep all incomplete rows; still remove short completed rows if requested.
            query += f"""
            DELETE FROM timeline t
            WHERE t.Duration < {kwargs['min_duration']}
              AND NOT EXISTS (
                SELECT 1 FROM unmatched_events u
                WHERE u.TimeStamp = t.StartTime
                  AND u.DeviceId = t.DeviceId
                  AND u.EventId = t.EventId
                  AND u.Parameter = t.Parameter
              );
            """
        else:
            # Delete unmatched rows from timeline table, including 902 (Phase Wait state tracking)
            # which is only used for incremental processing and should never appear in output
            query += f" DELETE FROM timeline WHERE EndTime IS NULL OR Duration < {kwargs['min_duration']} OR EventId = 902; "
        # Drop columns not needed in saved output
        query += " ALTER TABLE timeline DROP COLUMN Parameter; "
        query += " ALTER TABLE timeline DROP COLUMN EventId; "

    # For coordination_agg aggregation, insert synthetic state events into unmatched_events
    # Uses synthetic EventIds 931-934 to carry coordination state across incremental runs:
    # 931: Pattern, 932: CycleLength, 933: ActualCycleLength, 934: ActualOffset
    # These are coordination state markers, not timeline events, so IsValid is always TRUE
    # Only save state if running incrementally (unmatched_events table exists)
    if aggregation_name == 'coordination_agg' and kwargs.get('incremental_run', False):
        # The last value of each over every event the device has had, not just its finished bins: the bin a later run finishes
        # takes it. A 0 is kept too: a cycle length of 0 is known, where none carried is NULL. Stamped with the device's last event (a device with none in this run keeps its state as it was).
        previous = kwargs.get('coord_state_found', False)
        sources = {
            931: "SELECT StartTime AS t, DeviceId, EventValue AS v FROM timeline WHERE EventClass = 'Pattern Change'",
            932: "SELECT StartTime AS t, DeviceId, EventValue AS v FROM timeline WHERE EventClass = 'Cycle Length Change'",
            # MAXTIME logs no 316 while free: a programmed cycle of 0 (132) sets it to 0, and wins over a 316 at the same time
            933: f"""SELECT t, DeviceId, v FROM (
                SELECT TimeStamp AS t, DeviceId, Parameter AS v, 0 AS free FROM {kwargs['from_table']} WHERE EventId = 316
                UNION ALL
                SELECT StartTime, DeviceId, 0, 1 FROM timeline WHERE EventClass = 'Cycle Length Change' AND EventValue = 0
                  AND DeviceId IN (SELECT DeviceId FROM {kwargs['from_table']} WHERE EventId = 316{
                      " UNION SELECT DeviceId FROM unmatched_previous WHERE EventId = 933" if previous else ''}))
                QUALIFY free = max(free) OVER (PARTITION BY DeviceId, t)""",
            934: f"SELECT TimeStamp AS t, DeviceId, Parameter AS v FROM {kwargs['from_table']} WHERE EventId = 318",
        }
        for code, source in sources.items():
            old = f" UNION ALL SELECT TimeStamp, DeviceId, Parameter FROM unmatched_previous WHERE EventId = {code} AND Parameter < 10000" if previous else ''
            query += f"""
            INSERT INTO unmatched_events
            SELECT COALESCE(l.Last_Event, MAX(s.t)) AS TimeStamp, s.DeviceId, {code} AS EventId, LAST(s.v ORDER BY s.t, s.v) AS Parameter, TRUE AS IsValid
            FROM ({source}{old}) s
            LEFT JOIN (SELECT DeviceId, MAX(TimeStamp) AS Last_Event FROM {kwargs['from_table']} GROUP BY 1) l ON l.DeviceId = s.DeviceId
            GROUP BY s.DeviceId, l.Last_Event;
            """
        # The coordinated phases (152) of each device's last bin, as 10000 + the phase: the bin may be finished by a later run
        carried = " UNION ALL SELECT TimeStamp, DeviceId, Parameter FROM unmatched_previous WHERE EventId = 934 AND Parameter >= 10000" if previous else ''
        bucket = f"TIME_BUCKET(INTERVAL '{kwargs['bin_size']} minutes', "
        query += f"""
            INSERT INTO unmatched_events
            SELECT MAX(s.TimeStamp), s.DeviceId, 934 AS EventId, s.Parameter, TRUE AS IsValid
            FROM (SELECT TimeStamp, DeviceId, 10000 + Parameter AS Parameter FROM {kwargs['from_table']} WHERE EventId = 152{carried}) s
            LEFT JOIN (SELECT DeviceId, MAX(TimeStamp) AS Last_Event FROM {kwargs['from_table']} GROUP BY 1) l ON l.DeviceId = s.DeviceId
            WHERE l.Last_Event IS NULL OR {bucket}s.TimeStamp) >= {bucket}l.Last_Event)
            GROUP BY s.DeviceId, s.Parameter;
            """

    # phase_wait judges a wait by the greens and calls during it (phase_wait.sql). For the waits still open, the next run needs those
    # logged so far: the greens of each phase since the device's oldest open wait began (2 hours back at most, all a
    # wait is judged by), the one before that, and each phase's last call on (43) and last call off (44), however old, and the preempts (102, 104) and
    # pattern changes (131, kept as 700) from 15 minutes before the oldest open wait began, or of the last 15 minutes, and a preempt still
    # on, however old.
    if aggregation_name == 'phase_wait' and kwargs.get('incremental_run', False):
        previous = (" UNION ALL SELECT DeviceId, TimeStamp, Parameter FROM unmatched_previous WHERE EventId = 969"
                    if kwargs.get('unmatched', False) else '')
        query += f"""
            INSERT INTO unmatched_events
            WITH seen AS (
                SELECT DeviceId, TimeStamp, (CASE EventId WHEN 1 THEN 100 + Parameter WHEN 7 THEN 200 + Parameter WHEN 43 THEN 300 + Parameter
                                             WHEN 44 THEN 400 + Parameter WHEN 102 THEN 500 + Parameter WHEN 104 THEN 600 + Parameter
                                             ELSE 700 END)::INT16 AS Code
                FROM {kwargs['from_table']} WHERE (EventId IN (1, 7, 43, 44, 102, 104) AND Parameter BETWEEN 0 AND 99) OR EventId = 131{previous}
            ),
            oldest AS (
                SELECT w.DeviceId, GREATEST(MIN(w.TimeStamp), ANY_VALUE(n.Newest) - INTERVAL 2 HOUR) AS Since
                FROM unmatched_events w JOIN (SELECT DeviceId, MAX(TimeStamp) AS Newest FROM seen GROUP BY 1) n ON n.DeviceId = w.DeviceId
                WHERE w.EventId IN (902, 903) GROUP BY 1
            )
            SELECT DISTINCT s.TimeStamp, s.DeviceId, 969 AS EventId, s.Code AS Parameter, TRUE AS IsValid
            FROM seen s LEFT JOIN oldest o ON o.DeviceId = s.DeviceId
            JOIN (SELECT DeviceId, MAX(TimeStamp) AS Newest FROM seen GROUP BY 1) n ON n.DeviceId = s.DeviceId
            QUALIFY (s.Code // 100 < 3 AND s.TimeStamp >= o.Since)
                 -- preempts that a wait still open or about to begin can overlap with their recovery, and pattern changes just before it
                 OR (s.Code // 100 >= 5 AND s.TimeStamp >= LEAST(COALESCE(o.Since, n.Newest), n.Newest) - INTERVAL 15 MINUTE)
                 OR s.TimeStamp = MAX(CASE WHEN s.Code // 100 IN (3, 4) OR (s.Code // 100 < 3 AND s.TimeStamp < o.Since) THEN s.TimeStamp END)
                                  OVER (PARTITION BY s.DeviceId, s.Code)
                 -- a preempt still on, however old
                 OR (s.Code // 100 = 5 AND s.TimeStamp = MAX(s.TimeStamp) OVER (PARTITION BY s.DeviceId, s.Code)
                     AND s.TimeStamp > COALESCE(MAX(CASE WHEN s.Code // 100 = 6 THEN s.TimeStamp END)
                                                OVER (PARTITION BY s.DeviceId, s.Code % 100), '-infinity'::TIMESTAMP));
            """

    try:
        if to_sql: # return sql as string
            return query
        # Otherwise, execute the query
        conn.query(query)
        return None
    except Exception as e:
        print('Error when executing query for: ', aggregation_name)
        #print(query)
        raise e
