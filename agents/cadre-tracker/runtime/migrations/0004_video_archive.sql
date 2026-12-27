-- Local commentary only. No fact, alert, or note projection triggers.
CREATE TABLE IF NOT EXISTS video_sources (
    video_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    channel TEXT NOT NULL,
    published TEXT,
    duration_ms INTEGER NOT NULL,
    method TEXT NOT NULL,
    digest TEXT NOT NULL,
    review_json TEXT NOT NULL,
    archived_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS video_cues (
    video_id TEXT NOT NULL REFERENCES video_sources(video_id) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    start_ms INTEGER NOT NULL,
    end_ms INTEGER NOT NULL CHECK(end_ms > start_ms),
    body TEXT NOT NULL,
    score REAL,
    PRIMARY KEY(video_id, seq)
);
