-- Keep the evidence even when an older or lower-tier assertion loses.
-- An empty effective_at represents unknown time, never the ingest time.
CREATE TABLE IF NOT EXISTS person_status_history (
    person_id TEXT NOT NULL REFERENCES persons(person_id),
    source_id TEXT NOT NULL REFERENCES raw_sources(source_id),
    status TEXT NOT NULL,
    effective_at TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    credibility_tier INTEGER NOT NULL,
    is_correction INTEGER NOT NULL CHECK (is_correction IN (0, 1)),
    is_current INTEGER NOT NULL DEFAULT 0 CHECK (is_current IN (0, 1)),
    PRIMARY KEY (person_id, source_id, status, effective_at, is_correction)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_person_current_status
    ON person_status_history(person_id) WHERE is_current = 1;
