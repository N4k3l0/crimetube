"""
FastAPI Backend — AI Video Factory

Serves the dashboard API and static frontend.
Manages workers in background threads.
"""

import threading
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse

import requests as _requests

from app.core.config import (
    PROJECT_DIR, IMAGES_DIR, VIDEOS_DIR, API_HOST, API_PORT,
    PARALLEL_IMAGE_WORKERS, PARALLEL_VIDEO_WORKERS, GENAIPRO_API_KEY,
)
from app.db.connection import get_db, init_db
from app.db.manifest_sync import import_csv, export_csv

# ─── App Setup ────────────────────────────────────────────────────────────────

app = FastAPI(title="AI Video Factory", version="1.0.0")

FRONTEND_DIR = Path(__file__).parent.parent.parent / "frontend"

# Worker thread references
_worker_threads = {}
_stop_flags = {}


# ─── Startup ──────────────────────────────────────────────────────────────────

@app.on_event("startup")
def startup():
    init_db()
    count = import_csv()
    print(f"[STARTUP] Imported {count} shots from manifest.csv")
    # Reset any stale 'running' worker states left over from a crash or restart.
    # No threads are running at startup — any 'running' state is stale.
    conn = get_db()
    conn.execute(
        "UPDATE worker_state SET status='idle', current_shot_id=NULL, current_stage=NULL"
        " WHERE status IN ('running', 'starting', 'stopping')"
    )
    # Reset shots stuck in 'generating' — but only if their generation job started
    # longer ago than the generation timeout. Jobs started recently (within timeout)
    # may still be processing on the provider side; resetting them causes duplicate submissions.
    IMAGE_TIMEOUT_S = 600   # slightly above WAIT_IMAGE_GENERATION (480s)
    VIDEO_TIMEOUT_S = 480   # slightly above WAIT_VIDEO_GENERATION (360s)
    conn.execute(
        f"""UPDATE shots SET image_status='pending'
            WHERE image_status='generating'
            AND (
                image_job_id IS NULL
                OR image_job_id NOT IN (
                    SELECT job_id FROM generation_jobs
                    WHERE started_at > datetime('now', '-{IMAGE_TIMEOUT_S} seconds')
                )
            )"""
    )
    conn.execute(
        f"""UPDATE shots SET video_status='pending'
            WHERE video_status='generating'
            AND (
                video_job_id IS NULL
                OR video_job_id NOT IN (
                    SELECT job_id FROM generation_jobs
                    WHERE started_at > datetime('now', '-{VIDEO_TIMEOUT_S} seconds')
                )
            )"""
    )
    conn.commit()
    conn.close()
    print("[STARTUP] Stale worker states and timed-out generating shots reset")


# ─── Stats ────────────────────────────────────────────────────────────────────

@app.get("/api/stats")
def get_stats():
    """Dashboard summary stats."""
    conn = get_db()

    total = conn.execute("SELECT COUNT(*) FROM shots").fetchone()[0]

    image_stats = {}
    for row in conn.execute("SELECT image_status, COUNT(*) as cnt FROM shots GROUP BY image_status"):
        image_stats[row["image_status"]] = row["cnt"]

    video_stats = {}
    for row in conn.execute("SELECT video_status, COUNT(*) as cnt FROM shots GROUP BY video_status"):
        video_stats[row["video_status"]] = row["cnt"]

    priority_stats = {}
    for row in conn.execute("SELECT priority, COUNT(*) as cnt FROM shots GROUP BY priority"):
        priority_stats[row["priority"]] = row["cnt"]

    cluster_stats = {}
    for row in conn.execute("SELECT scene_cluster_id, COUNT(*) as cnt FROM shots GROUP BY scene_cluster_id"):
        cluster_stats[row["scene_cluster_id"]] = row["cnt"]

    # Worker states
    workers = {}
    for row in conn.execute("SELECT * FROM worker_state"):
        workers[row["worker_type"]] = dict(row)

    # Quota tracking — credits spent on images, videos, and wasted on errors
    quota = {"image": {}, "video": {}, "total": {}}
    for row in conn.execute(
        "SELECT job_type, status, COUNT(*) as cnt FROM generation_jobs GROUP BY job_type, status"
    ):
        jtype = row["job_type"] or "unknown"
        status = row["status"] or "unknown"
        if jtype not in quota:
            quota[jtype] = {}
        quota[jtype][status] = row["cnt"]

    # Summary
    img_done = quota.get("image", {}).get("done", 0)
    img_failed = quota.get("image", {}).get("failed", 0)
    img_running = quota.get("image", {}).get("running", 0)
    vid_done = quota.get("video", {}).get("done", 0)
    vid_failed = quota.get("video", {}).get("failed", 0)
    vid_running = quota.get("video", {}).get("running", 0)
    quota["total"] = {
        "credits_used": img_done + img_failed + img_running + vid_done + vid_failed + vid_running,
        "successful": img_done + vid_done,
        "wasted_on_errors": img_failed + vid_failed,
        "in_progress": img_running + vid_running,
    }

    conn.close()

    return {
        "total_shots": total,
        "image_status": image_stats,
        "video_status": video_stats,
        "priority": priority_stats,
        "clusters": cluster_stats,
        "workers": workers,
        "quota": quota,
    }


# ─── Jobs (Shots) ────────────────────────────────────────────────────────────

@app.get("/api/jobs")
def get_jobs(
    status: str = Query(None, description="Filter by image_status or video_status"),
    cluster: str = Query(None, description="Filter by scene_cluster_id"),
    priority: str = Query(None, description="Filter by priority"),
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
):
    """List all shots with optional filters."""
    conn = get_db()
    query = "SELECT * FROM shots WHERE 1=1"
    params = []

    if status:
        query += " AND (image_status = ? OR video_status = ?)"
        params.extend([status, status])
    if cluster:
        query += " AND scene_cluster_id = ?"
        params.append(cluster)
    if priority:
        query += " AND priority = ?"
        params.append(priority)

    query += " ORDER BY id LIMIT ? OFFSET ?"
    params.extend([limit, offset])

    rows = [dict(r) for r in conn.execute(query, params).fetchall()]

    # Get total count for pagination
    count_query = "SELECT COUNT(*) FROM shots WHERE 1=1"
    count_params = []
    if status:
        count_query += " AND (image_status = ? OR video_status = ?)"
        count_params.extend([status, status])
    if cluster:
        count_query += " AND scene_cluster_id = ?"
        count_params.append(cluster)
    if priority:
        count_query += " AND priority = ?"
        count_params.append(priority)

    total = conn.execute(count_query, count_params).fetchone()[0]
    conn.close()

    return {"jobs": rows, "total": total, "limit": limit, "offset": offset}


@app.get("/api/jobs/{shot_id}")
def get_job(shot_id: str):
    """Get full details for a single shot."""
    conn = get_db()
    row = conn.execute("SELECT * FROM shots WHERE id = ?", (shot_id,)).fetchone()
    conn.close()

    if not row:
        raise HTTPException(status_code=404, detail=f"Shot {shot_id} not found")

    return dict(row)


@app.post("/api/jobs/{shot_id}/retry-image")
def retry_image(shot_id: str):
    """Reset a failed image job to pending."""
    conn = get_db()
    row = conn.execute("SELECT image_status, retry_count FROM shots WHERE id = ?", (shot_id,)).fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail=f"Shot {shot_id} not found")

    conn.execute(
        "UPDATE shots SET image_status='pending', image_error='', retry_count=retry_count+1 WHERE id=?",
        (shot_id,),
    )
    conn.commit()
    conn.close()
    export_csv()
    return {"status": "ok", "shot_id": shot_id, "new_status": "pending"}


@app.post("/api/jobs/{shot_id}/retry-video")
def retry_video(shot_id: str):
    """Reset a failed video job to pending (if image is ready)."""
    conn = get_db()
    row = conn.execute("SELECT image_status, video_status FROM shots WHERE id = ?", (shot_id,)).fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail=f"Shot {shot_id} not found")

    if row["image_status"] not in ("complete", "approved"):
        conn.close()
        raise HTTPException(status_code=400, detail="Image must be complete before retrying video")

    conn.execute(
        "UPDATE shots SET video_status='pending', video_error='', retry_count=retry_count+1 WHERE id=?",
        (shot_id,),
    )
    conn.commit()
    conn.close()
    export_csv()
    return {"status": "ok", "shot_id": shot_id, "new_status": "pending"}


@app.post("/api/jobs/retry-all-failed")
def retry_all_failed():
    """Reset all failed image and video jobs."""
    conn = get_db()
    img_count = conn.execute(
        "UPDATE shots SET image_status='pending', image_error='', retry_count=retry_count+1 WHERE image_status='failed'"
    ).rowcount
    vid_count = conn.execute(
        "UPDATE shots SET video_status='pending', video_error='', retry_count=retry_count+1 WHERE video_status='failed' AND image_status IN ('complete','approved')"
    ).rowcount
    conn.commit()
    conn.close()
    export_csv()
    return {"status": "ok", "image_retries": img_count, "video_retries": vid_count}


@app.get("/api/jobs/{shot_id}/attempts")
def get_attempts(shot_id: str):
    """Get all generation attempts and assets for a shot."""
    conn = get_db()
    row = conn.execute("SELECT id FROM shots WHERE id = ?", (shot_id,)).fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail=f"Shot {shot_id} not found")

    jobs = [dict(r) for r in conn.execute(
        "SELECT * FROM generation_jobs WHERE shot_id = ? ORDER BY created_at",
        (shot_id,),
    ).fetchall()]
    assets = [dict(r) for r in conn.execute(
        "SELECT * FROM assets WHERE shot_id = ? ORDER BY created_at",
        (shot_id,),
    ).fetchall()]
    conn.close()
    return {"shot_id": shot_id, "jobs": jobs, "assets": assets}


@app.post("/api/jobs/{shot_id}/approve-image")
def approve_image(shot_id: str):
    """Mark a completed image as approved."""
    conn = get_db()
    row = conn.execute("SELECT image_status FROM shots WHERE id = ?", (shot_id,)).fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail=f"Shot {shot_id} not found")
    if row["image_status"] != "complete":
        conn.close()
        raise HTTPException(status_code=400, detail="Image must be complete to approve")

    conn.execute("UPDATE shots SET image_status='approved' WHERE id=?", (shot_id,))
    conn.commit()
    conn.close()
    export_csv()
    return {"status": "ok", "shot_id": shot_id}


# ─── Logs ─────────────────────────────────────────────────────────────────────

@app.get("/api/logs")
def get_logs(
    worker_type: str = Query(None),
    shot_id: str = Query(None),
    level: str = Query(None),
    limit: int = Query(100, ge=1, le=1000),
):
    """Get worker log entries."""
    conn = get_db()
    query = "SELECT * FROM worker_log WHERE 1=1"
    params = []

    if worker_type:
        query += " AND worker_type = ?"
        params.append(worker_type)
    if shot_id:
        query += " AND shot_id = ?"
        params.append(shot_id)
    if level:
        query += " AND level = ?"
        params.append(level)

    query += " ORDER BY id DESC LIMIT ?"
    params.append(limit)

    rows = [dict(r) for r in conn.execute(query, params).fetchall()]
    conn.close()
    return {"logs": rows}


# ─── Workers ──────────────────────────────────────────────────────────────────

def _run_worker_thread(worker_type, priority_filter=None, max_rows=None):
    """Run a worker in a background thread."""
    stop_flag = threading.Event()
    _stop_flags[worker_type] = stop_flag

    if worker_type == "image":
        from app.workers.image_worker import run
    else:
        from app.workers.video_worker import run

    try:
        run(priority_filter=priority_filter, max_rows=max_rows, stop_flag=stop_flag)
    except Exception as e:
        print(f"[{worker_type.upper()} WORKER] Crashed: {e}")
        conn = get_db()
        conn.execute(
            "UPDATE worker_state SET status='error', last_error=? WHERE worker_type=?",
            (str(e)[:500], worker_type),
        )
        conn.commit()
        conn.close()
    finally:
        _worker_threads.pop(worker_type, None)
        _stop_flags.pop(worker_type, None)


@app.post("/api/workers/{worker_type}/start")
def start_worker(
    worker_type: str,
    priority: str = Query(None),
    max_rows: int = Query(None),
):
    """Start an image or video worker in a background thread.
    Starting the image worker also auto-starts the video worker immediately.
    """
    if worker_type not in ("image", "video"):
        raise HTTPException(status_code=400, detail="worker_type must be 'image' or 'video'")

    if worker_type in _worker_threads and _worker_threads[worker_type].is_alive():
        raise HTTPException(status_code=409, detail=f"{worker_type} worker is already running")

    thread = threading.Thread(
        target=_run_worker_thread,
        args=(worker_type, priority, max_rows),
        daemon=True,
    )
    _worker_threads[worker_type] = thread
    thread.start()

    # Starting image worker also starts video worker immediately (it polls for jobs)
    if worker_type == "image" and (
        "video" not in _worker_threads or not _worker_threads["video"].is_alive()
    ):
        v_thread = threading.Thread(
            target=_run_worker_thread, args=("video", priority, None), daemon=True
        )
        _worker_threads["video"] = v_thread
        v_thread.start()
        print("[AUTO] Video worker started alongside image worker")

    return {"status": "started", "worker_type": worker_type}


@app.post("/api/workers/{worker_type}/clear-error")
def clear_worker_error(worker_type: str):
    """Clear last_error and last_error_type from worker state."""
    if worker_type not in ("image", "video"):
        raise HTTPException(status_code=400, detail="worker_type must be 'image' or 'video'")
    conn = get_db()
    conn.execute(
        "UPDATE worker_state SET last_error='', last_error_type='' WHERE worker_type=?",
        (worker_type,),
    )
    conn.commit()
    conn.close()
    return {"status": "ok", "worker_type": worker_type}


@app.post("/api/workers/{worker_type}/stop")
def stop_worker(worker_type: str):
    """Signal a running worker to stop gracefully."""
    if worker_type not in ("image", "video"):
        raise HTTPException(status_code=400, detail="worker_type must be 'image' or 'video'")

    flag = _stop_flags.get(worker_type)
    if not flag:
        raise HTTPException(status_code=404, detail=f"{worker_type} worker is not running")

    flag.set()
    return {"status": "stopping", "worker_type": worker_type}


@app.get("/api/workers/status")
def workers_status():
    """Get current worker states."""
    conn = get_db()
    workers = {}
    for row in conn.execute("SELECT * FROM worker_state"):
        d = dict(row)
        d["thread_alive"] = (
            d["worker_type"] in _worker_threads
            and _worker_threads[d["worker_type"]].is_alive()
        )
        workers[d["worker_type"]] = d

    # Count shots actively being processed right now (generating state)
    img_active = conn.execute(
        "SELECT COUNT(*) FROM shots WHERE image_status='generating'"
    ).fetchone()[0]
    vid_active = conn.execute(
        "SELECT COUNT(*) FROM shots WHERE video_status='generating'"
    ).fetchone()[0]
    if "image" in workers:
        workers["image"]["active_threads"] = img_active
        workers["image"]["parallel_tabs"] = PARALLEL_IMAGE_WORKERS
    if "video" in workers:
        workers["video"]["active_threads"] = vid_active
        workers["video"]["parallel_tabs"] = PARALLEL_VIDEO_WORKERS

    conn.close()
    return workers


# ─── Assets ───────────────────────────────────────────────────────────────────

@app.get("/api/assets/images")
def list_images():
    """List generated image files."""
    if not IMAGES_DIR.exists():
        return {"images": []}
    files = sorted(IMAGES_DIR.glob("*.png")) + sorted(IMAGES_DIR.glob("*.jpg"))
    return {"images": [{"name": f.name, "size": f.stat().st_size, "path": str(f)} for f in files]}


@app.get("/api/assets/videos")
def list_videos():
    """List generated video files."""
    if not VIDEOS_DIR.exists():
        return {"videos": []}
    files = sorted(VIDEOS_DIR.glob("*.mp4")) + sorted(VIDEOS_DIR.glob("*.webm"))
    return {"videos": [{"name": f.name, "size": f.stat().st_size, "path": str(f)} for f in files]}


# ─── Veo Quota ────────────────────────────────────────────────────────────────

@app.get("/api/veo/quota")
def get_veo_quota():
    """Fetch live Veo quota from genaipro.vn."""
    try:
        resp = _requests.get(
            "https://genaipro.vn/api/v2/veo/credits",
            headers={"Authorization": f"Bearer {GENAIPRO_API_KEY}"},
            timeout=8,
        )
        if resp.status_code == 401:
            return {"available": None, "used": None, "total": None, "error": "auth"}
        resp.raise_for_status()
        packages = resp.json()  # V2 returns array of credit packages
        # Only count non-expired packages
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc)
        active = []
        for p in packages:
            expires = p.get("expires_at", "")
            try:
                exp_dt = datetime.fromisoformat(expires.replace("Z", "+00:00"))
                if exp_dt > now:
                    active.append(p)
            except (ValueError, TypeError):
                active.append(p)  # include if can't parse date
        total = sum(p.get("quota", 0) for p in active)
        used = sum(p.get("used", 0) for p in active)
        return {
            "available": total - used,
            "used": used,
            "total": total,
            "error": None,
        }
    except Exception as e:
        return {"available": None, "used": None, "total": None, "error": str(e)[:80]}


@app.get("/api/quota/breakdown")
def get_quota_breakdown(project: str = Query(None, description="Filter by project name")):
    """Detailed quota breakdown — credits spent on images, videos, and wasted on errors."""
    conn = get_db()

    # Project filter — "current" resolves to the active PROJECT_DIR
    if project == "current":
        project = PROJECT_DIR.name if PROJECT_DIR else None
    where = ""
    params = []
    if project:
        where = " WHERE project = ?"
        params = [project]

    # Per job type and status
    breakdown = {}
    for row in conn.execute(
        f"SELECT job_type, status, COUNT(*) as cnt FROM generation_jobs{where} GROUP BY job_type, status ORDER BY job_type, status",
        params,
    ):
        jtype = row["job_type"] or "unknown"
        if jtype not in breakdown:
            breakdown[jtype] = {}
        breakdown[jtype][row["status"] or "unknown"] = row["cnt"]

    # Per-day spending
    daily = []
    for row in conn.execute(
        f"SELECT DATE(created_at) as day, job_type, status, COUNT(*) as cnt "
        f"FROM generation_jobs{where} GROUP BY day, job_type, status ORDER BY day DESC",
        params,
    ):
        daily.append({
            "date": row["day"],
            "type": row["job_type"],
            "status": row["status"],
            "count": row["cnt"],
        })

    # Summary
    img_done = breakdown.get("image", {}).get("done", 0)
    img_failed = breakdown.get("image", {}).get("failed", 0)
    img_running = breakdown.get("image", {}).get("running", 0)
    vid_done = breakdown.get("video", {}).get("done", 0)
    vid_failed = breakdown.get("video", {}).get("failed", 0)
    vid_running = breakdown.get("video", {}).get("running", 0)

    total_used = img_done + img_failed + img_running + vid_done + vid_failed + vid_running
    total_wasted = img_failed + vid_failed
    waste_pct = round(total_wasted / total_used * 100, 1) if total_used > 0 else 0

    # Live quota from genaipro
    live_quota = None
    try:
        resp = _requests.get(
            "https://genaipro.vn/api/v2/veo/credits",
            headers={"Authorization": f"Bearer {GENAIPRO_API_KEY}"},
            timeout=8,
        )
        if resp.status_code == 200:
            from datetime import timezone
            now = datetime.now(timezone.utc)
            packages = resp.json()
            active = []
            for p in packages:
                expires = p.get("expires_at", "")
                try:
                    exp_dt = datetime.fromisoformat(expires.replace("Z", "+00:00"))
                    if exp_dt > now:
                        active.append(p)
                except (ValueError, TypeError):
                    active.append(p)
            total_q = sum(p.get("quota", 0) for p in active)
            used_q = sum(p.get("used", 0) for p in active)
            live_quota = {"available": total_q - used_q, "used": used_q, "total": total_q}
    except Exception:
        pass

    # List all projects
    projects = []
    for row in conn.execute("SELECT DISTINCT project FROM generation_jobs WHERE project IS NOT NULL ORDER BY project"):
        projects.append(row["project"])

    conn.close()

    return {
        "current_project": project or "all",
        "projects": projects,
        "summary": {
            "total_credits_used": total_used,
            "successful": img_done + vid_done,
            "wasted_on_errors": total_wasted,
            "waste_percentage": waste_pct,
            "in_progress": img_running + vid_running,
        },
        "image": {
            "successful": img_done,
            "failed": img_failed,
            "in_progress": img_running,
            "total_credits": img_done + img_failed + img_running,
        },
        "video": {
            "successful": vid_done,
            "failed": vid_failed,
            "in_progress": vid_running,
            "total_credits": vid_done + vid_failed + vid_running,
        },
        "live_quota": live_quota,
        "daily": daily,
    }


# ─── Audit ────────────────────────────────────────────────────────────────────

import subprocess as _subprocess

_audit_state = {
    "status": "idle",       # idle | running | done | error
    "started_at": None,
    "finished_at": None,
    "shots_audited": 0,
    "shots_fixed": 0,
    "issues": [],           # list of {id, issues, reasons}
    "log": [],              # streamed output lines
}
_audit_lock = threading.Lock()


def _run_audit_thread(project_dir: str, cluster: str = None, dry_run: bool = False):
    """Run pre_audit.py in a subprocess and stream output into _audit_state."""
    global _audit_state
    with _audit_lock:
        _audit_state.update({
            "status": "running",
            "started_at": datetime.utcnow().isoformat(),
            "finished_at": None,
            "shots_audited": 0,
            "shots_fixed": 0,
            "issues": [],
            "log": [],
        })

    pipeline_script = Path(__file__).parent.parent.parent.parent / "pipeline" / "pre_audit.py"
    cmd = ["/usr/local/bin/python3", str(pipeline_script), "--project", project_dir]
    if cluster:
        cmd += ["--cluster", cluster]
    if dry_run:
        cmd += ["--dry-run"]

    try:
        proc = _subprocess.Popen(
            cmd,
            stdout=_subprocess.PIPE,
            stderr=_subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        import re as _re
        for line in proc.stdout:
            line = line.rstrip()
            with _audit_lock:
                _audit_state["log"].append(line)
                # "[PRE-AUDIT] 100 issue(s) found in 310 shots (210 clean)"
                m = _re.search(r"(\d+) issue.s. found in (\d+) shots", line)
                if m:
                    _audit_state["shots_fixed"] = int(m.group(1))
                    _audit_state["shots_audited"] = int(m.group(2))
                # "  SHOT 016 [C02] [WARDROBE]: ..."
                if line.strip().startswith("SHOT ") and "[" in line:
                    _audit_state["issues"].append(line.strip())
        proc.wait()
        with _audit_lock:
            _audit_state["status"] = "done" if proc.returncode == 0 else "error"
            _audit_state["finished_at"] = datetime.utcnow().isoformat()
    except Exception as e:
        with _audit_lock:
            _audit_state["status"] = "error"
            _audit_state["log"].append(f"ERROR: {e}")
            _audit_state["finished_at"] = datetime.utcnow().isoformat()


@app.post("/api/audit/run")
def run_audit(
    cluster: str = Query(None),
    dry_run: bool = Query(False),
):
    """Trigger pre-generation prompt audit. Runs pre_audit.py in background."""
    from app.core.config import PROJECT_DIR as _proj_dir
    with _audit_lock:
        if _audit_state["status"] == "running":
            raise HTTPException(status_code=409, detail="Audit already running")

    thread = threading.Thread(
        target=_run_audit_thread,
        args=(str(_proj_dir), cluster, dry_run),
        daemon=True,
    )
    thread.start()
    return {"status": "started"}


@app.get("/api/audit/status")
def audit_status():
    """Get current audit status and log."""
    with _audit_lock:
        return dict(_audit_state)


# ─── Sync ─────────────────────────────────────────────────────────────────────

@app.post("/api/sync/import")
def sync_import():
    """Re-import manifest.csv into SQLite."""
    count = import_csv()
    return {"status": "ok", "imported": count}


@app.post("/api/sync/export")
def sync_export():
    """Export SQLite back to manifest.csv."""
    count = export_csv()
    return {"status": "ok", "exported": count}


# ─── Static Frontend ─────────────────────────────────────────────────────────

# Serve images and videos as static files
if IMAGES_DIR.exists():
    app.mount("/assets/images", StaticFiles(directory=str(IMAGES_DIR)), name="images")
if VIDEOS_DIR.exists():
    app.mount("/assets/videos", StaticFiles(directory=str(VIDEOS_DIR)), name="videos")

# Serve frontend static files (CSS, JS)
app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR / "static")), name="static")


@app.get("/")
def serve_frontend():
    """Serve the dashboard HTML."""
    return FileResponse(str(FRONTEND_DIR / "index.html"))
