-- Coordination Aggregation
-- Aggregates coordination-related events from the timeline into time buckets
-- This provides per-time-bucket coordination state (Pattern, CycleLength, ActualCycleLength, ActualOffset, CoordPhases)
-- 
-- Events:
-- 131: Pattern Change (Parameter = pattern number)
-- 132: Cycle Length Change (Parameter = cycle length in seconds)
-- 316: Actual Cycle Length (Parameter = actual cycle length in seconds)
-- 318: Actual Cycle Offset (Parameter = actual offset in seconds)
-- 152: Coordinated phase begin (Parameter = phase), once a cycle for each coordinated phase
--
-- Note: 316 and 318 events may not be present in all systems. A CycleLength or ActualCycleLength not known yet (no event
-- before the bin, here or carried) is NULL, not 0; Pattern and ActualOffset read 0.
-- Note: When multiple events occur at the same timestamp, the highest value is used as tie-breaker for determinism.
-- 
-- Incremental Processing:
-- For incremental runs, the previous coordination state is stored as synthetic events in unmatched_events:
-- 931: Pattern, 932: CycleLength, 933: ActualCycleLength, 934: ActualOffset; 934 with a Parameter of 10000 or more is
-- 10000 + a coordinated phase of the device's last bin, stamped with its event, for a bin the next run finishes
-- These are read from unmatched_previous and injected at a sentinel timestamp to enable fill-forward.

-- Get pattern changes from timeline - get the last pattern value for each time bucket
WITH pattern_agg AS (
    SELECT 
        TIME_BUCKET(INTERVAL '{{bin_size}} minutes', StartTime) AS TimeStamp,
        DeviceId,
        LAST(EventValue ORDER BY StartTime, EventValue)::INT16 AS Pattern
    FROM timeline
    WHERE EventClass = 'Pattern Change'
    GROUP BY 1, 2
),

-- Get cycle length changes from timeline - get the last cycle length value for each time bucket
cycle_length_agg AS (
    SELECT 
        TIME_BUCKET(INTERVAL '{{bin_size}} minutes', StartTime) AS TimeStamp,
        DeviceId,
        LAST(EventValue ORDER BY StartTime, EventValue)::INT16 AS CycleLength
    FROM timeline
    WHERE EventClass = 'Cycle Length Change'
    GROUP BY 1, 2
),

-- Get actual cycle length events (316) from raw data - last value per time bucket
-- MAXTIME logs no 316 while it runs free: a programmed cycle of 0 (132) sets it to 0 there, else the last coordinated
-- one would be filled forward through free running. At the same time, the change to free wins.
actual_cycle_length_agg AS (
    SELECT 
        TIME_BUCKET(INTERVAL '{{bin_size}} minutes', TimeStamp) AS TimeStamp,
        DeviceId,
        LAST(Value ORDER BY TimeStamp, IsFree, Value)::INT16 AS ActualCycleLength
    FROM (
        SELECT TimeStamp, DeviceId, Parameter AS Value, FALSE AS IsFree FROM {{from_table}} WHERE EventId = 316
        UNION ALL
        SELECT StartTime, DeviceId, 0, TRUE FROM timeline WHERE EventClass = 'Cycle Length Change' AND EventValue = 0
          -- only where an actual cycle is logged: with no 316 at all ActualCycleLength stays unknown (NULL)
          AND DeviceId IN (SELECT DeviceId FROM {{from_table}} WHERE EventId = 316
{% if coord_state_found %}
                           UNION SELECT DeviceId FROM unmatched_previous WHERE EventId = 933
{% endif %}
                          )
    )
    GROUP BY 1, 2
),

-- Get actual cycle offset events (318) from raw data - last value per time bucket
actual_offset_agg AS (
    SELECT 
        TIME_BUCKET(INTERVAL '{{bin_size}} minutes', TimeStamp) AS TimeStamp,
        DeviceId,
        LAST(Parameter ORDER BY TimeStamp, Parameter)::INT16 AS ActualOffset
    FROM {{from_table}}
    WHERE EventId = 318
    GROUP BY 1, 2
),

-- The coordinated phases logged in each bin, as text ('2,6'). Not filled forward: a bin with none logged has NULL.
coord_phases_agg AS (
    SELECT TimeStamp, DeviceId, STRING_AGG(Phase::VARCHAR, ',' ORDER BY Phase) AS CoordPhases
    FROM (
        SELECT DISTINCT TIME_BUCKET(INTERVAL '{{bin_size}} minutes', TimeStamp) AS TimeStamp, DeviceId, Phase
        FROM (
            SELECT TimeStamp, DeviceId, Parameter AS Phase FROM {{from_table}} WHERE EventId = 152
{% if coord_state_found %}
            UNION ALL
            SELECT TimeStamp, DeviceId, Parameter - 10000 FROM unmatched_previous WHERE EventId = 934 AND Parameter >= 10000
{% endif %}
        )
    )
    GROUP BY 1, 2
),

-- The bins: those has_data finishes in this run with a Score of 0.5 or more, each signal's own. A bin is written once, by the
-- run that finishes it, with the values its events and the carried state give, so the rows are the same wherever runs are cut.
-- A bin finished in this run whose events came in an earlier run takes the carried state, which those events last set.
time_buckets AS (
    SELECT DISTINCT TimeStamp, DeviceId FROM has_data WHERE Score >= 0.5
),

-- Every event sets the values from its time on, in a bin written or not (one mostly in a data gap is not written, but its plan
-- change still holds after it), as the carried state has it across runs: so one run and runs cut anywhere give the same values.
bins AS (
    SELECT TimeStamp, DeviceId FROM time_buckets
    UNION SELECT TimeStamp, DeviceId FROM pattern_agg
    UNION SELECT TimeStamp, DeviceId FROM cycle_length_agg
    UNION SELECT TimeStamp, DeviceId FROM actual_cycle_length_agg
    UNION SELECT TimeStamp, DeviceId FROM actual_offset_agg
),

{% if coord_state_found %}
-- For incremental runs: extract previous state from synthetic events in unmatched_previous
-- Synthetic EventIds: 931=Pattern, 932=CycleLength, 933=ActualCycleLength, 934=ActualOffset
min_timestamp AS (
    SELECT MIN(TimeStamp) - INTERVAL '1 second' AS SentinelTimeStamp FROM bins
),

previous_state_injected AS (
    -- Pivot the synthetic events back into a row per DeviceId, injected at sentinel timestamp
    SELECT 
        (SELECT SentinelTimeStamp FROM min_timestamp) AS TimeStamp,
        DeviceId,
        MAX(CASE WHEN EventId = 931 THEN Parameter END)::INT16 AS Pattern,
        MAX(CASE WHEN EventId = 932 THEN Parameter END)::INT16 AS CycleLength,
        MAX(CASE WHEN EventId = 933 THEN Parameter END)::INT16 AS ActualCycleLength,
        MAX(CASE WHEN EventId = 934 AND Parameter < 10000 THEN Parameter END)::INT16 AS ActualOffset
    FROM unmatched_previous
    WHERE EventId IN (931, 932, 933, 934)
    GROUP BY DeviceId
),
{% endif %}

-- Fill forward values using window functions
-- First, join all aggregated values to time buckets
combined AS (
{% if coord_state_found %}
    -- Start with injected previous state for fill-forward seeding
    SELECT * FROM previous_state_injected
    UNION ALL
{% endif %}
    SELECT
        tb.TimeStamp,
        tb.DeviceId,
        p.Pattern,
        cl.CycleLength,
        acl.ActualCycleLength,
        ao.ActualOffset
    FROM bins tb
    LEFT JOIN pattern_agg p ON tb.TimeStamp = p.TimeStamp AND tb.DeviceId = p.DeviceId
    LEFT JOIN cycle_length_agg cl ON tb.TimeStamp = cl.TimeStamp AND tb.DeviceId = cl.DeviceId
    LEFT JOIN actual_cycle_length_agg acl ON tb.TimeStamp = acl.TimeStamp AND tb.DeviceId = acl.DeviceId
    LEFT JOIN actual_offset_agg ao ON tb.TimeStamp = ao.TimeStamp AND tb.DeviceId = ao.DeviceId
),

-- Fill forward missing values using LAST_VALUE with IGNORE NULLS
filled AS (
    SELECT
        TimeStamp,
        DeviceId,
        COALESCE(
            LAST_VALUE(Pattern IGNORE NULLS) OVER (PARTITION BY DeviceId ORDER BY TimeStamp ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW),
            0
        )::INT16 AS Pattern,
        LAST_VALUE(CycleLength IGNORE NULLS) OVER (PARTITION BY DeviceId ORDER BY TimeStamp ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW)::INT16 AS CycleLength,
        LAST_VALUE(ActualCycleLength IGNORE NULLS) OVER (PARTITION BY DeviceId ORDER BY TimeStamp ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW)::INT16 AS ActualCycleLength,
        COALESCE(
            LAST_VALUE(ActualOffset IGNORE NULLS) OVER (PARTITION BY DeviceId ORDER BY TimeStamp ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW),
            0
        )::INT16 AS ActualOffset
    FROM combined
)

-- Filter out the sentinel row and return only real time buckets
SELECT
    f.TimeStamp,
    f.DeviceId,
    f.Pattern,
    f.CycleLength,
    f.ActualCycleLength,
    f.ActualOffset,
    cp.CoordPhases
FROM filled f
INNER JOIN time_buckets tb ON f.TimeStamp = tb.TimeStamp AND f.DeviceId = tb.DeviceId
LEFT JOIN coord_phases_agg cp ON f.TimeStamp = cp.TimeStamp AND f.DeviceId = cp.DeviceId
