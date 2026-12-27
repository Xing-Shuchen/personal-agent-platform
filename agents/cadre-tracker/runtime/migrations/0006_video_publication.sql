-- The two transcript formats are one rebuildable projection of committed cues.
CREATE TABLE IF NOT EXISTS pending_video_exports (
    video_id TEXT PRIMARY KEY REFERENCES video_sources(video_id) ON DELETE CASCADE,
    digest TEXT NOT NULL
);
