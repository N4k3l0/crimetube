"""
SQLite database connection and initialization.
"""

import sqlite3
from app.core.config import DB_PATH

SCHEMA = """
CREATE TABLE IF NOT EXISTS shots (
    id TEXT PRIMARY KEY,
    timestamp TEXT,
    act TEXT,
    beat_text TEXT,
    beat_type TEXT,
    location_tag TEXT,
    cast_tags TEXT,
    shot_type TEXT,
    shot_label TEXT,
    lens_type TEXT,
    focal_length_mm TEXT,
    camera_move TEXT,
    lighting_mood TEXT,
    duration_s TEXT,
    character_state TEXT,
    guidebook_state TEXT,
    camp_state TEXT,
    motion_intensity TEXT,
    needs_reference_lock TEXT,
    scene_cluster_id TEXT,
    cluster_type TEXT,
    cluster_purpose TEXT,
    camera_relationship TEXT,
    shot_role TEXT,
    visual_payoff TEXT,
    coverage_order TEXT,
    reuse_allowed TEXT,
    continuity_in TEXT,
    continuity_out TEXT,
    coverage_tier TEXT,
    cut_value TEXT,
    content_prompt TEXT,
    video_prompt TEXT,
    image_file TEXT,
    video_file TEXT,
    video_source_image TEXT,
    aspect_ratio TEXT,
    image_model TEXT,
    video_model TEXT,
    video_mode TEXT,
    priority TEXT,
    retry_count INTEGER DEFAULT 0,
    image_job_id TEXT,
    video_job_id TEXT,
    image_error TEXT,
    video_error TEXT,
    resolved_image_prompt TEXT,
    resolved_video_prompt TEXT,
    image_subject_state TEXT,
    video_motion_plan TEXT,
    image_status TEXT DEFAULT 'pending',
    video_status TEXT DEFAULT 'blocked',
    cluster_anchor_image TEXT DEFAULT '',
    retry_after TEXT DEFAULT NULL
);

CREATE TABLE IF NOT EXISTS worker_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    worker_type TEXT NOT NULL,
    shot_id TEXT,
    level TEXT DEFAULT 'INFO',
    message TEXT,
    FOREIGN KEY (shot_id) REFERENCES shots(id)
);

CREATE TABLE IF NOT EXISTS worker_state (
    worker_type TEXT PRIMARY KEY,
    status TEXT DEFAULT 'idle',
    current_shot_id TEXT,
    current_stage TEXT DEFAULT '',
    started_at TEXT,
    stage_started_at TEXT,
    completed_count INTEGER DEFAULT 0,
    failed_count INTEGER DEFAULT 0,
    last_error TEXT,
    last_error_type TEXT DEFAULT ''
);

-- Pre-populate worker state rows
INSERT OR IGNORE INTO worker_state (worker_type, status) VALUES ('image', 'idle');
INSERT OR IGNORE INTO worker_state (worker_type, status) VALUES ('video', 'idle');

CREATE TABLE IF NOT EXISTS generation_jobs (
    job_id TEXT PRIMARY KEY,
    shot_id TEXT NOT NULL,
    job_type TEXT NOT NULL,           -- image | video
    project TEXT,                     -- project directory name (e.g. papillon_project)
    attempt INTEGER DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'pending',  -- pending | running | done | failed
    error_code TEXT,
    error_message TEXT,
    created_at TEXT DEFAULT (datetime('now')),
    started_at TEXT,
    finished_at TEXT,
    FOREIGN KEY (shot_id) REFERENCES shots(id)
);

CREATE TABLE IF NOT EXISTS assets (
    asset_id TEXT PRIMARY KEY,
    shot_id TEXT NOT NULL,
    job_id TEXT NOT NULL,
    asset_type TEXT NOT NULL,         -- image | video
    file_path TEXT,
    approved INTEGER DEFAULT 0,
    created_at TEXT DEFAULT (datetime('now')),
    FOREIGN KEY (shot_id) REFERENCES shots(id),
    FOREIGN KEY (job_id) REFERENCES generation_jobs(job_id)
);

CREATE TABLE IF NOT EXISTS character_anchors (
    character_tag TEXT PRIMARY KEY,
    image_path TEXT NOT NULL,
    set_from_shot_id TEXT,
    created_at TEXT DEFAULT (datetime('now'))
);
"""


def get_db():
    """Get a database connection with row factory.

    timeout=10: readers wait up to 10s for a write lock to release before
    raising OperationalError. Prevents dashboard API calls from hanging
    indefinitely when a worker holds a short exclusive lock.
    """
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), check_same_thread=False, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db():
    """Initialize database schema (safe to run on existing DB)."""
    conn = get_db()
    conn.executescript(SCHEMA)
    # Migration: add cluster_anchor_image column to databases created before this field existed
    try:
        conn.execute("ALTER TABLE shots ADD COLUMN cluster_anchor_image TEXT DEFAULT ''")
        conn.commit()
    except Exception:
        pass  # Column already exists
    # Migration: add character_anchors table
    try:
        conn.execute("""CREATE TABLE IF NOT EXISTS character_anchors (
            character_tag TEXT PRIMARY KEY,
            image_path TEXT NOT NULL,
            set_from_shot_id TEXT,
            created_at TEXT DEFAULT (datetime('now'))
        )""")
        conn.commit()
    except Exception:
        pass
    # Migration: add retry_after column
    try:
        conn.execute("ALTER TABLE shots ADD COLUMN retry_after TEXT DEFAULT NULL")
        conn.commit()
    except Exception:
        pass
    conn.commit()
    conn.close()


def reset_db():
    """Drop and recreate all tables."""
    if DB_PATH.exists():
        DB_PATH.unlink()
    init_db()
