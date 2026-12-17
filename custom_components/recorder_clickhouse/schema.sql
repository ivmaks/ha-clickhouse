-- =============================================================================
-- Home Assistant -> ClickHouse recorder schema, latest version v2
-- (baseline v1 + forward migrations in migrations.py).
-- Tested on ClickHouse 25.8 LTS (ReplacingMergeTree / AggregatingMergeTree).
--
-- This file is the canonical latest schema for fresh installations.
-- `ensure_schema()` records applied versions in `schema_version` and upgrades
-- existing databases with `migrations.py`. Keep the two in sync.
--
-- Design notes
--  * No dedup side tables (states_meta / state_attributes / event_types /
--    event_data). entity_id / event_type are stored directly as
--    LowCardinality(String); JSON blobs are raw strings compressed with ZSTD.
--  * No old_state_id, no AUTOINCREMENT. "what changed" is derived at read time
--    with the window function lagInFrame().
--  * Statistics are produced by statistics_job.py (5-minute SQL job):
--    states_all -> statistics_5m -> statistics (hourly) -> statistics_daily.
--    There are no materialized views and no Python statistics worker.
--  * Retention is implemented with TTL. purge_api.py rewrites the TTL through
--    ALTER TABLE ... MODIFY TTL, and drops whole partitions for instant purges.
-- =============================================================================

CREATE DATABASE IF NOT EXISTS ha;

-- -----------------------------------------------------------------------------
-- 0. Schema version bookkeeping. `ensure_schema()` records every applied
--    version here; fresh databases start at baseline v1 and apply the
--    forward migrations up to SCHEMA_VERSION (currently 2).
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS ha.schema_version
(
    version    UInt32,
    applied_at DateTime64(3, 'UTC') DEFAULT now64(3),
    name       String DEFAULT ''
)
ENGINE = ReplacingMergeTree(applied_at)
ORDER BY version;

-- -----------------------------------------------------------------------------
-- 1. Raw states: one row per state write (attributes included).
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS ha.states
(
    entity_id         LowCardinality(String),
    state             String                          CODEC(ZSTD(3)),
    state_num         Nullable(Float64),
    attributes        String                          CODEC(ZSTD(3)),
    last_updated_ts   DateTime64(3, 'UTC'),
    last_changed_ts   Nullable(DateTime64(3, 'UTC')),
    context_id        String                          CODEC(ZSTD(3)),
    context_user_id   Nullable(String)                CODEC(ZSTD(3)),
    context_parent_id Nullable(String)                CODEC(ZSTD(3)),
    origin_idx        UInt8 DEFAULT 0
)
ENGINE = MergeTree
-- Monthly is the default: PARTITION BY is fixed at CREATE time and cannot be
-- changed later. For very high volume with purge_keep_days <= 14 consider
-- PARTITION BY toMonday(last_updated_ts) plus ttl_only_drop_parts = 1, so TTL
-- drops whole weeks; retention granularity then becomes a week (up to +7 days).
PARTITION BY toYYYYMM(last_updated_ts)
ORDER BY (entity_id, last_updated_ts)
TTL toDateTime(last_updated_ts) + toIntervalYear(5) DELETE
SETTINGS index_granularity = 8192,
         ttl_only_drop_parts = 0;


-- -----------------------------------------------------------------------------
-- Downsampled raw states: one row per entity per 5 minutes (last value in the
-- bucket, with full attributes). Older raw partitions are aggregated here and
-- dropped; history reads go through ha.states_all. ReplacingMergeTree keeps
-- re-runs/retries idempotent by collapsing identical rows with the same
-- (entity_id, last_updated_ts) key.
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS ha.states_5m
(
    entity_id         LowCardinality(String),
    state             String                          CODEC(ZSTD(3)),
    state_num         Nullable(Float64),
    attributes        String                          CODEC(ZSTD(3)),
    last_updated_ts   DateTime64(3, 'UTC'),
    last_changed_ts   Nullable(DateTime64(3, 'UTC')),
    context_id        String                          CODEC(ZSTD(3)),
    context_user_id   Nullable(String)                CODEC(ZSTD(3)),
    context_parent_id Nullable(String)                CODEC(ZSTD(3)),
    origin_idx        UInt8 DEFAULT 0
)
ENGINE = ReplacingMergeTree
PARTITION BY toYYYYMM(last_updated_ts)
ORDER BY (entity_id, last_updated_ts)
TTL toDateTime(last_updated_ts) + toIntervalYear(5) DELETE
SETTINGS index_granularity = 8192,
         ttl_only_drop_parts = 0;

-- Logical union of raw and downsampled states. History reads this table, so
-- old periods keep working after raw partitions are dropped.
CREATE TABLE IF NOT EXISTS ha.states_all
(
    entity_id         LowCardinality(String),
    state             String,
    state_num         Nullable(Float64),
    attributes        String,
    last_updated_ts   DateTime64(3, 'UTC'),
    last_changed_ts   Nullable(DateTime64(3, 'UTC')),
    context_id        String,
    context_user_id   Nullable(String),
    context_parent_id Nullable(String),
    origin_idx        UInt8
)
ENGINE = Merge(ha, '^states(_5m)?$');

-- -----------------------------------------------------------------------------
-- 2. Raw events: everything except EVENT_STATE_CHANGED (those live in states).
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS ha.events
(
    event_type        LowCardinality(String),
    event_data        String                          CODEC(ZSTD(3)),
    time_fired_ts     DateTime64(3, 'UTC'),
    origin_idx        UInt8 DEFAULT 0,
    context_id        String                          CODEC(ZSTD(3)),
    context_user_id   Nullable(String)                CODEC(ZSTD(3)),
    context_parent_id Nullable(String)                CODEC(ZSTD(3))
)
ENGINE = MergeTree
PARTITION BY toYYYYMM(time_fired_ts)
ORDER BY (event_type, time_fired_ts)
TTL toDateTime(time_fired_ts) + toIntervalYear(5) DELETE
SETTINGS index_granularity = 8192,
         ttl_only_drop_parts = 0;

-- -----------------------------------------------------------------------------
-- 3. Statistics metadata. This is *configuration* metadata (unit, name,
--    has_mean/has_sum), not a dedup table: the Energy dashboard and the
--    statistics card cannot work without it.
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS ha.statistics_meta
(
    statistic_id        LowCardinality(String),
    source              LowCardinality(String) DEFAULT 'recorder',
    unit_of_measurement Nullable(String),
    unit_class          Nullable(String),
    has_mean            Bool DEFAULT 1,
    has_sum             Bool DEFAULT 0,
    mean_type           UInt8 DEFAULT 1,
    name                Nullable(String),
    updated_ts          DateTime64(3, 'UTC') DEFAULT now64(3)
)
ENGINE = ReplacingMergeTree(updated_ts)
ORDER BY statistic_id;

-- -----------------------------------------------------------------------------
-- 4. Hourly statistics, AggregatingMergeTree. Columns hold aggregation states
--    produced by statistics_job.py (5 minute step-function job), read back with
--    minMerge/maxMerge/avgMerge/argMaxMerge/sumMerge/countMerge.
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS ha.statistics
(
    entity_id       LowCardinality(String),
    hour            DateTime('UTC'),
    min_state       AggregateFunction(min,     Nullable(Float64)),
    max_state       AggregateFunction(max,     Nullable(Float64)),
    mean_state      AggregateFunction(avg,     Nullable(Float64)),
    sum_state       AggregateFunction(sum,     Nullable(Float64)),
    sin_state       AggregateFunction(sum,     Nullable(Float64)),
    cos_state       AggregateFunction(sum,     Nullable(Float64)),
    samples         AggregateFunction(count),
    first_state     AggregateFunction(argMin,  Nullable(Float64), DateTime64(3, 'UTC')),
    last_state_num  AggregateFunction(argMax,  Nullable(Float64), DateTime64(3, 'UTC')),
    last_state_text AggregateFunction(argMax,  String,            DateTime64(3, 'UTC')),
    max_updated_ts  AggregateFunction(max,     DateTime64(3, 'UTC'))
)
ENGINE = AggregatingMergeTree
PARTITION BY toYYYYMM(hour)
ORDER BY (entity_id, hour)
TTL hour + toIntervalYear(5) DELETE
SETTINGS index_granularity = 8192;

-- The whole statistics pipeline: every INSERT into ha.states is aggregated
-- into ha.statistics, no background worker involved.



-- -----------------------------------------------------------------------------
-- Raw states aggregated into 5 minute buckets. This tier survives raw-state
-- retention (5 years), so the 5-minute statistics chart keeps working after
-- old raw partitions are downsampled/dropped.
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS ha.statistics_5m
(
    entity_id       LowCardinality(String),
    bucket          DateTime('UTC'),
    min_state       AggregateFunction(min,     Nullable(Float64)),
    max_state       AggregateFunction(max,     Nullable(Float64)),
    mean_state      AggregateFunction(avg,     Nullable(Float64)),
    sum_state       AggregateFunction(sum,     Nullable(Float64)),
    sin_state       AggregateFunction(sum,     Nullable(Float64)),
    cos_state       AggregateFunction(sum,     Nullable(Float64)),
    samples         AggregateFunction(count),
    first_state     AggregateFunction(argMin,  Nullable(Float64), DateTime64(3, 'UTC')),
    last_state_num  AggregateFunction(argMax,  Nullable(Float64), DateTime64(3, 'UTC')),
    last_state_text AggregateFunction(argMax,  String,            DateTime64(3, 'UTC')),
    max_updated_ts  AggregateFunction(max,     DateTime64(3, 'UTC'))
)
ENGINE = AggregatingMergeTree
PARTITION BY toYYYYMM(bucket)
ORDER BY (entity_id, bucket)
TTL bucket + toIntervalYear(5) DELETE
SETTINGS index_granularity = 8192;



-- -----------------------------------------------------------------------------
-- 5. Daily rollup, long term retention for the Energy dashboard. It is built
--    from raw states (not from the hourly table) so argMin/argMax stay exact
--    and no aggregation state has to be re-wrapped. `mean` is derived at read
--    time as sumMerge(sum_state) / countMerge(samples) to stay weighting
--    correct across days with a different number of samples.
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS ha.statistics_daily
(
    entity_id       LowCardinality(String),
    day             Date,
    min_state       AggregateFunction(min,    Nullable(Float64)),
    max_state       AggregateFunction(max,    Nullable(Float64)),
    sum_state       AggregateFunction(sum,    Nullable(Float64)),
    sin_state       AggregateFunction(sum,    Nullable(Float64)),
    cos_state       AggregateFunction(sum,    Nullable(Float64)),
    samples         AggregateFunction(count),
    first_state     AggregateFunction(argMin, Nullable(Float64), DateTime64(3, 'UTC')),
    last_state_num  AggregateFunction(argMax, Nullable(Float64), DateTime64(3, 'UTC')),
    last_state_text AggregateFunction(argMax, String,            DateTime64(3, 'UTC'))
)
ENGINE = AggregatingMergeTree
PARTITION BY toYYYYMM(day)
ORDER BY (entity_id, day)
TTL day + toIntervalYear(5) DELETE
SETTINGS index_granularity = 8192;



-- -----------------------------------------------------------------------------
-- 5b. Watermarks for the statistics jobs (one row per job name).
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS ha.statistics_watermark
(
    name       String,
    bucket     DateTime64(3, 'UTC'),
    updated_ts DateTime64(3, 'UTC') DEFAULT now64(3)
)
ENGINE = ReplacingMergeTree(updated_ts)
ORDER BY name;

-- -----------------------------------------------------------------------------
-- 6. Statistics written by external sources / the "import statistics" UI.
--    Plain columns (not aggregate states) because the source already provides
--    min/max/mean/sum, they cannot be re-derived from raw states.
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS ha.statistics_import
(
    statistic_id LowCardinality(String),
    start        DateTime('UTC'),
    end          DateTime('UTC'),
    min          Nullable(Float64),
    max          Nullable(Float64),
    mean         Nullable(Float64),
    sum          Nullable(Float64),
    state        Nullable(Float64),
    last_reset   Nullable(DateTime('UTC')),
    updated_ts   DateTime64(3, 'UTC') DEFAULT now64(3),
    -- Queries read `start < window_end AND end > window_start`; `end` is not
    -- part of the sort key. Measured on a 10 year hourly series: 531k -> 8k
    -- rows for a 1 day window. Monthly partitions keep DROP PARTITION useful;
    -- import_statistics() chunks bulk writes so one INSERT never spans more
    -- than MAX_IMPORT_MONTHS_PER_INSERT partitions.
    INDEX idx_import_end end TYPE minmax GRANULARITY 1
)
ENGINE = ReplacingMergeTree(updated_ts)
PARTITION BY toYYYYMM(start)
ORDER BY (statistic_id, start)
TTL start + toIntervalYear(5) DELETE;

-- -----------------------------------------------------------------------------
-- 7. Sum adjustments made from the UI (recorder/adjust_sum_statistics).
--    Applied at read time to the cumulative sum, from `start` onwards.
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS ha.statistics_adjustments
(
    statistic_id LowCardinality(String),
    start        DateTime('UTC'),
    delta        Float64,
    id           UUID DEFAULT generateUUIDv4(),
    updated_ts   DateTime64(3, 'UTC') DEFAULT now64(3)
)
ENGINE = ReplacingMergeTree(updated_ts)
ORDER BY (statistic_id, start, id);

-- -----------------------------------------------------------------------------
-- 8. Convenience: retention overrides (adjust in purge_api.py / by hand).
--    TTL is the preferred purge mechanism: it is async, merge-time and
--    does not generate tombstones like row-by-row DELETE.
-- -----------------------------------------------------------------------------
-- ALTER TABLE ha.states    MODIFY TTL toDateTime(last_updated_ts) + toIntervalYear(5) DELETE;
-- ALTER TABLE ha.events    MODIFY TTL toDateTime(time_fired_ts)  + toIntervalYear(5) DELETE;
-- ALTER TABLE ha.statistics MODIFY TTL hour + toIntervalYear(5) DELETE;


-- -----------------------------------------------------------------------------
-- 9. Forward migrations and legacy upgrades live in `migrations.py`
--    (`LEGACY_UNVERSIONED_STATEMENTS` brings pre-versioning databases to the
--    baseline columns; `MIGRATIONS` holds versioned forward migrations).
-- -----------------------------------------------------------------------------
