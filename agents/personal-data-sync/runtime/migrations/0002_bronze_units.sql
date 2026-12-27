-- Keep source integrity checks local to Silver, outside the public record envelope.
CREATE TABLE IF NOT EXISTS bronze_units (
    record_id TEXT PRIMARY KEY REFERENCES records(record_id) ON DELETE CASCADE,
    digest TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_records_raw_ref ON records(source_raw_ref);
