-- A cancellation can arrive before its invitation and contain no DTSTART.
-- Keep its version without inventing a start time or creating a busy block.
CREATE TABLE IF NOT EXISTS calendar_cancellations (
    dedup_key TEXT PRIMARY KEY,
    sequence INTEGER NOT NULL,
    stamp TEXT NOT NULL
);
