#!/usr/bin/env python3
"""
enrich_video_prompts.py — LLM-based video prompt enrichment

Replaces generic motion_vocab templates with narrative micro-stories
for each shot's resolved_video_prompt. Processes shots in batches per cluster.

Usage:
    python enrich_video_prompts.py --project poyais_project/ --manifest manifest_v2.csv
    python enrich_video_prompts.py --project poyais_project/ --manifest manifest_v2.csv --cluster C01
    python enrich_video_prompts.py --project poyais_project/ --manifest manifest_v2.csv --dry-run

Uses claude_agent_sdk (Claude Code auth, no separate API key).
"""

import csv
import json
import os
import sys
import time
from pathlib import Path
from collections import defaultdict

# Force unbuffered output so prints show up in real time
sys.stdout.reconfigure(line_buffering=True) if hasattr(sys.stdout, 'reconfigure') else None

import anyio
from claude_agent_sdk import query, ClaudeAgentOptions, ResultMessage

PIPELINE_DIR = Path(__file__).parent
PROJECT_DIR = PIPELINE_DIR
MANIFEST_PATH = None
CAST_PATH = None

# Canonical column order — must match prompt_resolver.py
MANIFEST_COLUMNS = [
    "id", "timestamp", "act", "beat_text", "beat_type", "location_tag", "cast_tags",
    "shot_type", "shot_label", "lens_type", "focal_length_mm", "camera_move",
    "lighting_mood", "duration_s", "character_state", "guidebook_state", "camp_state",
    "motion_intensity", "needs_reference_lock",
    "scene_cluster_id", "cluster_type", "cluster_purpose",
    "camera_relationship", "shot_role", "visual_payoff", "coverage_order",
    "reuse_allowed", "continuity_in", "continuity_out", "shot_priority",
    "content_prompt", "video_prompt",
    "image_file", "video_file", "video_source_image",
    "aspect_ratio", "image_model", "video_model", "video_mode", "priority",
    "retry_count", "image_job_id", "video_job_id", "image_error", "video_error",
    "resolved_image_prompt", "resolved_video_prompt",
    "image_subject_state", "video_motion_plan",
    "image_status", "video_status",
]


def _init_paths(project_dir: Path, manifest_override: Path = None):
    global PROJECT_DIR, MANIFEST_PATH, CAST_PATH
    PROJECT_DIR = project_dir.resolve()
    MANIFEST_PATH = manifest_override if manifest_override else PROJECT_DIR / "manifest_v2.csv"
    CAST_PATH = PROJECT_DIR / "cast.json"


def load_manifest():
    with open(MANIFEST_PATH, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        return list(reader), reader.fieldnames


def save_manifest(rows, fieldnames=None):
    tmp = Path(str(MANIFEST_PATH) + ".enrich.tmp")
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(
            f, fieldnames=MANIFEST_COLUMNS, quoting=csv.QUOTE_ALL,
            restval="", extrasaction="ignore",
        )
        writer.writeheader()
        writer.writerows(rows)
    tmp.replace(MANIFEST_PATH)


def load_cast():
    data = json.loads(CAST_PATH.read_text())
    return {c["tag"]: c for c in data["cast"]}


# ── System prompt ────────────────────────────────────────────────────────────

SYSTEM_PROMPT = """You are a video prompt writer for a documentary that uses white faceless 3D mannequin figures.

## OUTPUT FORMAT
For each shot, write a Veo 3.1 video prompt with exactly this structure:

Camera: {camera motion sentence — use the provided camera sentence}

- 0s: {Compressed restatement of the source image: figure identity + spatial positioning + location + lighting. Everything Veo needs to match the source image exactly. 2-3 sentences max.}

- 1-3s: {Primary physical action — what the figure(s) physically DO in the first 3 seconds. Derived from the content_prompt. Specific to THIS shot: posture shifts, hand movements, head orientation changes, weight transfers. 2-3 sentences.}

- 4-6s: {Continuation — what happens NEXT. Secondary figures react, crowd shifts, environment responds. Or the primary figure completes their action, adjusts grip, settles weight. 2-3 sentences.}

- 7-8s: {Visual landing — a moment of stillness or culmination. The shot settles into its final composition. 1-2 sentences.}

## MANNEQUIN VOCABULARY — MANDATORY
- ALL figures are "white faceless 3D figure" with "smooth blank head"
- Hands: "smooth white 3D right hand" / "smooth white 3D left hand"
- Head: "smooth blank head oriented toward [target]" — NEVER "looks at", "gazes", "watches"
- NEVER write: face, expression, eyes, mouth, looking, gazing, staring, watching, glancing
- Use posture and body language ONLY: shoulders sag, spine straightens, weight shifts, head tilts, hand grips

## MOTION WRITING RULES
- Every action uses trigger → body → consequence: "The figure's white right hand releases the rail — fingers uncurling — and drops to his side."
- Static postures become micro-motions: "stands at rail" → "shifts weight at the rail, one hand adjusting its grip on the wood"
- Include temporal pacing: "slowly", "over 2 seconds", "a fraction of a degree"
- The 8 seconds must feel like continuous motion, not a slideshow of poses
- Match the emotional register: collapse shots = laboured/failing motion; process shots = efficient/rhythmic; establishment = observational/scanning

## FIGURE-FREE SHOTS
When cast_tags is empty and there are no NARRATOR_HANDS:
- 0s: Describe the environment/weather/object only
- 1-3s through 7-8s: Environment motion only — wind, waves, rain, light, objects moving
- NEVER mention figures, people, or human motion

## COLOR RULE
Never describe vivid colors in vegetation, water, or sky. Describe FORM not color.
Exception: warm amber for firelight/candlelight only.

## RESPONSE FORMAT
Return ONLY valid JSON — no markdown fences, no explanation:
{"shots": [
  {"shot_label": "1", "video_prompt": "Camera: ...\\n\\n- 0s: ...\\n\\n- 1-3s: ...\\n\\n- 4-6s: ...\\n\\n- 7-8s: ..."},
  ...
]}
"""


def build_user_message(cluster_id, cluster_type, shots, cast_db):
    """Build the user message for one cluster batch."""
    lines = [f"CLUSTER {cluster_id} — {cluster_type.upper()}"]
    lines.append(f"Write video prompts for all {len(shots)} shots below.\n")

    for shot in shots:
        label = shot["shot_label"]
        role = shot.get("shot_role", "")
        cast = shot.get("cast_tags", "")
        content = shot.get("content_prompt", "")
        camera = shot.get("video_prompt", "")
        beat_type = shot.get("beat_type", "")
        char_state = shot.get("character_state", "")
        gb_state = shot.get("guidebook_state", "")
        location = shot.get("location_tag", "")
        lighting = shot.get("lighting_mood", "")

        # Build cast identity hint
        cast_hint = ""
        if cast:
            tags = [t.strip() for t in cast.split(",")]
            hints = []
            for t in tags:
                if t in cast_db:
                    c = cast_db[t]
                    wardrobe = c.get("wardrobe", "")
                    hints.append(f"{t}: {wardrobe[:80]}")
                else:
                    hints.append(t)
            cast_hint = " | ".join(hints)

        lines.append(f"### Shot {label} [{role}] beat={beat_type}")
        lines.append(f"Cast: {cast_hint or '(none — figure-free)'}")
        if char_state and char_state != "n/a":
            lines.append(f"Character state: {char_state}")
        if gb_state and gb_state != "n/a":
            lines.append(f"Guidebook state: {gb_state}")
        lines.append(f"Location: {location} | Lighting: {lighting}")
        lines.append(f"Camera: {camera}")
        lines.append(f"Content prompt: {content}")
        lines.append("")

    return "\n".join(lines)


# ── LLM call ─────────────────────────────────────────────────────────────────

# Video enrichment — per-cluster rule-following, Sonnet is the right tier.
VIDEO_ENRICH_MODEL = "claude-sonnet-4-6"

async def _call_claude_async(system_prompt, user_msg):
    old_val = os.environ.pop("CLAUDECODE", None)
    try:
        result = ""
        async for message in query(
            prompt=user_msg,
            options=ClaudeAgentOptions(
                allowed_tools=[],
                system_prompt=system_prompt,
                model=VIDEO_ENRICH_MODEL,
            ),
        ):
            if isinstance(message, ResultMessage):
                result = message.result
        return result
    finally:
        if old_val is not None:
            os.environ["CLAUDECODE"] = old_val


def call_claude(system_prompt, user_msg):
    return anyio.run(_call_claude_async, system_prompt, user_msg)


def parse_json_response(raw):
    text = raw.strip()
    # Strip markdown fences
    if text.startswith("```"):
        text = text.split("\n", 1)[1] if "\n" in text else text[3:]
        if text.endswith("```"):
            text = text[:-3]
        text = text.strip()
    # Find the JSON object — LLM sometimes adds prose before/after
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        text = text[start:end + 1]
    try:
        data = json.loads(text)
        if isinstance(data, dict):
            return data.get("shots", None)
        return None
    except json.JSONDecodeError:
        return None


# ── Main ─────────────────────────────────────────────────────────────────────

def main():
    # Parse args
    project_dir = PIPELINE_DIR
    if "--project" in sys.argv:
        idx = sys.argv.index("--project")
        if idx + 1 < len(sys.argv):
            project_dir = Path(sys.argv[idx + 1])

    manifest_override = None
    if "--manifest" in sys.argv:
        idx = sys.argv.index("--manifest")
        if idx + 1 < len(sys.argv):
            raw = sys.argv[idx + 1]
            p = Path(raw)
            manifest_override = p if p.is_absolute() else project_dir / p

    cluster_filter = None
    if "--cluster" in sys.argv:
        idx = sys.argv.index("--cluster")
        if idx + 1 < len(sys.argv):
            cluster_filter = sys.argv[idx + 1]

    dry_run = "--dry-run" in sys.argv

    _init_paths(project_dir, manifest_override)

    print(f"Loading manifest: {MANIFEST_PATH}")
    rows, fieldnames = load_manifest()
    cast_db = load_cast()
    print(f"  {len(rows)} shots, {len(cast_db)} cast members")

    # Group by cluster
    clusters = defaultdict(list)
    for row in rows:
        cid = row.get("scene_cluster_id", "")
        if cid:
            clusters[cid].append(row)

    # Sort clusters naturally
    cluster_ids = sorted(clusters.keys())
    if cluster_filter:
        cluster_ids = [c for c in cluster_ids if c == cluster_filter]
        if not cluster_ids:
            print(f"ERROR: Cluster {cluster_filter} not found")
            sys.exit(1)

    print(f"  Processing {len(cluster_ids)} cluster(s): {', '.join(cluster_ids)}")
    print()

    total_enriched = 0
    total_failed = 0

    for cid in cluster_ids:
        shots = clusters[cid]
        cluster_type = shots[0].get("cluster_type", "unknown")
        print(f"── {cid} ({cluster_type}) — {len(shots)} shots ──")

        user_msg = build_user_message(cid, cluster_type, shots, cast_db)

        if dry_run:
            print(f"  [DRY RUN] System prompt: {len(SYSTEM_PROMPT)} chars")
            print(f"  [DRY RUN] User message: {len(user_msg)} chars")
            print(f"  [DRY RUN] First 300 chars of user msg:")
            print(f"  {user_msg[:300]}...")
            print()
            continue

        t0 = time.time()
        try:
            raw = call_claude(SYSTEM_PROMPT, user_msg)
        except Exception as e:
            print(f"  ERROR calling LLM: {e}")
            total_failed += len(shots)
            continue
        elapsed = time.time() - t0
        print(f"  LLM response in {elapsed:.1f}s ({len(raw)} chars)")

        result_shots = parse_json_response(raw)
        if not result_shots:
            print(f"  ERROR: Failed to parse JSON response")
            print(f"  Raw (first 500): {raw[:500]}")
            total_failed += len(shots)
            continue

        # Build lookup by shot_label
        result_map = {}
        for rs in result_shots:
            label = str(rs.get("shot_label", ""))
            vp = rs.get("video_prompt", "")
            if label and vp:
                result_map[label] = vp

        # Apply to manifest rows
        matched = 0
        for shot in shots:
            label = shot["shot_label"]
            if label in result_map:
                shot["resolved_video_prompt"] = result_map[label]
                shot["_video_enriched"] = "1"
                matched += 1
            else:
                print(f"  WARN: Shot {label} not in LLM response")

        print(f"  Enriched {matched}/{len(shots)} shots")
        total_enriched += matched
        total_failed += (len(shots) - matched)

    if dry_run:
        print(f"\n[DRY RUN] Would process {sum(len(clusters[c]) for c in cluster_ids)} shots")
        return

    # Save
    print(f"\nSaving manifest...")
    save_manifest(rows, fieldnames)
    print(f"Done. Enriched {total_enriched} shots, {total_failed} failed/skipped.")


if __name__ == "__main__":
    main()
