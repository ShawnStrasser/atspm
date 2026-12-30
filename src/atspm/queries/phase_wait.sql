-- Phase Wait Time Aggregation
-- Calculates binned average phase wait times per phase with preempt exclusion
-- 
-- This measure filters phase wait events from the timeline and:
-- 1. Excludes phase waits occurring during or within N minutes after a preempt
-- 2. Identifies skipped phases: the wait is longer than 1.5× the cycle length, and
--    a. the phase was called: its call was on during the wait (a 43 not yet followed by a 44, or a 43 or 44 logged in
--       the wait), and that call came on within skip_call_hours before the wait ended. A call on for longer is a phase on
--       recall, a stuck detector or a lost call end, and cannot be told from a skip; and
--    b. the signal passed it by during the wait: a phase on the other side of the barrier (1, 2, 5, 6 against 3, 4, 7, 8,
--       and so on by eights) was green, then started green again, so the signal went round without it; or a phase of its
--       own ring (1-4, 5-8, ...) did, with no pattern change in the wait or the 150 s before it (a change of plan can move
--       a turn to the other side of the main street phase); or a phase of its own ring was held green for 3 cycles
--       (5 minutes at least). A signal whose round is longer than the cycle on file (every phase running to its max, one
--       phase held long, free overnight) serves every phase once a round: each wait is long, and no phase is skipped.
--       Phases of the other ring on the same side of the barrier run beside it and say nothing about it. A flashing
--       yellow arrow during the wait changes nothing: the phase's own green was still not served.
-- 3. Relaxes that threshold for waits that saw a TSP adjustment, which delays
--    service without skipping it
-- 4. Handles free mode (cycle length = 0) using assumed cycle length; for MAXTIME a programmed cycle of 0 (132)
--    starts free mode, since no 316 is logged while free
-- 5. Uses MAX of cycle lengths at start and end of phase wait to avoid
--    false skip detection when cycle length changes mid-wait
--
-- Requires: timeline (must be run before this aggregation)
--
-- Parameters:
--   bin_size: Aggregation interval in minutes
--   preempt_recovery_seconds: Time after preempt ends to exclude phase waits
--   assumed_cycle_length: Fallback cycle length when in free mode (cycle = 0)
--   skip_multiplier: Threshold multiplier for skipped phase detection
--   tsp_skip_multiplier: Threshold multiplier used in place of skip_multiplier when
--                        a TSP adjustment occurred during the wait
--   skip_call_hours: How long before a wait ends its phase's call may have come on for the wait to be a skip
--   controller_type: Controller type string (case-insensitive). When 'maxtime', 
--                    uses ActualCycleLength (EventId 316) instead of CycleLength (EventId 132)

-- Get cycle length changes from timeline
-- For MAXTIME controllers, use ActualCycleLength events (316) from raw data
-- For others, use Cycle Length Change events from timeline
WITH cycle_length_events AS (
{% if controller_type|default('')|lower == 'maxtime' %}
    -- MAXTIME: Use ActualCycleLength events (316) directly from raw data
    -- These are more accurate than the programmed cycle length (132)
    SELECT 
        DeviceId,
        TimeStamp AS ChangeTime,
        Parameter AS CycleLength,
        FALSE AS IsFree
    FROM {{from_table}}
    WHERE EventId = 316
    UNION ALL
    -- MAXTIME logs no 316 while it runs free, so without this the last coordinated cycle would be kept all through
    -- free running. A programmed cycle of 0 (132) starts free running: cycle 0, so assumed_cycle_length applies.
    SELECT
        DeviceId,
        StartTime AS ChangeTime,
        0 AS CycleLength,
        TRUE AS IsFree
    FROM timeline
    WHERE EventClass = 'Cycle Length Change' AND IsValid AND EventValue = 0
{% else %}
    -- Non-MAXTIME: Use Cycle Length Change events from timeline
    SELECT 
        DeviceId,
        StartTime AS ChangeTime,
        EventValue AS CycleLength,
        FALSE AS IsFree
    FROM timeline
    WHERE EventClass = 'Cycle Length Change' AND IsValid
{% endif %}
{% if incremental_run|default(false) and unmatched|default(false) %}
    -- For incremental runs: inject previous cycle length state from unmatched_previous
    -- Synthetic EventId 932 stores the last known CycleLength
    -- Synthetic EventId 933 stores the last known ActualCycleLength (MAXTIME)
    UNION ALL
    -- It is the cycle in force when this run begins, so it holds from before any wait still open: stamped at the
    -- previous run's last event, it would leave a wait that began before that without a cycle (assumed_cycle_length).
    SELECT 
        DeviceId,
        '-infinity'::TIMESTAMP AS ChangeTime,
        Parameter AS CycleLength,
        FALSE AS IsFree
    FROM unmatched_previous
    WHERE EventId = {% if controller_type|default('')|lower == 'maxtime' %}933{% else %}932{% endif %}
{% endif %}
),
-- One row per time, since the ASOF joins below could pick any of several. The longer cycle length wins, as in
-- coordination_agg, and is the one less likely to report a skip; a change to free running at that time wins over both.
cycle_lengths AS (
    SELECT DeviceId, ChangeTime, CASE WHEN bool_or(IsFree) THEN 0 ELSE MAX(CycleLength) END AS CycleLength
    FROM cycle_length_events
    GROUP BY DeviceId, ChangeTime
),

-- The pattern in effect (254: free, which keeps no cycle however the last cycle length change reads), for long waits.
-- Incremental runs add the pattern of earlier runs (synthetic EventId 931, kept by coordination_agg).
patterns AS (
    SELECT DeviceId, StartTime AS ChangeTime, EventValue AS Pattern
    FROM timeline
    WHERE EventClass = 'Pattern Change' AND IsValid
{% if incremental_run|default(false) and unmatched|default(false) %}
    UNION ALL
    SELECT DeviceId, '-infinity'::TIMESTAMP AS ChangeTime, Parameter AS Pattern
    FROM unmatched_previous
    WHERE EventId = 931
{% endif %}
),

-- Get preempt intervals and extend by recovery time
preempt_intervals AS (
    SELECT
        DeviceId,
        StartTime AS PreemptStart,
        -- Variable 'preempt_recovery_seconds' defines the exclusion window after preempt ends
        -- If EndTime is NULL (unmatched preempt), apply recovery time to StartTime
        COALESCE(EndTime, StartTime) + INTERVAL '{{preempt_recovery_seconds}}' SECOND AS ExclusionEnd
    FROM timeline
    WHERE EventClass = 'Preempt' AND IsValid
{% if incremental_run|default(false) and unmatched|default(false) %}
    -- Preempts of earlier runs (synthetic EventId 969, Parameter 500 + number for 102, 600 + number for 104), paired with
    -- this run's ends, so a wait that ends in this run is left out for a preempt the run before saw
    UNION ALL
    SELECT DeviceId, TimeStamp, COALESCE(CASE WHEN NextKind = 6 THEN NextTime END, TimeStamp) + INTERVAL '{{preempt_recovery_seconds}}' SECOND
    FROM (
        SELECT *, LEAD(Kind) OVER w AS NextKind, LEAD(TimeStamp) OVER w AS NextTime
        FROM (
            SELECT DeviceId, TimeStamp, Parameter % 100 AS Number, Parameter // 100 AS Kind FROM unmatched_previous
            WHERE EventId = 969 AND Parameter // 100 IN (5, 6)
            UNION ALL
            SELECT DeviceId, TimeStamp, Parameter, CASE EventId WHEN 102 THEN 5 ELSE 6 END FROM {{from_table}} WHERE EventId IN (102, 104)
        )
        WINDOW w AS (PARTITION BY DeviceId, Number ORDER BY TimeStamp, Kind)
    )
    WHERE Kind = 5 AND TimeStamp < (SELECT MIN(TimeStamp) FROM {{from_table}})
{% endif %}
),

-- Get TSP adjustment events. Unlike a preempt these are not excluded: TSP delays
-- service rather than skipping it, so a wait that saw one is judged against a
-- higher multiplier instead of being dropped. Only the event time is needed - the
-- timeline's EndTime for these runs to the next adjustment on the same phase, which
-- says nothing about how long the adjustment itself lasted.
tsp_adjustments AS (
    SELECT
        DeviceId,
        StartTime AS AdjustTime
    FROM timeline
    WHERE EventClass = 'TSP Adjustment' AND IsValid
),

-- Get all phase wait events from timeline
phase_waits_raw AS (
    SELECT
        DeviceId,
        StartTime,
        EndTime,
        Duration,
        EventValue AS Phase
    FROM timeline
    WHERE EventClass = 'Phase Wait' AND IsValid
),

-- Flag phase waits that overlap with preempt exclusion windows
-- Proper overlap detection: ranges overlap if Start1 < End2 AND Start2 < End1
phase_waits_flagged AS (
    SELECT
        pw.*,
        -- Flag TRUE if this phase wait overlaps with any preempt exclusion window
        -- Overlap occurs when: PW.Start < Preempt.ExclusionEnd AND Preempt.PreemptStart < PW.End
        COALESCE(bool_or(
            pw.StartTime < p.ExclusionEnd AND p.PreemptStart < pw.EndTime
        ), FALSE) AS PreemptFlag
    FROM phase_waits_raw pw
    LEFT JOIN preempt_intervals p ON pw.DeviceId = p.DeviceId
    GROUP BY pw.DeviceId, pw.StartTime, pw.EndTime, pw.Duration, pw.Phase
),

-- Join with cycle length using ASOF joins to get cycle length at BOTH start and end
-- This handles the edge case where cycle length changes mid-wait:
-- e.g., phase wait starts at cycle=120, cycle changes to 60 mid-wait, wait ends
-- Without this, the 60s cycle would cause false skip detection
phase_waits_with_cycle AS (
    SELECT
        pw.*,
        -- Get cycle length active at the START of the phase wait
        COALESCE(NULLIF(cl_start.CycleLength, 0), {{assumed_cycle_length}}) AS StartCycleLength,
        -- Get cycle length active at the END of the phase wait
        COALESCE(NULLIF(cl_end.CycleLength, 0), {{assumed_cycle_length}}) AS EndCycleLength,
        -- TRUE when a TSP adjustment landed inside the wait. The ASOF join returns
        -- the latest adjustment at or before EndTime, so comparing that one against
        -- StartTime is enough to know whether any fell in the window - and it stays
        -- linear, where joining on the whole window would be quadratic. At a signal
        -- calling TSP every cycle that product is millions of rows per device.
        COALESCE(tsp.AdjustTime >= pw.StartTime, FALSE) AS TspFlag,
        -- running free (pattern 254, or no cycle length) at the wait's start or end: no cycle to judge a long wait by
        (COALESCE(cl_start.CycleLength, 0) = 0 OR COALESCE(cl_end.CycleLength, 0) = 0
         OR COALESCE(pt_start.Pattern = 254, FALSE) OR COALESCE(pt_end.Pattern = 254, FALSE)) AS IsFree
    FROM phase_waits_flagged pw
    -- ASOF join: find the most recent cycle length change before or at StartTime
    ASOF LEFT JOIN cycle_lengths cl_start 
        ON pw.DeviceId = cl_start.DeviceId 
        AND pw.StartTime >= cl_start.ChangeTime
    -- ASOF join: find the most recent cycle length change before or at EndTime
    ASOF LEFT JOIN cycle_lengths cl_end
        ON pw.DeviceId = cl_end.DeviceId
        AND pw.EndTime >= cl_end.ChangeTime
    -- ASOF join: find the most recent TSP adjustment before or at EndTime
    ASOF LEFT JOIN tsp_adjustments tsp
        ON pw.DeviceId = tsp.DeviceId
        AND pw.EndTime >= tsp.AdjustTime
    ASOF LEFT JOIN patterns pt_start
        ON pw.DeviceId = pt_start.DeviceId
        AND pw.StartTime >= pt_start.ChangeTime
    ASOF LEFT JOIN patterns pt_end
        ON pw.DeviceId = pt_end.DeviceId
        AND pw.EndTime >= pt_end.ChangeTime
    WHERE NOT pw.PreemptFlag
),

-- Flag the waits long enough to be a skip, using the MAXIMUM of start and end cycle lengths
-- This prevents false positives when cycle length decreases mid-wait
phase_waits_classified AS (
    SELECT
        *,
        -- Use the MAX of start and end cycle lengths to be conservative
        -- This ensures we don't flag a phase as skipped just because
        -- the cycle length dropped after the phase started waiting
        GREATEST(StartCycleLength, EndCycleLength) AS EffectiveCycleLength,
        -- A wait that saw a TSP adjustment is held to the looser threshold. TSP
        -- pushes service later in the cycle, so where calls are frequent the
        -- ordinary multiplier reports skips for phases that were in fact served.
        CASE WHEN Duration > (GREATEST(StartCycleLength, EndCycleLength) *
                 CASE WHEN TspFlag THEN {{tsp_skip_multiplier}} ELSE {{skip_multiplier}} END)
             THEN 1 ELSE 0 END AS IsLong
    FROM phase_waits_with_cycle
),

-- What the long waits are judged by. Kind 1 = green start, 2 = green end, 3 = call on, 4 = call off.
-- Incremental runs add those of earlier runs a wait still open began before (synthetic EventId 969, Parameter = kind * 100 + phase).
service_events AS MATERIALIZED (
    SELECT DeviceId, TimeStamp, Parameter AS Phase, CASE EventId WHEN 1 THEN 1 WHEN 7 THEN 2 WHEN 43 THEN 3 ELSE 4 END AS Kind
    FROM {{from_table}} WHERE EventId IN (1, 7, 43, 44)
{% if incremental_run|default(false) and unmatched|default(false) %}
    UNION ALL
    SELECT DeviceId, TimeStamp, Parameter % 100, Parameter // 100 FROM unmatched_previous WHERE EventId = 969
{% endif %}
),
greens AS (
    -- GreenEnd is null only for a green still on at the end of the events; one whose end was lost (another green start
    -- comes next) counts at its start only
    SELECT DeviceId, Phase, TimeStamp AS GreenStart,
        CASE WHEN NextKind = 2 THEN NextTime WHEN NextKind = 1 THEN TimeStamp END AS GreenEnd
    FROM (
        SELECT *, LEAD(Kind) OVER w AS NextKind, LEAD(TimeStamp) OVER w AS NextTime
        FROM service_events WHERE Kind IN (1, 2)
        WINDOW w AS (PARTITION BY DeviceId, Phase ORDER BY TimeStamp, Kind DESC)
    )
    WHERE Kind = 1
),
long_waits AS MATERIALIZED (
    -- judged by its last 2 hours at most, so a wait open for days keeps no more than that between runs (data_aggregator.py)
    SELECT *, GREATEST(StartTime, EndTime - INTERVAL 2 HOUR) AS JudgeFrom FROM phase_waits_classified WHERE IsLong = 1
),
-- The times of the pattern changes, of earlier runs too (synthetic EventId 969, Parameter 700)
plan_changes AS (
    SELECT DeviceId, TimeStamp FROM {{from_table}} WHERE EventId = 131
{% if incremental_run|default(false) and unmatched|default(false) %}
    UNION ALL
    SELECT DeviceId, TimeStamp FROM unmatched_previous WHERE EventId = 969 AND Parameter // 100 = 7
{% endif %}
),
-- Long waits during which a phase across the barrier, or one of the same ring away from a pattern change, was green, then
-- started green again, or a phase of the same ring was held green for 3 cycles (5 minutes at least). A green with no
-- logged end is not taken as held.
passed_by AS (
    SELECT DISTINCT DeviceId, Phase, StartTime
    FROM (
        SELECT w.DeviceId, w.Phase, w.StartTime
        FROM (
            SELECT w.DeviceId, w.Phase, w.StartTime, w.JudgeFrom, w.EndTime, g.Phase AS Other
            FROM long_waits w
            JOIN greens g ON g.DeviceId = w.DeviceId AND g.Phase <> w.Phase AND (g.Phase - 1) // 8 = (w.Phase - 1) // 8
                AND g.GreenStart < w.EndTime AND COALESCE(g.GreenEnd, w.EndTime) > w.JudgeFrom
            GROUP BY ALL
            HAVING COUNT(*) >= 2
        ) w
        WHERE (w.Other - 1) % 4 // 2 <> (w.Phase - 1) % 4 // 2
           OR ((w.Other - 1) // 4 = (w.Phase - 1) // 4
               AND NOT EXISTS (SELECT 1 FROM plan_changes c WHERE c.DeviceId = w.DeviceId
                               AND c.TimeStamp > w.JudgeFrom - INTERVAL 150 SECOND AND c.TimeStamp <= w.EndTime))
        UNION ALL
        SELECT w.DeviceId, w.Phase, w.StartTime
        FROM long_waits w
        JOIN greens g ON g.DeviceId = w.DeviceId AND g.Phase <> w.Phase AND (g.Phase - 1) // 4 = (w.Phase - 1) // 4
            AND g.GreenEnd IS NOT NULL AND g.GreenStart < w.EndTime AND g.GreenEnd > w.JudgeFrom
        WHERE date_diff('millisecond', GREATEST(g.GreenStart, w.JudgeFrom), LEAST(g.GreenEnd, w.EndTime)) / 1000.0
              >= GREATEST(3 * w.EffectiveCycleLength, 300)
    )
),
-- Long waits whose phase was called: the last call event by the wait's end is a 43 or falls in the wait, and the
-- last 43 came on within skip_call_hours of the wait's end
called AS (
    SELECT w.DeviceId, w.Phase, w.StartTime
    FROM long_waits w
    ASOF JOIN (SELECT DeviceId, Phase, TimeStamp FROM service_events WHERE Kind = 3) o
        ON o.DeviceId = w.DeviceId AND o.Phase = w.Phase AND w.EndTime >= o.TimeStamp
    ASOF JOIN (SELECT DeviceId, Phase, TimeStamp, Kind FROM service_events WHERE Kind IN (3, 4)) l
        ON l.DeviceId = w.DeviceId AND l.Phase = w.Phase AND w.EndTime >= l.TimeStamp
    WHERE o.TimeStamp >= w.EndTime - INTERVAL '{{skip_call_hours}}' HOUR
      AND (l.Kind = 3 OR l.TimeStamp >= w.StartTime)
),
phase_waits_judged AS (
    SELECT w.*,
        CASE WHEN w.IsLong = 1 AND p.Phase IS NOT NULL AND c.Phase IS NOT NULL THEN 1 ELSE 0 END AS IsSkipped,
        -- A long wait: called, not skipped, on a cycle (not free), over long_wait_multiplier cycles (the TSP multiplier
        -- where a TSP adjustment landed in it, and never under skip_multiplier: only the waits judged for skips qualify)
        CASE WHEN w.IsLong = 1 AND p.Phase IS NULL AND c.Phase IS NOT NULL AND NOT w.IsFree
              AND w.Duration > w.EffectiveCycleLength * GREATEST({{long_wait_multiplier}}, {{skip_multiplier}},
                                                                 CASE WHEN w.TspFlag THEN {{tsp_skip_multiplier}} ELSE 0 END)
             THEN 1 ELSE 0 END AS IsLongWait
    FROM phase_waits_classified w
    LEFT JOIN passed_by p ON p.DeviceId = w.DeviceId AND p.Phase = w.Phase AND p.StartTime = w.StartTime
    LEFT JOIN called c ON c.DeviceId = w.DeviceId AND c.Phase = w.Phase AND c.StartTime = w.StartTime
)

-- Final aggregation by time bucket, device, and phase
SELECT
    TIME_BUCKET(INTERVAL '{{bin_size}} minutes', EndTime) AS TimeStamp,
    DeviceId,
    Phase,
    AVG(Duration) AS AvgPhaseWait,
    MAX(Duration) AS MaxPhaseWait,
    SUM(IsSkipped) AS TotalSkips,
    COUNT(*)::INT32 AS Samples,
    SUM(IsLongWait) AS TotalLongWaits
FROM phase_waits_judged
GROUP BY 1, 2, 3
