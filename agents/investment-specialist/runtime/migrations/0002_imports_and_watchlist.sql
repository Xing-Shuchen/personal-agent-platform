-- Keep every attempt, including failed extractions, under one document id.
CREATE TABLE IF NOT EXISTS pdf_extraction_attempts (
    doc_id TEXT NOT NULL REFERENCES source_documents(doc_id) ON DELETE CASCADE,
    attempt INTEGER NOT NULL,
    archive_path TEXT NOT NULL,
    error TEXT,
    attempted_at TEXT NOT NULL,
    PRIMARY KEY(doc_id, attempt)
);

-- No snapshot means that an installation still uses the legacy ledger scope.
-- An explicit empty list, by contrast, disables scans of historical instruments.
CREATE TABLE IF NOT EXISTS watchlist_selection (
    singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
    active_ids TEXT NOT NULL CHECK(json_valid(active_ids))
);
