--Aggregate Detector Actuations
--Written in SQL for DuckDB. This is a jinja2 template, with variables inside curly braces.

WITH base_counts AS (
    SELECT
        TIME_BUCKET(interval '{{bin_size}} minutes', TimeStamp) as TimeStamp,
        DeviceId,
        Parameter::int16 as Detector,
        COUNT(*)::int16 AS Total
    FROM {{from_table}}
    WHERE EventID = 82
    GROUP BY ALL
)
{% if fill_in_missing | default(false) %}
-- Missing detector counts are filled with 0 only in bins where the device sent any event (a device with a data outage gets
-- no rows rather than zero counts), and only for a detector seen before: from the bin after its first actuation to
-- known_detectors_max_days_old days after its last. Each bin depends only on events up to its own end (earlier runs' last
-- actuations are carried as 956), so the rows are the same wherever runs are cut.
,device_bins AS (
    SELECT DISTINCT
        TIME_BUCKET(interval '{{bin_size}} minutes', TimeStamp) as TimeStamp,
        DeviceId
    FROM {{from_table}}
),
detector_ons AS (
    -- each detector's last actuation in each bin it has, and the one carried from earlier runs
    SELECT DeviceId, Detector, TIME_BUCKET(interval '{{bin_size}} minutes', Last_On) AS Bin, Last_On FROM (
        SELECT DeviceId, Parameter::int16 AS Detector, MAX(TimeStamp) AS Last_On
        FROM {{from_table}} WHERE EventID = 82
        GROUP BY DeviceId, Parameter, TIME_BUCKET(interval '{{bin_size}} minutes', TimeStamp)
        {% if known_detectors_found | default(false) %}
        UNION ALL
        SELECT DeviceId, Parameter::int16, MAX(TimeStamp) FROM unmatched_previous WHERE EventId = 956 GROUP BY 1, 2
        {% endif %}
    )
),
device_detectors AS (
    SELECT DISTINCT DeviceId, Detector FROM detector_ons
),
filled AS (
    SELECT t.TimeStamp, d.DeviceId, d.Detector, o.Last_On
    FROM device_bins t
    JOIN device_detectors d ON t.DeviceId = d.DeviceId
    -- the detector's last actuation before this bin
    ASOF JOIN detector_ons o ON o.DeviceId = d.DeviceId AND o.Detector = d.Detector AND t.TimeStamp > o.Bin
    WHERE t.TimeStamp - o.Last_On < INTERVAL ({{ known_detectors_max_days_old | default(2) }}) DAY
)
SELECT
    COALESCE(b.TimeStamp, f.TimeStamp) AS TimeStamp,
    COALESCE(b.DeviceId, f.DeviceId) AS DeviceId,
    COALESCE(b.Detector, f.Detector)::int16 AS Detector,
    COALESCE(b.Total, 0::int16) AS Total
FROM base_counts b
FULL JOIN filled f
    ON f.TimeStamp = b.TimeStamp
    AND f.DeviceId = b.DeviceId
    AND f.Detector = b.Detector
{% else %}
SELECT *
FROM base_counts
{% endif %}
