-- Successful scans are not proof of new upstream data.
CREATE TABLE IF NOT EXISTS source_progress (
    source_id TEXT PRIMARY KEY REFERENCES sync_cursors(source_id) ON DELETE CASCADE,
    first_scan_at TEXT NOT NULL,
    last_data_at TEXT
);
-- A first empty scan after upgrading must not restart an old grace period.
INSERT OR IGNORE INTO source_progress(source_id,first_scan_at)
    SELECT source_id,last_success_at FROM sync_cursors WHERE last_success_at IS NOT NULL;
CREATE VIEW IF NOT EXISTS v_sync_progress AS
    SELECT c.*, p.first_scan_at, p.last_data_at
    FROM sync_cursors AS c LEFT JOIN source_progress AS p USING(source_id);
