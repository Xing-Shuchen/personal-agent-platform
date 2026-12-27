-- SPEC v0.11 Personal Data Full Sync (PDFS) — Silver Core Schema (v1)
-- SQLite WAL mode is enabled at connection time in db.py.

CREATE TABLE IF NOT EXISTS schema_migrations (
    version     TEXT PRIMARY KEY,
    applied_at  TEXT NOT NULL
);

-- Unified PDSRecord v1 envelope table
CREATE TABLE IF NOT EXISTS records (
    record_id                   TEXT PRIMARY KEY,
    schema_version              TEXT NOT NULL DEFAULT '1.0',
    domain                      TEXT NOT NULL,
    entity_type                 TEXT NOT NULL,
    occurred_at                 TEXT NOT NULL,
    ended_at                    TEXT,
    occurred_at_utc_ms          INTEGER NOT NULL,
    logical_date                TEXT NOT NULL,
    timezone                    TEXT NOT NULL,
    ingested_at                 TEXT NOT NULL,
    valid_until                 TEXT,
    source_system               TEXT NOT NULL,
    source_channel              TEXT NOT NULL,
    source_native_id            TEXT,
    source_raw_ref              TEXT NOT NULL,
    source_ingestor_version     TEXT,
    sensitivity                 TEXT NOT NULL CHECK (sensitivity IN ('L0', 'L1', 'L2', 'L3', 'L4')),
    authority_tier              INTEGER NOT NULL CHECK (authority_tier BETWEEN 1 AND 5),
    confidence                  REAL NOT NULL CHECK (confidence >= 0.0 AND confidence <= 1.0),
    dedup_key                   TEXT NOT NULL UNIQUE,
    status                      TEXT NOT NULL DEFAULT 'active'
                                CHECK (status IN ('active', 'superseded', 'needs_review', 'tombstoned')),
    supersedes_id               TEXT,
    contains_bystander_pii      INTEGER NOT NULL DEFAULT 0,
    tags_json                   TEXT NOT NULL DEFAULT '[]',
    redacted_summary            TEXT NOT NULL,
    payload_json                TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_records_domain_date
    ON records (domain, logical_date DESC);
CREATE INDEX IF NOT EXISTS idx_records_status
    ON records (status);
CREATE INDEX IF NOT EXISTS idx_records_entity_type
    ON records (domain, entity_type, logical_date DESC);
CREATE INDEX IF NOT EXISTS idx_records_source_system
    ON records (source_system, ingested_at DESC);

-- Cross-channel entity linkage (e.g., bank clearing tx <-> e-commerce order SKU enrichment)
CREATE TABLE IF NOT EXISTS record_links (
    link_id             TEXT PRIMARY KEY,
    primary_record_id   TEXT NOT NULL REFERENCES records(record_id),
    linked_record_id    TEXT NOT NULL REFERENCES records(record_id),
    link_type           TEXT NOT NULL,
    match_confidence    REAL NOT NULL DEFAULT 1.0,
    metadata_json       TEXT NOT NULL DEFAULT '{}',
    created_at          TEXT NOT NULL,
    UNIQUE(primary_record_id, linked_record_id, link_type)
);

CREATE INDEX IF NOT EXISTS idx_record_links_primary
    ON record_links (primary_record_id);
CREATE INDEX IF NOT EXISTS idx_record_links_linked
    ON record_links (linked_record_id);

-- Sync watermarks & exponential backoff state
CREATE TABLE IF NOT EXISTS sync_cursors (
    source_id               TEXT PRIMARY KEY,
    domain                  TEXT NOT NULL,
    cursor_value            TEXT,
    last_success_at         TEXT,
    last_attempt_at         TEXT,
    consecutive_failures    INTEGER NOT NULL DEFAULT 0,
    backoff_until           TEXT,
    last_error              TEXT
);

-- Tier-5 passive agent observations awaiting confirmation
CREATE TABLE IF NOT EXISTS staging_observations (
    observation_id      TEXT PRIMARY KEY,
    domain              TEXT NOT NULL,
    summary             TEXT NOT NULL,
    payload_json        TEXT NOT NULL,
    proposed_at         TEXT NOT NULL,
    status              TEXT NOT NULL DEFAULT 'pending'
                        CHECK (status IN ('pending', 'approved', 'rejected')),
    promoted_record_id  TEXT,
    reviewed_at         TEXT
);

-- Standardized Read-Only Views exposed to pds_query_sql (§5.1.2)

CREATE VIEW IF NOT EXISTS v_transactions AS
SELECT
    r.record_id,
    r.domain,
    r.entity_type,
    r.occurred_at,
    r.logical_date,
    r.timezone,
    r.source_system,
    r.source_native_id AS native_id,
    r.source_raw_ref AS raw_ref,
    r.sensitivity,
    r.authority_tier,
    r.status,
    json_extract(r.payload_json, '$.account_alias') AS account_alias,
    json_extract(r.payload_json, '$.anchor_token') AS anchor_token,
    json_extract(r.payload_json, '$.direction') AS direction,
    json_extract(r.payload_json, '$.category') AS category,
    CAST(json_extract(r.payload_json, '$.amount_minor') AS INTEGER) AS amount_minor,
    json_extract(r.payload_json, '$.amount_decimal') AS amount_decimal,
    json_extract(r.payload_json, '$.currency') AS currency,
    json_extract(r.payload_json, '$.counterparty') AS counterparty,
    json_extract(r.payload_json, '$.raw_description') AS raw_description,
    COALESCE(json_extract(r.payload_json, '$.is_financial_ledger_entry'), 1) AS is_financial_ledger_entry,
    r.redacted_summary,
    r.payload_json
FROM records r
WHERE r.status = 'active'
  AND r.domain IN ('banking', 'consumption')
  AND r.entity_type IN ('transaction', 'fee_transaction', 'payment_tx', 'ecommerce_order');

CREATE VIEW IF NOT EXISTS v_lab_results AS
SELECT
    r.record_id,
    r.occurred_at,
    r.logical_date,
    r.source_system,
    r.source_raw_ref AS raw_ref,
    r.authority_tier,
    r.status,
    json_extract(r.payload_json, '$.institution') AS institution,
    CAST(json_extract(r.payload_json, '$.package_paid_minor') AS INTEGER) AS package_paid_minor,
    json_extract(r.payload_json, '$.item_code_loinc') AS item_code_loinc,
    json_extract(r.payload_json, '$.item_name_cn') AS item_name_cn,
    json_extract(r.payload_json, '$.item_abbr') AS item_abbr,
    CAST(json_extract(r.payload_json, '$.value_numeric') AS REAL) AS value_numeric,
    json_extract(r.payload_json, '$.unit') AS unit,
    CAST(json_extract(r.payload_json, '$.ref_low') AS REAL) AS ref_low,
    CAST(json_extract(r.payload_json, '$.ref_high') AS REAL) AS ref_high,
    json_extract(r.payload_json, '$.abnormal_flag') AS abnormal_flag,
    r.redacted_summary
FROM records r
WHERE r.status = 'active'
  AND r.domain = 'health'
  AND r.entity_type = 'lab_result';

CREATE VIEW IF NOT EXISTS v_sleep_daily AS
SELECT
    r.record_id,
    r.logical_date,
    r.occurred_at,
    r.ended_at,
    r.source_system,
    r.authority_tier,
    json_extract(r.payload_json, '$.sleep_type') AS sleep_type,
    CAST(json_extract(r.payload_json, '$.duration_s') AS INTEGER) AS duration_s,
    CAST(json_extract(r.payload_json, '$.deep_sleep_s') AS INTEGER) AS deep_sleep_s,
    CAST(json_extract(r.payload_json, '$.light_sleep_s') AS INTEGER) AS light_sleep_s,
    CAST(json_extract(r.payload_json, '$.rem_sleep_s') AS INTEGER) AS rem_sleep_s,
    CAST(json_extract(r.payload_json, '$.resting_hr_bpm') AS REAL) AS resting_hr_bpm,
    CAST(json_extract(r.payload_json, '$.hrv_ms') AS REAL) AS hrv_ms,
    CAST(json_extract(r.payload_json, '$.steps') AS INTEGER) AS steps,
    r.redacted_summary
FROM records r
WHERE r.status = 'active'
  AND r.domain = 'health'
  AND r.entity_type IN ('sleep_session', 'daily_health_summary');

CREATE VIEW IF NOT EXISTS v_holdings AS
SELECT
    r.record_id,
    r.logical_date,
    r.entity_type,
    r.source_system,
    r.authority_tier,
    json_extract(r.payload_json, '$.broker') AS broker,
    json_extract(r.payload_json, '$.symbol') AS symbol,
    json_extract(r.payload_json, '$.name') AS name,
    json_extract(r.payload_json, '$.market') AS market,
    json_extract(r.payload_json, '$.quantity_decimal') AS quantity_decimal,
    CAST(json_extract(r.payload_json, '$.cost_minor') AS INTEGER) AS cost_minor,
    CAST(json_extract(r.payload_json, '$.market_value_minor') AS INTEGER) AS market_value_minor,
    CAST(json_extract(r.payload_json, '$.commission_minor') AS INTEGER) AS commission_minor,
    CAST(json_extract(r.payload_json, '$.trade_amount_minor') AS INTEGER) AS trade_amount_minor,
    json_extract(r.payload_json, '$.currency') AS currency,
    r.redacted_summary
FROM records r
WHERE r.status = 'active'
  AND r.domain = 'investment'
  AND r.entity_type IN ('holding_snapshot', 'trade_execution');

CREATE VIEW IF NOT EXISTS v_screen_daily AS
SELECT
    r.record_id,
    r.logical_date,
    json_extract(r.payload_json, '$.cutoff_date') AS cutoff_date,
    json_extract(r.payload_json, '$.device_type') AS device_type,
    json_extract(r.payload_json, '$.app_name') AS app_name,
    CAST(json_extract(r.payload_json, '$.active_s') AS INTEGER) AS active_s,
    CAST(json_extract(r.payload_json, '$.late_night_s') AS INTEGER) AS late_night_s,
    r.source_system,
    r.redacted_summary
FROM records r
WHERE r.status = 'active'
  AND r.domain = 'device_screen'
  AND r.entity_type IN ('screen_daily', 'screen_app_usage');

CREATE VIEW IF NOT EXISTS v_subscriptions AS
SELECT
    r.record_id,
    r.logical_date,
    r.entity_type,
    r.valid_until,
    r.source_system,
    json_extract(r.payload_json, '$.service_name') AS service_name,
    json_extract(r.payload_json, '$.plan_tier') AS plan_tier,
    json_extract(r.payload_json, '$.billing_cycle') AS billing_cycle,
    CAST(json_extract(r.payload_json, '$.price_minor') AS INTEGER) AS price_minor,
    json_extract(r.payload_json, '$.currency') AS currency,
    json_extract(r.payload_json, '$.payment_method_ref') AS payment_method_ref,
    json_extract(r.payload_json, '$.auto_renew') AS auto_renew,
    CAST(json_extract(r.payload_json, '$.quota_window.remaining_pct') AS REAL) AS quota_remaining_pct,
    json_extract(r.payload_json, '$.quota_window.resets_at') AS quota_resets_at,
    r.redacted_summary,
    r.payload_json
FROM records r
WHERE r.status = 'active'
  AND r.domain IN ('subscription', 'telecom');
