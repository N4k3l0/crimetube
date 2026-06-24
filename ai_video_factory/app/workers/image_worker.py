"""
Image Worker — AI Video Factory

Generates images via GenAIPro REST API (no browser automation).
Reports stage-level progress and typed errors.
"""

import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

from app.core.config import (
    IMAGES_DIR, PROJECT_DIR, WAIT_IMAGE_GENERATION,
    PARALLEL_IMAGE_WORKERS, IMAGE_PROVIDER,
    AI33_API_KEY, AI33_IMAGE_MODEL, GENAIPRO_API_KEY,
)
from app.db.connection import get_db
from app.db.manifest_sync import export_csv
from app.workers.ai33_image_client import AI33ImageClient
from app.workers.prompt_sanitizer import sanitize as sanitize_prompt
from app.workers.errors import (
    GenerationTimeout, DownloadTimeout,
    SessionExpired, SafetyBlocked, RateLimited,
)

PRIORITY_ORDER = {"critical": 0, "high": 1, "normal": 2, "low": 3}

_EXCLUDED_CHAR_TAGS = {"NARRATOR_HANDS"}  # hands-only — no full-figure anchor needed


def get_character_anchors(cast_tags_str: str) -> dict:
    """Return {tag: abs_path} for any cast_tags that have an anchor set."""
    if not cast_tags_str:
        return {}
    tags = [t.strip().upper() for t in cast_tags_str.split(",")
            if t.strip() and t.strip().upper() not in _EXCLUDED_CHAR_TAGS]
    if not tags:
        return {}
    conn = get_db()
    placeholders = ",".join("?" * len(tags))
    rows = conn.execute(
        f"SELECT character_tag, image_path FROM character_anchors WHERE character_tag IN ({placeholders})",
        tags,
    ).fetchall()
    conn.close()
    result = {}
    for row in rows:
        p = PROJECT_DIR / row["image_path"]
        if p.exists():
            result[row["character_tag"]] = str(p)
    return result


def set_character_anchors(cast_tags_str: str, image_rel_path: str, shot_id: str):
    """For each cast_tag not yet anchored, set this image as their project anchor."""
    if not cast_tags_str:
        return
    tags = [t.strip().upper() for t in cast_tags_str.split(",")
            if t.strip() and t.strip().upper() not in _EXCLUDED_CHAR_TAGS]
    if not tags:
        return
    conn = get_db()
    for tag in tags:
        conn.execute(
            "INSERT OR IGNORE INTO character_anchors (character_tag, image_path, set_from_shot_id) VALUES (?, ?, ?)",
            (tag, image_rel_path, shot_id),
        )
    conn.commit()
    conn.close()


# ─── DB Helpers ───────────────────────────────────────────────────────────────

def log_event(shot_id, level, message):
    conn = get_db()
    conn.execute(
        "INSERT INTO worker_log (timestamp, worker_type, shot_id, level, message) VALUES (?, ?, ?, ?, ?)",
        (datetime.now().isoformat(), "image", shot_id, level, message),
    )
    conn.commit()
    conn.close()
    ts = datetime.now().strftime("%H:%M:%S")
    print(f"[{ts}] [IMG] [{level}] [{shot_id or '-'}] {message}")


def set_stage(stage, shot_id=None):
    conn = get_db()
    conn.execute(
        "UPDATE worker_state SET current_stage=?, stage_started_at=?, current_shot_id=? WHERE worker_type='image'",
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
        f"UPDATE worker_state SET {set_clause} WHERE worker_type='image'",
        list(updates.values()),
    )
    conn.commit()
    conn.close()


def increment_counter(field):
    conn = get_db()
    conn.execute(f"UPDATE worker_state SET {field} = {field} + 1 WHERE worker_type='image'")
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
    job_id = f"img_{shot_id}_{attempt}_{uuid.uuid4().hex[:8]}"
    conn = get_db()
    conn.execute(
        "INSERT INTO generation_jobs (job_id, shot_id, job_type, project, attempt, status, started_at) "
        "VALUES (?, ?, 'image', ?, ?, 'running', ?)",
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
        "INSERT INTO assets (asset_id, shot_id, job_id, asset_type, file_path) VALUES (?, ?, ?, 'image', ?)",
        (asset_id, shot_id, job_id, str(file_path)),
    )
    conn.commit()
    conn.close()
    return asset_id


def claim_next_image_shot(priority_filter=None):
    """Atomically claim one pending image shot. Returns shot dict or None."""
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
        priority_clause = ""
        params = []
        if priority_filter and priority_filter in PRIORITY_ORDER:
            cutoff = PRIORITY_ORDER[priority_filter]
            allowed = [p for p, v in PRIORITY_ORDER.items() if v <= cutoff]
            placeholders = ",".join(["?"] * len(allowed))
            priority_clause = f"AND priority IN ({placeholders})"
            params.extend(allowed)
        row = conn.execute(
            f"""SELECT id FROM shots WHERE image_status='pending' {priority_clause}
                AND (retry_after IS NULL OR retry_after <= strftime('%Y-%m-%dT%H:%M:%S', 'now'))
                AND (
                    video_mode = 'prompt_to_video'
                    OR coverage_order IS NULL OR coverage_order = ''
                    OR (cluster_anchor_image IS NOT NULL AND cluster_anchor_image != '')
                    OR NOT EXISTS (
                        SELECT 1 FROM shots s2
                        WHERE s2.scene_cluster_id = shots.scene_cluster_id
                        AND s2.video_mode != 'prompt_to_video'
                        AND s2.image_status IN ('pending', 'generating')
                        AND CAST(s2.coverage_order AS INTEGER) < CAST(shots.coverage_order AS INTEGER)
                    )
                )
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
        conn.execute("UPDATE shots SET image_status='generating' WHERE id=?", (shot_id,))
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


# ─── Error helpers ────────────────────────────────────────────────────────────

def _raise_from_http(exc, shot_id):
    """Translate requests.HTTPError into a typed WorkerError."""
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if status == 401:
        raise SessionExpired("API key invalid or expired (HTTP 401)", shot_id)
    if status == 429:
        raise RateLimited("API rate limit exceeded (HTTP 429)", shot_id)
    raise GenerationTimeout(f"API HTTP error {status}: {exc}", shot_id)


def _check_result(result, shot_id):
    """Raise a typed WorkerError if the API result did not succeed."""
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

def _figure_count_from_prompt(content_prompt: str) -> int:
    """Parse the figure count from a content_prompt. Returns 0 if no figure count found."""
    import re
    # Match "EXACTLY 4", "EXACTLY FOUR", "THREE", "ONE", etc.
    _WORD_TO_NUM = {"ONE": 1, "TWO": 2, "THREE": 3, "FOUR": 4, "FIVE": 5,
                    "SIX": 6, "SEVEN": 7, "EIGHT": 8, "NINE": 9, "TEN": 10}
    m = re.search(
        r'\bEXACTLY\s+(\d+|ONE|TWO|THREE|FOUR|FIVE|SIX|SEVEN|EIGHT|NINE|TEN)\b',
        content_prompt, re.IGNORECASE,
    )
    if m:
        val = m.group(1)
        return int(val) if val.isdigit() else _WORD_TO_NUM.get(val.upper(), 0)
    return 0


def _set_anchors(shot: dict, target_path: Path, shot_id: str):
    """Set cluster anchor and character anchors after a successful image save.
    Shared by both AI33 and GenAIPro paths.
    Shots with 4+ figures are excluded from being cluster anchors — wide ensemble
    shots make poor anchors for medium shots because the figure proportions mismatch."""
    cluster_id = shot.get("scene_cluster_id", "")
    rel_path = f"images/{target_path.name}"
    _shot_role = shot.get("shot_role", "")
    _is_aerial = _shot_role == "aerial_wide"
    _has_cast = bool((shot.get("cast_tags") or "").strip())
    _has_figures_in_prompt = "faceless 3D rendered figure" in (shot.get("content_prompt") or "")
    _has_figures = _has_cast or _has_figures_in_prompt
    # Count figures — skip shots with 4+ figures as cluster anchor candidates
    _figure_count = _figure_count_from_prompt(shot.get("content_prompt", "") or shot.get("resolved_image_prompt", ""))
    _too_many_figures = _figure_count >= 4
    if cluster_id and not _is_aerial and _has_figures and not _too_many_figures:
        try:
            anchor_conn = get_db()
            existing = anchor_conn.execute(
                "SELECT id FROM shots WHERE scene_cluster_id=? "
                "AND cluster_anchor_image IS NOT NULL AND cluster_anchor_image != '' "
                "AND image_file IS NOT NULL AND image_file != '' "
                "AND cluster_anchor_image = image_file LIMIT 1",
                (cluster_id,),
            ).fetchone()
            if not existing:
                anchor_conn.execute(
                    "UPDATE shots SET cluster_anchor_image=? WHERE scene_cluster_id=?",
                    (rel_path, cluster_id),
                )
                anchor_conn.commit()
                log_event(shot_id, "INFO", f"Cluster anchor set for {cluster_id}")
            anchor_conn.close()
        except Exception as anchor_err:
            log_event(shot_id, "WARN", f"Could not set cluster anchor: {anchor_err}")
    try:
        set_character_anchors(shot.get("cast_tags", ""), rel_path, shot_id)
    except Exception as char_err:
        log_event(shot_id, "WARN", f"Could not set character anchors: {char_err}")


def generate_one_image(client, shot: dict, download_dir: Path, attempt: int = 1,
                       stop_flag=None, reference_image_path: str = None,
                       character_image_path: str = None) -> Path:
    """Call API to generate one image. Records a generation_job and asset on success."""
    shot_id = shot["id"]
    base_prompt = shot.get("resolved_image_prompt") or shot["content_prompt"]

    # Retry variation: each subsequent attempt uses a different compositional framing
    # so repeated failures don't just re-send the identical prompt.
    _RETRY_REFRAMES = [
        "",  # attempt 1 — original prompt unchanged
        "Reframe: shift the primary subject to the left third of the composition, slightly off-center.",
        "Alternative framing: pull back slightly for a wider view — same scene, broader context visible.",
    ]
    if attempt > 1:
        suffix = _RETRY_REFRAMES[min(attempt - 1, len(_RETRY_REFRAMES) - 1)]
        if suffix:
            base_prompt = base_prompt.rstrip(". ") + ". " + suffix

    from app.core.config import get_style_lock_line
    style_lock = get_style_lock_line()

    # Strip "realistic human figures..." clause when there are no figures in the shot —
    # otherwise the model renders people that shouldn't be there.
    # Applies to: object_insert (prop macro) AND shots with no figures at all.
    # Must strip from BOTH base_prompt (style lock embedded by prompt_resolver)
    # AND the style_lock variable appended below.
    _has_figures = bool((shot.get("cast_tags") or "").strip()) or "faceless 3D rendered figure" in (shot.get("content_prompt") or "")
    if shot.get("shot_role") == "object_insert" or not _has_figures:
        import re as _re
        _figure_pat = r"realistic human figures.*?realistic period clothing and props,?\s*"
        base_prompt = _re.sub(_figure_pat, "", base_prompt)
        if style_lock:
            style_lock = _re.sub(_figure_pat, "", style_lock)

    # style_lock is already embedded at the end of resolved_image_prompt by prompt_resolver.
    # Don't append it again — that doubles ~350 chars and causes unnecessary truncation.
    # Only append if somehow absent (safety net for legacy/manual rows).
    if style_lock and style_lock not in base_prompt:
        prompt = f"{base_prompt.rstrip('. ')}. {style_lock}"
    else:
        prompt = base_prompt
    prompt = sanitize_prompt(prompt)

    # Truncate if prompt exceeds provider limit; preserve style lock at the end.
    # ai33pro has a documented 2000-char cap. genaipro has no documented cap — we give it
    # more room so the new prop-density / motivated-source / shadow-geography rules can breathe.
    MAX_PROMPT_CHARS = 2000 if IMAGE_PROVIDER == "ai33pro" else 3500
    if len(prompt) > MAX_PROMPT_CHARS:
        original_len = len(prompt)
        if style_lock and style_lock in prompt:
            body = prompt[: prompt.rfind(style_lock)].rstrip(". ")
            max_body = MAX_PROMPT_CHARS - len(style_lock) - 2
            body = body[:max_body]
            last_period = body.rfind(". ")
            if last_period > max_body // 2:
                body = body[: last_period + 1]
            prompt = body.rstrip(". ") + ". " + style_lock
        else:
            prompt = prompt[:MAX_PROMPT_CHARS]
        log_event(shot_id, "WARN",
                  f"Prompt truncated: {original_len} → {len(prompt)} chars")

    aspect_ratio = client.map_image_aspect_ratio(shot.get("aspect_ratio", ""))
    job_id = create_job(shot_id, attempt)

    # ── AI33 path (Nano Banana 2 via ai33.pro) ────────────────────────────────
    if isinstance(client, AI33ImageClient):
        set_stage("submitting_generation", shot_id)
        log_event(shot_id, "INFO", f"Prompt ({len(prompt.split())} words), aspect={aspect_ratio}")
        try:
            images_bytes = client.generate_images(
                prompt, aspect_ratio, n=2, max_wait=WAIT_IMAGE_GENERATION,
                stop_flag=stop_flag,
                reference_image_path=reference_image_path,
                character_image_path=character_image_path,
            )
        except requests.HTTPError as e:
            finish_job(job_id, success=False, error_code="http_error", error_message=str(e))
            _raise_from_http(e, shot_id)
        except RuntimeError as e:
            msg = str(e)
            if "WORKER_STOPPED" in msg:
                finish_job(job_id, success=False, error_code="stopped", error_message="Worker stopped by user")
                raise
            finish_job(job_id, success=False, error_code="generation_error", error_message=msg)
            if "SAFETY_BLOCKED" in msg:
                raise SafetyBlocked(msg, shot_id)
            if "Insufficient quota" in msg or "insufficient_quota" in msg.lower():
                raise RuntimeError(f"QUOTA_EXHAUSTED: {msg}")
            raise GenerationTimeout(msg, shot_id)

        best_bytes = max(images_bytes, key=len)

        set_stage("saving_output", shot_id)
        target_path = download_dir / f"{shot_id}_{shot['shot_label']}.png"
        target_path.write_bytes(best_bytes)

        MIN_IMAGE_BYTES = 10_000
        actual_size = target_path.stat().st_size
        if actual_size < MIN_IMAGE_BYTES:
            target_path.unlink(missing_ok=True)
            err = DownloadTimeout(
                f"Downloaded file too small ({actual_size} bytes) — likely a broken stub", shot_id
            )
            finish_job(job_id, success=False, error_code="file_too_small", error_message=str(err))
            raise err

        finish_job(job_id, success=True)
        create_asset(shot_id, job_id, f"images/{target_path.name}")
        log_event(shot_id, "INFO", f"Saved: {target_path.name} ({actual_size:,} bytes)")

        # Set cluster anchor and character anchors
        _set_anchors(shot, target_path, shot_id)
        return target_path

    # ── Stage: submitting_generation ──
    set_stage("submitting_generation", shot_id)
    log_event(shot_id, "INFO", f"Prompt ({len(prompt.split())} words), aspect={aspect_ratio}")

    # Collect reference images (cluster anchor + character anchor) for genaipro
    ref_images = []
    if reference_image_path:
        ref_images.append(reference_image_path)
    if character_image_path and character_image_path not in ref_images:
        ref_images.append(character_image_path)

    # Prepend labeled reference-image directives following Nano Banana's documented
    # prompting pattern: label each image's role, then state the relationship.
    # Google's guide: "Tell the model what to copy from which image" + "maintain identity".
    # Without this, the text prompt's environment description competes with (and overrides)
    # the reference image, which is why environments drift even with the anchor in place.
    if ref_images:
        anchor_directives = []
        if reference_image_path:
            anchor_directives.append(
                "ENVIRONMENT ANCHOR — the first attached reference image is the exact "
                "environment reference for this shot: match its architectural details, "
                "surface materials, spatial layout, lighting style, and visual rendering "
                "exactly. Do not invent new architectural features, alter the room's "
                "appearance, or substitute different materials. Maintain identity of the space."
            )
        if character_image_path and character_image_path != reference_image_path:
            anchor_directives.append(
                "CHARACTER ANCHOR — the second attached reference image is the exact "
                "figure reference: match the figure's appearance, proportions, height, "
                "build, silhouette, and wardrobe exactly. Maintain identity of the figure."
            )
        prompt = " ".join(anchor_directives) + " " + prompt

    try:
        create_result = client.start_create_image(
            prompt, aspect_ratio,
            number_of_images=1,
            reference_image_paths=ref_images if ref_images else None,
        )
        task_id = create_result["task_id"]
        log_event(shot_id, "INFO", f"Task submitted: {task_id}")
    except requests.HTTPError as e:
        finish_job(job_id, success=False, error_code="http_error", error_message=str(e))
        _raise_from_http(e, shot_id)

    # ── Stage: waiting_for_result ──
    set_stage("waiting_for_result", shot_id)
    result = client.read_result(task_id, max_wait=WAIT_IMAGE_GENERATION, stop_flag=stop_flag)
    try:
        _check_result(result, shot_id)
    except Exception as e:
        finish_job(job_id, success=False, error_code=getattr(e, "error_type", "unknown"), error_message=str(e))
        raise

    file_urls = result.get("file_urls", [])
    if not file_urls:
        err = GenerationTimeout(f"No file_urls in API response: {result}", shot_id)
        finish_job(job_id, success=False, error_code="no_file_urls", error_message=str(err))
        raise err

    # ── Stage: selecting_best_image ──
    # When 2+ URLs returned, pick the larger one (larger file = more detail rendered).
    # Try HEAD first to avoid downloading the loser; fall back to download-both if HEAD fails.
    set_stage("selecting_best_image", shot_id)
    target_path = None

    if len(file_urls) >= 2:
        sizes = [client.get_remote_size(u) for u in file_urls[:2]]
        log_event(shot_id, "INFO", f"Remote sizes: {sizes[0]:,} vs {sizes[1]:,} bytes")

        if sizes[0] > 0 and sizes[1] > 0:
            # HEAD succeeded — select winner, download only it
            winner_idx = 0 if sizes[0] >= sizes[1] else 1
            file_url = file_urls[winner_idx]
            log_event(shot_id, "INFO", f"Selected image {'A' if winner_idx == 0 else 'B'} by remote size")
        else:
            # HEAD gave no Content-Length — download both, compare on disk, delete loser
            log_event(shot_id, "INFO", "HEAD gave no Content-Length — downloading both to compare")
            tmp_paths = []
            for i, url in enumerate(file_urls[:2]):
                url_path = url.split("?")[0]
                ext = Path(url_path).suffix.lower() or ".png"
                p = download_dir / f"{shot_id}_{shot['shot_label']}_{'ab'[i]}{ext}"
                try:
                    client.download_file(url, p)
                    tmp_paths.append(p)
                except Exception as e:
                    log_event(shot_id, "WARN", f"Could not download image {'ab'[i]}: {e}")
            if not tmp_paths:
                err = DownloadTimeout("All image downloads failed", shot_id)
                finish_job(job_id, success=False, error_code="download_timeout", error_message=str(err))
                raise err
            winner = max(tmp_paths, key=lambda p: p.stat().st_size)
            for p in tmp_paths:
                if p != winner:
                    p.unlink(missing_ok=True)
            log_event(shot_id, "INFO",
                      f"Selected {winner.name} by disk size ({winner.stat().st_size:,} bytes)")
            target_path = winner
    else:
        file_url = file_urls[0]

    # ── Stage: downloading_image ── (skipped if fallback already downloaded)
    if target_path is None:
        set_stage("downloading_image", shot_id)
        url_path = file_url.split("?")[0]
        ext = Path(url_path).suffix.lower() or ".png"
        target_path = download_dir / f"{shot_id}_{shot['shot_label']}{ext}"
        try:
            client.download_file(file_url, target_path)
        except Exception as e:
            err = DownloadTimeout(f"File download failed: {e}", shot_id)
            finish_job(job_id, success=False, error_code="download_timeout", error_message=str(err))
            raise err

    # ── Stage: saving_output ──
    set_stage("saving_output", shot_id)
    if not target_path.exists():
        err = DownloadTimeout(f"File not found after download: {target_path}", shot_id)
        finish_job(job_id, success=False, error_code="file_missing", error_message=str(err))
        raise err

    MIN_IMAGE_BYTES = 10_000  # anything under 10 KB is a broken stub
    actual_size = target_path.stat().st_size
    if actual_size < MIN_IMAGE_BYTES:
        target_path.unlink(missing_ok=True)
        err = DownloadTimeout(
            f"Downloaded file too small ({actual_size} bytes) — likely a broken stub", shot_id
        )
        finish_job(job_id, success=False, error_code="file_too_small", error_message=str(err))
        raise err

    finish_job(job_id, success=True)
    create_asset(shot_id, job_id, f"images/{target_path.name}")
    log_event(shot_id, "INFO", f"Saved: {target_path.name} ({target_path.stat().st_size:,} bytes)")

    # Set cluster anchor and character anchors
    _set_anchors(shot, target_path, shot_id)
    return target_path


# ─── Worker Loop ──────────────────────────────────────────────────────────────

def _api_image_worker(client, worker_index, n_workers, stop_flag,
                      priority_filter, results, results_lock):
    """One API worker thread's image generation loop."""
    idle_wait = 0
    while True:
        if stop_flag and stop_flag.is_set():
            break

        shot = claim_next_image_shot(priority_filter)
        if not shot:
            # Check if there is genuinely no work left at all (not just nothing claimable now).
            # If zero pending/generating shots exist globally, exit immediately — no point waiting.
            conn = get_db()
            any_active = conn.execute(
                "SELECT 1 FROM shots WHERE image_status IN ('pending','generating') LIMIT 1"
            ).fetchone()
            conn.close()
            if not any_active:
                break  # nothing pending anywhere — truly done

            # Shots exist but none claimable right now (anchor not yet set, retry_after in future).
            # Wait up to 300s for the anchor to complete before giving up.
            if idle_wait >= 300:
                break
            time.sleep(3)
            idle_wait += 3
            continue
        idle_wait = 0  # reset idle counter on successful claim

        shot_id = shot["id"]
        attempt = int(shot.get("retry_count", 0) or 0) + 1

        # Only aerial_wide skips image generation (figures invisible from altitude).
        # reality_wide and environment_detail may have visible figures → need source image.
        _TEXT_TO_VIDEO_ROLES = {"aerial_wide"}
        if shot.get("shot_role", "") in _TEXT_TO_VIDEO_ROLES:
            update_shot(shot_id, {
                "image_status": "complete",
                "image_file": "",
                "video_status": "pending",
                "image_error": "",
            })
            log_event(shot_id, "INFO",
                      f"Text-to-video role ({shot.get('shot_role')}) — skipping image generation")
            increment_counter("completed_count")
            with results_lock:
                results["completed"] += 1
            continue

        retry = int(shot.get("retry_count", 0) or 0)
        retry_info = f" (retry {retry}/3)" if retry > 0 else ""
        log_event(shot_id, "INFO",
                  f"Worker {worker_index + 1}/{n_workers}{retry_info}: {shot['beat_text'][:60]}...")

        is_aerial = shot.get("video_mode") == "prompt_to_video"

        # Resolve cluster anchor (environment/style consistency within cluster)
        anchor_rel = (shot.get("cluster_anchor_image") or "").strip()
        anchor_abs = None
        if anchor_rel and not is_aerial:
            p = PROJECT_DIR / anchor_rel
            if p.exists():
                # Location gate — suppress cluster anchor when this shot's location
                # differs from the anchor shot's location. Prevents the cluster's
                # primary-location environment (bar, vault, courthouse) from bleeding
                # into reference/flashback shots that the script pins to a different
                # location ("before the photography", "the office where he came from").
                # Symmetric to the character anchor gate below.
                _cluster_anchor_loc_match = True
                try:
                    _ca_conn = get_db()
                    _ca_row = _ca_conn.execute(
                        "SELECT location_tag FROM shots "
                        "WHERE scene_cluster_id = ? AND image_file = ? LIMIT 1",
                        (shot.get("scene_cluster_id", ""), anchor_rel),
                    ).fetchone()
                    _ca_conn.close()
                    if _ca_row:
                        _ca_loc = _ca_row["location_tag"]
                        _shot_loc = shot.get("location_tag", "")
                        if _ca_loc and _shot_loc and _ca_loc != _shot_loc:
                            _cluster_anchor_loc_match = False
                            log_event(shot_id, "INFO",
                                      f"Cluster anchor suppressed — anchor location "
                                      f"({_ca_loc}) differs from shot location ({_shot_loc})")
                except Exception:
                    pass  # If lookup fails, use the anchor anyway

                if _cluster_anchor_loc_match:
                    anchor_abs = str(p)
            else:
                log_event(shot_id, "WARN", f"Cluster anchor file missing: {anchor_rel}")

        # Resolve character anchor (figure/wardrobe consistency across project)
        char_anchor_abs = None
        _shot_has_figures = bool((shot.get("cast_tags") or "").strip())
        if not is_aerial:
            char_anchors = get_character_anchors(shot.get("cast_tags", ""))
            if char_anchors:
                char_tag = next(iter(char_anchors.keys()))
                char_path = next(iter(char_anchors.values()))
                # Check if the anchor was set from a different location — if so,
                # suppress it to avoid environment bleed (e.g. home office desk
                # appearing in SEC office because the character anchor shows the
                # character at home). The content prompt's wardrobe description is
                # sufficient for figure consistency without the reference image.
                _anchor_location_match = True
                try:
                    _anchor_conn = get_db()
                    _anchor_row = _anchor_conn.execute(
                        "SELECT ca.set_from_shot_id, s.location_tag "
                        "FROM character_anchors ca JOIN shots s ON ca.set_from_shot_id = s.id "
                        "WHERE ca.character_tag = ?", (char_tag,)
                    ).fetchone()
                    _anchor_conn.close()
                    if _anchor_row:
                        _anchor_loc = _anchor_row["location_tag"]
                        _shot_loc = shot.get("location_tag", "")
                        if _anchor_loc and _shot_loc and _anchor_loc != _shot_loc:
                            _anchor_location_match = False
                            log_event(shot_id, "INFO",
                                      f"Character anchor suppressed — anchor location "
                                      f"({_anchor_loc}) differs from shot location ({_shot_loc})")
                except Exception:
                    pass  # If lookup fails, use the anchor anyway

                if _anchor_location_match:
                    char_anchor_abs = char_path
                    log_event(shot_id, "INFO", f"Character anchor: {char_tag}")
                    # When a character anchor is available for this shot's cast members,
                    # skip the cluster anchor to avoid figure bleed.
                    if _shot_has_figures:
                        anchor_abs = None
                        log_event(shot_id, "INFO",
                                  "Character anchor found — cluster anchor suppressed to avoid figure bleed")

        try:
            img_path = generate_one_image(
                client, shot, IMAGES_DIR, attempt,
                stop_flag=stop_flag,
                reference_image_path=anchor_abs,
                character_image_path=char_anchor_abs,
            )
            rel_path = f"images/{img_path.name}"

            update_shot(shot_id, {
                "image_status": "complete",
                "image_file": rel_path,
                "video_source_image": rel_path,
                "image_job_id": f"img_{shot_id}_{int(time.time())}",
                "video_status": "pending",
                "image_error": "",
            })
            increment_counter("completed_count")
            with results_lock:
                results["completed"] += 1
            log_event(shot_id, "INFO", f"Complete ({results['completed']} total)")

        except Exception as e:
            _stop_worker = False
            try:
                error_msg = str(e)[:300]
                error_type = getattr(e, "error_type", "unknown")

                if "WORKER_STOPPED" in error_msg:
                    update_shot(shot_id, {"image_status": "pending", "image_error": ""})
                    log_event(shot_id, "INFO", "Worker stopped — shot reset to pending")
                    _stop_worker = True
                elif "QUOTA_EXHAUSTED" in error_msg:
                    log_event(None, "ERROR", "ai33.pro quota exhausted — stopping worker.")
                    update_shot(shot_id, {"image_status": "pending", "image_error": "quota_exhausted"})
                    if stop_flag:
                        stop_flag.set()
                    _stop_worker = True
                else:
                    log_event(shot_id, "ERROR", f"[{error_type}] {error_msg}")
                    retry = int(shot.get("retry_count", 0) or 0)
                    MAX_INLINE_RETRIES = 3

                    if error_type == "session_expired":
                        log_event(None, "ERROR", "API key invalid — stopping worker.")
                        update_shot(shot_id, {
                            "image_status": "failed",
                            "image_error": f"[{error_type}] {error_msg}",
                            "retry_count": retry + 1,
                        })
                        if stop_flag:
                            stop_flag.set()
                        _stop_worker = True
                    elif retry < MAX_INLINE_RETRIES:
                        cooldown_s = 60 * (retry + 1)
                        retry_after = (
                            datetime.now(timezone.utc) + timedelta(seconds=cooldown_s)
                        ).strftime("%Y-%m-%dT%H:%M:%S")
                        log_event(shot_id, "INFO",
                                  f"Retry {retry + 1}/{MAX_INLINE_RETRIES} — cooldown {cooldown_s}s")
                        update_shot(shot_id, {
                            "image_status": "pending",
                            "image_error": f"[retry {retry + 1}] {error_msg}",
                            "retry_count": retry + 1,
                            "retry_after": retry_after,
                        })
                    else:
                        log_event(shot_id, "ERROR",
                                  f"Exhausted {MAX_INLINE_RETRIES} retries — marking failed")
                        update_shot(shot_id, {
                            "image_status": "failed",
                            "image_error": f"[{error_type}] {error_msg}",
                            "retry_count": retry + 1,
                        })
                        increment_counter("failed_count")
                        with results_lock:
                            results["failed"] += 1

                    set_worker_status("running", shot_id, error=error_msg, error_type=error_type)

            except Exception as inner_e:
                # Error handler itself failed — log and keep the worker alive
                print(f"[IMG] Error handler crashed for shot {shot_id}: {inner_e}")
                try:
                    update_shot(shot_id, {
                        "image_status": "failed",
                        "image_error": f"handler_crash: {str(e)[:150]}",
                    })
                except Exception:
                    pass

            if _stop_worker:
                break

        try:
            export_csv()
        except Exception as csv_e:
            log_event(None, "WARN", f"export_csv failed (non-fatal): {csv_e}")
        time.sleep(3)


# ─── Main Entry Point ─────────────────────────────────────────────────────────

def run(priority_filter=None, max_rows=None, dry_run=False, stop_flag=None,
        single_row=None):
    """Main image worker — runs PARALLEL_IMAGE_WORKERS API workers concurrently."""
    IMAGES_DIR.mkdir(parents=True, exist_ok=True)

    if single_row:
        conn = get_db()
        rows = conn.execute("SELECT * FROM shots WHERE id=?", (single_row,)).fetchall()
        conn.close()
        if not rows:
            log_event(None, "ERROR", f"Shot {single_row} not found")
            return 0
        update_shot(single_row, {"image_status": "pending"})

    if dry_run:
        conn = get_db()
        rows = conn.execute(
            "SELECT id, beat_text FROM shots WHERE image_status='pending' LIMIT 20"
        ).fetchall()
        conn.close()
        for r in rows:
            log_event(r[0], "INFO", f"[DRY RUN] Would generate: {r[1][:60]}...")
        return 0

    conn = get_db()
    pending = conn.execute(
        "SELECT COUNT(*) FROM shots WHERE image_status='pending'"
    ).fetchone()[0]
    conn.close()
    if pending == 0:
        log_event(None, "INFO", "No pending image jobs.")
        set_worker_status("idle")
        return 0

    log_event(None, "INFO",
              f"Image worker starting — {pending} pending, {PARALLEL_IMAGE_WORKERS} parallel workers")
    conn = get_db()
    conn.execute(
        "UPDATE worker_state SET last_error='', last_error_type='', "
        "completed_count=0, failed_count=0 WHERE worker_type='image'"
    )
    conn.commit()
    conn.close()
    set_worker_status("starting")

    results = {"completed": 0, "failed": 0}
    results_lock = threading.Lock()

    set_worker_status("running")

    try:
        if IMAGE_PROVIDER == "ai33pro":
            client = AI33ImageClient(AI33_API_KEY, AI33_IMAGE_MODEL)
            log_event(None, "INFO", "Image provider: ai33pro (Nano Banana 2)")
        else:
            from app.workers.api_client import GenAIProClient
            client = GenAIProClient(GENAIPRO_API_KEY)
            log_event(None, "INFO", "Image provider: genaipro (Veo image)")
        if PARALLEL_IMAGE_WORKERS == 1:
            _api_image_worker(client, 0, 1, stop_flag, priority_filter, results, results_lock)
        else:
            threads = []
            for i in range(PARALLEL_IMAGE_WORKERS):
                t = threading.Thread(
                    target=_api_image_worker,
                    args=(client, i, PARALLEL_IMAGE_WORKERS, stop_flag,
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
              f"Image worker done. {results['completed']} completed, {results['failed']} failed.")
    return results["completed"]
