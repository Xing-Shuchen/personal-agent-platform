-- Only unfinished post-commit work. No source paths or record contents.
CREATE TABLE IF NOT EXISTS forget_maintenance (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    request_key TEXT NOT NULL UNIQUE,
    matched INTEGER NOT NULL,
    bronze_purged INTEGER NOT NULL,
    vacuum_pending INTEGER NOT NULL CHECK (vacuum_pending IN (0, 1))
);
