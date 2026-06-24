"""
Video Worker — AI Video Factory

Generates videos via GenAIPro REST API (no browser automation).
Uploads the source image file and streams the response until the video is ready.
Reports stage-level progress and typed errors.
"""

import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

import requests

from app.core.config import (
    VIDEOS_DIR, PROJECT_DIR, WAIT_VIDEO_GENERATION,
    PARALLEL_VIDEO_WORKERS, GENAIPRO_API_KEY,
)
from app.db.connection import get_db
from app.db.manifest_sync import export_csv
from app.workers.api_client import GenAIProClient
from app.workers.prompt_sanitizer import sanitize as sanitize_prompt
from app.workers.errors import (
    GenerationTimeout, DownloadTimeout,
    SessionExpired, SafetyBlocked, RateLimited, SourceImageMissing,
)

PRIORITY_ORDER = {"critical": 0, "high": 1, "normal": 2, "low": 3}


# ─── DB Helpers ───────────────────────────────────────────────────────────────

def log_event(shot_id, level, message):
    conn = get_db()
    conn.execute(
        "INSERT INTO worker_log (timestamp, worker_type, shot_id, level, message) VALUES (?, ?, ?, ?, ?)",
        (datetime.now().isoformat(), "video", shot_id, level, message),
    )
    conn.commit()
    conn.close()
    ts = datetime.now().strftime("%H:%M:%S")
    print(f"[{ts}] [VID] [{level}] [{shot_id or '-'}] {message}")


def set_stage(stage, shot_id=None):
    conn = get_db()
    conn.execute(
        "UPDATE worker_state SET current_stage=?, stage_started_at=?, current_shot_id=? WHERE worker_type='video'",
        (stage, datetime.now().isoformat(), shot_id or ""),
    )
    conn.commit()
    conn.close()
    log_event(shot_id, "INFO", f"Stage: {stage}")


def set_worker_status(status, shot_id=None, error=None, error_type=None):
    conn = get_db()
    updates = {
        "status": status,
        "current_shot_id": shot_id or "",
        "current_stage": "",
    }
    if status == "running":
        updates["started_at"] = datetime.now().isoformat()
    if error:
        updates["last_error"] = str(error)[:500]
    if error_type:
        updates["last_error_type"] = error_type
    set_clause = ", ".join(f"{k}=?" for k in updates)
    conn.execute(
        f"UPDATE worker_state SET {set_clause} WHERE worker_type='video'",
        list(updates.values()),
    )
    conn.commit()
    conn.close()


def increment_counter(field):
    conn = get_db()
    conn.execute(f"UPDATE worker_state SET {field} = {field} + 1 WHERE worker_type='video'")
    conn.commit()
    conn.close()


def update_shot(shot_id, updates):
    conn = get_db()
    set_clause = ", ".join(f"{k}=?" for k in updates)
    conn.execute(f"UPDATE shots SET {set_clause} WHERE id=?", list(updates.values()) + [shot_id])
    conn.commit()
    conn.close()


def create_job(shot_id, attempt) -> str:
    from app.core.config import PROJECT_DIR
    project_name = PROJECT_DIR.name if PROJECT_DIR else None
    job_id = f"vid_{shot_id}_{attempt}_{uuid.uuid4().hex[:8]}"
    conn = get_db()
    conn.execute(
        "INSERT INTO generation_jobs (job_id, shot_id, job_type, project, attempt, status, started_at) "
        "VALUES (?, ?, 'video', ?, ?, 'running', ?)",
        (job_id, shot_id, project_name, attempt, datetime.now().isoformat()),
    )
    conn.commit()
    conn.close()
    return job_id


def finish_job(job_id, success, error_code=None, error_message=None):
    conn = get_db()
    conn.execute(
        "UPDATE generation_jobs SET status=?, finished_at=?, error_code=?, error_message=? WHERE job_id=?",
        (
            "done" if success else "failed",
            datetime.now().isoformat(),
            error_code,
            str(error_message)[:500] if error_message else None,
            job_id,
        ),
    )
    conn.commit()
    conn.close()


def create_asset(shot_id, job_id, file_path):
    asset_id = f"asset_{uuid.uuid4().hex[:12]}"
    conn = get_db()
    conn.execute(
        "INSERT INTO assets (asset_id, shot_id, job_id, asset_type, file_path) VALUES (?, ?, ?, 'video', ?)",
        (asset_id, shot_id, job_id, str(file_path)),
    )
    conn.commit()
    conn.close()
    return asset_id


def claim_next_video_shot(priority_filter=None):
    """Atomically unblock and claim one pending video shot. Returns shot dict or None."""
    for attempt in range(5):
        conn = get_db()
        conn.isolation_level = None
        try:
            conn.execute("BEGIN EXCLUSIVE")
            break
        except Exception:
            conn.close()
            if attempt < 4:
                time.sleep(0.5 + attempt * 0.5)
            else:
                return None
    try:
        conn.execute("""
            UPDATE shots SET video_status='pending'
            WHERE video_status='blocked'
            AND image_status IN ('complete', 'approved')
        """)
        priority_clause = ""
        params = []
        if priority_filter and priority_filter in PRIORITY_ORDER:
            cutoff = PRIORITY_ORDER[priority_filter]
            allowed = [p for p, v in PRIORITY_ORDER.items() if v <= cutoff]
            placeholders = ",".join(["?"] * len(allowed))
            priority_clause = f"AND priority IN ({placeholders})"
            params.extend(allowed)
        row = conn.execute(
            f"""SELECT id FROM shots
                WHERE video_status='pending'
                AND image_status IN ('complete', 'approved')
                {priority_clause}
                ORDER BY CASE priority WHEN 'critical' THEN 0 WHEN 'high' THEN 1
                WHEN 'normal' THEN 2 WHEN 'low' THEN 3 END,
                scene_cluster_id, CAST(coverage_order AS INTEGER), id LIMIT 1""",
            params,
        ).fetchone()
        if not row:
            conn.execute("ROLLBACK")
            conn.close()
            return None
        shot_id = row[0]
        conn.execute("UPDATE shots SET video_status='generating' WHERE id=?", (shot_id,))
        shot = conn.execute("SELECT * FROM shots WHERE id=?", (shot_id,)).fetchone()
        conn.execute("COMMIT")
        result = dict(shot)
        conn.close()
        return result
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        conn.close()
        return None


def images_still_in_flight():
    """True if any images are still pending/generating or the image worker is active."""
    conn = get_db()
    in_flight = conn.execute(
        "SELECT COUNT(*) FROM shots WHERE image_status IN ('pending', 'generating')"
    ).fetchone()[0]
    img_worker_status = conn.execute(
        "SELECT status FROM worker_state WHERE worker_type='image'"
    ).fetchone()
    conn.close()
    img_running = img_worker_status and img_worker_status[0] in ("running", "starting")
    return in_flight > 0 or img_running


# ─── Error helpers ────────────────────────────────────────────────────────────

def _raise_from_http(exc, shot_id):
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if status == 401:
        raise SessionExpired("API key invalid or expired (HTTP 401)", shot_id)
    if status == 429:
        raise RateLimited("API rate limit exceeded (HTTP 429)", shot_id)
    raise GenerationTimeout(f"API HTTP error {status}: {exc}", shot_id)


def _check_result(result, shot_id):
    status = result.get("status", "")
    if status == "completed":
        return
    error_msg = result.get("error") or result.get("message") or str(result)
    if not result:
        raise GenerationTimeout(
            "API returned empty response (stream closed without completion)", shot_id
        )
    if any(k in str(error_msg).lower() for k in ("safety", "blocked", "policy", "harmful")):
        raise SafetyBlocked(f"Content blocked: {error_msg}", shot_id)
    raise GenerationTimeout(f"Generation failed with status '{status}': {error_msg}", shot_id)


# ─── Core Generation ──────────────────────────────────────────────────────────

_TEXT_TO_VIDEO_ROLES = {"aerial_wide"}  # legacy — kept for shots without video_mode set


def generate_one_video(client: GenAIProClient, shot: dict, download_dir: Path, attempt: int = 1) -> Path:
    """Call API to generate one video. Aerial/environment shots use text-to-video (no source image).
    All other shots use frames-to-video (source image required). Records a generation_job and asset."""
    shot_id = shot["id"]
    prompt = sanitize_prompt(shot.get("resolved_video_prompt") or shot["video_prompt"])
    shot_role = shot.get("shot_role", "")
    is_text_to_video = (shot.get("video_mode") == "prompt_to_video"
                        or shot_role in _TEXT_TO_VIDEO_ROLES)

    # For text-to-video shots with figures, prepend the mannequin style so the
    # video model renders sphere-headed figures (no source image to guide it).
    if is_text_to_video and shot.get("cast_tags", "").strip():
        _MANNEQUIN_PREFIX = (
            "All humans are white faceless 3D mannequin figures with smooth blank heads. "
        )
        prompt = _MANNEQUIN_PREFIX + prompt

    # Append cinematic color grade so Veo doesn't default to natural color
    _COLOR_GRADE = (
        "Cinematic Hollywood color grade — teal-and-orange palette, rich saturated color, "
        "warm amber tones on lit surfaces, deep teal in shadows and water, "
        "high contrast with lifted blacks, filmic grain."
    )
    prompt = prompt.rstrip(". ") + ". " + _COLOR_GRADE

    aspect_ratio = client.map_video_aspect_ratio(shot.get("aspect_ratio", ""))
    job_id = create_job(shot_id, attempt)

    # ── Stage: submitting_generation ──
    set_stage("submitting_generation", shot_id)

    if is_text_to_video:
        # Aerial and environment shots: pure text-to-video — no source image needed
        log_event(shot_id, "INFO",
                  f"Text-to-video (role={shot_role}), prompt: {prompt[:60]}...")
        try:
            create_result = client.start_create_video(prompt, aspect_ratio)
            task_id = create_result["task_id"]
            log_event(shot_id, "INFO", f"Task submitted: {task_id}")
        except requests.HTTPError as e:
            finish_job(job_id, success=False, error_code="http_error", error_message=str(e))
            _raise_from_http(e, shot_id)
    else:
        # Standard shots: image → video (source image required)
        source_rel = shot.get("video_source_image") or shot.get("image_file", "")
        source_path = (PROJECT_DIR / source_rel) if source_rel else None

        if source_path and not source_path.exists():
            for ext in (".jpg", ".jpeg", ".png", ".webp"):
                candidate = source_path.with_suffix(ext)
                if candidate.exists():
                    source_path = candidate
                    log_event(shot_id, "INFO", f"Source found with alt ext: {candidate.name}")
                    break

        if not source_path or not source_path.exists():
            raise SourceImageMissing(f"Source image not found: {source_path}", shot_id)

        log_event(shot_id, "INFO",
                  f"Source: {source_path.name} ({source_path.stat().st_size:,} bytes), "
                  f"prompt: {prompt[:60]}...")

        try:
            create_result = client.start_frames_to_video(source_path, prompt, aspect_ratio)
            task_id = create_result["task_id"]
            log_event(shot_id, "INFO", f"Task submitted: {task_id}")
        except requests.HTTPError as e:
            finish_job(job_id, success=False, error_code="http_error", error_message=str(e))
            _raise_from_http(e, shot_id)

    # ── Stage: waiting_for_render ──
    set_stage("waiting_for_render", shot_id)
    result = client.read_result(task_id, max_wait=WAIT_VIDEO_GENERATION)
    _resp_status = result.get("status", "NONE")
    _log_level = "ERROR" if _resp_status == "failed" else "INFO"
    log_event(shot_id, _log_level, f"API response: status={_resp_status} keys={list(result.keys())} raw={str(result)[:200]}")
    try:
        _check_result(result, shot_id)
    except Exception as e:
        finish_job(job_id, success=False, error_code=getattr(e, "error_type", "unknown"), error_message=str(e))
        raise

    file_url = result.get("file_url")
    if not file_url:
        err = GenerationTimeout(f"No file_url in API response: {result}", shot_id)
        finish_job(job_id, success=False, error_code="no_file_url", error_message=str(err))
        raise err

    # ── Stage: downloading_video ──
    set_stage("downloading_video", shot_id)
    url_path = file_url.split("?")[0]
    ext = Path(url_path).suffix.lower() or ".mp4"
    target_path = download_dir / f"{shot_id}_{shot['shot_label']}{ext}"

    for _dl_attempt in range(3):
        try:
            client.download_file(file_url, target_path)
            break  # success
        except Exception as e:
            if _dl_attempt < 2:
                log_event(shot_id, "WARN", f"Download attempt {_dl_attempt + 1} failed ({e}), retrying in 5s...")
                time.sleep(5)
            else:
                err = DownloadTimeout(f"File download failed: {e}", shot_id)
                finish_job(job_id, success=False, error_code="download_timeout", error_message=str(err))
                raise err

    # ── Stage: saving_output ──
    set_stage("saving_output", shot_id)
    if not target_path.exists():
        err = DownloadTimeout(f"File not found after download: {target_path}", shot_id)
        finish_job(job_id, success=False, error_code="file_missing", error_message=str(err))
        raise err

    finish_job(job_id, success=True)
    create_asset(shot_id, job_id, f"videos/{target_path.name}")
    log_event(shot_id, "INFO", f"Saved: {target_path.name} ({target_path.stat().st_size:,} bytes)")
    return target_path


# ─── Worker Loop ──────────────────────────────────────────────────────────────

def _api_video_worker(client, worker_index, n_workers, stop_flag,
                      priority_filter, results, results_lock):
    """One API worker thread's video generation loop. Polls while images are in flight."""
    while True:
        if stop_flag and stop_flag.is_set():
            break

        shot = claim_next_video_shot(priority_filter)
        if shot:
            shot_id = shot["id"]
            attempt = int(shot.get("retry_count", 0) or 0) + 1
            log_event(shot_id, "INFO",
                      f"Worker {worker_index + 1}/{n_workers}: {shot['beat_text'][:60]}...")

            try:
                vid_path = generate_one_video(client, shot, VIDEOS_DIR, attempt)
                rel_path = f"videos/{vid_path.name}"

                update_shot(shot_id, {
                    "video_status": "complete",
                    "video_file": rel_path,
                    "video_job_id": f"vid_{shot_id}_{int(time.time())}",
                    "video_error": "",
                })
                increment_counter("completed_count")
                with results_lock:
                    results["completed"] += 1
                log_event(shot_id, "INFO", f"Complete ({results['completed']} total)")

            except Exception as e:
                error_msg = str(e)[:300]
                error_type = getattr(e, "error_type", "unknown")
                log_event(shot_id, "ERROR", f"[{error_type}] {error_msg}")

                retry = int(shot.get("retry_count", 0) or 0)
                MAX_INLINE_RETRIES = 2

                if error_type == "session_expired":
                    log_event(None, "ERROR", "API key invalid — stopping worker.")
                    update_shot(shot_id, {
                        "video_status": "failed",
                        "video_error": f"[{error_type}] {error_msg}",
                        "retry_count": retry + 1,
                    })
                    if stop_flag:
                        stop_flag.set()
                    break
                elif retry < MAX_INLINE_RETRIES:
                    # Re-queue immediately — any free worker picks it up next iteration
                    log_event(shot_id, "INFO",
                              f"Retry {retry + 1}/{MAX_INLINE_RETRIES} — re-queuing immediately")
                    update_shot(shot_id, {
                        "video_status": "pending",
                        "video_error": f"[retry {retry + 1}] {error_msg}",
                        "retry_count": retry + 1,
                    })
                else:
                    # Exhausted retries — mark permanently failed
                    log_event(shot_id, "ERROR",
                              f"Exhausted {MAX_INLINE_RETRIES} retries — marking failed")
                    update_shot(shot_id, {
                        "video_status": "failed",
                        "video_error": f"[{error_type}] {error_msg}",
                        "retry_count": retry + 1,
                    })
                    increment_counter("failed_count")
                    with results_lock:
                        results["failed"] += 1

                set_worker_status("running", shot_id, error=error_msg, error_type=error_type)

            export_csv()
            time.sleep(3)
            continue

        # No video jobs right now — poll every 3s while images are still being generated
        if images_still_in_flight():
            time.sleep(3)
            continue

        break  # image queue done and video queue empty


# ─── Main Entry Point ─────────────────────────────────────────────────────────

def run(priority_filter=None, max_rows=None, dry_run=False, stop_flag=None,
        single_row=None):
    """Main video worker — runs PARALLEL_VIDEO_WORKERS API workers concurrently."""
    VIDEOS_DIR.mkdir(parents=True, exist_ok=True)

    if dry_run:
        conn = get_db()
        rows = conn.execute(
            "SELECT id, beat_text FROM shots "
            "WHERE video_status='pending' AND image_status IN ('complete','approved') LIMIT 20"
        ).fetchall()
        conn.close()
        for r in rows:
            log_event(r[0], "INFO", f"[DRY RUN] Would generate: {r[1][:60]}...")
        return 0

    if single_row:
        conn = get_db()
        row = conn.execute("SELECT * FROM shots WHERE id=?", (single_row,)).fetchone()
        conn.close()
        if not row:
            log_event(None, "ERROR", f"Shot {single_row} not found")
            return 0
        update_shot(single_row, {"video_status": "pending"})

    log_event(None, "INFO",
              f"Video worker starting — {PARALLEL_VIDEO_WORKERS} parallel workers (polling mode)")
    conn = get_db()
    conn.execute(
        "UPDATE worker_state SET last_error='', last_error_type='', "
        "completed_count=0, failed_count=0 WHERE worker_type='video'"
    )
    conn.commit()
    conn.close()
    set_worker_status("starting")

    results = {"completed": 0, "failed": 0}
    results_lock = threading.Lock()

    set_worker_status("running")

    try:
        if PARALLEL_VIDEO_WORKERS == 1:
            client = GenAIProClient(GENAIPRO_API_KEY)
            _api_video_worker(client, 0, 1, stop_flag, priority_filter, results, results_lock)
        else:
            threads = []
            for i in range(PARALLEL_VIDEO_WORKERS):
                client = GenAIProClient(GENAIPRO_API_KEY)
                t = threading.Thread(
                    target=_api_video_worker,
                    args=(client, i, PARALLEL_VIDEO_WORKERS, stop_flag,
                          priority_filter, results, results_lock),
                    daemon=True,
                )
                threads.append(t)
                t.start()
            for t in threads:
                t.join()
    finally:
        set_worker_status("idle")

    log_event(None, "INFO",
              f"Video worker done. {results['completed']} completed, {results['failed']} failed.")
    return results["completed"]
