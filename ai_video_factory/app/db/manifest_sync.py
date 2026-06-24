"""
Sync between manifest.csv and SQLite database.

- import_csv(): reads manifest.csv → inserts/updates all rows into SQLite
- export_csv(): reads SQLite → writes back to manifest.csv
- sync_row(): updates a single row in both directions

The CSV remains the canonical source file. SQLite is the runtime layer
that gives us fast queries, atomic updates, and the API.
"""

import csv
from app.core.config import MANIFEST_PATH
from app.db.connection import get_db


# Columns that exist in the CSV (order matters for export)
CSV_COLUMNS = [
    "id", "timestamp", "act", "beat_text", "beat_type", "location_tag",
    "cast_tags", "shot_type", "shot_label", "lens_type", "focal_length_mm",
    "camera_move", "lighting_mood", "duration_s", "character_state",
    "guidebook_state", "camp_state", "motion_intensity", "needs_reference_lock",
    "scene_cluster_id", "cluster_type", "cluster_purpose", "camera_relationship",
    "shot_role", "visual_payoff", "coverage_order", "reuse_allowed",
    "continuity_in", "continuity_out", "coverage_tier", "cut_value", "content_prompt",
    "video_prompt", "image_file", "video_file", "video_source_image",
    "aspect_ratio", "image_model", "video_model", "video_mode", "priority",
    "retry_count", "image_job_id", "video_job_id", "image_error", "video_error",
    "resolved_image_prompt", "resolved_video_prompt", "image_subject_state",
    "video_motion_plan", "image_status", "video_status",
]


def import_csv():
    """Import manifest.csv into SQLite. Upserts all rows."""
    if not MANIFEST_PATH.exists():
        return 0

    with open(MANIFEST_PATH, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        rows = list(reader)

    if not rows:
        return 0

    conn = get_db()
    count = 0

    # These fields are owned by the DB (workers update them at runtime).
    # Never overwrite them on upsert — a running/complete job must not be reset.
    RUNTIME_PROTECTED = {
        "image_status", "video_status", "image_file", "video_file",
        "image_job_id", "video_job_id", "image_error", "video_error",
        "retry_count", "video_source_image", "cluster_anchor_image", "retry_after",
    }

    # Pre-load existing cluster assignments so we can detect recycled IDs
    existing_clusters = {}
    existing = conn.execute("SELECT id, scene_cluster_id FROM shots").fetchall()
    for ex in existing:
        existing_clusters[ex[0]] = ex[1]

    # Filter out corrupted rows — scene_cluster_id must start with "C"
    rows = [r for r in rows if r.get("scene_cluster_id", "").startswith("C")]

    for row in rows:
        # Build column list from what's actually in the CSV
        cols = [c for c in CSV_COLUMNS if c in row]
        placeholders = ", ".join(["?"] * len(cols))
        col_names = ", ".join(cols)
        # On INSERT: write everything including initial statuses (e.g. video_status='blocked')
        # On UPDATE (conflict): never overwrite runtime fields — workers own those
        # EXCEPTION: if the shot ID was recycled for a different cluster, reset runtime fields
        # so stale complete/generating state from the old cluster doesn't block the new one.
        row_id = row.get("id", "")
        old_cluster = existing_clusters.get(row_id)
        new_cluster = row.get("scene_cluster_id", "")
        cluster_changed = old_cluster and old_cluster != new_cluster
        protected = set() if cluster_changed else RUNTIME_PROTECTED
        update_set = ", ".join([
            f"{c}=excluded.{c}" for c in cols
            if c != "id" and c not in protected
        ])
        if not update_set:
            update_set = "id=excluded.id"  # no-op fallback

        values = []
        for c in cols:
            val = row.get(c, "")
            if c == "retry_count":
                try:
                    val = int(val) if val else 0
                except ValueError:
                    val = 0
            elif c == "priority" and not val:
                val = "normal"
            elif c == "image_status" and not val:
                val = "pending"
            elif c == "video_status" and not val:
                val = "blocked"
            elif c == "cluster_anchor_image" and not val:
                # Preserve existing anchor on INSERT — don't overwrite with empty
                # Check if this cluster already has an anchor in the DB
                existing_anchor = conn.execute(
                    "SELECT cluster_anchor_image FROM shots WHERE scene_cluster_id=? AND cluster_anchor_image != '' LIMIT 1",
                    (row.get("scene_cluster_id", ""),)
                ).fetchone()
                if existing_anchor:
                    val = existing_anchor[0]
            values.append(val)

        conn.execute(
            f"""INSERT INTO shots ({col_names}) VALUES ({placeholders})
                ON CONFLICT(id) DO UPDATE SET {update_set}""",
            values,
        )
        count += 1

    # Auto-set cluster anchors for clusters with complete shots but no anchor
    _fix_missing_anchors(conn)

    conn.commit()
    conn.close()
    return count


def _fix_missing_anchors(conn):
    """Set cluster_anchor_image for clusters where first shot is complete but anchor is empty."""
    clusters = conn.execute("""
        SELECT DISTINCT scene_cluster_id FROM shots
        WHERE image_status = 'complete'
        AND image_file IS NOT NULL AND image_file != ''
        AND scene_cluster_id IN (
            SELECT DISTINCT scene_cluster_id FROM shots
            WHERE (cluster_anchor_image IS NULL OR cluster_anchor_image = '')
        )
    """).fetchall()
    for (cid,) in clusters:
        anchor = conn.execute("""
            SELECT image_file FROM shots
            WHERE scene_cluster_id=? AND image_status='complete'
            AND image_file IS NOT NULL AND image_file != ''
            ORDER BY CAST(coverage_order AS INTEGER) LIMIT 1
        """, (cid,)).fetchone()
        if anchor:
            conn.execute(
                "UPDATE shots SET cluster_anchor_image=? WHERE scene_cluster_id=? AND (cluster_anchor_image IS NULL OR cluster_anchor_image = '')",
                (anchor[0], cid),
            )


def export_csv():
    """Merge SQLite state back into manifest.csv.

    Reads ALL rows from the existing CSV (preserving unloaded clusters),
    then updates only the runtime-mutable fields for rows that exist in the DB.
    Rows not in the DB are written back unchanged.
    """
    # Runtime fields that the DB owns (status, job IDs, file paths, errors)
    RUNTIME_FIELDS = {
        "image_status", "video_status", "image_file", "video_file",
        "image_job_id", "video_job_id", "image_error", "video_error",
        "retry_count", "video_source_image",
    }

    # Load current DB state indexed by id
    conn = get_db()
    cursor = conn.execute("SELECT * FROM shots ORDER BY id")
    db_rows = {r["id"]: dict(r) for r in cursor.fetchall()}
    conn.close()

    if not MANIFEST_PATH.exists():
        return 0

    # Load all CSV rows (full manifest including unloaded clusters)
    with open(MANIFEST_PATH, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        csv_rows = list(reader)
        fieldnames = reader.fieldnames or CSV_COLUMNS

    if not csv_rows:
        return 0

    # Merge: update runtime fields for rows that are in the DB
    for row in csv_rows:
        db_row = db_rows.get(row["id"])
        if db_row:
            for field in RUNTIME_FIELDS:
                if field in db_row:
                    val = db_row[field]
                    row[field] = "" if val is None else str(val)

    # Write all rows back atomically — use tmp+rename to prevent partial writes
    # Use the file's own fieldnames to preserve all columns as-is
    tmp = MANIFEST_PATH.with_suffix(".export.tmp")
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(
            f, fieldnames=fieldnames, quoting=csv.QUOTE_ALL,
            extrasaction="ignore",
        )
        writer.writeheader()
        writer.writerows(csv_rows)
    tmp.replace(MANIFEST_PATH)

    return len(csv_rows)
