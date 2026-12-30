--Timeline Events for Troubleshooting by Visualizing What Happened
--Written in SQL for DuckDB. This is a jinja2 template, with variables inside curly braces.
--jinja2 macros are used to reduce code duplication for common patterns.

-- Two events stamped in the same tenth of a second have to be sorted by something other than time, or their order
-- changes from run to run. The sorts here break those ties on EventId, so a start comes before its end (a momentary
-- interval, not a new one starting as the old one ends), except that 65 sorts before 67 and 93 before 94. A toggle's
-- ties are on Parameter, so off comes before on.
-- Pair matching start/end events into intervals with a validity flag.
-- max_duration (seconds), when given, is a sanity check: intervals longer than that are marked invalid.
{% macro paired_event(name, start_event, end_event, partition_cols='DeviceID, Parameter', order_by='TimeStamp, EventId', max_duration=none, source='UncommonEvents', carried_end=none) -%}
{{ name }}1 AS
	(
	SELECT *,
		LEAD(TimeStamp) OVER (PARTITION BY {{ partition_cols }} ORDER BY {{ order_by }}) AS EndTime,
		LEAD(EventId) OVER (PARTITION BY {{ partition_cols }} ORDER BY {{ order_by }}) AS NextEventId
	{%- if carried_end is not none and unmatched %}
	-- the stream's last event from earlier runs when it was an end event (synthetic {{ carried_end }}), so two end events in a
	-- row are paired across runs as within one
	FROM (SELECT TimeStamp, DeviceID, EventId, Parameter FROM {{ source }} WHERE EventId IN ({{ start_event }}, {{ end_event }})
	      UNION ALL
	      SELECT TimeStamp, DeviceID, {{ end_event }} AS EventId, Parameter FROM unmatched_previous WHERE EventId = {{ carried_end }})
	{%- else %}
	FROM {{ source }}
	WHERE EventId IN ({{ start_event }}, {{ end_event }})
	{%- endif %}
	),
{{ name }} AS
	(
	SELECT TimeStamp, DeviceID, EventID, Parameter, EndTime,
		   CASE WHEN EventId = {{ start_event }} AND NextEventId = {{ end_event }}
				{%- if max_duration is not none %} AND DATE_DIFF('millisecond', TimeStamp, EndTime) <= {{ max_duration * 1000 }}{% endif %}
				THEN TRUE ELSE FALSE END AS IsValid
	FROM {{ name }}1
	WHERE EventId = {{ start_event }} OR (EventId = {{ end_event }} AND NextEventId = {{ end_event }})
	)
{%- endmacro %}

-- Capture on/off style toggles as intervals with validity flags.
{% macro parameter_toggle(name, event_id, on_value=1, off_value=0, partition_cols='DeviceID, EventId') -%}
{{ name }}1 AS
	(
	SELECT *,
		LEAD(TimeStamp) OVER (PARTITION BY {{ partition_cols }} ORDER BY TimeStamp, Parameter) AS EndTime,
		LEAD(Parameter) OVER (PARTITION BY {{ partition_cols }} ORDER BY TimeStamp, Parameter) AS NextParameter
	FROM UncommonEvents
	WHERE EventId = {{ event_id }}
	),
{{ name }} AS
	(
	SELECT TimeStamp, DeviceID, EventId, Parameter, EndTime,
		   CASE WHEN Parameter = {{ on_value }} AND NextParameter = {{ off_value }} THEN TRUE ELSE FALSE END AS IsValid
	FROM {{ name }}1
	WHERE Parameter = {{ on_value }} OR (Parameter = {{ off_value }} AND NextParameter = {{ off_value }})
	)
{%- endmacro %}

-- Create a point-in-time event with a cushioned EndTime and validity flag.
{% macro instant_event(name, event_id) -%}
{{ name }} AS
	(
	SELECT TimeStamp, DeviceID, EventId, Parameter,
	       TimeStamp + INTERVAL ({{cushion_time}}) SECOND AS EndTime,
	       TRUE AS IsValid
	FROM UncommonEvents
	WHERE EventId = {{ event_id }}
	)
{%- endmacro %}

WITH
-- Most of what timeline reads is rare, and each of those reads would otherwise scan every event looking for its few.
-- They share one read here. The common events, phase states and calls, are read where needed. Detector on and off
-- (81, 82) are not used at all, and event ids above 218 are vendor-specific except for the synthetic ones below and 905, a configured press still
-- waiting for its walk at the end of the last run (see PedDelay1).
UncommonEvents AS MATERIALIZED
	(
	SELECT * FROM {{from_table}}
	WHERE (EventId <= 218 AND EventId NOT IN (1, 7, 8, 9, 10, 11, 43, 44, 81, 82)) OR EventId = 905
	),
-- Paired event macros
{{ paired_event('AdvanceWarningOverlap', 71, 72) }},
{{ paired_event('AdvanceWarningPhase', 55, 56) }},
{{ paired_event('FYA', 32, 33) }},
{{ paired_event('GreenPaired', 1, 7, source=from_table, carried_end=966) }},
-- A green is over once its phase logs the end of its yellow (9) or its red clearance (10, 11). One that runs on past them lost
-- its own end (7), and the start of the phase's next green too, so it was drawn to the end of that one: invalid, its end is not known.
PhaseClearances AS (
	SELECT TimeStamp, DeviceID, Parameter FROM {{from_table}} WHERE EventId IN (9, 10, 11)
	{%- if unmatched %}
	-- For a green still open from earlier runs: the phase's last yellow and red ends (967, 968). An open red clearance (10) is in the events.
	UNION ALL
	SELECT TimeStamp, DeviceID, Parameter FROM unmatched_previous WHERE EventId IN (967, 968)
	{%- endif %}
),
Green AS (
	SELECT g.TimeStamp, g.DeviceID, g.EventID, g.Parameter, g.EndTime,
	       g.IsValid AND NOT COALESCE(c.TimeStamp < g.EndTime, FALSE) AS IsValid
	FROM GreenPaired g
	ASOF LEFT JOIN PhaseClearances c
		ON g.DeviceID = c.DeviceID AND g.Parameter = c.Parameter AND g.TimeStamp < c.TimeStamp
),
-- Phase yellow/red clearance intervals over 10 seconds indicate bad data, so flag them invalid.
{{ paired_event('Yellow', 8, 9, max_duration=10, source=from_table, carried_end=967) }},
{{ paired_event('Red', 10, 11, max_duration=10, source=from_table, carried_end=968) }},
{{ paired_event('OverlapPed', 67, 65) }},
{{ paired_event('Ped', 21, 23) }},
{{ paired_event('PhaseCall', 43, 44, source=from_table) }},
{{ paired_event('PhaseHold', 41, 42) }},
{{ paired_event('PhaseOmit', 46, 47) }},
{{ paired_event('PedOmit', 48, 49) }},
{{ paired_event('PedDetectorFailed', 91, 92) }},
{{ paired_event('Preempt', 102, 104) }},
{{ paired_event('SpecialFunction', 176, 177) }},
{{ paired_event('TSP_Checkin', 112, 115) }},
{{ paired_event('TSP_Detector', 94, 93) }},
{{ paired_event('TSP_Service', 118, 119) }},


-- Parameter toggle macros
{{ parameter_toggle('AuxSwitch', 202) }},
{{ parameter_toggle('StopTime', 180) }},
{{ parameter_toggle('ManualControl', 178) }},

-- Instant event macros
-- Instant events have no real duration, so keep their EventIds in the clock update exemption list in the final SELECT.
{{ instant_event('Coord', 131) }},
{{ instant_event('IntervalAdvance', 179) }},
{{ instant_event('PowerFailure', 182) }},
{{ instant_event('PowerRestored', 184) }},
{{ instant_event('CycleLengthChange', 132) }},
{{ instant_event('OffsetChange', 133) }},
{{ instant_event('ClockUpdate', 181) }},

-- Controller clock update (181) windows used only for invalidation, not output. The Parameter
-- (correction in seconds) is optional and often 0, so the size of the jump is unknown. A fixed window
-- of 5 seconds either side of the event covers most updates; intervals overlapping it are marked
-- invalid in the final SELECT.
ClockUpdateWindow AS
	(
	SELECT DeviceID,
	       TimeStamp - INTERVAL 5 SECOND AS StartTime,
	       TimeStamp + INTERVAL 5 SECOND AS EndTime
	FROM UncommonEvents
	WHERE EventId = 181
	),

{% if controller_type|default('')|lower == 'siemens' %}
-- Siemens controllers write a new log each hour. Logging stops at the top of the hour and resumes a few
-- seconds later (sometimes 30 or more) with EventId 1000 and a snapshot of the current state, all stamped
-- with the restart time. Events in between are lost, so an interval running across the hour has its true
-- start or end replaced by the snapshot time. The window runs from the device's last event before the
-- restart, but no earlier than the top of the hour, through the restart itself, which catches intervals
-- that start in the snapshot.
SiemensLogStart AS
	(
	SELECT DISTINCT DeviceID, TimeStamp
	FROM {{from_table}}
	WHERE EventId = 1000
	),
SiemensLogGapWindow AS
	(
	SELECT s.DeviceID,
	       GREATEST(COALESCE(r.TimeStamp, DATE_TRUNC('hour', s.TimeStamp)), DATE_TRUNC('hour', s.TimeStamp)) AS StartTime,
	       s.TimeStamp + INTERVAL 1 MILLISECOND AS EndTime
	FROM SiemensLogStart s
	ASOF LEFT JOIN {{from_table}} r ON s.DeviceID = r.DeviceID AND s.TimeStamp > r.TimeStamp
	),
{% endif %}

{% if event_gap_schedule %}
-- A device that logs nothing for longer than the threshold has dropped out, and an interval paired across
-- the silence has lost whatever happened during it. The window is the silence itself, from the last
-- event before it to the first event after it.
EventGapWindow AS
	(
	{% include 'event_gaps.sql' %}
	),
{% endif %}

-- Windows where event timestamps can't be trusted. EndTime is the latest end of any window starting at or
-- before this one, so the ASOF join in the final SELECT only needs the latest window starting before an
-- interval ends, even when windows differ in length. Windows starting together all get the latest end of the group,
-- since the ASOF join could pick any of them.
InvalidWindow AS
	(
	SELECT DeviceID, StartTime,
	       MAX(EndTime) OVER (PARTITION BY DeviceID ORDER BY StartTime) AS EndTime
	FROM (
		SELECT DeviceID, StartTime, EndTime FROM ClockUpdateWindow
		{% if controller_type|default('')|lower == 'siemens' %}
		UNION ALL
		SELECT DeviceID, StartTime, EndTime FROM SiemensLogGapWindow
		{% endif %}
		{% if event_gap_schedule %}
		UNION ALL
		SELECT DeviceID, StartTime, EndTime FROM EventGapWindow
		{% endif %}
	)
	),


-- Phase Wait Logic (Revised)
-- Measures how long a phase waits after being called until it gets green.
-- Key events: 43=Phase Call Registered, 44=Phase Call Dropped, 1=Green Start, 7=Green End
--
-- Rules:
-- 1. 43→1 (no 44 in between): Valid Phase Wait from 43 to 1
-- 2. 43→44: Dropped call, NO Phase Wait event (call cancelled before green)
-- 3. 43→1→7→1 (no 44 between 7 and next 1): Persistent call, creates ANOTHER Phase Wait from 7 to 1
-- 4. 43→1→7→44: Call drops after green, no more Phase Wait events from this call
--
-- State tracking for incremental processing:
-- - EventId 902: Unmatched Phase Call (43 waiting for resolution)
-- - EventId 903: Unmatched Green End with active call (7 waiting for next event)
-- - EventId 904: Green currently active marker (1 at end of chunk, waiting for 7 in next chunk)
--                This marker tells the next chunk that when a 7 arrives, the call was active
--
-- The algorithm:
-- 1. Filter to relevant events (43, 44, 1, 7)
-- 2. Use LEAD to see next event
-- 3. Track call state: call is active if most recent 43/44 was 43 (not 44)
-- 4. 43→1 creates Phase Wait (and call state becomes active)
-- 5. 7→1 creates Phase Wait ONLY if call is still active (no 44 since last 43)
-- 6. (Dropped in 3.2.0: whether the call is ended by a 44 before the next 43 is only known after the green that ends the wait, so a wait
--    judged by it would differ with where runs are cut.)
-- 7. A Phase Wait is invalid when the device logged no call on any phase during it or in the 15 minutes before it ended.
--    The call state was then not being logged, so "no 44 since the last 43" means nothing. A controller can come back
--    from an outage logging greens but no calls for days, and a phase its timing plan leaves out overnight then "waits"
--    for hours. Other phases' calls are the test, since a phase with its own call held on, by a stuck detector say, logs
--    no 43 or 44 of its own for as long as that lasts.
-- 8. A data gap (the device logging nothing, see EventGapWindow) drops every call. The 44 that ended a call may be
--    among the events lost in the gap, so a call that was on before it says nothing about after it. Without this, a
--    call registered just before an outage made every green-to-green after it a "wait", and the side street of a
--    signal resting in main-street green overnight was reported skipped. The wait spanning the gap itself is kept
--    but invalid.
{% if unmatched %}
-- Incremental mode: Include 43, 44, 1, 7 from raw_data, and 902/903/904 from unmatched_previous
-- 902 from previous chunk means an unmatched call is active
-- 903 from previous chunk means green end with active call (call is still active)
-- 904 from previous chunk means a green was active and call persisted
PhaseWait_Source AS (
    SELECT TimeStamp, DeviceID, EventId, Parameter FROM raw_data WHERE EventId IN (43, 44, 1, 7)
    UNION ALL
    SELECT TimeStamp, DeviceId, EventId, Parameter FROM unmatched_previous WHERE EventId IN (902, 903, 904)
),
{% else %}
-- Batch mode or first chunk: Use from_table directly
PhaseWait_Source AS (
    SELECT TimeStamp, DeviceID, EventId, Parameter FROM {{from_table}} WHERE EventId IN (43, 44, 1, 7, 902, 903, 904)
),
{% endif %}
-- Rule 8: a call reset (EventId -1, never output) for each of the device's phases just before the first event after
-- each data gap.
PhaseWait_Resets AS (
{% if event_gap_schedule %}
    SELECT g.EndTime - INTERVAL 1 MILLISECOND AS TimeStamp, g.DeviceID, -1 AS EventId, p.Parameter
    FROM EventGapWindow g
    JOIN (SELECT DISTINCT DeviceID, Parameter FROM PhaseWait_Source) p ON p.DeviceID = g.DeviceID
{% else %}
    SELECT * FROM PhaseWait_Source WHERE FALSE
{% endif %}
),
PhaseWait_WithCallState AS (
    SELECT *,
        -- Find the most recent call state change (43=call active, 44 or a reset=call inactive)
        LAST_VALUE(CASE WHEN EventId IN (43, 44, -1{% if unmatched %}, 902, 903, 904{% endif %}) THEN EventId END IGNORE NULLS)
            OVER (PARTITION BY DeviceID, Parameter ORDER BY TimeStamp, EventId
                  ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS LastCallChangeEvent,
        MAX(CASE WHEN EventId = -1 THEN TimeStamp END) OVER (PARTITION BY DeviceID, Parameter) AS LastResetTime
    FROM (SELECT * FROM PhaseWait_Source UNION ALL SELECT * FROM PhaseWait_Resets)
),
PhaseWait_Events AS (
    SELECT *,
        LEAD(EventId) OVER (PARTITION BY DeviceID, Parameter ORDER BY TimeStamp, EventId) AS NextEventId,
        LEAD(TimeStamp) OVER (PARTITION BY DeviceID, Parameter ORDER BY TimeStamp, EventId) AS NextTime,
        -- Call is active if the most recent call-state event was 43, 902, 903, or 904 (not 44 or a reset)
        COALESCE(LastCallChangeEvent IN (43, 902, 903, 904), FALSE) AS CallIsActive
    FROM PhaseWait_WithCallState
    WHERE EventId <> -1
),
-- Case 1: Phase Call (43 or 902) directly followed by Green Start (1) = Phase Wait
PhaseWait_CallToGreen AS (
    SELECT TimeStamp, DeviceID, 901 AS EventID, Parameter, NextTime AS EndTime
    FROM PhaseWait_Events
    WHERE EventId IN (43, 902) AND NextEventId = 1
),
-- Case 2: Green End (7 or 903) directly followed by Green Start (1) = Persistent call Phase Wait
-- This ONLY counts if call is still active (most recent 43/44 was 43)
PhaseWait_PersistentCall AS (
    SELECT TimeStamp, DeviceID, 901 AS EventID, Parameter, NextTime AS EndTime
    FROM PhaseWait_Events
    WHERE EventId IN (7, 903) 
      AND NextEventId = 1 
      AND CallIsActive = TRUE
),
-- Combine Phase Wait events and inherit validity from the PhaseCall CTE
-- A Phase Wait is valid if the underlying Phase Call (43→44) is valid
PhaseWait_Combined AS (
    SELECT * FROM PhaseWait_CallToGreen
    UNION ALL
    SELECT * FROM PhaseWait_PersistentCall
),
-- Invalid signal state events indicate missing/corrupt data during that time period
-- Only include matched events (EndTime IS NOT NULL) - unmatched events at chunk boundaries
-- will be resolved in subsequent chunks and shouldn't invalidate Phase Wait events
-- Two end events in a row count too (events lost between them); the stream's last end event is carried (966 to 968).
InvalidEvents AS (
    SELECT DeviceID, TimeStamp AS StartTime, EndTime FROM Green WHERE IsValid = FALSE AND EndTime IS NOT NULL
    UNION ALL
    SELECT DeviceID, TimeStamp AS StartTime, EndTime FROM Yellow WHERE IsValid = FALSE AND EndTime IS NOT NULL
    UNION ALL
    SELECT DeviceID, TimeStamp AS StartTime, EndTime FROM Red WHERE IsValid = FALSE AND EndTime IS NOT NULL
),
-- Every call event of each device. Incremental runs add the device's last one from earlier runs (synthetic EventId 955).
PhaseWait_DeviceCalls AS (
    SELECT DeviceID, TimeStamp FROM {{from_table}} WHERE EventId IN (43, 44{% if unmatched %}, 955{% endif %})
),
PhaseWait_WithValidity AS (
    SELECT 
        pw.TimeStamp, pw.DeviceID, pw.EventID, pw.Parameter, pw.EndTime,
        -- Phase Wait is invalid if: (1) an invalid green, yellow or red interval of the device that ended by the end of the wait
        -- overlaps it, or (2) the device was not logging calls (rule 7), or (3) it spans a data gap (rule 8). Only what is known
        -- when the wait ends counts, so the verdict is the same wherever runs are cut; an invalid interval that ended in an
        -- earlier run while the wait was open marks its carried start (902/903) invalid there, which the wait inherits.
        -- Using proper overlap detection: ranges overlap if Start1 < End2 AND Start2 < End1
        CASE 
            WHEN COALESCE(dc.TimeStamp >= LEAST(pw.TimeStamp, pw.EndTime - INTERVAL 15 MINUTE), FALSE) = FALSE THEN FALSE
            WHEN EXISTS (
                SELECT 1 FROM InvalidEvents ie 
                WHERE ie.DeviceID = pw.DeviceID
                AND pw.TimeStamp < ie.EndTime 
                AND ie.StartTime < pw.EndTime
                AND ie.EndTime <= pw.EndTime
            ) THEN FALSE
            {% if event_gap_schedule %}
            -- Rule 8: a wait spanning a data gap lost whatever happened during it
            WHEN EXISTS (
                SELECT 1 FROM EventGapWindow g
                WHERE g.DeviceID = pw.DeviceID
                AND pw.TimeStamp < g.EndTime
                AND g.StartTime < pw.EndTime
            ) THEN FALSE
            {% endif %}
            ELSE TRUE
        END AS IsValid
    FROM PhaseWait_Combined pw
    -- The device's latest call at or before the end of the wait
    ASOF LEFT JOIN PhaseWait_DeviceCalls dc
        ON pw.DeviceID = dc.DeviceID
        AND pw.EndTime >= dc.TimeStamp
),
-- Unmatched events for incremental processing
-- A wait still open (its carried start, 902 or 903) is invalid once an invalid interval of its device ends after it began: the
-- wait will overlap it and end after it, so it would be invalid in one run too. The next run's wait inherits the verdict.
PhaseWait_UnmatchedCall AS (
    SELECT pw.TimeStamp, pw.DeviceID, 902 AS EventID, pw.Parameter, NULL::TIMESTAMP AS EndTime,
           NOT EXISTS (SELECT 1 FROM InvalidEvents ie WHERE ie.DeviceID = pw.DeviceID AND ie.EndTime > pw.TimeStamp) AS IsValid
    FROM PhaseWait_Events pw
    WHERE pw.EventId IN (43, 902) AND pw.NextEventId IS NULL
      AND (pw.LastResetTime IS NULL OR pw.TimeStamp > pw.LastResetTime)
),
PhaseWait_UnmatchedGreenEnd AS (
    SELECT pw.TimeStamp, pw.DeviceID, 903 AS EventID, pw.Parameter, NULL::TIMESTAMP AS EndTime,
           NOT EXISTS (SELECT 1 FROM InvalidEvents ie WHERE ie.DeviceID = pw.DeviceID AND ie.EndTime > pw.TimeStamp) AS IsValid
    FROM PhaseWait_Events pw
    WHERE pw.EventId IN (7, 903) AND pw.NextEventId IS NULL AND pw.CallIsActive = TRUE
      AND (pw.LastResetTime IS NULL OR pw.TimeStamp > pw.LastResetTime)
),
PhaseWait_UnmatchedGreenStart AS (
    SELECT TimeStamp, DeviceID, 904 AS EventID, Parameter, NULL::TIMESTAMP AS EndTime, FALSE AS IsValid
    FROM PhaseWait_Events
    WHERE EventId = 1 AND NextEventId IS NULL AND CallIsActive = TRUE
      AND (LastResetTime IS NULL OR TimeStamp > LastResetTime)
),
PhaseWait AS (
    SELECT * FROM PhaseWait_WithValidity
    UNION ALL
    SELECT * FROM PhaseWait_UnmatchedCall
    UNION ALL
    SELECT * FROM PhaseWait_UnmatchedGreenEnd
    UNION ALL
    SELECT * FROM PhaseWait_UnmatchedGreenStart
),


-- Core derived event windows
Transition1 AS /* intermediate step */
	(
	SELECT *,
	LEAD(TimeStamp) OVER (PARTITION BY DeviceID ORDER BY TimeStamp, Parameter DESC) AS EndTime
	FROM UncommonEvents
	WHERE EventId = 150 AND Parameter IN (0, 1, 2, 3, 4)
	),
Transition AS
	(
	SELECT *
	FROM Transition1
	WHERE Parameter IN (2, 3, 4)
	),
{{ paired_event('Splits', 0, 12) }},
TSP_AdjustEvents AS /* intermediate step */
	(
	SELECT *,
	LEAD(TimeStamp) OVER (PARTITION BY DeviceID, Parameter ORDER BY TimeStamp, EventId) AS EndTime
	FROM UncommonEvents
	WHERE EventId IN (113, 114, 115) -- 113=early green, 114=extend green, 115=checkout
	),
TSP_Early_Green_Adjust AS
	(
	SELECT TimeStamp, DeviceID, EventID, Parameter, EndTime, TRUE AS IsValid
	FROM TSP_AdjustEvents
	WHERE EventId = 113
	),
TSP_Extend_Green_Adjust AS
	(
	SELECT TimeStamp, DeviceID, EventID, Parameter, EndTime, TRUE AS IsValid
	FROM TSP_AdjustEvents
	WHERE EventId = 114
	),
Fault1 AS /* intermediate step */
	(
	SELECT *,
	LEAD(TimeStamp) OVER (PARTITION BY DeviceID, Parameter ORDER BY TimeStamp, EventId) AS EndTime,
	LEAD(EventId) OVER (PARTITION BY DeviceID, Parameter ORDER BY TimeStamp, EventId) AS NextEventId
	FROM UncommonEvents
	WHERE EventId IN (83, 84, 85, 86, 87, 88) -- 83 = detector restored, so a restore sorts before a fault in the same tenth
	),
Fault AS
	(
	SELECT TimeStamp, DeviceID, EventID, Parameter, EndTime,
	       CASE WHEN EventId IN (84, 85, 86, 87, 88) AND NextEventId = 83 THEN TRUE ELSE FALSE END AS IsValid
	FROM Fault1
	WHERE EventID IN (84, 85, 86, 87, 88) 
	   OR (EventId = 83 AND NextEventId = 83)
	),
-- Ped delay runs from the ped call to the walk (21) of its phase. A call counts when it is the first since the last
-- flashing don't walk (22): a call during the walk is served by it, and a second call before the walk adds nothing.
-- The call is the Ped Call Registered event (45), whose Parameter is the phase. The controller logs it about a tenth of
-- a second after the press that places a new call, and not for a press on a call already in. A signal with ped
-- buttons in detector_config (Function 'Ped', with a Phase) uses its button presses (90) instead, each on the phase(s)
-- its button is configured to; a press on an unconfigured button there is not a call. A press still waiting at the end
-- of the run is kept for the next run as 905 with the phase, so a button on two phases, one of which has walked, does not
-- start a second wait on that phase.
-- A call in the same tenth as a walk sorts before it: the controller logs the call before answering it. A call in the
-- same tenth as a 22 sorts after it and waits for the next walk. A press (90) in the same tenth as a walk or a 22 sorts
-- after it, as a press during that service: of about 21,000 first presses followed by a walk within a second, 9 were in
-- the same tenth, 620 a tenth before and about 19,000 two or three tenths before.
{%- if ped_config %}
PedButtons AS
	(
	SELECT DISTINCT DeviceId, Parameter AS Button, Phase
	FROM detector_config
	WHERE Function = 'Ped' AND Phase IS NOT NULL
	),
{%- endif %}
PedDelay1 AS /* intermediate step */
(
	SELECT *,
		LAG(EventId) OVER (PARTITION BY DeviceID, Parameter ORDER BY TimeStamp, TieOrder) AS PrevEvent,
		MIN(CASE WHEN EventId IN (21,22) THEN TimeStamp END)
		OVER (PARTITION BY DeviceID, Parameter
				ORDER BY TimeStamp, TieOrder
				ROWS BETWEEN 1 FOLLOWING AND UNBOUNDED FOLLOWING) AS WalkStart
	FROM (
	SELECT *, CASE EventId WHEN 22 THEN 0 WHEN 45 THEN 1 WHEN 21 THEN 2 ELSE 3 END AS TieOrder
	FROM (
		SELECT TimeStamp, DeviceID, EventId, Parameter
		FROM UncommonEvents
		WHERE EventId IN (21, 22)
		   OR (EventId = 45{% if ped_config %} AND DeviceID NOT IN (SELECT DeviceId FROM PedButtons){% endif %})
		{%- if ped_config %}
		UNION ALL
		SELECT r.TimeStamp, r.DeviceID, r.EventId, b.Phase AS Parameter
		FROM UncommonEvents r
		JOIN PedButtons b ON r.DeviceID = b.DeviceId AND r.Parameter = b.Button
		WHERE r.EventId = 90
		{%- endif %}
		UNION ALL
		SELECT TimeStamp, DeviceID, 90 AS EventId, Parameter
		FROM UncommonEvents
		WHERE EventId = 905
	)
	)
	),
PedDelay AS (
	SELECT TimeStamp AS StartTime,
			DeviceID,
			CASE WHEN EventId = 90 AND WalkStart IS NULL THEN 905 ELSE EventId END AS EventId,
			Parameter,
			WalkStart AS EndTime, TRUE AS IsValid
	FROM PedDelay1
	WHERE EventId IN (45, 90) AND (PrevEvent=22 OR PrevEvent IS NULL OR WalkStart IS NULL)
	),
--Unmatched eventid 90 is accounted for above, 21 is covered by Ped Services, but 22 is not covered by any other event
--so this is just to capture the unmatched event 22 for incremental processing
PedDelayUnmatched AS (
	SELECT TimeStamp AS StartTime,
			DeviceID,
			EventId,
			Parameter,
			WalkStart AS EndTime, FALSE AS IsValid
	FROM PedDelay1
	WHERE EventId = 22 AND WalkStart IS NULL
	),
OverlapEvents AS /* intermediate step */
(
  SELECT
    *,
    LEAD(TimeStamp) OVER (PARTITION BY DeviceID, Parameter ORDER BY TimeStamp, EventId) AS EndTime,
    LEAD(EventId) OVER (PARTITION BY DeviceID, Parameter ORDER BY TimeStamp, EventId) AS NextEventId,
    MAX(CASE WHEN EventId = 65 THEN 1 ELSE 0 END) OVER (PARTITION BY DeviceID, Parameter) AS HasOverlapOff
  FROM UncommonEvents
  WHERE EventId BETWEEN 61 AND 66
),
OverlapGreen AS (
  -- Overlap Green: starts with EventId 61
  SELECT TimeStamp, DeviceID, EventID, Parameter, EndTime,
         CASE WHEN NextEventId <> 61 THEN TRUE ELSE FALSE END AS IsValid
  FROM OverlapEvents
  WHERE EventId = 61
),
OverlapTrailGreen AS (
  -- Overlap Trail Green: starts with EventId 62
  SELECT TimeStamp, DeviceID, EventID, Parameter, EndTime,
         CASE WHEN NextEventId <> 62 THEN TRUE ELSE FALSE END AS IsValid
  FROM OverlapEvents
  WHERE EventId = 62
),
OverlapYellow AS (
  -- Overlap Yellow: starts with EventId 63; consecutive begin events are legitimate
  SELECT TimeStamp, DeviceID, EventID, Parameter, EndTime,
         TRUE AS IsValid
  FROM OverlapEvents
  WHERE EventId = 63
),
OverlapRed AS (
  -- Overlap Red: starts with EventId 64
  SELECT TimeStamp, DeviceID, EventID, Parameter, EndTime,
         CASE WHEN NextEventId = 65 OR (NextEventId = 61 AND HasOverlapOff = 0) THEN TRUE ELSE FALSE END AS IsValid
  FROM OverlapEvents
  WHERE EventId = 64
),
AlarmStatus1 AS /* intermediate step */
	(
	SELECT *,
	LEAD(TimeStamp) OVER (PARTITION BY DeviceID, EventId ORDER BY TimeStamp, Parameter DESC) AS EndTime
	FROM UncommonEvents
	WHERE EventId IN (173, 174{% if maxtime|default(false) %}, 175{% endif %})
	),
AlarmStatus AS
	(
	SELECT TimeStamp, DeviceID, EventId, Parameter,
	       {% if incremental_run %}EndTime{% else %}COALESCE(EndTime, TimeStamp + INTERVAL ({{cushion_time}}) SECOND){% endif %} AS EndTime,
	       TRUE AS IsValid
	FROM AlarmStatus1
	),
{% if incremental_run and not live -%}
-- An alarm or flash still open at the end of a run gets a row now, 60 seconds long with EventValue 0, once. The row with its true
-- length (EventValue NULL) comes when the next alarm event arrives. Both have the same DeviceId, EventClass and StartTime.
-- EventId + 1000 marks it, down to the end of this query. 173 Parameter 2 is the healthy state, not an alarm.
AlarmPrompt AS
	(
	SELECT a.TimeStamp, a.DeviceID, a.EventId + 1000 AS EventId, a.Parameter, a.TimeStamp + INTERVAL 60 SECOND AS EndTime, TRUE AS IsValid
	FROM AlarmStatus1 a
	WHERE a.EndTime IS NULL AND a.EventId IN (173, 174) AND NOT (a.EventId = 173 AND a.Parameter = 2)
	{%- if unmatched %}
	  AND NOT EXISTS (SELECT 1 FROM unmatched_previous u WHERE u.DeviceId = a.DeviceID AND u.EventId = a.EventId AND u.TimeStamp = a.TimeStamp AND u.Parameter = a.Parameter)
	{%- endif %}
	),
{% endif -%}
alarm_definitions AS (
  WITH d AS (SELECT * FROM (VALUES
    (174, 0, 'Cycle Fault', 1, 'bitmap'),
    (174, 1, 'Coord Fault', 2, 'bitmap'),
    (174, 2, 'Coord Fail', 4, 'bitmap'),
    (174, 3, 'Cycle Fail', 8, 'bitmap'),
    (174, 4, 'MMU Flash', 16, 'bitmap'),
    (174, 5, 'Local Flash', 32, 'bitmap'),
    (173, 1, 'Flash - Other', 1, 'enum'),
    (173, 2, 'Flash - Not Flash', 2, 'enum'),
    (173, 3, 'Flash - Automatic', 3, 'enum'),
    (173, 4, 'Flash - Local Manual', 4, 'enum'),
    (173, 5, 'Flash - Fault Monitor', 5, 'enum'),
    (173, 6, 'Flash - MMU', 6, 'enum'),
    (173, 7, 'Flash - Startup', 7, 'enum'),
    (173, 8, 'Flash - Preempt', 8, 'enum')
  ) AS t(event_id, bit_position, alarm_type, bit_mask, alarm_class))
  SELECT * FROM d UNION ALL SELECT event_id + 1000, bit_position, alarm_type, bit_mask, alarm_class FROM d
),
categories AS (
  SELECT * FROM (VALUES
    (901, 'Phase Wait'),
    (902, 'Phase Wait'),
    (903, 'Phase Wait'),
    (904, 'Phase Wait'),
    (150, 'Transition'),
    (102, 'Preempt'),
    (84, 'Other'),
    (85, 'Watchdog'),
    (86, 'Stuck Off'),
    (87, 'Stuck On'),
    (88, 'Erratic'),
    (21, 'Ped Service'),
    (131, 'Pattern Change'),
    (0, 'Split'),
    (43, 'Phase Call'),
    (32, 'FYA'),
    (67, 'Overlap Ped'),
    (112, 'TSP Call'),
    (113, 'TSP Adjustment'),
    (114, 'TSP Adjustment'),
    (118, 'TSP Service'),
    (119, 'TSP Service'),
    (94, 'TSP Detector'),
    (93, 'TSP Detector'),
    (1, 'Green'),
    (8, 'Yellow'),
    (10, 'Red'),
    (176, 'Special Function'),
    (55, 'Advance Warning Phase'),
    (71, 'Advance Warning Overlap'),
    (90, 'Ped Delay'),
    (45, 'Ped Delay'),
    (905, 'Ped Delay'),
    (61, 'Overlap Green'),
    (62, 'Overlap Trail Green'),
    (63, 'Overlap Yellow'),
    (64, 'Overlap Red'),
    (41, 'Phase Hold'),
    (46, 'Phase Omit'),
    (48, 'Ped Omit'),
    (178, 'Manual Control'),
    (179, 'Interval Advance'),
    (180, 'Stop Time Input'),
    (182, 'Power Failure'),
    (184, 'Power Restored'),
    (202, 'Aux Switch'),
    (132, 'Cycle Length Change'),
    (133, 'Offset Change'),
    (181, 'Clock Update'),
    (91, 'Ped Detector Failed'),
    (22, 'Ped Delay')--just for unmatched events, 22 is begin FDW, but 21 (begin walk) is already covered
  ) AS t(EventId, EventClass)
)

SELECT *
FROM (
  SELECT
    t.DeviceID AS DeviceId,
    t.EventID AS EventId, --to be dropped after extracting unmatched events
    t.Parameter AS Parameter, --same as above
    t.TimeStamp AS StartTime,
    t.EndTime,
    DATE_DIFF('millisecond', t.TimeStamp, t.EndTime)::FLOAT / 1000 AS Duration,
    t.IsValid AS IsValid,
    CASE
      WHEN t.EventId = 175 THEN 'Alarm Group State' --MAXTIME SPECIFIC
      WHEN a.alarm_type IS NOT NULL THEN a.alarm_type
      WHEN c.EventClass = 'Transition' THEN
        CASE t.Parameter
          WHEN 3 THEN 'Transition Shortway'
          WHEN 2 THEN 'Transition Longway'
          WHEN 4 THEN 'Transition Dwell'
          ELSE 'Transition'
        END
      ELSE c.EventClass
    END AS EventClass,
    (CASE
      WHEN t.EventId = 175 THEN t.Parameter
      WHEN a.alarm_type IS NOT NULL THEN CASE WHEN t.EventId > 1000 THEN 0 END
      WHEN c.EventClass = 'Split' THEN t.Parameter
      WHEN c.EventClass IN ('Ped Service', 'FYA', 'Phase Call', 'Preempt', 'TSP Call', 'TSP Checkin', 
                            'TSP Adjustment', 'TSP Service', 'TSP Detector', 'Overlap Ped', 
                            'Pattern Change', 'Erratic', 'Stuck On', 'Stuck Off', 'Other',
                            'Green', 'Yellow', 'Red', 'Special Function', 'Advance Warning Phase', 
                            'Advance Warning Overlap', 'Ped Delay', 'Overlap Green', 
                            'Overlap Trail Green', 'Overlap Yellow', 'Overlap Red',
                            'Phase Hold', 'Phase Omit', 'Ped Omit', 'Aux Switch',
                            'Manual Control', 'Stop Time Input', 'Interval Advance', 'Phase Wait',
                            'Cycle Length Change', 'Offset Change', 'Clock Update',
                            'Ped Detector Failed') THEN t.Parameter
      ELSE NULL
    END)::INT16 AS EventValue
  FROM
  (
  -- A controller clock update (181) during an interval shifts its end relative to its start, and a Siemens
  -- hourly log restart (1000) or a device silence loses its true start or end, so the duration can't be trusted. The ASOF join
  -- finds the latest invalid window starting before EndTime; if any window up to it ends after StartTime
  -- they overlap.
  -- Instant events have no real duration and are exempt, as is the clock update itself.
  SELECT u.TimeStamp, u.DeviceID, u.EventID, u.Parameter, u.EndTime,
         u.IsValid AND NOT COALESCE(u.EventId NOT IN (131, 132, 133, 179, 181, 182, 184)
                                    AND cu.EndTime > u.TimeStamp, FALSE) AS IsValid
  FROM
  (
    SELECT TimeStamp, DeviceID, EventID, Parameter, EndTime, TRUE AS IsValid FROM Transition
    UNION ALL
    SELECT TimeStamp, DeviceID, EventID, Parameter, EndTime, IsValid FROM PhaseWait
    UNION ALL
    SELECT TimeStamp, DeviceID, EventID, Parameter, EndTime, IsValid FROM Preempt
    UNION ALL 
    SELECT TimeStamp, DeviceID, EventID, Parameter, EndTime, IsValid FROM TSP_Checkin
    UNION ALL
    SELECT TimeStamp, DeviceID, EventID, Parameter, EndTime, IsValid FROM TSP_Service
    UNION ALL
    SELECT TimeStamp, DeviceID, EventID, Parameter, EndTime, IsValid FROM TSP_Detector
    UNION ALL
    SELECT TimeStamp, DeviceID, EventID, Parameter, EndTime, IsValid FROM TSP_Early_Green_Adjust
    UNION ALL
    SELECT TimeStamp, DeviceID, EventID, Parameter, EndTime, IsValid FROM TSP_Extend_Green_Adjust
    UNION ALL
    SELECT TimeStamp, DeviceID, EventID, Parameter, EndTime, IsValid FROM Fault  
    UNION ALL
    SELECT TimeStamp, DeviceID, EventID, Parameter, EndTime, IsValid FROM Ped
    UNION ALL 
    SELECT TimeStamp, DeviceID, EventID, Parameter, EndTime, IsValid FROM OverlapPed
    UNION ALL
    SELECT TimeStamp, DeviceID, EventID, Parameter, EndTime, IsValid FROM Coord
    UNION ALL
    SELECT TimeStamp, DeviceID, EventID, Parameter, EndTime, IsValid FROM PhaseCall
    UNION ALL
    SELECT TimeStamp, DeviceID, EventID, Parameter, EndTime, IsValid FROM FYA
    UNION ALL
    SELECT TimeStamp, DeviceID, EventID, Parameter, EndTime, IsValid FROM Splits
  	UNION ALL
  	SELECT TimeStamp, DeviceID, EventID, Parameter, EndTime, IsValid FROM Green
  	UNION ALL
  	SELECT TimeStamp, DeviceID, EventID, Parameter, EndTime, IsValid FROM Yellow
  	UNION ALL
  	SELECT TimeStamp, DeviceID, EventID, Parameter, EndTime, IsValid FROM Red
  	UNION ALL
  	SELECT TimeStamp, DeviceID, EventID, Parameter, EndTime, IsValid FROM OverlapGreen
  	UNION ALL
  	SELECT TimeStamp, DeviceID, EventID, Parameter, EndTime, IsValid FROM OverlapTrailGreen
  	UNION ALL
  	SELECT TimeStamp, DeviceID, EventID, Parameter, EndTime, IsValid FROM OverlapYellow
  	UNION ALL
  	SELECT TimeStamp, DeviceID, EventID, Parameter, EndTime, IsValid FROM OverlapRed
    UNION ALL
    SELECT TimeStamp, DeviceID, EventID, Parameter, EndTime, IsValid FROM SpecialFunction
    UNION ALL
    SELECT TimeStamp, DeviceID, EventID, Parameter, EndTime, IsValid FROM AdvanceWarningPhase
    UNION ALL
    SELECT TimeStamp, DeviceID, EventID, Parameter, EndTime, IsValid FROM AdvanceWarningOverlap
    UNION ALL
    SELECT StartTime AS TimeStamp, DeviceID, EventId, Parameter, EndTime, IsValid FROM PedDelay
    UNION ALL
    SELECT StartTime AS TimeStamp, DeviceID, EventId, Parameter, EndTime, IsValid FROM PedDelayUnmatched
    UNION ALL
    SELECT TimeStamp, DeviceID, EventID, Parameter, EndTime, IsValid FROM PhaseHold
    UNION ALL
    SELECT TimeStamp, DeviceID, EventID, Parameter, EndTime, IsValid FROM PhaseOmit
    UNION ALL
    SELECT TimeStamp, DeviceID, EventID, Parameter, EndTime, IsValid FROM PedOmit
    UNION ALL
    SELECT TimeStamp, DeviceID, EventID, Parameter, EndTime, IsValid FROM StopTime
    UNION ALL
    SELECT TimeStamp, DeviceID, EventID, Parameter, EndTime, IsValid FROM AuxSwitch
    UNION ALL
    SELECT TimeStamp, DeviceID, EventID, Parameter, EndTime, IsValid FROM PowerFailure
    UNION ALL
    SELECT TimeStamp, DeviceID, EventID, Parameter, EndTime, IsValid FROM PowerRestored
    UNION ALL
    SELECT TimeStamp, DeviceID, EventID, Parameter, EndTime, IsValid FROM ManualControl
    UNION ALL
    SELECT TimeStamp, DeviceID, EventID, Parameter, EndTime, IsValid FROM IntervalAdvance
    UNION ALL
    SELECT TimeStamp, DeviceID, EventID, Parameter, EndTime, IsValid FROM CycleLengthChange
    UNION ALL
    SELECT TimeStamp, DeviceID, EventID, Parameter, EndTime, IsValid FROM OffsetChange
    UNION ALL
    SELECT TimeStamp, DeviceID, EventID, Parameter, EndTime, IsValid FROM ClockUpdate
    UNION ALL
    SELECT TimeStamp, DeviceID, EventID, Parameter, EndTime, IsValid FROM PedDetectorFailed
    UNION ALL
    SELECT TimeStamp, DeviceID, EventID, Parameter, EndTime, IsValid FROM AlarmStatus
    {%- if incremental_run and not live %}
    UNION ALL
    SELECT TimeStamp, DeviceID, EventID, Parameter, EndTime, IsValid FROM AlarmPrompt
    {%- endif %}
  ) u
  ASOF LEFT JOIN InvalidWindow cu ON u.DeviceID = cu.DeviceID AND u.EndTime > cu.StartTime
  ) t
  LEFT JOIN alarm_definitions a ON t.EventId = a.event_id AND 
    ((a.alarm_class = 'bitmap' AND (t.Parameter & a.bit_mask) > 0) OR
     (a.alarm_class = 'enum' AND t.Parameter = a.bit_mask))
  LEFT JOIN categories c ON t.EventId = c.EventId
) final
WHERE EventClass IS NOT NULL
