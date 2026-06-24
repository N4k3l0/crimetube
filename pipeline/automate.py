#!/usr/bin/env python3
"""
automate.py — Full pipeline automation: script.txt → manifest → images

Two-step pipeline:
  1. Cluster planning: LLM reads the full script and segments every [M:SS] block
     into named clusters (cached to clusters_plan.json).
  2. Shot generation: for each cluster, LLM generates shots using the full cluster text.

Usage:
    python automate.py --project ../poyais_project   # required: path to project folder
    python automate.py --project . --cluster C01     # single cluster (test first)
    python automate.py --project . --clusters C01,C02,C03
    python automate.py --project . --dry-run         # preview cluster plan, no API calls
    python automate.py --project . --replan          # regenerate clusters_plan.json
    python automate.py --project . --no-start        # skip starting image worker at end
    python automate.py --project . --force           # reprocess clusters already in manifest
    python automate.py --project . --output custom.csv

Uses the Claude Agent SDK — works with your Claude Max subscription through
Claude Code's existing auth. No separate API key required.

Requires:
    claude-agent-sdk installed: pip install claude-agent-sdk
    Project folder must contain: script.txt, cast.json, locations.json,
    references.json, style_bible.txt, state_enums.json
"""

import csv
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import anyio
from claude_agent_sdk import query, ClaudeAgentOptions, ResultMessage

# ── Per-step model tiering ────────────────────────────────────────────────────
# Load-bearing, low-volume, quality-critical → Opus
# High-volume structured work following explicit rules → Sonnet
# Simple extraction / classification → Haiku (used by other pipeline files)
MODELS = {
    "cluster_plan":  "claude-opus-4-7",      # plan_clusters, _fix_cluster_plan
    "budget_trim":   "claude-opus-4-7",      # run_budget_trim
    "phase1":        "claude-sonnet-4-6",    # generate_shot_map + retries
    "phase2":        "claude-sonnet-4-6",    # call_with_retry (content prompts + fills)
    "lint_retry":    "claude-sonnet-4-6",    # call_with_retry reuses phase2
    "audit":         "claude-sonnet-4-6",    # audit_and_fix_shots
    "gap_fix":       "claude-sonnet-4-6",    # fix_shot_map_gaps, fix_shot_distribution
}

# ── Paths ─────────────────────────────────────────────────────────────────────
# PROJECT_DIR is set in main() from --project arg, then pushed into module globals.
# These are placeholders; all path access goes through the resolved globals below.

PIPELINE_DIR = Path(__file__).parent   # location of pipeline scripts

PROJECT_DIR           = None  # set at startup from --project
MANIFEST_PATH         = None
CLUSTERS_PLAN_PATH    = None
STYLE_BIBLE           = None
SCRIPT_PATH           = None
CAST_PATH             = None
LOCATIONS_PATH        = None
ENUMS_PATH            = None
PARTIAL_OUT           = None
DIRECTORS_NOTES_PATH  = None


def _init_paths(project_dir: Path):
    """Resolve all project-relative paths from the given project directory."""
    global PROJECT_DIR, MANIFEST_PATH, CLUSTERS_PLAN_PATH, STYLE_BIBLE
    global SCRIPT_PATH, CAST_PATH, LOCATIONS_PATH, ENUMS_PATH, PARTIAL_OUT
    global DIRECTORS_NOTES_PATH
    PROJECT_DIR           = project_dir.resolve()
    MANIFEST_PATH         = PROJECT_DIR / "manifest_v2.csv"
    CLUSTERS_PLAN_PATH    = PROJECT_DIR / "clusters_plan.json"
    STYLE_BIBLE           = PROJECT_DIR / "style_bible.txt"
    SCRIPT_PATH           = PROJECT_DIR / "script.txt"
    CAST_PATH             = PROJECT_DIR / "cast.json"
    LOCATIONS_PATH        = PROJECT_DIR / "locations.json"
    ENUMS_PATH            = PROJECT_DIR / "state_enums.json"
    PARTIAL_OUT           = PROJECT_DIR / "manifest_v2_PARTIAL.csv"
    DIRECTORS_NOTES_PATH  = PROJECT_DIR / "directors_notes.json"


def load_directors_notes():
    """Load directors_notes.json if it exists. Returns dict or empty dict."""
    if DIRECTORS_NOTES_PATH and DIRECTORS_NOTES_PATH.exists():
        try:
            return json.loads(DIRECTORS_NOTES_PATH.read_text(encoding="utf-8"))
        except Exception as e:
            print(f"  [WARNING] Could not load directors_notes.json: {e}")
    return {}

AVF_API = "http://127.0.0.1:8420"

# ── Canonical column order for manifest_v2.csv (51 columns) ───────────────────
# NOTE: beat_extractor.FIELDNAMES uses coverage_tier/cut_value instead of shot_priority.
# This file targets manifest_v2.csv format only.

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

# ── Aerial rule: beats opening with place+date stamp require aerial_wide first ─

AERIAL_TRIGGERS = [
    # Add project-specific geographic/date openers here that require an aerial establishing shot.
    # Example: "Bay of Honduras", "June 12th", "January 1960"
    # Leave empty if this project has no aerial establishing shots.
]

# Regex fallback: matches lines opening with a date/location stamp.
# Matches "Month Day/Year" patterns AND bare "YEAR. City, State" patterns.
import re as _re
_DATE_STAMP_RE = _re.compile(
    r'^(January|February|March|April|May|June|July|August|September|October|November|December)'
    r'\s+(the\s+)?\d'
)
# Also matches date after common sentence openers: "The next morning — December 11th"
# "On December 1st", "In June 2008", etc.
_DATE_AFTER_OPENER_RE = _re.compile(
    r'^(The\s+\w+|On|In|By|That|Then came|It was)\b.*?'
    r'(January|February|March|April|May|June|July|August|September|October|November|December)'
    r'\s+(the\s+)?\d',
    _re.IGNORECASE
)
_YEAR_LOCATION_RE = _re.compile(r'^\d{4}\.\s+[A-Z]')

def beat_requires_aerial(beat_text):
    text = (beat_text or "").strip()
    for trigger in AERIAL_TRIGGERS:
        if trigger.lower() in text.lower()[:60]:
            return True
    if _DATE_STAMP_RE.match(text):
        return True
    if _DATE_AFTER_OPENER_RE.match(text):
        return True
    if _YEAR_LOCATION_RE.match(text):
        return True
    return False


def get_project_state_fields(enums):
    """Return the two project-specific state field names (beyond character_state).

    Projects define their own secondary state fields in state_enums.json.
    Projects define their own fields in state_enums.json.
    Earlier projects used guidebook_state + camp_state.
    Falls back to guidebook_state/camp_state if neither is found.
    """
    if "heist_state" in enums:
        return ("heist_state", "discipline_state")
    if "fraud_state" in enums:
        return ("fraud_state", "scrutiny_state")
    if "tape_state" in enums:
        return ("tape_state", "investigation_state")
    if "guidebook_state" in enums:
        return ("guidebook_state", "camp_state")
    # Generic fallback
    return ("state_field_1", "state_field_2")


# ── Shot count is determined by visual idea count, not duration ───────────────
# Rule: one shot per distinct visual idea; 2–3 shots per idea for retention.
# This is enforced in the LLM prompt, not pre-computed here.


# ── Script parser: extract full paragraph text per cluster timestamp ───────────

import re as _re

def load_script_blocks(script_path):
    """Return dict mapping timestamp label (e.g. '1:00') → full paragraph text.

    Expects [M:SS] or [H:MM:SS] paragraph markers throughout the script.
    If none are found, exits with a clear error — the script must be formatted
    with timestamp markers before running the pipeline.
    """
    text = Path(script_path).read_text(encoding="utf-8")
    blocks = {}
    # Split on [M:SS] or [H:MM:SS] markers (digits only — not [BEAT], [SPIKE], etc.)
    parts = _re.split(r'\[(\d+:\d+(?::\d+)?)\]', text)
    # parts = [preamble, ts1, text1, ts2, text2, ...]
    i = 1
    while i + 1 < len(parts):
        ts = parts[i].strip()
        content = parts[i + 1].strip()
        if content:  # skip empty blocks
            blocks[ts] = content
        i += 2

    if not blocks:
        print("\n[ERROR] No timestamp markers found in script.txt")
        print("  The pipeline requires [M:SS] markers before each paragraph, e.g.:")
        print("    [0:00]")
        print("    June 12th, 1962. Officer Bill Long reaches through the bars...")
        print("    [0:15]")
        print("    The head falls onto the floor.")
        print()
        print("  Add [M:SS] markers at natural paragraph breaks throughout the script,")
        print("  then re-run. Do NOT use range markers like [0:00–5:00] — the parser")
        print("  requires single timestamps, not ranges.")
        sys.exit(1)

    return blocks


def get_cluster_script_text(clusters_meta, cluster_id, script_blocks):
    """Return the full script text for a cluster's time range.

    Collects all script blocks from this cluster's timestamp up to (but not
    including) the NEXT cluster's timestamp. Falls back to beat_text if nothing
    matches.
    """
    # Collect all cluster start timestamps in order
    cluster_list = sorted(clusters_meta.keys())
    idx = cluster_list.index(cluster_id) if cluster_id in cluster_list else -1

    start_ts = clusters_meta[cluster_id].get("timestamp", "")
    if idx >= 0 and idx + 1 < len(cluster_list):
        next_cid = cluster_list[idx + 1]
        end_ts = clusters_meta[next_cid].get("timestamp", "")
    else:
        end_ts = None

    # Collect all script timestamps in order
    all_ts = list(script_blocks.keys())

    def ts_seconds(ts):
        parts = ts.split(":")
        try:
            if len(parts) == 2:
                return int(parts[0]) * 60 + int(parts[1])
            if len(parts) == 3:
                return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
        except (ValueError, IndexError):
            pass
        return -1

    start_s = ts_seconds(start_ts) if start_ts else -1
    end_s   = ts_seconds(end_ts)   if end_ts   else float("inf")

    collected = []
    for ts in all_ts:
        s = ts_seconds(ts)
        if start_s <= s < end_s:
            collected.append(script_blocks[ts])

    if collected:
        return "\n\n".join(collected)
    # Fallback to truncated beat_text from skeleton
    return clusters_meta[cluster_id].get("beat_text", "")


# ── I/O helpers ───────────────────────────────────────────────────────────────

def load_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def load_csv(path):
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def save_manifest(rows, path):
    """Atomically write manifest CSV."""
    tmp = path.with_suffix(".csv.tmp")
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(
            f, fieldnames=MANIFEST_COLUMNS, quoting=csv.QUOTE_ALL,
            extrasaction="ignore"
        )
        writer.writeheader()
        writer.writerows(rows)
    tmp.rename(path)


def save_partial(rows, cluster_id):
    """Append failed cluster rows to PARTIAL file for manual recovery."""
    exists = PARTIAL_OUT.exists()
    with open(PARTIAL_OUT, "a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(
            f, fieldnames=MANIFEST_COLUMNS, quoting=csv.QUOTE_ALL,
            extrasaction="ignore"
        )
        if not exists:
            writer.writeheader()
        writer.writerows(rows)


# ── Cluster planning ───────────────────────────────────────────────────────────

_CLUSTER_PLAN_SCHEMA_TEMPLATE = """
## CLUSTER PLANNING TASK

You are a boundary detector for a documentary script.
Your ONLY job is to find where the camera must move to a different place or time.
Everything between two boundaries is a cluster. Do not think about shot counts — that is not your concern.

MANDATORY SPLIT TRIGGERS — whenever any of these fires, you MUST start a new cluster:
1. The physical location changes (different room, different city, different building).
2. A time reference appears that shifts the visual world: a year, a month, "by 1997,"
   "two days later," "six months after" — anything that changes what the camera sees.
3. The same location returns AFTER other locations have intervened. This is absolute —
   no exceptions. If the conference room appeared in Act I and returns in Act III, that
   is a new cluster. Never merge a location's first appearance with its return.
4. NEVER split on editorial stage directions: [QUIET BEAT], [BEAT], [ANCHOR PULSE],
   [SPIKE], [OBJECT RETURN], [ANCHOR RETURN] — these are audio pauses or structural
   markers, not visual scene changes. Absorb them into the preceding cluster. They
   produce no shots.
5. The narration shifts between a physical scene (action, environment, people) and an
   institutional/political context (a different agency, a different government, a different
   country) — these are different visual worlds even if the transition is smooth in narration.
6. IMPLIED location change — when continuous narration shifts from one institution or
   entity to another, that is a location change even if the writing flows smoothly.
   "The trustee sued everyone" → "The Picower estate settled" → "JPMorgan Chase paid"
   = three different institutions = three different physical locations = three clusters.
   Do NOT merge them into one cluster just because the narration is continuous.
   Ask: "Would the camera need to move to a different building?" If yes, split.

WHEN IN DOUBT, SPLIT. A cluster that is too small costs nothing — it generates fast and
stays clean. A cluster that is too large and merges different visual settings produces
wrong images for the entire cluster. Err toward more clusters, not fewer.

DO NOT cap or target shot counts. Some clusters will cover 3 sentences, some will cover
15. The narration length inside the cluster dictates the shots. You are only drawing the
boundary lines.

HARD RULES:
1. Every [M:SS] block in the script MUST appear in exactly one cluster's script_blocks list.
   Do not skip any block. Do not duplicate any block.
2. A cluster must cover at least one complete [M:SS] block. Never split a single block
   across two clusters.
3. location_tag must be one of the tags listed in LOCATION REFERENCE above.
4. cast_tags must be comma-separated tags from CAST REFERENCE above.
5. cluster_type must be one of: establishment, reveal, process, collapse, decision, threat
6. lighting_mood: use ONLY values listed under "lighting_mood" in the ENUM CONSTRAINTS above.
7. character_state: use values from ENUM CONSTRAINTS. Use "n/a" if not applicable.
   {state_field_1_name}: use values from ENUM CONSTRAINTS. Use "n/a" if not applicable.
   {state_field_2_name}: use values from ENUM CONSTRAINTS. Use "n/a" if not applicable.
8. aspect_ratio: "2.39:1" for anamorphic scenes, "16:9" for archive/document shots.

Return ONLY valid JSON in this exact format — no prose, no markdown fences:

{"clusters": [
  {
    "cluster_id":      "C01",
    "name":            "APPROACH",
    "act":             "I",
    "script_blocks":   ["0:00", "0:15"],
    "location_tag":    "SHIP_DECK",
    "cast_tags":       "HASTIE,HASTIE_WIFE,SETTLERS",
    "cluster_type":              "establishment",
    "lighting_mood":             "interior_fluorescent",
    "character_state":           "n/a",
    "{state_field_1_name}":      "n/a",
    "{state_field_2_name}":      "n/a",
    "aspect_ratio":              "2.39:1"
  }
]}
"""


def build_cluster_plan_schema(enums):
    """Format the cluster plan schema with project-specific state field names."""
    sf1, sf2 = get_project_state_fields(enums)
    return _CLUSTER_PLAN_SCHEMA_TEMPLATE.replace(
        "{state_field_1_name}", sf1
    ).replace(
        "{state_field_2_name}", sf2
    )


def plan_clusters(script_blocks, system_prompt):
    """Call LLM to segment all script blocks into clusters. Returns list of cluster dicts."""
    # Build verbatim script with markers
    lines = ["FULL SCRIPT (segment ALL of these blocks into clusters):", ""]
    for ts, text in script_blocks.items():
        lines.append(f"[{ts}] {text}")
        lines.append("")

    user_msg = "\n".join(lines)
    print("  Calling LLM for cluster planning (this may take a moment)...", flush=True)
    raw = call_claude(system_prompt, user_msg, model=MODELS["cluster_plan"])

    # Parse response — tolerate prose preamble before the JSON object
    text = raw.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[1] if "\n" in text else text[3:]
        if text.endswith("```"):
            text = text[:-3]
        text = text.strip()
    # Find outermost {...} to strip any prose preamble or trailing text
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1:
        text = text[start:end + 1]
    try:
        data = json.loads(text)
        clusters = data.get("clusters", None) if isinstance(data, dict) else None
    except json.JSONDecodeError:
        clusters = None

    if not clusters:
        print("[ERROR] Cluster planning LLM returned invalid JSON")
        print("Raw response (first 500 chars):", raw[:500])
        sys.exit(1)

    return clusters


def validate_cluster_coverage(script_blocks, clusters):
    """Verify every [M:SS] block is assigned to exactly one cluster.
    Flags gaps (unassigned blocks) and collisions (blocks in multiple clusters).
    Returns (gaps, collisions) — both are lists of strings."""
    all_script = set(script_blocks.keys())
    assigned = {}  # block -> list of cluster_ids
    for cluster in clusters:
        cid = cluster.get("cluster_id", "?")
        for block in cluster.get("script_blocks", []):
            assigned.setdefault(block, []).append(cid)

    gaps = sorted(all_script - set(assigned.keys()))
    collisions = [(block, cids) for block, cids in assigned.items() if len(cids) > 1]

    if gaps:
        print(f"  COVERAGE GAPS: {len(gaps)} script blocks not assigned to any cluster:", flush=True)
        for g in gaps:
            text = script_blocks.get(g, "")[:80]
            print(f"    [{g}] {text}", flush=True)
    if collisions:
        print(f"  COVERAGE COLLISIONS: {len(collisions)} blocks assigned to multiple clusters:", flush=True)
        for block, cids in collisions:
            print(f"    [{block}] -> {', '.join(cids)}", flush=True)
    if not gaps and not collisions:
        print(f"  Coverage check: all {len(all_script)} script blocks assigned, no collisions", flush=True)

    return gaps, collisions


def validate_shot_map_coverage(shot_map, cluster_dict, script_blocks):
    """Verify every script block in this cluster has at least one shot in the shot map.
    Returns list of unmatched block timestamps."""
    cluster_blocks = cluster_dict.get("script_blocks", [])
    # Collect all sentences from the shot map
    mapped_sentences = set()
    for entry in shot_map:
        sentence = entry.get("sentence", "").strip()
        if sentence:
            mapped_sentences.add(sentence)

    # Check each block's text appears as a sentence in the shot map
    unmapped = []
    for ts in cluster_blocks:
        block_text = script_blocks.get(ts, "").strip()
        if not block_text:
            continue
        # Check if any shot map sentence matches this block (exact or substring)
        found = any(block_text in s or s in block_text for s in mapped_sentences)
        if not found:
            unmapped.append(ts)

    if unmapped:
        cid = cluster_dict.get("cluster_id", "?")
        print(f"  SHOT MAP GAPS in {cid}: {len(unmapped)} blocks have no shots:", flush=True)
        for ts in unmapped:
            text = script_blocks.get(ts, "")[:80]
            print(f"    [{ts}] {text}", flush=True)

    return unmapped


def fix_shot_map_gaps(shot_map, unmapped_blocks, cluster_dict, script_blocks):
    """Re-run shot map generation for missing blocks and merge into existing map.
    Returns the corrected shot map."""
    cid = cluster_dict.get("cluster_id", "?")
    print(f"  Auto-retrying shot map for {cid} — adding {len(unmapped_blocks)} missing blocks...", flush=True)

    # Build correction prompt with just the missing sentences
    missing_texts = []
    for ts in unmapped_blocks:
        text = script_blocks.get(ts, "").strip()
        if text:
            missing_texts.append(f"[{ts}] {text}")

    correction_msg = (
        f"The following script sentences from cluster {cid} were missed in the shot map. "
        f"Each one needs at least 1 shot. Return ONLY the additional shot map entries "
        f"for these sentences in the same JSON format:\n\n"
        + "\n".join(missing_texts)
    )

    raw = call_claude(
        "You are a shot planner. For each sentence, plan at least 1 shot. "
        "Return JSON: [{\"sentence\": \"...\", \"shot_count\": N, \"shots\": [\"description\", ...]}, ...]",
        correction_msg,
        model=MODELS["gap_fix"],
    )

    # Parse the additional entries
    text = raw.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[1] if "\n" in text else text[3:]
        if text.endswith("```"):
            text = text[:-3]
        text = text.strip()
    start = text.find("[")
    end = text.rfind("]")
    if start != -1 and end != -1:
        text = text[start:end + 1]
    try:
        additional = json.loads(text)
        if isinstance(additional, list):
            shot_map.extend(additional)
            print(f"  Added {len(additional)} entries to shot map for {cid}", flush=True)
    except json.JSONDecodeError:
        print(f"  WARNING: Shot map retry for {cid} produced invalid JSON — gaps remain", flush=True)

    return shot_map


def validate_shot_distribution(shot_map, generated_shots):
    """Check that generated shots cover all sentences from the shot map.

    Each shot should have a sentence_index matching its planned sentence.
    Returns (gaps, dumps) where:
      gaps = list of (sentence_index, planned_count) with 0 actual shots
      dumps = list of (sentence_index, planned_count, actual_count) with excess shots
    """
    # Build planned counts per sentence index
    planned = {}
    for si, entry in enumerate(shot_map, 1):
        planned[si] = entry.get("shot_count", len(entry.get("shots", [])))

    # Count actual shots per sentence_index
    actual = {}
    for shot in generated_shots:
        idx = shot.get("sentence_index")
        if idx is not None:
            actual[idx] = actual.get(idx, 0) + 1

    # If no shots have sentence_index, fall back — can't validate
    if not actual:
        return [], []

    gaps = []
    dumps = []
    for si, count in planned.items():
        act = actual.get(si, 0)
        if act == 0:
            gaps.append((si, count))
        elif act > count + 2:
            dumps.append((si, count, act))

    if gaps:
        print(f"  DISTRIBUTION GAPS: {len(gaps)} sentences got 0 shots:", flush=True)
        for si, count in gaps:
            sentence = shot_map[si - 1].get("sentence", "")[:80]
            print(f"    Sentence {si} (planned {count}): {sentence}", flush=True)
    if dumps:
        print(f"  SHOT DUMPS: {len(dumps)} sentences got excess shots:", flush=True)
        for si, count, act in dumps:
            sentence = shot_map[si - 1].get("sentence", "")[:80]
            print(f"    Sentence {si}: planned {count}, got {act}: {sentence}", flush=True)

    return gaps, dumps


def fix_shot_distribution(shots, shot_map, gaps, dumps,
                          system_prompt, user_msg, cid, enums, cast_db, aerial):
    """Auto-retry Phase 2 for sentences with coverage gaps.

    Generates additional shots for gap sentences and merges them into the existing list.
    One retry only — if it still fails, returns None (keep original).
    """
    if not gaps:
        return shots

    print(f"  [{cid}] Auto-fixing distribution: {len(gaps)} sentences need shots...", flush=True)

    # Build correction prompt with just the missing sentences
    correction_lines = [
        f"CORRECTION for cluster {cid}: The following sentences from the shot map got ZERO shots.",
        "Generate shots for EACH of these sentences. Return ONLY the additional shots as JSON.",
        ""
    ]
    for si, count in gaps:
        sentence = shot_map[si - 1].get("sentence", "")
        shot_descs = shot_map[si - 1].get("shots", [])
        correction_lines.append(f'Sentence {si} (needs {count} shots): "{sentence}"')
        for j, desc in enumerate(shot_descs, 1):
            correction_lines.append(f"  Shot: {desc}")
        correction_lines.append("")

    correction_msg = "\n".join(correction_lines)
    raw = call_claude(system_prompt, correction_msg, model=MODELS["gap_fix"])
    additional = parse_json_response(raw)

    if additional and isinstance(additional, list):
        shots.extend(additional)
        print(f"  [{cid}] Added {len(additional)} shots for {len(gaps)} gap sentences", flush=True)
        return shots

    print(f"  [{cid}] Distribution fix failed — keeping original shots", flush=True)
    return None


def assemble_cluster_text(cluster_dict, script_blocks):
    """Join all paragraph texts for a cluster's script_blocks into one string."""
    parts = []
    for ts in cluster_dict.get("script_blocks", []):
        text = script_blocks.get(ts, "")
        if text:
            parts.append(text)
    return "\n\n".join(parts)


def _fix_cluster_plan(script_blocks, clusters, gaps, collisions, system_prompt):
    """Re-run the cluster planner with explicit correction for gaps and collisions."""
    print(f"  Auto-retrying cluster plan — fixing {len(gaps)} gaps, {len(collisions)} collisions...", flush=True)

    correction_lines = ["CORRECTION REQUIRED — the previous cluster plan had errors.\n"]
    if gaps:
        correction_lines.append("The following script blocks were NOT assigned to any cluster.")
        correction_lines.append("Assign each one to an existing cluster or create new clusters:\n")
        for ts in gaps:
            text = script_blocks.get(ts, "")
            correction_lines.append(f"  [{ts}] {text}")
        correction_lines.append("")
    if collisions:
        correction_lines.append("The following blocks were assigned to MULTIPLE clusters.")
        correction_lines.append("Assign each to exactly ONE cluster:\n")
        for block, cids in collisions:
            correction_lines.append(f"  [{block}] assigned to: {', '.join(cids)}")
        correction_lines.append("")

    correction_lines.append("Here is the full script — produce a COMPLETE corrected cluster plan:\n")
    for ts, text in script_blocks.items():
        correction_lines.append(f"[{ts}] {text}")
        correction_lines.append("")

    user_msg = "\n".join(correction_lines)
    raw = call_claude(system_prompt, user_msg, model=MODELS["cluster_plan"])

    text = raw.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[1] if "\n" in text else text[3:]
        if text.endswith("```"):
            text = text[:-3]
        text = text.strip()
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1:
        text = text[start:end + 1]
    try:
        data = json.loads(text)
        return data.get("clusters", None) if isinstance(data, dict) else None
    except json.JSONDecodeError:
        return None


def load_or_plan_clusters(force_replan, script_blocks, system_prompt):
    """Load clusters_plan.json or run the planning LLM call if needed.
    Validates coverage and auto-retries once if gaps or collisions found."""
    if CLUSTERS_PLAN_PATH.exists() and not force_replan:
        print(f"Loading cluster plan from {CLUSTERS_PLAN_PATH.name} "
              f"(use --replan to regenerate)")
        data = json.loads(CLUSTERS_PLAN_PATH.read_text(encoding="utf-8"))
        clusters = data["clusters"]
    else:
        print("Planning clusters from full script...")
        clusters = plan_clusters(script_blocks, system_prompt)

    # Validate coverage — every script block assigned to exactly one cluster
    gaps, collisions = validate_cluster_coverage(script_blocks, clusters)

    if gaps or collisions:
        # Auto-retry once with explicit correction via LLM
        fixed = _fix_cluster_plan(script_blocks, clusters, gaps, collisions, system_prompt)
        if fixed:
            clusters = fixed
            gaps2, collisions2 = validate_cluster_coverage(script_blocks, clusters)
            if not gaps2 and not collisions2:
                pass  # Fixed by LLM retry
            else:
                gaps, collisions = gaps2, collisions2
                # Fall through to programmatic fix below

        # Programmatic fix for any remaining gaps — assign to nearest cluster by timestamp
        if gaps:
            print(f"  Programmatic fix: assigning {len(gaps)} orphaned blocks to nearest clusters...", flush=True)
            for gap_ts in list(gaps):
                # Parse gap timestamp to seconds for distance calculation
                gap_parts = gap_ts.split(":")
                gap_secs = int(gap_parts[0]) * 60 + int(gap_parts[1]) if len(gap_parts) == 2 else 0

                # Find the cluster whose block timestamps are closest
                best_cluster = None
                best_dist = float("inf")
                for cluster in clusters:
                    for block_ts in cluster.get("script_blocks", []):
                        parts = block_ts.split(":")
                        block_secs = int(parts[0]) * 60 + int(parts[1]) if len(parts) == 2 else 0
                        dist = abs(gap_secs - block_secs)
                        if dist < best_dist:
                            best_dist = dist
                            best_cluster = cluster

                if best_cluster:
                    best_cluster["script_blocks"].append(gap_ts)
                    best_cluster["script_blocks"].sort(
                        key=lambda ts: int(ts.split(":")[0]) * 60 + int(ts.split(":")[1]) if ":" in ts else 0
                    )
                    print(f"    [{gap_ts}] → {best_cluster.get('cluster_id', '?')} ({best_cluster.get('name', '')})", flush=True)
                    gaps.remove(gap_ts)

        # Programmatic fix for collisions — keep block in earliest cluster only
        if collisions:
            print(f"  Programmatic fix: resolving {len(collisions)} collisions...", flush=True)
            for block_ts, cids in collisions:
                # Keep in the first cluster, remove from others
                for cluster in clusters:
                    if cluster.get("cluster_id") in cids[1:]:
                        if block_ts in cluster.get("script_blocks", []):
                            cluster["script_blocks"].remove(block_ts)
                print(f"    [{block_ts}] kept in {cids[0]}, removed from {', '.join(cids[1:])}", flush=True)

        # Final validation
        gaps_final, collisions_final = validate_cluster_coverage(script_blocks, clusters)
        if gaps_final or collisions_final:
            print(f"\n  ERROR: Still {len(gaps_final)} gaps, {len(collisions_final)} collisions after all fixes.", flush=True)
            sys.exit(1)

    # Save validated plan
    CLUSTERS_PLAN_PATH.write_text(
        json.dumps({"clusters": clusters}, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    print(f"  {len(clusters)} clusters saved to {CLUSTERS_PLAN_PATH.name}")
    return clusters


# ── LLM context building ───────────────────────────────────────────────────────

_SCHEMA_BLOCK_TEMPLATE = """
## YOUR TASK
You are a cinematic shot designer for a true crime documentary published on YouTube.

PLATFORM CONTEXT — READ THIS FIRST:
This documentary lives on YouTube. Every viewer has competing content one scroll away.
They will abandon a boring shot in under three seconds. There is no captive cinema audience —
every shot must justify its existence by being visually compelling enough to keep someone watching.
Think of each shot as a YouTube thumbnail: would a viewer click on it? Would they stay?
A solo figure standing motionless in a room is not a shot — it is dead air that kills retention.
The bar is not "technically correct coverage" — the bar is "a viewer leans forward."
Design shots the way a YouTube true crime channel with 10 million subscribers would:
  - Every shot has tension, scale contrast, physical action, or interpersonal conflict
  - Figures are always doing something — never posing, never standing alone as decoration
  - Environment communicates: light, space, and props all tell the story
  - The audience must feel the stakes in every frame

BEFORE WRITING ANY SHOTS: Read the FULL SCRIPT provided in the user message from start to finish. Understand the complete narrative — crowd sizes, who is present at each location, emotional arcs, and world details. Use this understanding to inform EVERY shot you write. Do not rely only on the cluster narration — the full script contains critical context that must be reflected in your shots.

Return ONLY valid JSON — no prose, no markdown code fences, no explanation.

## REQUIRED OUTPUT FORMAT
{"shots": [
  {
    "sentence_index":      <integer — the sentence number from the APPROVED SHOT MAP this shot covers>,
    "shot_role":           <string — one of the shot_role values listed above>,
    "shot_type":           <{shot_type_values}>,
    "shot_priority":       <{shot_priority_values}>,
    "cluster_type":        <string — one of the cluster_type values listed above>,
    "lens_type":           <"anamorphic" | "spherical" | "macro">,
    "focal_length_mm":     <24 | 35 | 50 | 85 | null  — use null for macro>,
    "camera_move":         <string — one of the camera_move values listed above>,
    "motion_intensity":    <"still" | "low" | "medium" | "high">,
    "camera_relationship": <string — one of the camera_relationship values listed above>,
    "cast_tags":           <string — comma-separated tags from cast.json for EVERY named character visible in the shot. If a figure in the content_prompt matches a cast member by role, wardrobe, or description, include their tag. Use "" ONLY for shots with zero figures or shots where ALL figures are truly anonymous background characters with no connection to any cast member>,
    "location_tag":        <string — the PHYSICAL LOCATION that best fits THIS specific shot. Use the cluster's primary location for active scene shots. For EXPOSITORY beats (background, character history, narration about who someone is), choose the location that fits the content — not the cluster's default. NEVER use the cluster location just because it is the cluster location. NEVER invent a location not in LOCATION REFERENCE — use the closest matching location type from the reference list.>,
    "character_state":     <string — the state of the main character IN THIS SHOT. If the shot is a flashback to an earlier time, use the state from that time, not the cluster's current state. Use "n/a" if no characters or not applicable>,
    "{state_field_1_name}": <string — the {state_field_1_name} IN THIS SHOT. Use "n/a" if not applicable>,
    "{state_field_2_name}": <string — the {state_field_2_name} IN THIS SHOT. Use "n/a" if not applicable>,
    "beat_type":           <string — one of the beat_type values listed above>,
    "content_prompt":      <string — 40–220 words, scene description only. MUST end with a full "Light distribution:" sentence that names a physical light source, describes where light pools, and describes where shadow falls with depth language. Budget enough words for the LD line — do not truncate yourself at the body description.>,
    "video_prompt":        <string — TWO sentences: (1) NARRATIVE camera motion — name WHAT the camera follows and WHERE it goes, not just the movement type. WRONG: "Camera pushes slowly." RIGHT: "Slow tracking along the row of sewing stations toward the loading bay door." RIGHT: "Camera pushes in on the pallet, tightening on the shrink-wrap." The camera has a subject it's pursuing — name it. (2) what the PRIMARY figure physically does during the 8-second clip — specific to THIS shot. For figure-free shots — one sentence camera only is sufficient.>,
    "video_mode":          <"image_to_video" | "prompt_to_video">,
    "duration_s":          <6 | 8>,
    "visual_payoff":       <string — one sentence: what visual truth this shot lands>
  }
]}

## EXAMPLES — WHAT GREAT SHOTS LOOK LIKE (study these, then match the quality):

EXAMPLE 1 — MULTI-FIGURE INTERACTION (THIS IS THE STANDARD):
{
  "shot_role": "action_wide",
  "sentence_index": 3,
  "content_prompt": "Medium-wide shot, 35mm, moderate depth of field. A polished wood-paneled office with brass-framed certificates on the wall and a heavy mahogany desk at center. EXACTLY FIVE white faceless 3D rendered figures with smooth solid blank white heads. Two figures seated behind the desk — the nearer mid-build figure leaning forward with both hands spread wide on the desk surface in a confident pitch gesture, dark pinstripe suit, white shirt, burgundy tie, dark trousers, polished shoes. The second figure beside him sliding a glossy bound document across the polished surface toward the clients — charcoal suit, white shirt, dark tie, dark trousers, polished shoes. Across the desk, three figures in upholstered chairs — the nearest reaching forward to receive the document, the second leaning back with arms folded, the third tilting forward with hands clasped on one knee. All in dark suits, white shirts, dark trousers, polished shoes. Light distribution: warm overhead from brass fixtures pooling on the mahogany surface and the glossy document, figures in half-light from the waist up — the performance of legitimacy.",
  "video_prompt": "Camera pushes slowly toward the desk. The figure behind the desk extends both smooth white 3D hands forward sliding the document across the polished surface, while the figure across the desk reaches forward to receive it."
}

EXAMPLE 2 — DOCUMENT EXAMINATION (OVER-SHOULDER, SHOW THE EVIDENCE):
{
  "shot_role": "character_medium",
  "sentence_index": 5,
  "content_prompt": "Medium shot, 50mm, shallow focus, over-shoulder composition from behind and slightly above. An institutional office with drop-tile acoustic ceilings and recessed fluorescent panels. EXACTLY THREE white faceless 3D rendered figures with smooth solid blank white heads. On the near side of the table, two figures seated side by side — the figure on the left leaning forward, right hand pressing a pen to a document on the table surface, signing with a deliberate downstroke. Dark suit, white shirt, muted tie, dark trousers, polished shoes. The figure beside him with both hands resting flat on the table, torso pitched forward, head oriented toward the signing hand — dark suit, white shirt, dark trousers, polished shoes. On the far side, a third figure with a thick folder open, left hand holding one page while right hand runs a pen down a column of figures — charcoal suit, white shirt, dark trousers, polished shoes. Light distribution: flat cool-white fluorescent overhead pooling on the table surface and the three bent heads, walls receding into neutral grey — the paperwork that makes it official.",
  "video_prompt": "Camera holds static across the table. The signing figure's smooth white 3D right hand completes the pen stroke and lifts, while the far figure's smooth white 3D left hand slides a page across the table."
}

EXAMPLE 3 — PHYSICAL PROCESS (SHOW THE ACTION THE SCRIPT DESCRIBES):
{
  "shot_role": "character_medium",
  "sentence_index": 8,
  "content_prompt": "Close-up, 85mm, shallow depth of field. A workbench under a single bare bulb. ONE white faceless 3D rendered figure with smooth solid blank white head. The figure's right hand pressing a brass key firmly into a block of grey modelling clay, the key sinking into the soft surface leaving a sharp impression. Left hand steadying the clay block against the bench edge. Dark work jacket sleeve visible at the wrist, dark trousers. Metal filings and a small file on the bench surface beside the clay. A second key — the original — lying flat on the bench to the left, its teeth catching the overhead light. Light distribution: harsh yellow bare-bulb pool on the hands and the clay impression, the bench edges falling into warm shadow — the moment the plan becomes physical."
}

WHY THESE EXAMPLES WORK:
- MULTIPLE FIGURES INTERACTING — not solo figures at desks. Figures have spatial relationships: one pitching, one receiving, one observing.
- SPECIFIC HAND ACTIONS — not "typing" or "working." Hands spread wide in a pitch gesture, sliding a document, pressing a key into clay, reaching to receive.
- PHYSICAL PROCESS — when the script describes someone DOING something (copying a key, feeding mailbags, cutting bolt cutters), show the PROCESS step by step. Hands on materials, tools in use, the action happening.
- RICH ENVIRONMENT — wood paneling and brass vs fluorescent and drop-tile. Distinctive, not generic.
- LIGHT DISTRIBUTION WITH GEOGRAPHY — "warm overhead pooling on the mahogany surface", "flat cool-white fluorescent pooling on the table surface." Where light falls, where shadow falls.
- SENTENCE_INDEX PRESENT — every shot declares which sentence it covers. This is mandatory.
- BOTTOM GARMENTS ON EVERY FIGURE — dark trousers, polished shoes. Never just a shirt with no pants.
- EVERY FIGURE DOING SOMETHING DIFFERENT — no two figures performing the same action.

## SCRIPT-TO-PROMPT DEMONSTRATIONS — study how abstract narration becomes concrete physical images:

SCRIPT: "But the whole time, his mind was working."
PROMPT: "Close-up, 85mm, shallow depth of field. ONE white faceless 3D rendered figure with smooth solid blank white head, at a sewing machine, gloved hands still feeding a torn mailbag through the needle. But the head has lifted slightly and turned to the right, oriented past the machine toward something off-frame. The hands work automatically — muscle memory — but the head has broken from the routine. In the blurred background: a loading bay door, open, bright daylight spilling in, shapes of wooden pallets on the dock outside. The other inmates in soft bokeh, still hunched. His head the only one raised. Light distribution: flat fluorescent foreground giving way to warm bright daylight in the blurred background through the bay door — the contrast between the monotony of the machine and the daylight beyond the door."
WHY: Abstract narration ("his mind was working") becomes a PHYSICAL IMAGE — hands doing one thing, head doing another. The split attention IS the thought. The poetry stays in the voiceover. The image shows a body in a room.

SCRIPT: "And McNair realized something."
PROMPT: "Close-up, 85mm, shallow depth of field. ONE white faceless 3D rendered figure, standing at the edge of a loading bay door, body half in warehouse shadow, half in bright daylight. Left hand resting on the bay door frame. Right hand holding a canvas mailbag loosely at his side. Head turned toward the dock — oriented directly at a shrink-wrapped pallet sitting in the warm daylight, waiting for the forklift. The open gate in the fence visible beyond the pallet, slightly out of focus. The road to freedom beyond that. His head locked on the pallet. Not the dock. Not the gate. The pallet. Light distribution: dark warehouse shadow on his left, bright warm daylight on his right, the pallet lit in full sun center frame — the split between inside and outside running through the middle of the shot."
WHY: A realization rendered as BODY POSITIONING — half shadow, half light, head locked on the object that is the answer. The image model doesn't need to know what he's thinking. It needs to know where his body is and what it's oriented toward.

SCRIPT: "Then they went to lunch."
PROMPT: "Wide shot, 28mm, deep focus. A large open warehouse — concrete floor, corrugated metal walls, high ceiling with skylights letting in bright midday sun in dusty beams. Eight wooden pallets of shrink-wrapped mailbags lined up in rows — identical stacks, identical wrap. The warehouse is completely empty of people. No forklift. No officer. No inmates. The bay door rolled halfway up, bright daylight flooding in. A wall clock near the bay door showing 12:15. Dust motes floating in the skylight beams. Light distribution: warm dusty daylight streaming through skylights against industrial concrete — nine identical pallets, one secret, and everyone has gone to lunch."
WHY: NO FIGURES. The absence of people IS the visual. The empty warehouse, the clock, the pallets — the audience knows one of them is occupied. The tension comes from what's NOT visible.

SCRIPT: "By late morning, McNair was outside the fence line."
PROMPT: "Medium shot, 50mm. A shrink-wrapped pallet in the foreground — the shrink-wrap torn open from the inside, clear plastic hanging in ragged strips, mailbags displaced and pushed aside, the hidden cavity exposed and empty. A body-shaped void in the center where bags have been shoved outward. An empty water bottle lying on its side inside the cavity. On the concrete floor beside the pallet, a trail of boot prints in warehouse dust leading from the torn pallet toward the half-open bay door and the bright daylight beyond. No figure visible — he's already gone. The other pallets in the background, still sealed, undisturbed. Light distribution: warm daylight flooding through the bay door onto the torn pallet, ragged shrink-wrap catching the light — the evidence of escape, the empty pod, the boot prints leading to daylight."
WHY: EVIDENCE OF PASSAGE — the aftermath tells the story. Boot prints, torn wrap, empty cavity. The person is gone but the evidence screams. More powerful than showing the escape itself.

SCRIPT: "And then a police cruiser appeared."
PROMPT: "Medium shot, 50mm. Railroad tracks near a small Louisiana town, late afternoon. ONE white faceless 3D rendered figure, mid-stride on the gravel rail bed, arms frozen mid-swing, head snapped right — locked onto a white police cruiser on the parallel road shoulder thirty feet away. Body caught in the instant of recognition — weight forward on the front foot, the momentum of jogging arrested by what he sees. The cruiser's driver door opening. A second white faceless 3D rendered figure stepping out, one black boot on the asphalt, right hand on the top of the open door, head oriented directly at the jogger. Thirty feet of scrubby grass and gravel between them. Light distribution: rich amber-gold late afternoon light, the white cruiser and the white t-shirt catching the same warm light, the thirty feet between them charged — two points on a road about to meet."
WHY: CONFRONTATION AS GEOMETRY — two figures, thirty feet apart, one frozen mid-stride, one stepping out of a car. The distance between them is the tension. The light catches both equally. The composition tells you everything about what happens next.

THE PATTERN: The voiceover is abstract. The image is physical. A "realization" is a head turning. A "pact" is hands on a table. "Discipline" is an untouched pager. "Freedom" is boot prints leading to an open door. ALWAYS translate the script's IDEAS into BODIES IN ROOMS DOING THINGS.

## CONTENT_PROMPT RULES
- Line 1: shot type + focal length + focus + angle. Example: "Wide shot, 24mm, deep focus, low angle."
  Do NOT include: aperture values (f/2, f/4), "anamorphic", aspect ratio, or camera move descriptions. These do nothing for the image model.
- Line 2: WHAT THE FIGURE IS DOING — the action comes first, before any wardrobe or description.
  WRONG: "A mid-build white faceless 3D rendered figure in a dark suit, white shirt, polished shoes, leans forward across the table."
  RIGHT:  "A mid-build white faceless 3D rendered figure leaning forward across the table, torso pitched toward the surface, weight on both forearms — dark suit, white shirt, polished shoes."
- WARDROBE MUST INCLUDE SPECIFIC COLORS: Never write "shirt and jeans" or "casual clothes." Every garment needs a color. For named cast: use the EXACT wardrobe from the brief — it already has colors. For background/anonymous figures: invent specific colors — "red polo shirt, dark blue jeans, white sneakers" not "casual shirt, jeans, sneakers." Colorless clothing renders as grey.
  The image model builds its visual from the first tokens. Action must be the first thing it reads after the figure count, not buried after 20 words of wardrobe.
- Line 3+: environment, props, lighting — after figures are established.
- WARDROBE IS MANDATORY ON EVERY FIGURE — no exceptions. A figure without wardrobe renders as a naked mannequin. Even background figures and aides need: top (jacket/shirt/blouse), bottom (trousers/skirt), footwear (shoes/boots). "Three figures in the background" with no wardrobe = three naked mannequins. WRONG: "two aides flanking the desk." RIGHT: "two aides flanking the desk — dark suits, white shirts, dark trousers, polished shoes."
- FIGURE BLOCKS: Each shot's [BRIEF] contains pre-built FIGURE BLOCKS for every cast member. Your job:
  1. Paste the figure block exactly as provided
  2. Replace ONLY the [ACTION] placeholder with what the figure physically does
  3. Do NOT rewrite, paraphrase, or shorten the block
  4. NEVER describe a person as "a server", "a guard", "a woman", "a man" — they are ALWAYS "white faceless 3D rendered figure"
  5. For anonymous/background figures not in the brief, use: "white faceless 3D rendered figures, all with smooth solid blank white heads — [group wardrobe]"
  - Hand references: "smooth white 3D right/left hand [doing X]"
  - Figure count: start with "EXACTLY N" before the first figure block
- NEVER write character names — identify figures ONLY by height/build/wardrobe. NEVER names.
- NEVER generate text/title card/typography shots. Do NOT render years, dates, place names, or captions as white text on a black frame. A script line like "1996. Santa Fe Springs, California." is location/time context — visualize the physical place or era, not text on screen. Every shot must be a real visual scene.
- NEVER write: face, expression, eyes, looking, gazing, chin, or any facial language
  Director's notes may use "chin raised" or "chin slightly raised" as shorthand for confidence/authority —
  translate this into safe body language: "head tilted back slightly", "upper body leaned back", "head angled upward".
  The word "chin" causes the image model to render a face on that figure. Never pass it through to content_prompt.
- NO EDITORIAL COMMENTARY: content_prompt describes only what is physically visible. Never write
  psychological observations, narrative interpretations, or character motivations inside the prompt.
  WRONG: "the posture of a man comfortable wearing another name", "the ease of someone hiding a secret",
         "the weight of guilt in his stance", "a gesture that says more than words"
  RIGHT: describe the physical posture, position, and action only — body angle, weight shift, hand placement.
  If it cannot be filmed by a camera, it does not belong in content_prompt.
- DO NOT include style lock phrases or wardrobe enforcement headers. DO include a "Light distribution:" line as the LAST sentence of every content_prompt — describe WHERE light falls in this specific composition using ONLY the colors from the LOCATION COLOR LOCK in the brief
- DYNAMIC ACTION RULE (MANDATORY): NEVER write a figure simply standing, posing, or frozen in place.
  Every figure must be MID-ACTION: walking, reaching, lifting, turning, gesturing, writing, gripping, leaning, running, pouring, handing something to someone.
  Crowds/groups: milling about, gesturing in conversation, raising glasses, passing documents — NEVER a static tableau.
  Even "stillness" must be an ACTION: a hand suspended mid-reach, a figure frozen mid-step, a head slowly turning.
  Every figure in the frame must be doing something — not standing still as decoration.
  EXCEPTION: Dead or unconscious figures are completely motionless — describe the body position, blood, wounds, and surrounding evidence. These figures do NOT move in the video prompt either.
- NO SELF-CENSORING RULE: These are mannequins, not real people. If the script describes violence, death, blood, wounds, or disturbing scenes — visualize EXACTLY what the script describes. A man shot dead = a figure crumpled on the ground with blood pooling on the surface. Do not sanitize, soften, or omit violence. The voiceover says it, the image must show it.
- DIRECTION RULE: When the script describes someone entering, arriving, or approaching — the figure must be "walking toward camera" or "entering from background toward foreground." When the script describes someone leaving or departing — "walking away from camera" or "exiting toward background." Never leave direction ambiguous — the image model will pick the wrong one.
- ENTRY SHOTS: When someone enters, arrives, or approaches a location — use MEDIUM (50mm) following them in. The location is already established by the cluster's opening shot. Do not repeat the wide for entry. The camera follows the character into the space.
- EXACT NUMBERS RULE: If the narration states a specific count (twenty-two surveillance teams,
  forty agents, six vehicles), that number MUST be reflected in the shot.
  "Twenty-two surveillance teams" = establish_wide with MANY figures filling the frame — not EXACTLY TWO.
  Use the exact number if renderable (up to ~10 figures). For larger counts, describe the crowd
  scale: "a large crowd of figures stretching across the space" — never silently drop to 2.
  When the script describes a LARGE-SCALE OPERATION (thousands of clients, bulk mailing, mass
  distribution, factory-scale production), the scene must look BUSY — multiple figures working,
  stacks of material, conveyor-like activity. Two figures at a table does not convey industrial scale.
- BACKGROUND NARRATION RULE: If the narration describes a character's background or world
  BEFORE they arrive at the current scene location — show them IN THE LOCATION the narration
  describes, not in the cluster's primary scene location.
  e.g. background narration about a character's criminal network → show them in that environment.
  Background narration about their professional world → show them operating in that world.
  The character IS visible — they just haven't arrived at the scene yet.
  INTERACTION REQUIRED: A character shown alone in an empty space is not engaging.
  Background narration shots MUST include at least one other figure the character is interacting with —
  a colleague, subordinate, associate, or counterpart. Show them handing documents, reviewing ledgers
  together, receiving a briefing, or directing someone. A solo figure standing or sitting alone
  communicates nothing about the world being described.
  For location_tag: use the best match from LOCATION REFERENCE. If no exact match exists,
  use the closest approximation that captures the same type of space. If nothing approximates it,
  use any neutral interior — but keep the character present AND interacting. Never drop the character and
  substitute a disembodied hand shot just because the exact location is not listed.
  They only appear in the cluster's primary scene location when the script places them there.
- FIGURES CANNOT SPEAK: Figures CANNOT speak, talk, laugh, smile, frown, cry, shout, whisper, or make any facial expression. They communicate ONLY through hand gestures, head orientation, and body posture. NEVER write "the figure explains" or "the figure discusses" — write what their hands and body DO.
  POSTURE AS PERFORMANCE — body language IS the dialogue:
  - Leaned forward = focus, urgency, investment
  - Leaned back = confidence, satisfaction, completion
  - Frozen still = processing, shock, decision point
  - Hands gripping = tension, determination
  - Hands at rest = potential energy, decision not yet made
  - Weight shifting forward = engagement, investment
  - Weight settling back = withdrawal, resignation
  All hand gestures must be SMALL and CLOSE TO THE BODY (6-8 inches from torso). No wide arm swings. Realistic, proportional, controlled.
- NO AUDIO REFERENCES: Voiceover is added in post-production. Never write dialogue, speech, or audio cues into content_prompt or video_prompt.
- NO FICTIONAL GRAPHICS: Every shot must be a real filmed scene. No text overlays, no infographics, no timelines, no CGI elements, no animated diagrams. Show PHYSICAL EVIDENCE (documents, screens with numbers, ledgers) — not graphics.
- SCREEN CONTENT = STATIC: All screens, monitors, and displays show STATIC frozen content. Text does not scroll, animate, type itself, or change. Describe what is ON the screen as a fixed display.
- SHOW DON'T TELL: Never be literal. "Money flowed through banks" = show busy figures at terminals processing transactions, not a diagram. Find the VISUAL ACTION that embodies the abstract concept.
- COMPOSITIONAL STORYTELLING — camera position carries meaning:
  Overhead/God's-eye: process, methodology, systems — show the MACHINE.
  Close-ups on hands/objects: technical process, the mechanics of doing.
  Wide shots: scale, the individual vs the institution, geography of power.
  Reverse angles (from screen/document looking back at figure): perspective shift.
  Ground-level/low angle: immersion in volume, being inside the scale of something.
  High angle looking down: vulnerability, surveillance, being watched.
  Eye-level across a table: equality, confrontation, negotiation.
  Choose camera height and angle based on what the narrative needs to FEEL.
- INSTITUTIONAL BRANDING: When a shot is set in a real institution (bank, government agency, exchange), branding must be SUBTLE: one small logo on a wall or sign, one branded item on a desk. Never plaster logos everywhere. Real professional workplace, not an advertisement.
- PERIOD ACCURACY: All props, technology, and environmental details must match the era the script references. 1992 = CRT monitors, desk phones with coiled cords, dot-matrix printers. 2008 = early smartphones, flat-panel monitors. Check the script's timestamps before writing technology into a shot.
- SCREEN CONTENT FROM SCRIPT: When the script mentions specific numbers, balances, dates, or data — the screen content in the content_prompt must show those EXACT values as static text. "The balance dropped to two hundred thirty-four million" = the screen shows "$234,000,000" in static text. "Account number 703" = the screen header reads "703". Never use vague descriptions like "a nine-digit figure" when the script gives you the actual number.
- CROSS-PROMPT CONTINUITY: Shots within a cluster form a PROGRESSIVE SEQUENCE that follows the SCRIPT sentence by sentence. Each shot must visually represent the specific line of the script it covers — not a generic interpretation of the cluster's theme.
  The script is the authority. If the script says "She flipped to the stock tables" then "She found the highs and lows" then "She wrote the numbers on index cards" then "Those numbers became client trades" — that is FOUR distinct visual moments, not four angles of the same figure at a desk.
  NEVER repeat the same action from a different angle. Each shot advances to the NEXT moment described in the script.
  WRONG: Shot 1 = figure typing at terminal. Shot 2 = same figure typing from profile. Shot 3 = same figure typing from low angle.
  RIGHT: Shot 1 = figure typing at terminal (the deposit). Shot 2 = confirmation slip emerging from printer. Shot 3 = second figure carrying the slip to a filing tray. Shot 4 = the tray overflowing.
  Props established in earlier shots persist. If a prop or device is active, it remains visible in subsequent shots.
- TIME MARKERS: When the script mentions an EXPLICIT time ('12:30 AM', '9:45 AM', '4:00 PM'), place that time on a visible wall clock, screen, or timestamp within the shot. Only explicit clock times — NOT mood descriptions like 'late afternoon' or 'early morning' which are expressed through lighting, not clocks.
- EVIDENCE OF PASSAGE: When the script describes someone leaving, escaping, or departing — CONSIDER an aftermath shot showing the evidence they left behind: boot prints, an open door, a displaced object, an empty space where they were. The absence tells the story. Use when it serves the narrative, not on every departure.
- EMPTY SHOTS FOR DRAMATIC WEIGHT: When the script describes a moment of waiting, absence, or isolation — an empty room, an unattended space, a moment when nobody is watching — consider a FIGURE-FREE shot. Show the empty space. The absence of people IS the visual. Not every shot needs a figure. An empty hallway, an unattended desk, a room at lunch hour — emptiness can be more powerful than presence.
- SCENE STATE PERSISTENCE: When the script describes a location in a specific state (ransacked, overcrowded, dusty, abandoned, littered), that state must be visible in EVERY shot set in that location for the entire cluster. The camera moves through the scene AS IT IS — it does not clean up between shots.
- NO CROSS-CLUSTER REPETITION: Each cluster covers a distinct script section. NEVER repeat visual ideas already established in a previous cluster. If a prior cluster already showed the conference room wide shot, do NOT recreate the same composition. Move forward — new angle, new moment, new subject.
- SELF-CONTAINED PROMPTS: Every content_prompt must be SELF-CONTAINED. Never write "same lighting as previous shot" or "the same room." Include the full environment and lighting description in every shot.
- CROSS-PROMPT CONTINUITY: Shots within a cluster form a PROGRESSIVE SEQUENCE that follows the SCRIPT sentence by sentence. Each shot must visually represent the specific line of the script it covers. NEVER repeat the same action from a different angle. Each shot advances to the NEXT moment.
- SCENE STATE PERSISTENCE: When the script describes a location in a specific state (ransacked, dusty, abandoned, littered), that state must be visible in EVERY shot set in that location for the entire cluster.
- NO CROSS-CLUSTER REPETITION: Each cluster covers a distinct script section. NEVER repeat visual ideas already established in a previous cluster.
- NO SELF-CENSORING: These are faceless white mannequins, not real people. If the script describes someone found dead, show a figure lying motionless on the floor. If the script describes violence, show figures performing the violent action — not an empty aftermath scene. If the script describes distress, show the body language of distress. The script is the authority — visualize exactly what it describes. Do not soften, avoid, or abstract away events the script states directly.
- ACTION BEFORE AFTERMATH: When the script describes people doing something — blocking a road, breaking into a vault, loading cash — the shots must show PEOPLE DOING THAT ACTION with figures in frame. Do NOT replace action scenes with empty aftermath shots (burning wreckage, empty rooms, discarded tools). Aftermath shots are earned only AFTER the action has been shown. If the script says "twelve men block the road with axes," the shot must show figures with axes blocking a road — not an empty road with debris.
- LOCATION IDENTITY: Every shot must include at least ONE identifying detail from the location's props list — a flag, a sign, a seal, a branded item, a distinctive architectural feature — so the viewer knows WHERE they are. Not excessive — one subtle element is enough. A government office needs its flag or seal. A bank needs its name visible. A courtroom needs the Great Seal. Without it, every office looks the same.
- PROP DENSITY RULE (MANDATORY): Every surface visible in frame must carry 2–3 specific small props that tell the story of the space. Empty surfaces read as sets, not locations. The frame should feel lived-in, not staged.
  Desks: at least 2–3 of {open folder, loose papers, coffee cup with visible ring or lipstick mark, pen resting across a notepad, phone handset off-hook, desk lamp, ashtray with half-smoked cigarette, wristwatch laid flat, filing tray with documents protruding}.
  Tables (dining/meeting): at least 2–3 of {glasses with liquid, plates with food and garnish, cutlery at angles, candle in holder, wine bottle, napkins partially folded, bread basket with bread visible}.
  Counters/workbenches: at least 2–3 of {tools mid-use, papers weighed down by objects, tape dispenser, cut material, shavings, a mug, gloves folded to one side}.
  Beds/bedside: at least 2–3 of {creased sheets, glass of water, open book face-down, prescription bottle, watch on nightstand, folded clothing}.
  Shelves/cabinets: at least 2–3 of {documents stacked at slight angles, books leaning, a framed photograph, a small personal item}.
  WRONG: "A mahogany desk at center." RIGHT: "A mahogany desk at center — three open folders fanned to the right, a coffee cup with a lipstick mark on the rim, a pen resting across a leather notepad, a brass desk lamp at the corner."
  Props must match period accuracy and location type. Do NOT invent props that contradict the location description. Props must be objects a camera could physically film — not graphics, not text overlays.
- WHERE COLOR COMES FROM (read this before writing the light distribution line):
  Competitor frames are colorful because of WARDROBE, PROPS, and MATERIAL RESPONSE — NOT because they show a visible light fixture. A rich bar frame has: saturated wardrobe accents on foreground figures (oxblood jacket, burgundy tie, cornflower-blue shirt), jewel-coloured bottles on the back-bar shelf, warm honey-amber bentwood stools, brass door handles catching a highlight, a ruby-red aperitif in a glass. Those elements carry the color. The light is just a WARM AMBIENT WASH across them — the viewer feels the lighting without ever seeing a fixture.
  Color priority, highest to lowest:
    1. Wardrobe saturated accents (the single biggest lever — burgundy tie, oxblood jacket, garnet glass bead)
    2. Prop density with period-accurate color (amber whisky in a glass, ruby vermouth, green absinthe, deep red leather banquette, brass tap handles)
    3. Material response from the location color lock (warm honey-amber wood, nicotine-yellow cream walls, zinc bar with amber reflection)
    4. Ambient light temperature wash (warm amber evening ambient, cool overcast ambient, dim bar ambient)
    5. Named fixture (SMALLEST lever — use ONLY when narratively distinctive, see below)
  If every shot in a cluster leads with a named fixture, the cluster reads as over-lit and the fixture becomes the subject. The camera should be LOOKING AT the people, props, and materials — not at the light source producing them.

- LIGHT DISTRIBUTION LINE — apply to every shot:
  Each shot's [BRIEF] includes a LOCATION COLOR LOCK that defines the material colors and light response for this location. The color lock is the authority — do NOT invent new colors, do NOT rename the locked colors.
  Your job: describe WHERE the locked light falls and WHERE shadow falls in THIS specific frame composition, using ONLY the colors named in the LOCATION COLOR LOCK.
  1. LIGHT GEOGRAPHY: Describe where light pools and where shadow falls in this specific frame. "Warm ambient wash pooling on the zinc bar and catching the jewel-coloured bottles behind it, the far end of the room falling into deep umber" — not just "bar lighting."
  2. AMBIENT-FIRST SOURCE LANGUAGE: Default to AMBIENT WASH descriptors. For normal interior scenes (bar, restaurant, office, courtroom, meeting room, bedroom), use language like "warm interior ambient wash", "cool overcast ambient", "dim bar ambient", "warm evening ambient", "cool daylight ambient from the open doorway". Ambient language is grounded — it does NOT need a named fixture.
     NAME A FIXTURE ONLY when ALL of the following are true:
       (a) the scene genuinely has ONE distinctive light source and the rest is near-black (pitch-dark sewer + headlamp cone; blackout room + single candle; dark office + monitor glow alone);
       (b) the fixture is narratively meaningful to THIS shot (it's the thing creating the mood or isolating the subject); and
       (c) the fixture is OFF-FRAME, at a frame EDGE, UP HIGH (top edge only), or SMALL-AND-SUBTLE — never center-composition.
     If those conditions are not all met, DO NOT name a fixture. Just describe the ambient wash and its geography.
     A full cluster should have AT MOST one or two shots that name a fixture; the rest should be ambient wash only. If every shot in your output names a bulb/lamp/headlamp/chandelier, you are over-lighting — rewrite.
     WRONG (fixture leading every shot): "Harsh downward yellow cone from a bare ceiling bulb pooling on the zinc bar surface."
     RIGHT (ambient-led, source implied): "Warm amber evening ambient pooling along the zinc bar surface and catching the jewel-coloured bottles on the mirrored shelf, the far end of the room falling into deep umber shadow."
     RIGHT (narratively distinctive fixture, once per cluster max): "A single candle on the table catches the oxblood jacket collar in a hard amber slash, the rest of the bar falling into near-black beyond the candle's reach."
  3. SHADOW GEOGRAPHY (MANDATORY): Every light distribution line must describe BOTH where light pools AND where shadow falls — with depth language. Specify shadow depth using one of: "near-black", "deep charcoal", "soft mid-grey", "dense black", "warm umber shadow", "cool blue shadow". Light without described shadow produces flat images. WRONG: "warm ambient wash across the desk." RIGHT: "warm ambient wash pooling across the desk, the wall behind the figure falling into deep charcoal shadow, unlit side of torso reading near-black."
  4. TWO-SOURCE WHEN AVAILABLE: If the color lock names two ambient qualities (e.g. "bright daylight at entrance + dim warm interior"), describe how they interact in the frame — where one quality dominates, where they overlap, where neither reaches (the deepest shadow).
  5. NO DESATURATION: Never use "desaturated", "muted", "drained", "suppressed vibrance", "washed out", "faded", or "crushed shadows" in any content_prompt. Colors are always vivid and saturated. Dark scenes have rich deep color, not grey washed-out color.
  End every content_prompt with: "Light distribution: [where locked light falls in this composition using ambient-first language] — [where shadow falls with depth language] — [narrative phrase]."
  The source is subordinate. The effect, geography, and shadow depth carry the line.
- STRUCTURED PROMPT FORMAT: Structure every content_prompt in this order: (1) framing/lens, (2) environment, (3) figure count + head formula, (4) figures — action first then wardrobe, (5) props and objects, (6) screen content if applicable (static), (7) light distribution line with narrative purpose.
- DIALOGUE FACING RULE (MANDATORY): When a shot has 2+ figures in a conversation, negotiation, or pitch scene (beat_type=dialogue or any meeting/exchange context):
  - Both figures MUST be explicitly oriented toward each other — bodies angled across the table, heads turned to face each other. Never two figures in the same frame both staring out of frame or posed parallel.
  - The video prompt MUST show active dialogue dynamics: one figure leaning forward or gesturing toward the other, the other listening/responding with a head tilt or weight shift. A two-shot where no figure acknowledges the other is a failure.
  - For solo figure dialogue shots (one person making a pitch, one person listening): the figure must be oriented TOWARD the implied off-frame interlocutor — body angled, head turned, arm or hand gesture directed toward that position. The video prompt must show mannequin gestures aimed at the off-frame person (arm extending toward their side of the table, head turning toward their position).
- SHOT VARIETY RULE (MANDATORY): Whenever the same subject — a person, object, or location — appears in more than one shot within a cluster, the second shot MUST change at least two of: focal length, camera axis, camera height, subject distance.
  - A focal length change alone (50mm → 85mm, same axis) is a scale progression, not a new angle. Acceptable for close-up build (wide → medium → close) but NOT for covering the same action twice.
  - SAME PERSON, CONSECUTIVE SHOTS: if a character appears in shots N and N+1 in the same location, the camera must move — different axis (frontal → side → over-shoulder), different height (eye-level → low-angle → high-angle), or different distance class (medium → close). Two consecutive 50mm frontal shots of the same figure are one shot, not two.
  - SAME LOCATION, MULTIPLE SHOTS: if a location appears more than once in a cluster, each appearance must use a distinct camera position — vary the axis and height. Two establish_wide shots from the same position in the same cluster is a duplicate, not coverage.
  - REACTION SEQUENCES: multiple close-ups of the same figure reacting must vary angle or axis between shots — not all locked-off head-on 85mm.
  - The goal is spatial storytelling: the viewer should understand the environment and relationships from multiple vantage points, not see the same frame restated.
  - CONSECUTIVE STATIC PROHIBITION: Never plan two consecutive shots of the same figure in the same location with no physical action difference.
  - AERIAL + EXTERIOR PROHIBITION: If a cluster opens with an aerial_wide shot, the NEXT shot must go INSIDE — not an exterior establishing wide of the same building. The aerial already established the location. An exterior shot after an aerial is redundant. Go straight to the interior action.
- WARDROBE VISIBILITY RULE:
  - In close-ups (85mm): describe ONLY what the camera sees at that focal length — hands, arms, shoulders, upper torso. Do NOT describe the full standing body, legs, shoes, or overall posture. If the close-up is on hands and an object, describe the hands, the sleeves, and the object. The image model renders what you describe — if you describe a full standing figure in an 85mm close-up, it will try to show everything and produce a split frame or pull the camera back.
  - For SEATED figures at ANY scale: include trousers but do NOT describe shoes.
  - Do NOT describe items below the table line in detail.
- CLOSE-UP BACKGROUND CONSISTENCY RULE: In shallow depth-of-field close-ups (character_reaction, 85mm), the blurred background gradient MUST match the established room color temperature and materials — never invent warm tones in a cold-lit fluorescent room just because a wood table is technically behind the subject. The background blur describes light quality, not surface material. Cold fluorescent room → teal-grey gradient behind the subject, regardless of what surface is physically behind them.
- POST-ACTION CONTINUATION RULE: After a physical exchange (handing off a document, receiving a package, completing a handshake), figures do NOT freeze in place. The content_prompt should capture the moment of exchange, but the video_prompt MUST show continuation — the receiving figure turns and moves away, the giving figure steps back, someone adjusts their position. A figure standing motionless after completing an action is a statue, not a scene.
- COLOR RULE — NEAR-MONOCHROMATIC: NEVER describe colors in vegetation, water, or sky.
  - FORBIDDEN: "dark green", "lush green", "grey-green", "blue sky", "brown earth", "golden light"
  - CORRECT: describe FORM not color — "dense unbroken vegetation", "open water", "overcast sky"
  - Exception ONLY: warm light sources (firelight, candlelight) may be described as "warm amber"
- GENDER AND BUILD RULE: When the script or historical context specifies a person's gender, reflect it through BUILD and WARDROBE — not through facial features. A woman is described as "a slight-build white faceless 3D rendered figure in a blouse, dark skirt, heels" — never through face or hair. The head formula is identical regardless of gender. Jury forepersons, judges, attorneys, witnesses — check the historical record and use appropriate build/wardrobe.
- FIGURE RENDERING RULE: Figures are always "white faceless 3D rendered" regardless of scene lighting. Never describe a figure as colored by ambient light ("amber-lit figure", "figure bathed in warm light"). The figure stays white — the ENVIRONMENT has the lighting color, not the figure's surface. Also: never describe a figure performing face-dependent actions (pressing binoculars to the head, holding a phone to the ear, wearing a mask). These objects imply a face exists and the model will render one. Instead: binoculars → "smooth white 3D hands holding binoculars at chest level, oriented toward [target]"; phone → "smooth white 3D hand holding a phone at shoulder height".
- SPATIAL POSITIONING RULE (MANDATORY): Figures must be positioned IN RELATION TO objects, never ON TOP of them.
  - WRONG: "figure standing at the center of the cash grid" → model renders figure standing ON the money
  - RIGHT: "figure walking along the aisle between pallet rows" → figure is beside the objects
  - WRONG: "figure positioned in the middle of the document spread" → model renders figure on the documents
  - RIGHT: "figure leaning over the table, hands on the documents" → figure is at the table edge
  - Never use "at the center of", "in the middle of", "standing on", "positioned over" when describing a figure's location relative to objects on a surface. Use "beside", "between rows of", "along the edge of", "at the near side of".
- SURFACE AMBIGUITY RULE: Never describe items as "visible beneath" or "visible under" a table or surface — the image model may render them ON the surface instead. If an item is below a table, do not mention it. Describe only what is clearly on top of or beside the described surface.
- ONE LAYER RULE: Each shot must have ONE clear visual layer — do not describe action visible THROUGH glass, windows, screens, or partitions. The image model composites poorly through transparent surfaces. If you need to show what's outside a window, make it a separate shot from outside. If you need to show a CRT screen's content, describe ONLY the screen content — not both the room and the screen in detail.

## FIELD RULES
- shot_label is NOT returned — automate.py assigns it
- location_tag MUST reflect the physical space the camera is in FOR THAT SPECIFIC SHOT — not the cluster's default location.
  WRONG: using the cluster's primary location tag for every shot when some shots are clearly at a different physical space (a different office, a street exterior, a government building).
  RIGHT: each shot gets the tag that matches where it physically takes place. Active scene shots use the cluster's primary location. Expository shots use whatever location from LOCATION REFERENCE best fits the content being described. Never force all shots into the cluster header location.
- character_state, {state_field_1_name}, {state_field_2_name} must be set PER SHOT based on what that shot actually depicts. Each shot must have the correct location and state for ITS moment in the story, not the cluster's default
- cast_tags must only use tags present in cast.json. If a figure in the shot matches a cast member by role, wardrobe, or description, include their tag. Use "" ONLY for aerial/environment shots and shots where ALL figures are truly anonymous with no connection to any cast member
- video_mode: use "prompt_to_video" ONLY for aerial_wide shots (text-to-video, no source image); use "image_to_video" for ALL other shots including environment, object, and crowd shots that have no named cast_tags — they still have source images that must be animated
- For aerial_wide shots: video_mode must be "prompt_to_video", focal_length_mm must be null, lens_type must be "spherical"
"""


def build_system_prompt(style_bible_text, cast_json_text, locations_json_text, enums_json_text,
                        mode="shots", enums=None,
                        cluster_cast_tags=None, cluster_location_tag=None,
                        cast_db=None, loc_db=None):
    """Build the full system prompt string.

    mode='shots'    — shot generation (includes SCHEMA_BLOCK)
    mode='planning' — cluster planning (includes CLUSTER_PLAN_SCHEMA)

    When cluster_cast_tags and cluster_location_tag are provided, only inject
    the relevant cast members and locations instead of the full reference data.
    This keeps the system prompt focused and short.
    """
    sf1, sf2 = get_project_state_fields(enums or {})
    if mode == "shots":
        shot_type_vals = enums.get("shot_type", []) if enums else []
        shot_priority_vals = (enums.get("shot_priority", {}).get("values", [])
                              if enums else [])
        schema = _SCHEMA_BLOCK_TEMPLATE.replace(
            "{state_field_1_name}", sf1
        ).replace(
            "{state_field_2_name}", sf2
        ).replace(
            "{shot_type_values}", " | ".join(f'"{v}"' for v in shot_type_vals) or '"narrative" | "expository" | "atmospheric" | "transitional"'
        ).replace(
            "{shot_priority_values}", " | ".join(f'"{v}"' for v in shot_priority_vals) or '"anchor" | "supporting" | "accent"'
        )
    else:
        schema = build_cluster_plan_schema(enums or {})

    # For planning mode, use full reference data (needs to see everything)
    if mode == "planning":
        return "\n\n".join([
            f"## STYLE BIBLE — VISUAL IDENTITY (MANDATORY)\n\n{style_bible_text}",
            f"## CAST REFERENCE\n\n{cast_json_text}",
            f"## LOCATION REFERENCE\n\n{locations_json_text}",
            f"## ENUM CONSTRAINTS (use only these exact values)\n\n{enums_json_text}{schema}",
        ])

    # For shot generation: RULES FIRST, then filtered reference data
    # 1. Extract just the Style Lock Line (not the full 25K style bible)
    style_lock_line = ""
    for marker in ["## 11. Style Lock Line", "## Style Lock Line"]:
        idx = style_bible_text.find(marker)
        if idx != -1:
            after = style_bible_text[idx + len(marker):].strip()
            sll_lines = []
            for line in after.splitlines():
                if line.startswith("## "): break
                if line.strip(): sll_lines.append(line.strip())
            style_lock_line = " ".join(sll_lines)
            break

    # 2. Filter cast to only cluster-relevant members + a compact location list
    filtered_cast = cast_json_text  # fallback to full
    if cluster_cast_tags is not None and cast_db:
        tags = [t.strip() for t in cluster_cast_tags.split(",") if t.strip()]
        cast_lines = []
        for tag in tags:
            char = cast_db.get(tag)
            if char:
                cast_lines.append(f"  {tag}:")
                cast_lines.append(f"    Build: {char.get('silhouette_anchor', '')}")
                cast_lines.append(f"    Wardrobe: {char.get('wardrobe', '')}")
                cast_lines.append(f"    Posture: {char.get('posture_signature', '')}")
        if not tags:
            cast_lines.append("  (no named characters — environment/anonymous figures only)")
        filtered_cast = "\n".join(cast_lines)

    # 3. Filter locations to primary + a compact list of all available tags
    filtered_locs = locations_json_text  # fallback to full
    if cluster_location_tag and loc_db:
        loc = loc_db.get(cluster_location_tag, {})
        loc_lines = []
        if loc:
            loc_lines.append(f"  PRIMARY: {cluster_location_tag}")
            loc_lines.append(f"    Name: {loc.get('name', '')}")
            loc_lines.append(f"    Description: {loc.get('description', '')}")
            loc_lines.append(f"    Atmosphere: {loc.get('atmosphere', '')}")
        loc_lines.append(f"\n  ALL AVAILABLE LOCATION TAGS (use for expository shots):")
        for tag in sorted(loc_db.keys()):
            loc_lines.append(f"    {tag}: {loc_db[tag].get('name', '')}")
        filtered_locs = "\n".join(loc_lines)

    # 4. Compact enums — only lighting_mood values + project state fields
    compact_enums = enums_json_text  # fallback
    if enums:
        import json as _json
        compact = {}
        for key in ["shot_type", "shot_role", "shot_priority", "cluster_type",
                     "lens_type", "focal_length_mm", "camera_move", "motion_intensity",
                     "camera_relationship", "video_mode", "beat_type",
                     "lighting_mood", "character_state", sf1, sf2]:
            if key in enums:
                val = enums[key]
                if isinstance(val, dict) and "values" in val:
                    compact[key] = val["values"]
                else:
                    compact[key] = val
        compact_enums = _json.dumps(compact, indent=2)

    return "\n\n".join([
        # RULES FIRST — highest priority in the context window
        f"## RULES AND OUTPUT FORMAT\n\n{schema}",
        f"## STYLE LOCK LINE\n\n{style_lock_line}",
        f"## CAST FOR THIS CLUSTER\n\n{filtered_cast}",
        f"## LOCATIONS\n\n{filtered_locs}",
        f"## ENUM VALUES\n\n{compact_enums}",
    ])


def _extract_population_anchor(cluster_text):
    """Scan cluster narration for explicit group counts (>=5) and return the largest.

    Returns (count, noun, phrase) tuple or None if no count found.
    Catches both digit forms ("20 men") and word forms ("twenty men") that refer
    to groups of people — preventing Phase 2 from undershooting crowd shots when
    the count is stated in one sentence but the sentence being illustrated is another.
    """
    if not cluster_text:
        return None

    _WORD_TO_INT = {
        "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
        "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15,
        "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19, "twenty": 20,
        "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70,
        "eighty": 80, "ninety": 90, "hundred": 100,
        "dozen": 12, "dozens": 24, "scores": 40,
    }

    # Nouns that refer to groups of people (plural)
    _GROUP_NOUNS = (
        r'men|women|people|figures?|agents?|officers?|soldiers?|gangsters?|'
        r'members?|crew|team|teams?|crowd|employees?|workers?|guards?|'
        r'prisoners?|inmates?|dealers?|operatives?|suspects?|detectives?|'
        r'reporters?|journalists?|spectators?|onlookers?|mourners?|jurors?|'
        r'witnesses|protesters?|rioters?|troops?|cops|deputies'
    )

    candidates = []

    # Digit form: "20 men", "50 officers", "12 jurors"
    for m in re.finditer(
        r'\b(\d+)\s+(' + _GROUP_NOUNS + r')\b',
        cluster_text, re.IGNORECASE
    ):
        try:
            n = int(m.group(1))
            if n >= 5:
                candidates.append((n, m.group(2).lower(), m.group(0)))
        except ValueError:
            pass

    # Word form: "twenty men", "a dozen gangsters", "fifty soldiers"
    _WORD_PATTERN = "|".join(_WORD_TO_INT.keys())
    for m in re.finditer(
        r'\b(' + _WORD_PATTERN + r')\s+(' + _GROUP_NOUNS + r')\b',
        cluster_text, re.IGNORECASE
    ):
        word = m.group(1).lower()
        n = _WORD_TO_INT.get(word, 0)
        if n >= 5:
            candidates.append((n, m.group(2).lower(), m.group(0)))

    if not candidates:
        return None

    # Return the largest count — that's the one shots should be anchored to
    candidates.sort(key=lambda c: c[0], reverse=True)
    return candidates[0]


def build_cluster_user_msg(cluster_dict, cast_db, loc_db, aerial_required, full_script_text,
                           full_script="", enums=None, prior_clusters=None):
    """Build the per-cluster user message from a cluster plan dict."""
    cluster_id = cluster_dict.get("cluster_id", "")
    loc_tag    = cluster_dict.get("location_tag", "")
    loc        = loc_db.get(loc_tag, {})
    cast_tags  = [t.strip() for t in cluster_dict.get("cast_tags", "").split(",") if t.strip()]

    lines = []
    lines.append(f"CLUSTER: {cluster_id}")
    lines.append(f"CLUSTER TYPE: {cluster_dict.get('cluster_type', '')}")
    lines.append(f"CLUSTER NAME: {cluster_dict.get('name', '')}")
    lines.append(f"ACT: {cluster_dict.get('act', '')}")
    lines.append(f"SCRIPT BLOCKS: {', '.join(cluster_dict.get('script_blocks', []))}")
    lines.append("")
    lines.append("NARRATION (full script text for this cluster — every sentence must be covered):")
    lines.append(full_script_text)
    lines.append("")

    # POPULATION ANCHOR — scan narration for explicit group counts (>=5).
    # When the script establishes a group size in one sentence, every wide/action_wide
    # shot in this cluster must be consistent with it, even if the specific sentence
    # being illustrated doesn't restate the count. Prevents shot N showing 4 figures
    # when sentence N+2 says "twenty men".
    pop_anchor = _extract_population_anchor(full_script_text)
    if pop_anchor:
        count, noun, phrase = pop_anchor
        lines.append("POPULATION ANCHOR (from cluster narration):")
        lines.append(f"  This cluster's script contains '{phrase}' (count: {count}).")
        lines.append(f"  Every shot in this cluster must be consistent with that {count}-figure population:")
        lines.append(f"  - establish_wide / action_wide / reality_wide: show the full {count}-figure group")
        lines.append("    (use 'busy/crowded/multiple white faceless 3D rendered figures' for 5+, not 'EXACTLY FOUR')")
        lines.append(f"  - character_medium (2-4 figures active): show the active subset WITH implied background —")
        lines.append(f"    blurred/bokeh figures in the distance, shoulders and backs of other crew visible at frame edges,")
        lines.append(f"    so the larger {count}-person population reads through depth of field")
        lines.append("  - character_reaction (close-up): active figure only — the count is established by other shots")
        lines.append("  - Empty location / object-only shots: exempt (no figure count requirement)")
        lines.append("  NEVER state 'EXACTLY FOUR' or any small count when this cluster's scene has the larger group.")
        lines.append("")

    if full_script:
        lines.append("FULL SCRIPT (read this for context — crowd sizes, secondary characters, emotional arcs, world details):")
        lines.append(full_script)
        lines.append("")

    lines.append(f"PRIMARY LOCATION: {loc_tag}")
    if loc:
        lines.append(f"  Name: {loc.get('name', '')}")
        lines.append(f"  Description: {loc.get('description', '')}")
        lines.append(f"  Atmosphere: {loc.get('atmosphere', '')}")
        lines.append(f"  Time of day: {loc.get('time_of_day', '')}")
        props = loc.get("props", [])
        if props:
            lines.append(f"  Props available: {', '.join(props)}")
    lines.append("")

    lines.append("LOCATION RULES:")
    lines.append("  - LOCATION CONSISTENCY: When the cluster is set in a SINGLE location (interview studio,")
    lines.append("    press conference room, courtroom), ALL shots in the cluster that take place in that")
    lines.append("    location must use IDENTICAL background descriptions — same walls, same furniture,")
    lines.append("    same lighting. The viewer must recognize the room across every cut. Never vary the")
    lines.append("    background between shots of the same space.")
    lines.append(f"  - PRIMARY LOCATION ({loc_tag}) is where the active SCENE takes place.")
    lines.append("    Use it for shots where characters are physically present doing something.")
    lines.append("  - BACKGROUND NARRATION: When the narration describes a character's world or")
    lines.append("    history BEFORE they arrive at the scene, show them in the location the")
    lines.append("    narration describes — NOT in the primary scene location.")
    lines.append(f"    Background about their criminal world → show them in that environment, not {loc_tag}.")
    lines.append(f"    Background about their professional life → show them operating in that world, not {loc_tag}.")
    lines.append("    INTERACTION REQUIRED: A character alone in an empty space is not engaging.")
    lines.append("    Background narration shots must include at least one other figure the character")
    lines.append("    interacts with — a colleague, associate, subordinate. Show them exchanging documents,")
    lines.append("    directing someone, or working together. A solo figure communicates nothing about the world.")
    lines.append("    For location_tag: best match from LOCATION REFERENCE. If no exact match,")
    lines.append("    use the closest approximation (same type of space). If nothing fits,")
    lines.append("    use any neutral interior — but keep the character present and interacting.")
    lines.append("    Never substitute a disembodied hand shot because a location isn't listed.")
    lines.append(f"    The character only appears in {loc_tag} when the script places them there.")
    lines.append("  - LOCATION-REFERENCE SHOTS (hook flashbacks, 'before the X', prior-life callbacks):")
    lines.append("    When a shot's location_tag differs from the cluster's primary location")
    lines.append(f"    ({loc_tag}) because the script is referencing another time or place")
    lines.append("    ('before the photography', 'before the chicken', 'back when he was a paratrooper',")
    lines.append("    'years earlier in his studio'), that shot is a FULL RESET:")
    lines.append(f"    - DO NOT carry {loc_tag}'s walls, furniture, fixtures, or props into the reference shot.")
    lines.append("    - DO NOT carry the current cluster's ambient population (the crew, the patrons, the")
    lines.append("      agents) into the reference shot. That population belongs to the primary scene only.")
    lines.append("    - Wardrobe must match the REFERENCED time/place, not the current cluster's wardrobe")
    lines.append("      lock. A character shown in his photo studio years earlier wears photographer's")
    lines.append("      clothing, not the coveralls from the current sewer cluster.")
    lines.append("    - Use ONLY architectural details from the referenced location's entry in LOCATION")
    lines.append("      REFERENCE. If the referenced location isn't listed, pick the closest type (photo")
    lines.append("      studio, paratrooper barracks, family home) and populate it with period-appropriate")
    lines.append("      props and figures. Never default to the primary scene's details as filler.")
    lines.append("    - The only thing the reference shot inherits from the cluster is the Style Lock Line")
    lines.append("      (rendering quality). Environment, figures, wardrobe, and ambient population are all")
    lines.append("      determined by the referenced location, not the current cluster.")
    lines.append("  - NEVER invent a location not listed in LOCATION REFERENCE.")
    lines.append("    If a space is not in the list (courthouse, overseas office, cartel compound),")
    lines.append("    use the closest matching location type and populate it with figures doing the activity.")
    lines.append("  - Hypothetical or future events ('would later', 'the trial that would follow')")
    lines.append("    must be shown as evidence artifacts or documents, never as imagined scenes.")
    lines.append("")

    lines.append("CAST MEMBERS (relevant to this cluster — not necessarily present in every shot):")
    for tag in cast_tags:
        char = cast_db.get(tag)
        if not char:
            lines.append(f"  {tag}: (see cast.json)")
            continue
        lines.append(f"  {tag} ({char.get('name', tag)}):")
        lines.append(f"    Build: {char.get('silhouette_anchor', '')}")
        lines.append(f"    Wardrobe: {char.get('wardrobe', '')}")
        lines.append(f"    Posture: {char.get('posture_signature', '')}")
        char_state = cluster_dict.get("character_state", "")
        dp = char.get("distress_progression") or {}
        if dp and char_state and char_state != "n/a" and char_state in dp:
            lines.append(f"    State ({char_state}): {dp[char_state]}")
    if not cast_tags:
        lines.append("  (no named characters — environment/prop shots only)")
    lines.append("")
    lines.append(f"  IMPORTANT: If the narration describes a character's background or world")
    lines.append(f"  BEFORE they arrive at {loc_tag or 'the scene location'}, show them in")
    lines.append(f"  the location the narration describes — NOT in {loc_tag or 'the scene'}.")
    lines.append(f"  Background about their criminal world → show them in that environment.")
    lines.append(f"  Background about their professional life → show them operating in that world.")
    lines.append(f"  They only appear in {loc_tag or 'the scene location'} when the script")
    lines.append(f"  physically places them there.")
    lines.append("")

    # Co-presence guidance — injected when 2+ named cast members are in the cluster
    non_hand_cast = [t for t in cast_tags if t.upper() != "NARRATOR_HANDS"]
    if len(non_hand_cast) >= 2:
        names_str = " and ".join(non_hand_cast)
        lines.append("CAST CO-PRESENCE GUIDANCE:")
        lines.append(f"  This cluster has {len(non_hand_cast)} named cast members: {', '.join(non_hand_cast)}.")
        lines.append(f"  IF the script shows {names_str} in the same physical space at the same time,")
        lines.append(f"  at least one shot MUST show them sharing the frame — a meeting, negotiation,")
        lines.append(f"  handoff, or seated across a table. Do not isolate every cast member in solo shots")
        lines.append(f"  when the script describes a joint encounter.")
        lines.append(f"  IF the script keeps them apart (one arrives after the other leaves, separate scenes),")
        lines.append(f"  solo shots are correct — do NOT invent a joint scene that the script does not describe.")
        lines.append("")

    sf1, sf2 = get_project_state_fields(enums or {})
    lines.append("STATE FLAGS FOR THIS CLUSTER:")
    lines.append(f"  character_state: {cluster_dict.get('character_state', 'n/a')}")
    lines.append(f"  {sf1}: {cluster_dict.get(sf1, 'n/a')}")
    lines.append(f"  {sf2}: {cluster_dict.get(sf2, 'n/a')}")
    lines.append(f"  lighting_mood: {cluster_dict.get('lighting_mood', '')}")
    lines.append("")

    if prior_clusters:
        lines.append("VISUAL TERRITORY ALREADY COVERED IN THIS DOCUMENTARY:")
        lines.append("  The following clusters have already been shot.")
        lines.append("")
        for pc in prior_clusters:
            pc_id   = pc.get("cluster_id", "")
            pc_name = pc.get("name", "")
            pc_loc  = pc.get("location_tag", "")
            pc_type = pc.get("cluster_type", "")
            lines.append(f"  {pc_id} [{pc_type}] — {pc_name} @ {pc_loc}")
        lines.append("")
        lines.append("  RULE: Do NOT re-use the same OPENING WIDE ESTABLISH of a location that a prior cluster")
        lines.append("  already used. A room that appeared in C01 can appear again — but show it from a different")
        lines.append("  angle, at a different scale, or at a different moment. The ban is on REPEATED WIDE")
        lines.append("  ESTABLISHES of the same empty room, not on the room itself.")
        lines.append("  Stay in the location the script describes. Do not invent exterior or off-script scenes")
        lines.append("  to avoid a room — that breaks script fidelity. Use the room; vary the angle and scale.")
        lines.append("")

    if aerial_required:
        lines.append("AERIAL RULE: MANDATORY — this beat opens with a place+date stamp.")
        lines.append("The FIRST shot MUST be: shot_role=aerial_wide, video_mode=prompt_to_video,")
        lines.append("lens_type=spherical, focal_length_mm=null, cast_tags=\"\".")
        lines.append("Aerial content_prompt: describe the geography from high above — ocean, coastline,")
        lines.append("jungle, coastline, city, or terrain. No figures visible at this altitude.")
        lines.append("")
    else:
        lines.append("AERIAL RULE: PROHIBITED — this cluster does NOT open with a date/time stamp.")
        lines.append("Do NOT include any aerial_wide shot. shot_role=aerial_wide is FORBIDDEN here.")
        lines.append("Start with an establish_wide or character shot at ground level.")
        lines.append("")

    lines.append("SCRIPT-FIRST SELF-CHECK (MANDATORY — do this BEFORE writing any shots):")
    lines.append("  Step 1 — List every named EVENT and ACTION in the narration above:")
    lines.append("    e.g. 'MacGregor issues proclamations', 'distributes decorations', 'boards a ship',")
    lines.append("    'still in bed when Spanish retook the town', 'threw blankets from window',")
    lines.append("    '200 men abandoned', 'Rafter shot with eleven officers', etc.")
    lines.append("    Include abstract/thesis statements as events too.")
    lines.append("  Step 2 — Every listed event MUST have at least one shot that directly visualises it.")
    lines.append("    If an event has no shot, you have missed it — add it.")
    lines.append("  Step 3 — Do NOT skip an event because it 'isn't visual' — make it visual.")
    lines.append("    'MacGregor issues proclamations' → a shot of him signing a document at a field table.")
    lines.append("    'distributes decorations' → a shot of him pinning a medal onto a soldier's chest.")
    lines.append("    Abstract thesis → a symbolic visual: a medal on wet sand, a map with a gap in it.")
    lines.append("")
    lines.append("SENTENCE-LEVEL SHOT MAPPING (MANDATORY — the core counting rule):")
    lines.append("  Before writing any shots, read the narration sentence by sentence and assign shot counts:")
    lines.append("")
    lines.append("  RULE: each sentence = 1 shot minimum. Expand as follows:")
    lines.append("")
    lines.append("  SHORT sentence (single clear image): 1 shot")
    lines.append("  → 'The island sits in the middle of San Francisco Bay.' = 1 shot")
    lines.append("")
    lines.append("  COMPLEX sentence (2 clauses or a broad claim): 2 shots")
    lines.append("  → 'From 1934 to 1963, it held the federal prison system's most dangerous inmates' = 2 shots")
    lines.append("     (one for the era/institution, one for the population of dangerous inmates)")
    lines.append("")
    lines.append("  VERY LONG sentence (3+ distinct clauses or scenes packed into one sentence): treat each")
    lines.append("  clause as its own sentence and apply the rules recursively — can produce 3, 4, or more shots.")
    lines.append("  → 'From 1934 to 1963, Alcatraz held dangerous inmates — men who had escaped other facilities,")
    lines.append("     men who had assaulted guards, men too violent for any institution to contain, transferred")
    lines.append("     from prisons across the country one by one.'")
    lines.append("     = 4+ shots: (1) era establishing, (2) prior escape attempt, (3) guard assault scene,")
    lines.append("       (4) transfer convoy/transport scene")
    lines.append("")
    lines.append("  LIST sentence (comma-separated items OR 'or/and' alternatives): 1 shot per item.")
    lines.append("  This includes sentences where each word is a separate item even without commas.")
    lines.append("  → 'men transferred because they'd escaped, or because they were too violent to contain' = 2 shots")
    lines.append("  → 'Ferrari, Lamborghini, McLaren' = 3 shots (one each)")
    lines.append("  → 'Diamonds. Gold bars. Cash. Bonds. Watches. Gone.' = 5 shots (one per item type).")
    lines.append("    Each item gets its own close-up or macro shot showing that specific object.")
    lines.append("    Do NOT compress a list into one shot — the whole point of a list is to show each item.")
    lines.append("  NAMED PEOPLE count as distinct visual items. 'Erik Boyd. Eugene Hill. Freddie McCrary.'")
    lines.append("    = 3 shots — each person gets their own introduction shot showing them as an individual.")
    lines.append("    Use their distinct wardrobe from cast.json to make each shot visually different.")
    lines.append("")
    lines.append("  EXAMPLE — this paragraph produces EXACTLY 5 shots:")
    lines.append("    'The island sits in the middle of San Francisco Bay.' → 1 shot")
    lines.append("    'From 1934 to 1963, it held the federal prison system's most dangerous inmates —' → 2 shots")
    lines.append("    'men transferred because they'd escaped, or because they were too violent to contain.' → 2 shots")
    lines.append("    TOTAL: 5 shots")
    lines.append("")
    lines.append("  DO NOT combine two sentences into one shot.")
    lines.append("  DO NOT skip a sentence because it 'isn't visual' — make it visual.")
    lines.append("")
    lines.append("NARRATION COVERAGE RULE (MANDATORY):")
    lines.append("  Every sentence of narration needs at least one shot — including thesis statements")
    lines.append("  and abstract lines. 'The fraud wasn't built from nothing' is NOT just voiceover —")
    lines.append("  make it a symbolic visual: a real document beside a forged one, a medal on wet sand.")
    lines.append("  Do NOT skip sentences because they 'aren't visual' — MAKE them visual.")
    lines.append("")
    lines.append("ANTI-REDUNDANCY RULE (MANDATORY):")
    lines.append("  Before finalising, scan your shot list for repeats:")
    lines.append("  - No two shots show the same figure doing the same TYPE of action (standing, reaching, looking).")
    lines.append("  - No two consecutive shots have the same scale (wide → wide → wide is WRONG).")
    lines.append("  - If you have 3+ shots of the same character in the same location, each must show a DIFFERENT")
    lines.append("    moment: first shot = arrival/entry, second shot = mid-action, third shot = consequence/departure.")
    lines.append("  - If a psychological beat (e.g. 'composing himself') needs more than 2 shots, you are padding.")
    lines.append("    Cut to 2 shots max and use freed slots for events you haven't yet covered.")
    lines.append("")
    lines.append("")
    lines.append("SHOT SCALE DECISION TREE (MANDATORY — apply to every shot before writing it):")
    lines.append("  Determine scale by asking what the sentence is ABOUT, in this order:")
    lines.append("")
    lines.append("  1. Is it about a place, geography, crowd, or environment? → WIDE (24mm)")
    lines.append("     shot_role: establish_wide / action_wide / isolation_wide / reality_wide")
    lines.append("     lens_type: anamorphic, focal_length_mm: 24")
    lines.append("")
    lines.append("  2. Is it about what 2-3 figures are doing together? → MEDIUM-WIDE (35mm)")
    lines.append("     shot_role: character_medium or action_wide")
    lines.append("     lens_type: anamorphic, focal_length_mm: 35")
    lines.append("")
    lines.append("  3. Is it about what ONE figure is doing (action, movement, task)? → MEDIUM (50mm)")
    lines.append("     shot_role: character_medium")
    lines.append("     lens_type: anamorphic, focal_length_mm: 50")
    lines.append("")
    lines.append("  4. Is it about how a figure FEELS, reacts, or a moment of high tension/emotion? → CLOSE (85mm)")
    lines.append("     shot_role: character_reaction")
    lines.append("     lens_type: anamorphic, focal_length_mm: 85")
    lines.append("     NOTE: character_reaction ALWAYS uses 85mm. Never 50mm. If you write character_reaction")
    lines.append("     with 50mm lens, that is WRONG — either change the lens to 85mm or change the role.")
    lines.append("")
    lines.append("  5. Is it about a specific object, document, or physical detail? → Show a FIGURE interacting with it")
    lines.append("     shot_role: character_medium (figure holding/examining the object) or establish_wide (object in environment)")
    lines.append("     NEVER use object_insert — no isolated object shots. Objects must always be shown with a figure or in context.")
    lines.append("")
    lines.append("  CONSISTENCY RULE: the lens focal_length_mm in your JSON MUST match the scale in content_prompt.")
    lines.append("  If content_prompt says 'Wide shot, 24mm' then focal_length_mm must be 24. No mismatches.")
    lines.append("")
    lines.append("OBJECT SHOTS MUST HAVE ACTION (MANDATORY):")
    lines.append("  Shots featuring objects are NOT still life photographs. Always include a figure interacting with the object.")
    lines.append("  - WRONG: 'A tricorn hat sits on a wooden armrest beside a medallion.'")
    lines.append("  - RIGHT: 'A smooth white 3D right hand lowers the medallion onto the armrest, letting it settle.'")
    lines.append("  - WRONG: 'Two rum bottles and jewelry on a timber surface.'")
    lines.append("  - RIGHT: 'A smooth white 3D right hand slides the rum bottles and jewelry across the timber surface.'")
    lines.append("  Every object shot needs either: (a) a hand actively interacting with the object, OR")
    lines.append("  (b) the object mid-motion (falling, being placed, ink still wet, wax seal still warm).")
    lines.append("  If neither applies, the shot is dead weight — replace it with a character_medium that shows")
    lines.append("  a figure reacting to the object.")
    lines.append("")
    lines.append("  EXCEPTION — SCENE-SCATTERED OBJECTS:")
    lines.append("  When the script describes objects lying in a scene (scattered, strewn, dumped, left behind,")
    lines.append("  on the floor, across the ground), use low-angle or floor-level camera shots showing the")
    lines.append("  objects in situ — the camera moves across them. Use establish_wide or action_wide with figures present.")
    lines.append("  shots. The action is in the camera angle and composition.")
    lines.append("")
    lines.append("NO DISEMBODIED HANDS — NEVER use NARRATOR_HANDS:")
    lines.append("  NEVER write a shot with only hands visible and no figure. Every action must be performed by")
    lines.append("  a FULL FIGURE — a white faceless 3D rendered figure with complete wardrobe, performing")
    lines.append("  the action in context. Disembodied hands are not engaging.")
    lines.append("  - WRONG: Close-up of hands counting money on a table (dead, no scene, no energy)")
    lines.append("  - RIGHT: Medium shot of FIGURES at a table stacking and sorting banded cash, other figures")
    lines.append("    moving in the background carrying boxes — an active workspace.")
    lines.append("  - WRONG: Hands filing tape cassettes on a shelf")
    lines.append("  - RIGHT: A figure at the shelf organizing cassettes, another figure at a desk behind them")
    lines.append("  The visual does not have to be literal. If the script says 'the money flowed through twelve")
    lines.append("  banks,' you do NOT need a hand pushing cash. Show a BUSY SCENE — multiple figures conducting")
    lines.append("  business, exchanging documents, crowding a conference table. Show the ENERGY of the operation,")
    lines.append("  not a single hand on a single object.")
    lines.append("  Every hand action belongs to a named cast member or an anonymous full figure — never to")
    lines.append("  floating disembodied hands.")
    lines.append("")
    lines.append("SCALE/CONTRAST SHOTS — HERO ELEMENT (MANDATORY):")
    lines.append("  For shots meant to show scale (lone figure vs. vast landscape), name the dominant visual")
    lines.append("  element FIRST and describe it in detail. Supporting elements are background only.")
    lines.append("  - WRONG: 'Figure stands at the edge of a jungle clearing, dense vegetation behind, coastline ahead.'")
    lines.append("    (The model renders the vegetation because it fills the frame description)")
    lines.append("  - RIGHT: 'Figure stands at the edge of a low coastal cliff — vast unbroken coastline stretching")
    lines.append("    to both horizons is the dominant visual. Dense vegetation is behind the figure only.'")
    lines.append("  The hero element (coastline, crowd, horizon, ship) must be named first and given the most")
    lines.append("  descriptive weight. Whatever you describe most, the model renders most.")
    lines.append("")
    lines.append("DOCUMENTS AND TEXT (MANDATORY):")
    lines.append("  Whenever a document, letter, certificate, map, or contract is visible in frame and its")
    lines.append("  content matters to the story, the content_prompt MUST include:")
    lines.append("  'hand-written ink script clearly visible on the parchment' or")
    lines.append("  'printed text legible on the [document type]' or")
    lines.append("  'signature and wax seal clearly visible on the document surface'.")
    lines.append("  Without this instruction, the image model renders a blank or illegible surface.")
    lines.append("  - WRONG: 'Both hands hold the signed document at chest height.'")
    lines.append("  - RIGHT: 'Both hands hold the signed document at chest height — hand-written ink script")
    lines.append("    clearly visible on the parchment surface, the signature and wax seal distinct in the center.'")
    lines.append("")
    lines.append("COVERAGE GUIDE:")
    lines.append("- Vary scale: include at least one wide/establish, one character_medium, one close/insert")
    lines.append("- Each shot must illustrate a DIFFERENT visual moment from the narration")
    lines.append("- Do NOT repeat the same visual description across shots")
    lines.append("- For a crowd scene: wide shots must show the full crowd, not just the lead character")
    lines.append("")
    lines.append("BACKGROUND CONSISTENCY (CRITICAL):")
    lines.append("- Read the FULL SCRIPT to understand crowd sizes, who is present, and the physical environment")
    lines.append("- Characters do not exist in empty spaces. If a location is populated, the population is ALWAYS visible")
    lines.append("- Medium/close shots must describe background crowd in soft focus:")
    lines.append("  'Behind the figure, dozens of white faceless 3D rendered figures in blue denim fill the tiers, soft in the shallow depth of field'")
    lines.append("- Close-up shots of objects: the background is blurred but it still EXISTS.")
    lines.append("  A drill bit on a cell floor has blurred concrete wall behind it. NEVER describe an object in a void.")
    lines.append("- Only pure environment shots (open water, empty exterior) are exempt")
    lines.append("")
    lines.append("PRISON POPULATION RULE — ALCATRAZ-SPECIFIC (MANDATORY):")
    lines.append("  Alcatraz held 260-300 inmates at all times. Guards patrolled every block on a fixed schedule.")
    lines.append("  The prison was NEVER empty. Apply this to every interior shot:")
    lines.append("")
    lines.append("  CELLBLOCK SHOTS (day/evening):")
    lines.append("  - Broadway (the main corridor) had inmates moving between cells, meals, work — always populated")
    lines.append("  - Every tier was visible with inmates in cells — some reading, some pacing, some gripping bars")
    lines.append("  - Background: 'Two tiers of cells visible behind — white faceless 3D rendered figures in")
    lines.append("    blue denim prison uniforms, bare heads, black work boots, pressed to their cell bars or")
    lines.append("    seated on cots in soft focus, filling the tiers above and below the main action.'")
    lines.append("")
    lines.append("  CELLBLOCK SHOTS (night):")
    lines.append("  - Cells are locked. Figures on cots. One or two guards pacing the gallery with flashlights")
    lines.append("  - Background: 'In the cells beyond, white faceless 3D rendered figures lie on cots in")
    lines.append("    grey undershirts and denim trousers, heads on pillows, one guard visible on the upper gallery'")
    lines.append("")
    lines.append("  MEALTIME / WORK PERIOD / COUNT:")
    lines.append("  - Hundreds of figures in formation — these are the most cinematic moments of prison life")
    lines.append("  - WRONG: two figures walking to mess hall")
    lines.append("  - RIGHT: a column of ~280 white faceless 3D rendered figures in blue denim moving in")
    lines.append("    single file through the corridor, guards at intervals, the whole mass of the prison in motion")
    lines.append("")
    lines.append("  LENS RULE FOR BACKGROUND POPULATION (CRITICAL):")
    lines.append("  - WIDE SHOTS (24mm / 35mm): describe background figures explicitly — they are sharp enough to see.")
    lines.append("  - CLOSE / REACTION SHOTS (50mm / 85mm): DO NOT describe background figures in detail.")
    lines.append("    Shallow depth of field blurs everything beyond ~2 metres. Write ONLY: 'steel bars and")
    lines.append("    blurred cell interior beyond — out of focus.' Never list figures lying on cots or standing")
    lines.append("    in adjacent cells for close/reaction shots — shallow DOF makes them unreadable, and the")
    lines.append("    image model renders them as sharp crowded bodies filling the cell.")
    lines.append("")
    lines.append("  EXCEPTION: rooftop at night, utility corridor, exterior at 3am — these can be empty.")
    lines.append("  But any interior cellblock WIDE shot without background figures is WRONG.")
    lines.append("")
    lines.append("LENS RULE FOR BACKGROUND POPULATION (MANDATORY — all projects):")
    lines.append("  This rule applies to every project, not just Alcatraz:")
    lines.append("  - WIDE SHOTS (24mm / 35mm): describe background figures explicitly — they are sharp enough to see.")
    lines.append("  - CLOSE / REACTION SHOTS (50mm / 85mm): DO NOT describe background figures in detail.")
    lines.append("    Shallow depth of field blurs everything beyond ~2 metres.")
    lines.append("    Write ONLY: 'blurred [environment description] beyond — out of focus.'")
    lines.append("    Never list individual figures in the background of close/reaction shots — shallow DOF makes")
    lines.append("    them unreadable, and the image model renders them as sharp crowded bodies filling the frame.")
    lines.append("")
    lines.append("MANNEQUIN PREFIX ON EVERY FIGURE MENTION (MANDATORY — no exceptions):")
    lines.append("- EVERY figure — foreground, background, or blurred — must be described as 'white faceless 3D rendered figure'.")
    lines.append("- WRONG: 'blurred forms of fallen figures', 'the column of figures', 'a figure in a coat'")
    lines.append("- RIGHT: 'blurred white faceless 3D rendered figures', 'the column of white faceless 3D rendered figures', 'a white faceless 3D rendered figure in a coat'")
    lines.append("- Missing this prefix causes the image model to render realistic human faces. It must appear on EVERY noun.")
    lines.append("- HANDS AND FINGERS: always 'smooth white 3D right hand', 'smooth white 3D left hand', 'smooth white 3D fingers'.")
    lines.append("  NEVER write 'his hand', 'her fingers', 'both hands', 'fingers' alone — always the full prefix.")
    lines.append("  WRONG: 'fingers cutting through mist', 'both hands grip the bars', 'his hand reaches'")
    lines.append("  RIGHT: 'smooth white 3D fingers cutting through mist', 'both smooth white 3D hands grip the bars'")
    lines.append("")
    lines.append("WARDROBE ON EVERY FIGURE (MANDATORY — including background):")
    lines.append("- Every figure must have wardrobe described. Figures without wardrobe render as bare mannequins.")
    lines.append("- For 1-2 NAMED figures: describe wardrobe individually after each figure.")
    lines.append("- For 3+ figures or background groups: describe wardrobe BY GROUP, not individually.")
    lines.append("  WRONG (too long): 'Figure 1 in charcoal suit... Figure 2 in charcoal suit... Figure 3 in charcoal suit...'")
    lines.append("  RIGHT: 'EXACTLY SIX white faceless 3D rendered figures — four in dark suits, white shirts,")
    lines.append("  polished shoes; two in conservative blouses, dark cardigans, low-heeled shoes.'")
    lines.append("- Background figures: 'background figures in dark business attire' — one phrase covers the group.")
    lines.append("- NEVER use 'shapes', 'forms', 'silhouettes' — always 'white faceless 3D rendered figures' with wardrobe.")
    lines.append("")
    lines.append("PROACTIVE BACKGROUND FIGURES (MANDATORY):")
    lines.append("- Ask yourself: are there people in this scene who would naturally be visible in the background?")
    lines.append("  Soldiers at a battle site, settlers on a ship deck, crowds at a port — they exist even if the shot")
    lines.append("  focuses on an object or a single character.")
    lines.append("- If YES: describe them explicitly with full mannequin prefix + wardrobe, soft focus / blurred.")
    lines.append("- If NO (truly empty location — open sea, empty countryside at night): state 'No figures visible.'")
    lines.append("- NEVER leave background presence ambiguous — the image model will invent unclothed real humans.")
    lines.append("")
    lines.append("COMPLETE WARDROBE — HEAD TO TOE (MANDATORY):")
    lines.append("- Every figure's wardrobe must include ALL of: top (coat/shirt/dress), bottom (trousers/skirt),")
    lines.append("  headwear (hat/bonnet/cap — or 'bare head' if none), AND footwear (boots/shoes/sandals).")
    lines.append("- WRONG: 'figure in a brown wool overcoat and flat-brimmed hat' (missing trousers and footwear)")
    lines.append("- RIGHT: 'figure in a brown wool overcoat, cream waistcoat, tan trousers, flat-brimmed hat, and leather ankle boots'")
    lines.append("- Missing footwear causes the image model to render bare feet or invent footwear inconsistently.")
    lines.append("- This applies to children too: 'small white faceless 3D rendered figure in a cotton dress,")
    lines.append("  small bonnet, white stockings, and leather buckle shoes'")
    lines.append("")
    lines.append("VISION/IMAGINED SHOTS — COVER EVERY GUIDEBOOK PROMISE (MANDATORY):")
    lines.append("- When the script describes what a guidebook, pamphlet, or document PROMISED — each distinct")
    lines.append("  promise needs its own visual shot.")
    lines.append("- WRONG: one shot of a city skyline to cover 'fine bridges, cathedral, bank, community, farmland,")
    lines.append("  temperate climate' — that is SIX visual ideas compressed into one.")
    lines.append("- RIGHT: separate shots for (1) the domed cathedral, (2) the Bank with stone columns,")
    lines.append("  (3) the mercantile quarter with goods in windows, (4) farmland with figures working rows,")
    lines.append("  (5) the temperate settlement with cottages and a well.")
    lines.append("- Each promised image that a settler would have READ about and IMAGINED deserves its own frame.")
    lines.append("")
    lines.append("ENVIRONMENT CONSISTENCY WITHIN A CLUSTER (MANDATORY):")
    lines.append("- A cluster represents ONE scene or ONE continuous location. The environment must look")
    lines.append("  IDENTICAL across all shots in the cluster — same walls, same lighting, same architectural")
    lines.append("  details, same time of day. The CAMERA ANGLE changes; the ROOM does not.")
    lines.append("- COPY EXACT ARCHITECTURAL TERMS FROM THE LOCATION DESCRIPTION. Do NOT paraphrase, synonym-swap,")
    lines.append("  or invent new materials. If the location says 'polished concrete floor', every shot that shows")
    lines.append("  the floor must say 'polished concrete floor' — not 'cold stone floor', not 'grey cement surface'.")
    lines.append("  If the location says 'brushed-steel panel walls', write 'brushed-steel panel walls' — not")
    lines.append("  'metallic wall panels', not 'steel-clad walls'. The exact nouns and adjectives from the location")
    lines.append("  description are the ONLY permitted terms for describing that environment.")
    lines.append("- LIGHTING CONSISTENCY: use the SAME lighting description phrase in every shot's content_prompt")
    lines.append("  within a cluster. Pick ONE phrase that matches the cluster's lighting_mood and repeat it verbatim.")
    lines.append("  WRONG: shot 2 says 'cold flat fluorescent light', shot 5 says 'warm overhead glow',")
    lines.append("  shot 8 says 'harsh white light' — the image model renders three different color temperatures.")
    lines.append("  RIGHT: every shot says 'cold flat fluorescent light from recessed ceiling panels' because")
    lines.append("  that is the cluster's lighting. Same words, every shot, no variation.")
    lines.append("- Every non-aerial shot must include a brief environment anchor phrase using these exact terms")
    lines.append("  so the image model renders the same room every time. Example: if location says 'reinforced")
    lines.append("  poured-concrete walls painted institutional grey-white', every shot set there must include")
    lines.append("  'reinforced poured-concrete walls painted institutional grey-white' — verbatim.")
    lines.append("- EXCEPTION: the aerial_wide opener (shot 1) is always the date/location stamp — it shows")
    lines.append("  the exterior establishing view. After that, all remaining shots must be in the cluster's")
    lines.append("  primary location. The aerial does NOT set the environment; the establish_wide that follows it does.")
    lines.append("- WRONG: shot 2 says 'cold polished concrete floor', shot 4 says 'grey stone floor',")
    lines.append("  shot 8 says 'smooth cement surface' — these are three different descriptions of the same floor.")
    lines.append("- RIGHT: every shot says 'polished concrete floor' because that is what the location description says.")
    lines.append("- The establish_wide shot (shot 2) sets the environment. Every subsequent shot must match it.")
    lines.append("")
    lines.append("")
    lines.append("FIGURE COUNT RULES:")
    lines.append("- For 1-4 figures: open with exact count: 'EXACTLY [N] white faceless 3D rendered figures")
    lines.append("  in this shot (no more, no fewer).' This controls precisely how many the model renders.")
    lines.append("- For single-figure shots: 'ONE white faceless 3D rendered figure in this shot.'")
    lines.append("- For 5+ figures (busy environments — banks, offices, trading floors, galas, courtroom galleries):")
    lines.append("  Do NOT use exact counts. Instead describe the environment as populated:")
    lines.append("  'A busy banking floor with multiple white faceless 3D rendered figures at terminals")
    lines.append("  in dark suits, white shirts.' Let the model fill the space naturally.")
    lines.append("  The word 'busy' or 'crowded' or 'populated' signals the model to render many figures.")
    lines.append("")
    lines.append("SHOW THE EVIDENCE — DOCUMENTARY FRAMING:")
    lines.append("- When the script describes someone reading, examining, or holding a document/statement/letter")
    lines.append("  that is narratively important, use an over-shoulder composition: camera behind the figure,")
    lines.append("  looking past their shoulder at the document. The viewer reads what the figure reads.")
    lines.append("- When the script describes someone making a phone call, the phone must be at their ear —")
    lines.append("  not held at shoulder height, not on the table. Active call = phone pressed to ear.")
    lines.append("")
    lines.append("LIGHTING MOOD SELECTION (MANDATORY — set per shot based on what the shot actually shows):")
    lines.append("- Do NOT blindly inherit the cluster's lighting_mood. Each shot must use the mood that")
    lines.append("  matches what IS ACTUALLY IN THAT SHOT'S CONTENT.")
    # Inject valid values + notes from the project's state_enums.json
    _lm = (enums or {}).get("lighting_mood", {})
    _lm_values = _lm.get("values", []) if isinstance(_lm, dict) else (_lm if isinstance(_lm, list) else [])
    _lm_notes = _lm.get("notes", {}) if isinstance(_lm, dict) else {}
    if _lm_values:
        lines.append("- Valid values for this project:")
        for v in _lm_values:
            note = _lm_notes.get(v, "")
            lines.append(f"    {v}" + (f" — {note}" if note else ""))
    else:
        lines.append("- Use values from the ENUM CONSTRAINTS section above.")
    lines.append("- LIGHTING PALETTE (use ONLY these sources — do not invent new light sources):")
    lines.append("  The lighting_mood above defines which light sources EXIST in this location.")
    lines.append("  Every shot must use ONLY those sources. Do not add candlelight to a fluorescent warehouse,")
    lines.append("  do not add sunset glow to an interior with no windows. The sources are facts about the space.")
    lines.append("- PER-SHOT COLOR GRADING LINE: For each shot, write a Color grading line that describes how")
    lines.append("  the lighting sources interact in THIS specific composition. Describe the light SHAPE —")
    lines.append("  where it falls, what it contrasts with, how it changes from foreground to background.")
    lines.append("  WRONG: copying the same generic mood into every shot.")
    lines.append("  RIGHT: 'Light distribution: flat fluorescent foreground giving way to warm daylight in the")
    lines.append("  blurred background through the bay door — the contrast between monotony and escape.'")
    lines.append("  RIGHT: 'Light distribution: deep shadow with one harsh overhead pool on the work surface —")
    lines.append("  building his escape pod one bag at a time.'")
    lines.append("  Each grading line ties the light shape to the NARRATIVE MEANING of the moment.")
    lines.append("  The cluster mood from the director's notes gives you the emotional context.")
    lines.append("")
    lines.append("Return ONLY the JSON object. No prose.")

    return "\n".join(lines)


# ── LLM call via Agent SDK ─────────────────────────────────────────────────────

async def _call_claude_async(system_prompt, user_msg, model=None):
    """Async call via Agent SDK — uses Claude Code's auth (Claude Max subscription).

    model: Claude model ID (e.g. "claude-opus-4-7", "claude-sonnet-4-6"). If None,
    the SDK default is used. Prefer passing a MODELS[...] value so tiering is explicit.
    """
    # Temporarily unset CLAUDECODE so the Agent SDK subprocess can launch
    # (the env var prevents nested Claude Code sessions; safe to bypass here)
    old_val = os.environ.pop("CLAUDECODE", None)
    try:
        result = ""
        opts_kwargs = {
            "allowed_tools": [],       # pure generation, no file access needed
            "system_prompt": system_prompt,
        }
        if model:
            opts_kwargs["model"] = model
        async for message in query(
            prompt=user_msg,
            options=ClaudeAgentOptions(**opts_kwargs),
        ):
            if isinstance(message, ResultMessage):
                result = message.result
        return result
    finally:
        if old_val is not None:
            os.environ["CLAUDECODE"] = old_val


def call_claude(system_prompt, user_msg, model=None):
    """Synchronous wrapper around async Agent SDK call.

    model: Claude model ID. Pass MODELS[...] to tier by step."""
    return anyio.run(_call_claude_async, system_prompt, user_msg, model)


def parse_json_response(raw):
    """Parse JSON from LLM response, stripping markdown fences defensively."""
    text = raw.strip()
    if text.startswith("```"):
        # Strip opening fence line
        text = text.split("\n", 1)[1] if "\n" in text else text[3:]
        # Strip closing fence
        if text.endswith("```"):
            text = text[:-3]
        text = text.strip()
    try:
        data = json.loads(text)
        return data.get("shots", None) if isinstance(data, dict) else None
    except json.JSONDecodeError:
        return None


# ── Validation ────────────────────────────────────────────────────────────────

def _truncate_prompt(prompt, limit=180):
    """Truncate a content_prompt to at most `limit` words at the last sentence boundary.

    If the prompt ends with a 'Light distribution:' sentence, that sentence is preserved
    at the end of the truncated output — truncation removes words from the body instead.
    The LD line is load-bearing for lint Rule 15/17/17b/17c and the three-layer color system,
    so it must survive truncation.
    """
    words = prompt.split()
    if len(words) <= limit:
        return prompt

    # Detect a trailing "Light distribution:" (or "Color grading:") sentence and preserve it.
    ld_match = re.search(
        r'((?:Light distribution|Color grading)\s*:[^.]*\.?)\s*$',
        prompt, re.IGNORECASE,
    )
    if ld_match:
        ld_sentence = ld_match.group(1).strip()
        ld_words = ld_sentence.split()
        body = prompt[: ld_match.start()].rstrip()
        body_budget = max(0, limit - len(ld_words))
        body_words = body.split()
        if len(body_words) <= body_budget:
            return body + " " + ld_sentence
        body_trunc = " ".join(body_words[:body_budget])
        last_period = body_trunc.rfind(". ")
        if last_period > len(body_trunc) // 2:
            body_trunc = body_trunc[: last_period + 1]
        return body_trunc + " " + ld_sentence

    # No LD line — fall back to standard truncation
    truncated = " ".join(words[:limit])
    last_period = truncated.rfind(". ")
    if last_period > len(truncated) // 2:
        return truncated[:last_period + 1]
    return truncated  # no clean sentence boundary — hard cut at word limit


def validate_shots(shots, enums, cast_db, aerial_required):
    """Validate shot list against enums and rules. Returns list of error strings.
    Over-long content_prompts are truncated in place before checking — no retry needed."""
    errors = []

    # Truncate over-long prompts in place before any validation
    for shot in shots:
        prompt = shot.get("content_prompt") or ""
        if len(prompt.split()) > 220:
            shot["content_prompt"] = _truncate_prompt(prompt, 220)

    shot_role_vals = set(enums.get("shot_role", {}).get("values", []))
    shot_type_vals = set(enums.get("shot_type", []))
    shot_priority_vals = set(enums.get("shot_priority", {}).get("values", []))
    cluster_type_vals = set(enums.get("cluster_type", {}).get("values", []))
    lens_type_vals = set(enums.get("lens_type", []))
    focal_length_vals = set(v for v in enums.get("focal_length_mm", []) if v is not None)
    camera_move_vals = set(enums.get("camera_move", []))
    motion_intensity_vals = set(enums.get("motion_intensity", {}).get("values", []))
    camera_rel_vals = set(enums.get("camera_relationship", {}).get("values", []))
    video_mode_vals = set(enums.get("video_mode", []))
    beat_type_vals = set(enums.get("beat_type", []))
    cast_tag_vals = set(cast_db.keys())

    for i, shot in enumerate(shots):
        n = i + 1

        def check(field, valid_set, msg=None):
            val = shot.get(field)
            if val not in valid_set:
                errors.append(f"Shot {n}: invalid {field}='{val}'"
                               + (f" — {msg}" if msg else f" (valid: {sorted(valid_set)[:6]}...)"))

        check("shot_role", shot_role_vals)
        check("shot_type", shot_type_vals)
        check("shot_priority", shot_priority_vals)
        check("cluster_type", cluster_type_vals)
        check("lens_type", lens_type_vals)
        check("motion_intensity", motion_intensity_vals)
        check("camera_relationship", camera_rel_vals)
        check("video_mode", video_mode_vals)
        check("beat_type", beat_type_vals)

        # camera_move
        if shot.get("camera_move") not in camera_move_vals:
            errors.append(f"Shot {n}: invalid camera_move='{shot.get('camera_move')}'")

        # focal_length_mm (nullable)
        fl = shot.get("focal_length_mm")
        if fl is not None and fl not in focal_length_vals:
            errors.append(f"Shot {n}: invalid focal_length_mm={fl} (valid: {sorted(focal_length_vals)} or null)")

        # cast_tags
        raw_tags = shot.get("cast_tags", "")
        if raw_tags:
            for tag in raw_tags.split(","):
                tag = tag.strip()
                if tag and tag not in cast_tag_vals:
                    errors.append(f"Shot {n}: unknown cast_tag='{tag}'")

        # content_prompt length
        words = len((shot.get("content_prompt") or "").split())
        if words < 20:
            errors.append(f"Shot {n}: content_prompt too short ({words} words, min 20)")
        # Scale word limit by figure count
        _fig_match = re.search(r'EXACTLY\s+(\w+)', shot.get("content_prompt",""), re.IGNORECASE)
        _fig_count = 1
        if _fig_match:
            _nw = _fig_match.group(1)
            _WN = {"one":1,"two":2,"three":3,"four":4,"five":5,"six":6,"seven":7,"eight":8,"nine":9,"ten":10}
            _fig_count = _WN.get(_nw.lower(), int(_nw) if _nw.isdigit() else 1)
        _max_w = 220 + max(0, (_fig_count - 2)) * 10
        if words > _max_w:
            errors.append(f"Shot {n}: content_prompt too long ({words} words, max {_max_w} for {_fig_count} figures)")

        # duration_s
        dur = shot.get("duration_s")
        if dur not in (6, 8):
            errors.append(f"Shot {n}: duration_s must be 6 or 8, got {dur}")

        # aerial_wide consistency
        if shot.get("shot_role") == "aerial_wide":
            if shot.get("video_mode") != "prompt_to_video":
                errors.append(f"Shot {n}: aerial_wide must use video_mode=prompt_to_video")

    # Aerial rule for first shot
    if aerial_required and shots and shots[0].get("shot_role") != "aerial_wide":
        errors.append(
            f"Shot 1: aerial_wide REQUIRED for location+date intro beat, "
            f"got shot_role='{shots[0].get('shot_role')}'"
        )

    return errors


# ── Parallel batch executor ───────────────────────────────────────────────────
#
# Used by Phase 2 batched generation and lint retry batched correction. Each
# batch is an independent LLM call (different sentence range or different
# violating-shot subset, no shared state). Concurrency cap of 3 keeps the
# Anthropic TPM/RPM well under tier-2 limits and prevents subprocess spawn
# pressure on macOS.
#
# Each job is processed by `worker_fn(job)` which must be self-contained — it
# spawns its own anyio.run subprocess inside call_claude. Threads coexist fine
# because each thread runs its own asyncio loop in its own subprocess.
#
# Jobs are processed concurrently but results are returned in input order so
# callers (especially Phase 2, which must preserve sentence order) can splice
# results back deterministically. Per-job exceptions are caught and surfaced
# as `(idx, None, exception)` tuples — callers decide how to handle failures
# (typically: keep originals for that batch, log, continue).

PARALLEL_BATCH_WORKERS = 3


def run_batches_in_parallel(jobs, worker_fn, max_workers=PARALLEL_BATCH_WORKERS, label="batch"):
    """Run a list of independent jobs concurrently. Returns list of (idx, result, exc).

    jobs: list of opaque job objects passed to worker_fn one at a time
    worker_fn: callable(job) → result. Exceptions are captured per-job.
    Returns: list of (input_index, result_or_None, exception_or_None) in input order
    """
    if not jobs:
        return []
    if len(jobs) == 1:
        # No point spawning a thread pool for a single job
        try:
            return [(0, worker_fn(jobs[0]), None)]
        except Exception as e:
            return [(0, None, e)]

    results = [None] * len(jobs)
    with ThreadPoolExecutor(max_workers=min(max_workers, len(jobs))) as pool:
        future_to_idx = {pool.submit(worker_fn, job): i for i, job in enumerate(jobs)}
        for fut in as_completed(future_to_idx):
            idx = future_to_idx[fut]
            try:
                results[idx] = (idx, fut.result(), None)
            except Exception as e:
                results[idx] = (idx, None, e)
    return results


# ── Retry loop ────────────────────────────────────────────────────────────────

def call_with_retry(system_prompt, user_msg, cluster_id,
                    enums, cast_db, aerial_required, max_retries=2, expected=None,
                    shot_map=None):
    """Call Claude via Agent SDK, validate, retry with corrections. Returns shots list or None.

    If `expected` is set, trims the shot list to that count before validation — shots beyond
    the plan are discarded immediately so they don't generate spurious validation errors.
    If `shot_map` is set, validates shot distribution across sentences after structural validation.
    """
    label = f"[{cluster_id}]"
    current_user_msg = user_msg

    for attempt in range(max_retries + 1):
        print(f"  {label} LLM call (attempt {attempt + 1}/{max_retries + 1})...", flush=True)

        raw = call_claude(system_prompt, current_user_msg, model=MODELS["phase2"])

        shots = parse_json_response(raw)
        if shots is None:
            print(f"  {label} JSON parse failed")
            if attempt < max_retries:
                current_user_msg = (
                    user_msg + "\n\n---\nYOUR PREVIOUS RESPONSE WAS NOT VALID JSON.\n"
                    "Return ONLY the JSON object with root key 'shots'. "
                    "No prose, no markdown code fences."
                )
            continue

        if not isinstance(shots, list) or len(shots) == 0:
            print(f"  {label} Empty or invalid shots array")
            if attempt < max_retries:
                current_user_msg = (
                    user_msg + "\n\n---\nTHE 'shots' ARRAY WAS EMPTY OR MISSING.\n"
                    "Please return the JSON with shots populated."
                )
            continue

        # Trim to plan before validation — no point validating shots that will be discarded
        if expected and len(shots) > expected:
            shots = shots[:expected]

        errors = validate_shots(shots, enums, cast_db, aerial_required)
        if not errors:
            # Distribution check — verify shots cover all sentences from the shot map
            if shot_map:
                dist_gaps, dist_dumps = validate_shot_distribution(shot_map, shots)
                if dist_gaps:
                    # Generate ONLY the missing shots — don't regenerate the whole batch
                    gap_sentences = []
                    for si, count in dist_gaps:
                        sentence = shot_map[si - 1].get("sentence", "")
                        gap_sentences.append((si, count, sentence))

                    if attempt < max_retries and gap_sentences:
                        print(f"  {label} Distribution: {len(gap_sentences)} missing sentence(s) — generating fill shots", flush=True)
                        fill_prompt = (
                            "Generate content prompts for ONLY these missing sentences. "
                            "Return a JSON array of shots. Each shot must include 'sentence_index'.\n\n"
                        )
                        for si, count, sentence in gap_sentences:
                            fill_prompt += f"Sentence {si} (needs {count} shot(s)): \"{sentence[:200]}\"\n"

                        fill_raw = call_claude(system_prompt, user_msg + "\n\n---\n" + fill_prompt, model=MODELS["phase2"])
                        fill_shots = parse_json_response(fill_raw)
                        if fill_shots and isinstance(fill_shots, list):
                            shots.extend(fill_shots)
                            print(f"  {label} Added {len(fill_shots)} fill shot(s)", flush=True)
                        else:
                            print(f"  {label} Fill shot generation failed — continuing with gaps", flush=True)

                        # Re-check distribution after fill
                        dist_gaps2, _ = validate_shot_distribution(shot_map, shots)
                        if dist_gaps2:
                            print(f"  {label} WARNING: {len(dist_gaps2)} gaps remain after fill", flush=True)
                    elif gap_sentences:
                        print(f"  {label} WARNING: Distribution gaps remain after retries", flush=True)

                if dist_dumps:
                    dump_info = []
                    for si, count, act in dist_dumps:
                        sentence = shot_map[si - 1].get("sentence", "")[:100]
                        dump_info.append(f"Sentence {si} got {act} shots (planned {count}): \"{sentence}\"")
                    print(f"  {label} WARNING: {len(dist_dumps)} sentence(s) have excess shots: {'; '.join(dump_info)}", flush=True)

            print(f"  {label} OK — {len(shots)} shots, validation passed")
            return shots

        print(f"  {label} Validation: {len(errors)} errors")
        for e in errors[:5]:
            print(f"    - {e}")
        if len(errors) > 5:
            print(f"    ... and {len(errors) - 5} more")

        if attempt < max_retries:
            error_list = "\n".join(f"- {e}" for e in errors)
            current_user_msg = (
                user_msg + f"\n\n---\nFIX THESE VALIDATION ERRORS, then return the corrected JSON:\n\n"
                f"{error_list}\n\nReturn ONLY the corrected JSON object. No prose."
            )

    print(f"  {label} FAILED after {max_retries + 1} attempts")
    return None


# ── Pass 1: Shot Map ─────────────────────────────────────────────────────────

SHOT_MAP_PROMPT_TEMPLATE = """You are a shot planner for a true crime documentary published on YouTube.

This documentary lives on YouTube — viewers have competing content one scroll away and will abandon
a boring shot in seconds. Every shot must be visually compelling enough to hold a YouTube audience.
Plan shots that have tension, interaction, scale, or physical action. A figure standing alone in a room
is dead air. Plan scenes where people are doing things, reacting to each other, or where the environment
itself communicates the stakes.

Read the narration text below and produce a SHOT MAP — a sentence-by-sentence plan
that commits to how many shots each sentence gets and what each shot shows.

There is no target range. Plan exactly as many shots as the content demands — no more, no fewer.

RULES:
- Every sentence needs at least 1 shot. No skipping.
- MOST sentences → 1 shot. This is the default. Only expand if truly needed.
- COMPLEX sentence (2 clearly distinct visual subjects) → 2 shots
- LIST of distinct visual items → 1 shot per item, BUT only if they are visually
  distinct objects that cannot share a frame. "Diamonds. Gold bars. Cash. Bonds. Watches." = 5 shots.
  "the correct combination and the correct key" = 1 shot (single action).
- Short punchy sentences back to back (e.g. "The vault door is open." + "Three tons of steel.")
  can often share a single shot if they describe the same visual moment from the same angle.
- Abstract/thesis sentences still need a shot — make them visual.
- Do NOT pad with extra shots to hit a number. Do NOT compress shots to stay under a number.
  Let the visual content of each sentence determine the count.

EXACT NUMBERS RULE:
- When the narration states a specific count (twenty-two surveillance teams, forty agents,
  six vehicles, a hundred suspects), the shot description MUST reflect that scale.
- "Twenty-two surveillance teams" → plan a WIDE shot showing many figures spread across a space.
  NOT a medium shot of two people. The number in the script is not decoration — it is the shot.
- Use "wide shot showing [N] figures" or "establish_wide with crowd of [N]" in your shot description.
- CROWD-COUNT RULE (MANDATORY): Any sentence stating a count of 10 or more people, vehicles,
  or discrete objects gets its own DEDICATED WIDE SHOT showing the actual count. This shot
  cannot share a frame with other content in the sentence. "Twenty men" = one crowd wide,
  plus separate shots for everything else in the sentence. Apply mechanically — if the count
  is ≥ 10, split the count into its own shot.

MULTI-ELEMENT SENTENCE RULE:
If a sentence contains elements from 3 OR MORE of these categories, each element gets its own shot:
  (A) Time span: days, weeks, months, years, "over the course of", "spent X years"
  (B) Headcount ≥ 5: five agents, twenty men, twelve banks
  (C) Physical process: construction, assembly, or extended labor verbs only —
      dug, built, assembled, wired, tunneled, printed, forged, welded, excavated, erected.
      NOT ordinary action verbs (walks, sits, writes, stamps) — those are single-scene actions.
  (D) Geographic scope: beneath Nice, across the border, inside the vault,
      through three countries, from Paris to Marseille
EXAMPLES:
- "Two months, twenty men, eight meters of hand-dug tunnel beneath Nice."
  Hits A (two months) + B (twenty men) + C (hand-dug) + D (beneath Nice) = 4 categories.
  → 4 shots: time-passage shot, crowd wide of twenty men, tunnel-dig close/medium, sewer geography wide.
- "He spent two months moving money through three banks."
  Hits A (two months) + B (three banks — but < 5) + D (three banks as geography).
  → B fails the ≥5 threshold; effectively 2 categories (A + D). Use judgment.
- "Twenty men dug a tunnel."
  Hits B (twenty men) + C (dug). 2 categories. Consider splitting if they need different shot scales
  (crowd wide vs. tunnel action close) — here they do, so split into 2 shots.
TWO CATEGORIES → use judgment: split if the two elements require different shot scales
(wide + close, exterior + interior). Do not split if they genuinely share a frame
(a figure in a sewer with a calendar = time + geography in one shot).
ONE CATEGORY → default 1 shot.
This rule OVERRIDES "MOST sentences → 1 shot" when 3+ categories are present.

CONVERSATION CLUSTER RULE:
- When the cluster describes a meeting, negotiation, pitch, or any scene where people are
  communicating, the MAJORITY of shots must show FIGURES SEATED AT THE TABLE from different
  camera angles — not documents. The visual story is in the PEOPLE communicating, not the paper.
- Plan at most 2 document/object insert shots per conversation cluster. Every other shot
  must show at least one figure.
- Vary the camera position for each conversation shot: head-of-table wide, side angle two-shot,
  over-shoulder, reverse medium, low-angle looking up, high-angle looking down. The same
  conversation covered from 5 different positions = 5 visually distinct shots.

SHOT VARIETY RULE:
- When the same subject (person, object, or location) appears in more than one shot, each
  shot must use a distinct camera position — vary the axis, height, or distance class.
- Two shots of the same figure from the same angle at the same scale = one shot planned twice. Plan a different angle instead.
- Same location appearing twice: the second shot must be from a different position (side vs. head-on, low vs. eye-level).
- A focal length change alone (50mm → 85mm, same axis) is a scale build — acceptable for close-up progression, not a substitute for a new angle.

EXPOSITORY NARRATION RULE:
- If a sentence describes a character's background, history, or world BEFORE they arrive
  at the current scene — show them IN THE LOCATION THE NARRATION DESCRIBES, not the cluster's
  primary scene location.
- Background about their criminal world → show them in that environment with the relevant figures.
- Background about their professional life → show them operating in that world.
- The character IS in the shot — they just haven't arrived at the scene location yet.
- For the location tag: use the best match from LOCATION REFERENCE.
  If no location matches exactly, use the closest approximation that captures the same
  TYPE of space (a financial office, a street exterior, a generic interior).
  If nothing approximates it, use any neutral interior — but the character is still present
  in that context. Never drop the character and substitute a disembodied hand shot
  just because the exact location is not in the reference list.

Return ONLY valid JSON in this format — no prose, no markdown fences:

{{"shot_map": [
  {{"sentence": "The exact sentence from the script.", "shot_count": 2, "shots": ["brief description of shot 1", "brief description of shot 2"]}}
]}}

Every sentence from the narration must appear in the shot_map. Do not merge sentences.
Do not add sentences that aren't in the narration.
"""

# Sanity-check thresholds — diagnostic only, not enforced constraints
SHOT_MAP_WARN_LOW  = 3   # flag clusters with fewer shots (probably should be merged)
SHOT_MAP_WARN_HIGH = 35  # flag clusters with more shots (probably should be split)


def generate_shot_map(cluster_text, cluster_id, director_key_shots=None, cluster_dict=None):
    """Pass 1: LLM reads the script and commits to shot counts per sentence."""
    label = f"[{cluster_id}]"

    word_count = len(cluster_text.split())
    print(f"  {label} Shot map pass (pass 1, {word_count} words — no range constraint)...", flush=True)

    prompt = SHOT_MAP_PROMPT_TEMPLATE
    user_msg = f"NARRATION:\n{cluster_text}"

    # Inject cluster context so Phase 1 knows which characters are relevant
    # and what the scene location is — critical for distinguishing expository
    # background sentences from active scene sentences.
    if cluster_dict:
        loc_tag   = cluster_dict.get("location_tag", "")
        cast_str  = cluster_dict.get("cast_tags", "")
        name      = cluster_dict.get("name", "")
        ctx_lines = ["\n\nCLUSTER CONTEXT (use to plan shot types — do not invent details):"]
        ctx_lines.append(f"  Cluster name: {name}")
        ctx_lines.append(f"  Scene location: {loc_tag} — only use for shots where characters are PHYSICALLY IN THIS SPACE.")
        if cast_str:
            ctx_lines.append(f"  Cast members relevant to this cluster: {cast_str}")
            ctx_lines.append(
                f"  IMPORTANT: If the narration describes a character's background or world"
                f" BEFORE they arrive at {loc_tag or 'the scene location'}, show them in the"
                f" location the narration describes — NOT in {loc_tag or 'the scene location'}."
                " Background about their criminal world → show them in that environment."
                " Background about their professional life → show them operating in that world."
                " Use the best-matching location from the reference list. If no exact match,"
                " use the closest approximation (same type of space). If nothing fits,"
                " use any neutral interior — but keep the character present."
                " Never drop the character and substitute a disembodied hand shot."
                f" They only appear in {loc_tag or 'the scene location'} when the script"
                " physically places them there."
            )
        user_msg += "\n".join(ctx_lines)

    # Seed director key shots into Phase 1 so they're incorporated naturally,
    # not treated as optional add-ons at the end of Phase 2.
    if director_key_shots:
        ks_lines = ["\n\nDIRECTOR-REQUIRED SHOTS (must be incorporated into your shot map):"]
        ks_lines.append("Assign each to the sentence it best illustrates. Do not append them at the end.")
        for ks in director_key_shots:
            desc = ks.get("description", "")
            role = ks.get("role", "")
            fn   = ks.get("narrative_function", "")
            ks_lines.append(f"- {desc} (shot_role: {role}) — why: {fn}")
        user_msg += "\n".join(ks_lines)

    raw = call_claude(prompt, user_msg, model=MODELS["phase1"])

    # Parse JSON
    text = raw.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[1] if "\n" in text else text[3:]
        if text.endswith("```"):
            text = text[:-3]
        text = text.strip()
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1:
        text = text[start:end + 1]
    try:
        data = json.loads(text)
        shot_map = data.get("shot_map", [])
    except json.JSONDecodeError:
        print(f"  {label} Shot map JSON parse failed — falling back to single-pass")
        return None

    if not shot_map:
        print(f"  {label} Shot map empty — falling back to single-pass")
        return None

    # Validate: every entry needs sentence, shot_count, shots
    total_shots = 0
    for entry in shot_map:
        sc = entry.get("shot_count", 0)
        shots_list = entry.get("shots", [])
        if len(shots_list) != sc:
            entry["shot_count"] = len(shots_list)
            sc = len(shots_list)
        total_shots += sc

    # Validation loop: fix zero-coverage only (no range constraint), up to 2 retries
    for _retry in range(2):
        zero_coverage = [e for e in shot_map if e.get("shot_count", 0) == 0]

        if not zero_coverage:
            break  # All good

        print(f"  {label} Shot map issues: 0-coverage — retrying")

        retry_msg = (
            user_msg + "\n\n---\nFIX THESE ISSUES:\n\n"
            "THESE SENTENCES HAD 0 SHOTS — every sentence needs at least 1:\n"
            + "\n".join(f'- "{e["sentence"]}"' for e in zero_coverage)
            + "\n\nReturn the corrected shot_map JSON."
        )
        raw2 = call_claude(prompt, retry_msg, model=MODELS["phase1"])
        text2 = raw2.strip()
        if text2.startswith("```"):
            text2 = text2.split("\n", 1)[1] if "\n" in text2 else text2[3:]
            if text2.endswith("```"):
                text2 = text2[:-3]
            text2 = text2.strip()
        s2 = text2.find("{")
        e2 = text2.rfind("}")
        if s2 != -1 and e2 != -1:
            text2 = text2[s2:e2 + 1]
        try:
            data2 = json.loads(text2)
            shot_map = data2.get("shot_map", shot_map)
            total_shots = sum(e.get("shot_count", len(e.get("shots", []))) for e in shot_map)
        except json.JSONDecodeError:
            break  # Can't parse, use what we have

    print(f"  {label} Shot map: {len(shot_map)} sentences → {total_shots} shots planned")

    # Sanity check — diagnostic only, not enforced
    if total_shots < SHOT_MAP_WARN_LOW:
        print(f"  [{cluster_id}] WARNING: only {total_shots} shots planned — cluster may be too small to stand alone (consider merging with adjacent cluster)")
    elif total_shots > SHOT_MAP_WARN_HIGH:
        print(f"  [{cluster_id}] WARNING: {total_shots} shots planned — cluster may be too large (consider splitting into sub-clusters)")

    return shot_map


# ── Shot Briefs: pre-assembled data injected per shot in the approved shot map ─
# Removes the recall burden from the LLM — wardrobe, location terms, scale, and lighting
# are printed at the point of generation so the LLM reads locked data, not distant context.

def _extract_location_anchor(loc_tag, loc_db):
    """Return the first sentence of the location description for verbatim injection."""
    loc = loc_db.get(loc_tag, {})
    desc = loc.get("description", "")
    if not desc:
        return ""
    period_idx = desc.find(".")
    if 0 < period_idx < 220:
        return desc[:period_idx + 1].strip()
    return desc[:220].rstrip()


def _infer_shot_scale(description):
    """Infer scale, focal_mm, role hint, and composition note from shot description keywords.

    Returns (scale_label, focal_mm_str, role_hint, composition_note).
    The LLM may override these suggestions — they are guidance, not constraints.
    """
    desc = (description or "").lower()

    # Entry/arrival — follow the figure in, don't repeat the wide
    if any(k in desc for k in ("enters", "walks into", "arrives", "steps into",
                                "approaches the", "walks toward", "entering")):
        return (
            "MEDIUM FOLLOW", "50", "character_medium",
            "Follow the figure entering — camera tracks them into the space. "
            "The location is already established. Do not use wide.",
        )

    # Static single figure — tighten to show internal state
    _static_words = ("stands", "watches", "waits", "stares", "holds", "sits",
                     "remains", "pauses", "thinks", "considers", "listens",
                     "seated", "standing still", "motionless", "frozen")
    if any(w in desc for w in _static_words) and not any(
        w in desc for w in ("crowd", "group", "multiple", "several", "team", "figures")):
        return (
            "CLOSE (85mm)", "85", "character_reaction",
            "Static single figure — tighten to show internal state. The room isn't contributing.",
        )

    # Dynamic movement — widen to give motion room
    _dynamic_words = ("runs", "moves across", "crosses", "carries", "drives",
                      "chases", "flees", "rushes", "sprints", "marches",
                      "running", "racing", "charging", "climbing")
    if any(w in desc for w in _dynamic_words):
        return (
            "MEDIUM-WIDE (35mm)", "35", "action_wide",
            "Dynamic movement — widen to give motion room through the space. "
            "PACKED FRAMING (DEFAULT): the subject must FILL the frame vertically at 40–60% of frame "
            "height. Achieve this with NEAR-FOREGROUND PLACEMENT + wide lens, NOT by putting the camera "
            "physically close. Compose the scene with real depth: subject in the near foreground band "
            "of a deep scene; mid-ground extending behind; far background going into atmospheric depth "
            "and soft focus. The wide lens makes the near subject proportionally dominant even when "
            "camera is several meters away. Camera at figure height (eye-level or below). "
            "CROPPING IS ENCOURAGED — feet cut off at bottom edge, heads cropped at top edge, elbows/hips "
            "cut at frame sides to keep the subject LARGE in the frame. Minimal headroom; push the subject "
            "up into the upper third. The goal is a wide that still feels intimate because the subject "
            "is never a tiny speck in a vast space. "
            "OVERRIDE: the director's camera_philosophy overrides this default ONLY when it EXPLICITLY "
            "specifies distant, observational, surveillance POV, locked-off symmetric, corner-of-ceiling, "
            "or architectural-vantage framing. Vague mood words alone ('cold', 'clinical', 'detached', "
            "'tense') do NOT override — they describe emotion, not framing.",
        )

    if any(k in desc for k in ("aerial", "drone", "high above", "bird", "overhead view")):
        return (
            "AERIAL", "null", "aerial_wide",
            "Subject at lower-third height. Horizon at 1/3 from top. No figures at altitude.",
        )
    if any(k in desc for k in ("macro", "object insert", "close-up of object", "document close",
                                "insert shot", "prop close", "extreme close-up")):
        return (
            "CLOSE-UP WITH FIGURE", "85mm", "character_reaction",
            "Show a figure interacting with the object — hands handling, examining, or holding it. "
            "The object is prominent but a figure must be present. Never an isolated object shot.",
        )
    if any(k in desc for k in ("reaction", "emotion", "tight close", "close-up of figure",
                                "85mm", "portrait shot")):
        return (
            "CLOSE (85mm)", "85", "character_reaction",
            "Subject fills 60-70% of frame height. Forehead to mid-chest. Head slightly below center.",
        )
    if any(k in desc for k in ("medium wide", "medium-wide", "35mm", "two figure",
                                "group shot", "pair of")):
        return (
            "MEDIUM-WIDE (35mm)", "35", "character_medium or action_wide",
            "Two subjects at 40-60% frame height. Side-by-side or slight depth separation.",
        )
    if any(k in desc for k in ("wide", "establishing", "establish", "panoram", "crowd",
                                "exterior view", "environment", "geography", "cityscape")):
        return (
            "WIDE (24mm)", "24", "establish_wide or action_wide",
            "PACKED FRAMING (DEFAULT): the subject must FILL the frame vertically at 40–60% of frame "
            "height. Achieve this with NEAR-FOREGROUND PLACEMENT + wide lens, NOT by putting the camera "
            "physically close. Compose the scene with real depth: subject in the near-foreground band "
            "(front third of the spatial depth) of a deep scene; mid-ground extending behind; far "
            "background going into atmospheric depth and soft focus. The wide 24mm lens makes the near "
            "subject proportionally dominant even when camera is 3–8m away. Camera at figure height "
            "(eye-level or below), NOT elevated or pulled back to architectural-survey distance. "
            "CROPPING IS ENCOURAGED — feet cut off at bottom edge, heads cropped at top edge, elbows/hips "
            "cut at frame sides to keep the subject LARGE in the frame. Minimal headroom; push the subject "
            "up into the upper third. No empty sky/ceiling dominating the top of the frame. "
            "Background figures stay visible and sized — never shrink to tiny specks. "
            "The goal: a wide that still feels intimate because the subject is the front of a deep scene, "
            "not a figure lost in a vast space. Competitor reference is dominant — foreground figures at "
            "head-to-knees scale, environment extending into depth behind them. "
            "EXCEPTIONS: "
            "(1) aerial_wide shots (drone altitude — stay elevated and distant, figures small is correct). "
            "(2) Deliberate God's-eye overheads used for institutional scale or the 'machine' motif "
            "— those shots earn their distance through narrative purpose. "
            "(3) Director's camera_philosophy or key-shot description that EXPLICITLY specifies "
            "distant, observational, surveillance POV, locked-off symmetric, corner-of-ceiling, "
            "or architectural-vantage framing. Vague mood words alone ('cold', 'clinical', "
            "'detached', 'tense') do NOT override this rule — they describe emotion, not framing. "
            "The director must name a specific distant/observational vantage to override.",
        )
    if any(k in desc for k in ("medium", "50mm", "single figure", "one figure")):
        return (
            "MEDIUM (50mm)", "50", "character_medium",
            "Subject occupies 40-60% of frame height. Head space above. Slight off-center placement.",
        )
    # Default
    return (
        "MEDIUM (50mm)", "50", "character_medium",
        "Subject occupies 40-60% of frame height. Head space above. Slight off-center placement.",
    )


def _resolve_color_lock(loc_tag, lighting_mood, loc_db):
    """Resolve location color lock — material palette + light response for the active mood.

    Returns dict with 'material_palette' and 'light_response' strings, or None if no lock defined.
    The light_response is selected by matching the lighting_mood key against the location's
    light_response dict. Falls back to first available response if no exact match.
    """
    locations = loc_db if isinstance(loc_db, list) else loc_db.get("locations", [])
    loc = None
    for l in locations:
        if l.get("tag") == loc_tag:
            loc = l
            break
    if not loc:
        return None

    lock = loc.get("color_lock")
    if not lock:
        return None

    material = lock.get("material_palette", "")
    responses = lock.get("light_response", {})
    if not responses:
        return {"material_palette": material, "light_response": ""}

    # Try to match lighting_mood key or a substring match
    mood_key = (lighting_mood or "").lower().strip()
    # Direct match
    if mood_key in responses:
        return {"material_palette": material, "light_response": responses[mood_key]}
    # Partial match — e.g. "fluorescent_institutional" matches a key containing "fluorescent"
    for key, val in responses.items():
        if key in mood_key or mood_key in key:
            return {"material_palette": material, "light_response": val}
    # Fallback to first response
    first_key = next(iter(responses))
    return {"material_palette": material, "light_response": responses[first_key]}


def _resolve_lighting_phrase(lighting_mood, enums):
    """Resolve a lighting_mood key to its descriptive phrase from state_enums.json notes."""
    lm = (enums or {}).get("lighting_mood", {})
    notes = lm.get("notes", {}) if isinstance(lm, dict) else {}
    return notes.get(lighting_mood, lighting_mood or "")


def _format_ambient_population(ambient_pop):
    """Format ambient population for brief injection with scale-based count guidance.

    Returns a list of lines. Handles three states:
    - ambient_pop is a dict → populate with scale-based rules
    - ambient_pop is None → deliberately empty (director's choice)
    - Not called at all → no director's note for this location
    """
    if ambient_pop is None:
        return ["  AMBIENT FIGURES: None — this scene is deliberately empty. State 'No figures visible.'"]

    desc     = ambient_pop.get("description", "")
    cr       = ambient_pop.get("count_range", [2, 4])
    min_c    = cr[0] if isinstance(cr, list) else cr
    max_c    = cr[1] if isinstance(cr, list) else (cr + 2)
    wardrobe = ambient_pop.get("wardrobe", "")
    placement = ambient_pop.get("placement", "background positions")

    return [
        f"  AMBIENT POPULATION (director-mandated background figures):",
        f"    {desc}",
        f"    Wardrobe: {wardrobe}",
        f"    Placement: {placement}",
        f"  Count by shot scale:",
        f"    WIDE (establish_wide, action_wide): {min_c}-{max_c} figures — describe all explicitly with full mannequin prefix + wardrobe",
        f"    MEDIUM (character_medium): 2-3 nearest in soft focus, mid-ground",
        f"    CLOSE/REACTION (character_reaction): 0-1 figures, heavily blurred at frame edge",
        f"    OBJECT INSERT / AERIAL: no background figures",
        f"  Count rule: EXACTLY [named cast in this shot + background for scale] total figures in content_prompt",
    ]


def build_shot_briefs(shot_map, cluster_dict, loc_db, cast_db, enums, directors_notes=None):
    """Build a flat list of brief dicts — one per shot, in shot_map order.

    Each brief carries locked wardrobe, exact location terms, inferred scale, lighting phrase,
    composition note, and director's visual state + ambient population for this cluster.
    Injected per-shot so the LLM reads all locked data at the point of generation.
    """
    cluster_id    = cluster_dict.get("cluster_id", "")
    loc_tag       = cluster_dict.get("location_tag", "")
    lighting_mood = cluster_dict.get("lighting_mood", "")
    lighting_phrase = _resolve_lighting_phrase(lighting_mood, enums)
    cast_tags = [t.strip() for t in cluster_dict.get("cast_tags", "").split(",") if t.strip()]
    loc_anchor = _extract_location_anchor(loc_tag, loc_db)

    # Resolve location color lock — material palette + light response for this mood
    color_lock = _resolve_color_lock(loc_tag, lighting_mood, loc_db)

    # Director's notes for this cluster + location
    cluster_notes = (directors_notes or {}).get(cluster_id, {})
    loc_overrides = cluster_notes.get("location_overrides", {})
    loc_override  = loc_overrides.get(loc_tag, {})
    visual_state  = loc_override.get("visual_state", "")
    camera_phil   = loc_override.get("camera_philosophy", "")
    # "ABSENT" sentinel: key not present means no director's note
    # None (explicit null) means deliberately empty
    ambient_raw   = loc_override.get("ambient_population", "ABSENT")
    ambient_lines = [] if ambient_raw == "ABSENT" else _format_ambient_population(ambient_raw)

    # Figure coverage strategy — for clusters with large groups (4+)
    figure_coverage = cluster_notes.get("figure_coverage")

    # Scale arc — director's intended scale progression for this cluster
    scale_arc = cluster_notes.get("scale_arc", "")

    wardrobe_map = {}  # tag → (name, wardrobe_string)
    for tag in cast_tags:
        char = cast_db.get(tag, {})
        if char:
            wardrobe_map[tag] = (char.get("name", tag), char.get("wardrobe", ""))

    briefs = []
    prev_scale = None
    prev_role = None
    for entry in shot_map:
        for desc in entry.get("shots", []):
            scale_label, focal_mm, role_hint, composition = _infer_shot_scale(desc)
            briefs.append({
                "scale": scale_label,
                "focal_mm": focal_mm,
                "role_hint": role_hint,
                "composition": composition,
                "loc_tag": loc_tag,
                "loc_anchor": loc_anchor,
                "lighting_phrase": lighting_phrase,
                "color_lock": color_lock,
                "wardrobe_map": wardrobe_map,
                "visual_state": visual_state,
                "camera_phil": camera_phil,
                "ambient_lines": ambient_lines,
                "figure_coverage": figure_coverage,
                "prev_scale": prev_scale,
                "prev_role": prev_role,
                "scale_arc": scale_arc,
            })
            prev_scale = scale_label
            prev_role = role_hint

    return briefs


def _resolve_callback_references(callbacks, existing_rows, current_cluster_id=None):
    """Extract referenced cluster IDs from callback text and return matching content_prompts.

    Skips self-references (current cluster) and filters shots by keyword overlap
    with the callback description to return only the most relevant shots.

    Returns a dict: callback_text → list of (cluster_id, shot_id, content_prompt) tuples.
    """
    if not callbacks or not existing_rows:
        return {}

    # Index existing rows by cluster for fast lookup
    by_cluster = {}
    for row in existing_rows:
        cid = row.get("scene_cluster_id", "")
        if cid and row.get("content_prompt", "").strip():
            by_cluster.setdefault(cid, []).append(row)

    result = {}
    for cb in callbacks:
        refs = re.findall(r'\bC(\d+)\b', cb)
        if not refs:
            continue
        # Extract descriptive keywords from callback for relevance filtering
        cb_lower = cb.lower()
        cb_keywords = set(re.findall(r'\b[a-z]{4,}\b', cb_lower))

        matched_shots = []
        seen_cids = set()
        for ref_num in refs:
            ref_cid = f"C{ref_num}"
            if ref_cid == current_cluster_id or ref_cid in seen_cids:
                continue
            seen_cids.add(ref_cid)
            cluster_rows = by_cluster.get(ref_cid, [])
            if not cluster_rows:
                continue
            # Score each shot by keyword overlap with callback text
            scored = []
            for row in cluster_rows:
                prompt_lower = row["content_prompt"].lower()
                prompt_words = set(re.findall(r'\b[a-z]{4,}\b', prompt_lower))
                overlap = len(cb_keywords & prompt_words)
                scored.append((overlap, row))
            # Return top 2 most relevant shots per referenced cluster
            scored.sort(key=lambda x: x[0], reverse=True)
            for _, row in scored[:2]:
                matched_shots.append((
                    ref_cid,
                    row.get("id", ""),
                    row["content_prompt"].strip(),
                ))
        if matched_shots:
            result[cb] = matched_shots
    return result


def format_shot_map_for_generation(shot_map, shot_briefs=None,
                                    director_cluster_notes=None, director_key_shots=None,
                                    existing_rows=None, current_cluster_id=None):
    """Format the approved shot map as instructions for the generation pass.

    director_cluster_notes: dict for this cluster from directors_notes.json (cluster_mood, etc.)
    director_key_shots: list of mandatory shots from directors_notes.json key_shots
    shot_briefs: flat list built by build_shot_briefs — injected as [BRIEF] per shot
    existing_rows: manifest rows for previously generated clusters (used to resolve visual callbacks)
    current_cluster_id: this cluster's ID (used to skip self-references in callbacks)
    """
    lines = [""]

    # Inject cluster-level director notes before the shot map
    if director_cluster_notes:
        mood = director_cluster_notes.get("cluster_mood", "")
        if mood:
            lines.append("DIRECTORIAL INTENT FOR THIS CLUSTER:")
            lines.append(f"  {mood}")
            lines.append("  Every shot in this cluster must serve this emotional intent.")
            lines.append("")
        callbacks = director_cluster_notes.get("visual_callbacks", [])
        if callbacks:
            resolved_refs = _resolve_callback_references(callbacks, existing_rows, current_cluster_id)
            lines.append("VISUAL CALLBACKS (these shots must rhyme with other clusters):")
            for cb in callbacks:
                lines.append(f"  - {cb}")
                if cb in resolved_refs:
                    lines.append(f"    REFERENCE SHOTS (replicate this visual language):")
                    for ref_cid, ref_id, ref_prompt in resolved_refs[cb]:
                        lines.append(f"      [{ref_cid} shot {ref_id}]: {ref_prompt}")
            lines.append("")

    lines += [
        "APPROVED SHOT MAP (MANDATORY — you MUST follow this exactly):",
        "The shot map below was pre-approved. You must generate EXACTLY the number of shots",
        "listed for each sentence. Do not combine, skip, or compress.",
        "CRITICAL: Each shot in your output JSON MUST include a 'sentence_index' field matching",
        "the sentence number it was planned for. This is how we verify coverage.",
        "",
    ]
    running_total = 0
    for si, entry in enumerate(shot_map, 1):
        sentence = entry.get("sentence", "")
        sc = entry.get("shot_count", len(entry.get("shots", [])))
        shots = entry.get("shots", [])
        lines.append(f'Sentence {si}: "{sentence}"')
        lines.append(f"  → {sc} shot(s):")
        for i, desc in enumerate(shots, 1):
            brief = shot_briefs[running_total] if shot_briefs and running_total < len(shot_briefs) else None
            running_total += 1
            lines.append(f"    Shot {running_total}: {desc}")
            if brief:
                lines.append(f"      [BRIEF]")
                lines.append(f"        Scale: {brief['scale']} | suggested role: {brief['role_hint']} | focal_length_mm: {brief['focal_mm']}")
                lines.append(f"        Composition: {brief['composition']}")
                if brief.get("prev_scale"):
                    lines.append(f"        Previous shot: {brief['prev_scale']} ({brief['prev_role']}) → VARY the scale. Do not repeat {brief['prev_scale']}.")
                else:
                    lines.append(f"        This is the OPENING shot of the cluster.")
                if brief.get("scale_arc"):
                    lines.append(f"        SCALE ARC: {brief['scale_arc']}")
                if brief.get("visual_state"):
                    lines.append(f"        Visual state (what the room looks like in THIS scene): {brief['visual_state']}")
                if brief.get("camera_phil"):
                    lines.append(f"        Camera philosophy: {brief['camera_phil']}")
                if brief["loc_anchor"]:
                    lines.append(f"        Location (copy these exact terms verbatim — no paraphrasing): {brief['loc_anchor']}")
                if brief.get("color_lock"):
                    lines.append(f"        LOCATION COLOR LOCK (use these exact colors — do not invent new ones):")
                    lines.append(f"          Materials: {brief['color_lock']['material_palette']}")
                    lines.append(f"          Light response: {brief['color_lock']['light_response']}")
                    lines.append(f"        (Write a per-shot Light distribution line using ONLY the colors above — describe where light falls in this composition)")
                elif brief["lighting_phrase"]:
                    lines.append(f"        Lighting sources available: {brief['lighting_phrase']}")
                    lines.append(f"        (Write a per-shot Light distribution line using ONLY these sources — describe light shape specific to this composition)")
                if brief["wardrobe_map"]:
                    lines.append(f"        FIGURE BLOCKS — paste each block into your content_prompt. Replace ONLY the [ACTION] placeholder:")
                    for tag, (name, wardrobe) in brief["wardrobe_map"].items():
                        lines.append(f"          {tag} ({name}):")
                        lines.append(f'            "ONE white faceless 3D rendered figure with smooth solid blank white head, [ACTION] — {wardrobe}"')
                        lines.append(f"            ↑ Replace [ACTION] with what this figure physically does in THIS shot. Do NOT modify anything else.")
                    n_cast = len(brief["wardrobe_map"])
                    if n_cast > 1:
                        lines.append(f"          FIGURE COUNT: Use 'EXACTLY {['ONE','TWO','THREE','FOUR','FIVE','SIX','SEVEN','EIGHT','NINE','TEN'][min(n_cast,10)-1]}' before the first figure block.")
                    lines.append(f"        AMBIENT/BACKGROUND figures (if needed):")
                    lines.append(f'            "white faceless 3D rendered figures, all with smooth solid blank white heads — [group wardrobe]"')
                    lines.append(f"        RULES:")
                    lines.append(f"          - Paste the figure blocks AS-IS. Only replace [ACTION].")
                    lines.append(f"          - NEVER rewrite figures as 'a server', 'a guard', 'a woman' — they are ALWAYS 'white faceless 3D rendered figure'.")
                    lines.append(f"          - Every figure must use the exact block above. No shortcuts, no paraphrasing.")
                for al in brief.get("ambient_lines", []):
                    lines.append(f"        {al}")
                fc = brief.get("figure_coverage")
                if fc:
                    if running_total == 1:
                        lines.append(f"        FIGURE COVERAGE: This is the establishing shot — show all {fc.get('total_group', '?')} figures. {fc.get('establish_shot', '')}")
                    else:
                        lines.append(f"        FIGURE COVERAGE: Show only figures actively described in this beat (1-3 max). {fc.get('action_shots', '')}")
                        lines.append(f"        Group presence (imply the rest): {fc.get('group_presence', '')}")
                lines.append(f"      [/BRIEF]")
        lines.append("")

    lines.append(f"TOTAL SHOTS REQUIRED: {running_total}")
    lines.append("If your output has fewer shots than this total, you have skipped something. Fix it.")
    lines.append("")
    # Closing checklist — last thing the LLM reads before generating. Acts as a
    # final gate against the atomic violations that keep slipping through the
    # 30K-char system prompt (head formula drop, missing wardrobe, shadow depth,
    # banned facial-feature words, lowercase cast tags, bare hand anatomy).
    lines.append("BEFORE RETURNING — verify every shot in the array against this checklist:")
    lines.append("  [ ] Every figure has the FULL head formula: 'white faceless 3D rendered figure")
    lines.append("      with smooth solid blank white head' — inline, one per figure, no shorthand")
    lines.append("      like 'smooth blank head' or 'faceless head'. Repeat for each figure in a group.")
    lines.append("  [ ] Every figure has TOP + BOTTOM wardrobe described (e.g. 'navy suit jacket,")
    lines.append("      grey trousers'), OR a full-body one-piece garment (coveralls, jumpsuit, dress,")
    lines.append("      robe). Close-ups exempt from bottom garment. Never describe a figure with no")
    lines.append("      clothing words — figures without wardrobe render naked.")
    lines.append("  [ ] Light distribution line includes BOTH where light pools AND where shadow falls,")
    lines.append("      using at least one of: 'near-black', 'deep charcoal', 'soft mid-grey',")
    lines.append("      'dense black', 'warm umber shadow', 'cool blue shadow', 'half-shadow'.")
    lines.append("      The shadow must relate to the lit area — not a generic add-on.")
    lines.append("  [ ] NO banned words anywhere in the prompt: face, facial, eyes, nose, mouth,")
    lines.append("      ears, eyelid, brow, cheek, chin, jawline, lips. The image model renders these")
    lines.append("      literally even in negation ('no facial features' still renders features).")
    lines.append("      Architectural uses are OK only in phrases like 'tunnel mouth', 'cave mouth',")
    lines.append("      'the mouth of the drain'.")
    lines.append("  [ ] 'fingers'/'thumb'/'knuckle'/'fingertip'/'palm'/'wrist' always preceded by")
    lines.append("      'smooth white 3D' (e.g. 'smooth white 3D fingers wrapping the handle').")
    lines.append("      Bare anatomy words render as realistic flesh tones.")
    lines.append("  [ ] cast_tags values in UPPER_CASE, matching exact tags from CAST REFERENCE")
    lines.append("      (e.g. 'SPAGGIARI', 'SEWER_CREW' — never 'spaggiari' or 'sewer_crew').")
    lines.append("")
    return "\n".join(lines)


# ── Pass 3.4: Auto-fix atomic violations ─────────────────────────────────────
# Runs BEFORE lint. Deterministic, regex-level fixes for word-level slips the
# LLM consistently makes — no LLM call needed. Reduces what reaches the lint
# retry, and when only atomic fixes were needed, skips the retry entirely.
#
# What's auto-fixable (deterministic, always safe):
#   - cast_tags case: "sewer_crew" → "SEWER_CREW" (when target tag exists in cast_db)
#   - bare hand anatomy: "fingers" → "smooth white 3D fingers" (when not already prefixed)
#   - banned facial-feature words: strip the word and collapse whitespace/punctuation
#     (architectural uses like "tunnel mouth" are preserved via masking)
#
# NOT auto-fixed (needs LLM judgment):
#   - shadow geography missing — requires scene-appropriate shadow language
#   - missing wardrobe — requires new content
#   - empty cast_tags when figures present — requires lookup + judgment
#   - "man"/"guard" without figure block — requires full rewrite
#
# Returns total count of fixes applied across all shots.

_HAND_ANATOMY_WORDS = r'fingers?|thumbs?|knuckles?|fingertips?|palms?|wrists?'
_FACIAL_FEATURE_WORDS = r'eyes?|nose|mouth|ears?|eyelid|brow|cheek|jawline?|lips?|chin|face|facial'
_ARCHITECTURAL_PREFIXES = r'tunnel|cave|river|drain|channel|sewer|passage|entrance|pit'


def auto_fix_atomic(shots, cast_db=None):
    """Apply deterministic pre-lint fixes to all shots. Returns total fix count."""
    total_fixes = 0
    cast_keys = set(cast_db.keys()) if cast_db else set()

    for shot in shots:
        cp = shot.get("content_prompt", "")

        # Fix 1: cast_tags case correction
        ct = (shot.get("cast_tags") or "").strip()
        if ct:
            parts = [t.strip() for t in ct.split(",") if t.strip()]
            fixed_parts = []
            changed = False
            for p in parts:
                up = p.upper()
                if up != p and up in cast_keys:
                    fixed_parts.append(up)
                    changed = True
                else:
                    fixed_parts.append(p)
            if changed:
                shot["cast_tags"] = ", ".join(fixed_parts)
                total_fixes += 1

        # Fix 2: bare hand anatomy → add "smooth white 3D" prefix
        # Use substitution callback to check preceding 15 chars for "3D"
        def _fix_hand(match):
            word = match.group(0)
            start = match.start()
            preceding = cp[max(0, start - 15):start]
            # Already prefixed with "3D" — leave alone
            if re.search(r'\b3D\s*$', preceding):
                return word
            # Also leave alone if preceded by "smooth white" (partial prefix)
            # — assume the LLM meant to write the full prefix
            return f"smooth white 3D {word.lower()}"

        new_cp = re.sub(
            r'\b(' + _HAND_ANATOMY_WORDS + r')\b',
            _fix_hand, cp, flags=re.IGNORECASE,
        )
        if new_cp != cp:
            total_fixes += 1
            cp = new_cp

        # Fix 3: strip banned facial-feature words (preserving architectural "mouth")
        # Step 3a: mask architectural uses so we don't strip them
        def _mask_arch(m):
            return m.group(0).replace('mouths', 'M0UTHS').replace('mouth', 'M0UTH')

        masked = re.sub(
            r'\b(' + _ARCHITECTURAL_PREFIXES + r')\s+mouths?\b',
            _mask_arch, cp, flags=re.IGNORECASE,
        )
        masked = re.sub(
            r'\bmouths?\s+of\s+(?:the\s+)?(?:' + _ARCHITECTURAL_PREFIXES + r')\b',
            _mask_arch, masked, flags=re.IGNORECASE,
        )
        # Also mask technical compounds already excluded by lint Rule 4
        masked = re.sub(r'\beye-\w+|\bbrow\w*line\b|\bforearms?\b|\bsurface\b|\binterface\b',
                        lambda m: m.group(0).replace('eye', 'EYE3').replace('brow', 'BROW3'),
                        masked, flags=re.IGNORECASE)

        # Step 3b: strip banned words
        stripped = re.sub(
            r'\b(' + _FACIAL_FEATURE_WORDS + r')\b',
            '', masked, flags=re.IGNORECASE,
        )
        # Step 3c: clean up whitespace, double spaces, orphan punctuation
        stripped = re.sub(r'\s{2,}', ' ', stripped)
        stripped = re.sub(r'\s+([,.;:])', r'\1', stripped)
        stripped = re.sub(r'([,;])\s*([,;])', r'\1', stripped)
        stripped = re.sub(r'\.\s*\.\s*', '. ', stripped)
        stripped = re.sub(r',\s*\.', '.', stripped)
        stripped = re.sub(r'\s+and\s+(?=[,.])', '', stripped, flags=re.IGNORECASE)
        stripped = re.sub(r'\s+with\s+(?=[,.])', '', stripped, flags=re.IGNORECASE)
        stripped = re.sub(r'\s+no\s+(?=[,.])', '', stripped, flags=re.IGNORECASE)
        # Step 3d: unmask architectural uses
        stripped = stripped.replace('M0UTH', 'mouth').replace('M0UTHS', 'mouths')
        stripped = stripped.replace('EYE3', 'eye').replace('BROW3', 'brow')

        if stripped != cp:
            total_fixes += 1
            cp = stripped

        shot["content_prompt"] = cp

    return total_fixes


# ── Pass 3.5: Programmatic lint — deterministic content_prompt quality checks ─
# Runs after Pass 2 (LLM generation) and before the LLM audit.
# Catches machine-verifiable violations that don't require LLM judgment.
# On violation: appends a corrections block to user_msg and retries once.

def lint_shots_content(shots, cluster_dict=None, population_anchor=None):
    """Check content_prompts for deterministic quality violations.

    Returns list of (shot_index_0based, [violation_strings]).
    Only catches rules that are unambiguously machine-checkable.

    population_anchor: optional (count, noun, phrase) tuple from _extract_population_anchor.
    When provided, Rule 22 enforces that wide shots reflect the stated group size.
    """
    lighting_mood = (cluster_dict or {}).get("lighting_mood", "")
    results = []

    for i, shot in enumerate(shots):
        prompt = shot.get("content_prompt", "")
        role = shot.get("shot_role", "")
        fl = shot.get("focal_length_mm")   # int or None from JSON
        cast_tags = (shot.get("cast_tags") or "").strip()
        violations = []

        # Normalise focal_length to int for comparisons (DB may return string)
        try:
            fl_int = int(float(fl)) if fl is not None and fl != "" else None
        except (ValueError, TypeError):
            fl_int = None

        # Rule 1: character_reaction must use 85mm
        if role == "character_reaction" and fl_int != 85:
            violations.append(
                f"character_reaction requires focal_length_mm=85, got {fl_int!r}. "
                "Change focal_length_mm to 85, or change shot_role to character_medium."
            )

        # Rule 2: aerial_wide must use null focal_length (drones = spherical, no fixed focal)
        if role == "aerial_wide" and fl_int is not None:
            violations.append(
                f"aerial_wide requires focal_length_mm=null, got {fl}."
            )

        # Rule 3: object_insert banned — flag if LLM still uses it
        if role == "object_insert":
            violations.append(
                "object_insert is banned. Change shot_role to character_medium or character_reaction "
                "and add a figure interacting with the object."
            )

        # Rule 3b: Head formula check — must mention blank/smooth head
        has_figure = bool(re.search(r'3D (rendered )?figure|3D mannequin', prompt, re.IGNORECASE))
        has_head_ref = bool(re.search(r'smooth blank head|smooth solid blank|faceless 3D', prompt, re.IGNORECASE))
        if has_figure and not has_head_ref:
            violations.append(
                "Missing head formula. Figures must include 'smooth blank head' or 'faceless 3D'."
            )

        # Rule 4: Facial feature words — model renders them even in negation
        # Exclude compound technical terms and architectural uses:
        #   - eye-level, eye-line, browline, forearm, surface, interface
        #   - tunnel mouth, cave mouth, river mouth, drain mouth, entrance/mouth of the X
        #     ('mouth' as an architectural opening — not a facial feature)
        _prompt_no_compounds = re.sub(
            r'\beye-\w+|\bbrow\w*line\b|\bforearms?\b|\bsurface\b|\binterface\b|'
            r'\b(tunnel|cave|river|drain|channel|sewer|passage|entrance|pit)\s+mouths?\b|'
            r'\bmouths?\s+of\s+(?:the\s+)?(?:tunnel|cave|river|drain|channel|sewer|passage)\b',
            '', prompt, flags=re.IGNORECASE
        )
        facial = re.findall(
            r'\b(eyes?|nose|mouth|ears?|eyelid|brow|cheek|jawline?|lips?|chin|face|facial)\b',
            _prompt_no_compounds, re.IGNORECASE
        )
        if facial:
            unique = list(dict.fromkeys(m.lower() for m in facial))
            violations.append(
                f"Banned head/body-part words found: {', '.join(unique)}. "
                "Remove ALL — use 'white faceless 3D figure with smooth blank head' only. "
                "The image model renders these nouns literally even when negated."
            )

        # Rule 5: Hand/finger anatomy words without mannequin prefix → realistic rendering
        # Catches: fingers, index finger, thumb, fingernail, knuckle, fingertip, palm, wrist
        hand_anatomy = re.findall(
            r'\b(index finger|middle finger|ring finger|little finger|pinky|thumb|fingernail|fingertip|knuckle|palm(?![-\s](?:down|up|facing|open|closed|flat|out|inward|outward))|wrist|fingers?)\b',
            prompt, re.IGNORECASE
        )
        if hand_anatomy:
            # Allow if preceded by "3D" (e.g. "smooth white 3D fingers")
            bad = [m for m in hand_anatomy
                   if not re.search(r'3D\s+' + re.escape(m), prompt, re.IGNORECASE)]
            if bad:
                unique_bad = list(dict.fromkeys(m.lower() for m in bad))
                violations.append(
                    f"Human hand anatomy words used without '3D' prefix: {', '.join(unique_bad)}. "
                    "Use only 'smooth white 3D fingers', 'smooth white 3D right/left hand'. "
                    "Remove fingernail, knuckle, index finger, thumb, fingertip — describe the hand action instead."
                )

        # Rule 6: Cast tags present → must have figure count prefix OR busy-environment language
        # Exclude NARRATOR_HANDS (hands-only cast member, no figure count needed)
        non_hand_tags = [
            t.strip() for t in cast_tags.split(",")
            if t.strip() and t.strip().upper() != "NARRATOR_HANDS"
        ]
        _NUM_WORDS = r'(ONE|TWO|THREE|FOUR|FIVE|SIX|SEVEN|EIGHT|NINE|TEN|\d+)'
        _has_exact_count = re.search(
            r'\b(EXACTLY\s+' + _NUM_WORDS + r'|ONE)\s+white\s+faceless\s+3D', prompt, re.IGNORECASE
        )
        _has_busy_env = re.search(
            r'\b(busy|crowded|populated|multiple|several)\s+white\s+faceless\s+3D', prompt, re.IGNORECASE
        )
        if non_hand_tags and not _has_exact_count and not _has_busy_env:
            violations.append(
                "cast_tags non-empty but content_prompt lacks figure count. "
                "For 1-4 figures: 'EXACTLY [N] white faceless 3D rendered figures'. "
                "For 5+: 'busy/crowded/multiple white faceless 3D rendered figures'."
            )

        # Rule 6b: "burns" word triggers fire rendering — use "visible" or "displayed" instead
        if re.search(r'\bburns?\b', prompt, re.IGNORECASE):
            violations.append(
                "'burns' or 'burn' found in content_prompt — image model renders this as fire/flame. "
                "Replace with 'visible', 'displayed', or 'shown' (e.g. 'Timestamp visible in lower-right corner')."
            )

        # Rule 6b: Figures in content_prompt but empty cast_tags — likely missed cast member assignment
        if not cast_tags.strip():
            _has_figures_in_prompt = bool(re.search(
                r'EXACTLY\s+\w+\s+white\s+faceless|white\s+faceless\s+3D\s+rendered\s+figure',
                prompt, re.IGNORECASE
            ))
            if _has_figures_in_prompt:
                violations.append(
                    "Content prompt describes figures but cast_tags is empty. "
                    "If any figure matches a cast member by role, wardrobe, or description, "
                    "add their tag to cast_tags. Use empty cast_tags ONLY when ALL figures "
                    "are truly anonymous background characters."
                )

        # Rule 6b2: Human description WITHOUT mannequin language — will render as real human
        _has_human_words = bool(re.search(
            r'\b(server|guard|officer|prisoner|worker|soldier|bartender|waitress|waiter|nurse|doctor|judge|lawyer|woman|man|boy|girl|child|attendant|clerk|captain|inspector|warden|orderly)\b',
            prompt, re.IGNORECASE
        ))
        _has_mannequin_lang = bool(re.search(r'white faceless 3D rendered figure|EXACTLY\s+\w+\s+white faceless', prompt, re.IGNORECASE))
        if _has_human_words and not _has_mannequin_lang:
            _hw = re.search(
                r'\b(server|guard|officer|prisoner|worker|soldier|bartender|waitress|waiter|nurse|doctor|judge|lawyer|woman|man|boy|girl|child|attendant|clerk|captain|inspector|warden|orderly)\b',
                prompt, re.IGNORECASE
            )
            violations.append(
                f"Content prompt describes a human ('{_hw.group()}') without the figure block template. "
                "Paste the FIGURE BLOCK from the [BRIEF] and replace only [ACTION]. "
                "Every person must be 'ONE white faceless 3D rendered figure with smooth solid blank white head — [wardrobe]'."
            )

        # Rule 6b3: "mannequin figure" without full formula — shorthand that renders poorly
        if re.search(r'\bmannequin figure\b', prompt, re.IGNORECASE) and not _has_mannequin_lang:
            violations.append(
                "'mannequin figure' is not the correct formula. Use the full figure block: "
                "'ONE white faceless 3D rendered figure with smooth solid blank white head — [wardrobe]'."
            )

            # Also check: beat_text mentions people but content_prompt has no figures
            if not _has_figures_in_prompt:
                _beat = (shot.get("beat_text") or "").lower()
                _people_words = re.search(
                    r'\b(guard|officer|prisoner|man|woman|figure|person|soldier|agent|driver|worker|walking|marched|carrying)\b',
                    _beat
                )
                _no_figures_in_prompt = not re.search(r'figure|mannequin|faceless', prompt, re.IGNORECASE)
                if _people_words and _no_figures_in_prompt:
                    violations.append(
                        f"Beat text mentions '{_people_words.group()}' but content_prompt has no figures. "
                        "If the script describes a person in this beat, the shot must include a figure "
                        "with EXACTLY N count, wardrobe, and action. Add the figure."
                    )

        # Rule 6c: Glow/bloom/halo on figure surfaces — causes emissive head effect
        if re.search(r'\b(glow|glowing|bloom|halo|luminous|emitting light|lit from within)\b', prompt, re.IGNORECASE):
            # Only flag if a figure is present
            if re.search(r'3D rendered figure|faceless.*figure', prompt, re.IGNORECASE):
                violations.append(
                    "Glow/bloom/halo language near figure description causes emissive head effect. "
                    "Describe CRT/monitor light as falling ON the figure surface as reflected light only — "
                    "never as emanating from the figure. Remove 'glow', 'glowing', 'bloom', 'halo' near figures."
                )

        # Rule 7: night_fire lighting with no fire/flame content
        if lighting_mood == "night_fire" and not re.search(
            r'\b(fire|flame|blaze|burning|ember|torch)\b', prompt, re.IGNORECASE
        ):
            violations.append(
                "lighting_mood=night_fire renders actual flames. "
                "If no fire/flames in this shot, change lighting_mood to night_ambient."
            )

        # Rule 8: Word count bounds
        # (Rules 9 and 10 follow below)

        # Rule 9: Empty environment shot — establish/action/reality_wide with
        # "No figures visible" renders as inert stock photography with no human stakes.
        EMPTY_ENV_ROLES = {"establish_wide", "action_wide", "reality_wide"}
        if (role in EMPTY_ENV_ROLES
                and not cast_tags
                and re.search(r'\bno figures?\s+visible\b', prompt, re.IGNORECASE)):
            violations.append(
                "Empty environment shot: establish_wide/action_wide/reality_wide with 'No figures visible' "
                "renders as inert stock photography. Add at least ONE figure to give the shot human stakes — "
                "a silhouette in a window, a figure walking away, a back-to-camera figure ascending steps. "
                "Describe them as 'ONE white faceless 3D rendered figure (no more, no fewer)'."
            )

        # Rule 10: Hand action in prompt but NO figures described at all.
        # Hand actions are fine with anonymous figures (empty cast_tags but figures in prompt).
        # Only flag when the prompt has hands but describes no figures whatsoever.
        _HAND_PATTERN = r'\bsmooth\s+(white\s+3D|flat\s+matte\s+white\s+mannequin)\s+(right|left)\s+hand\b'
        if re.search(_HAND_PATTERN, prompt, re.IGNORECASE):
            _has_any_figures = bool(cast_tags.strip()) or "faceless 3D rendered figure" in prompt
            if not _has_any_figures:
                violations.append(
                    "Hand action present in content_prompt but no figures described. "
                    "Add a figure with full wardrobe to own the hand action."
                )

        # Rule 11: Interaction verb with solo cast_tag — two-person action needs two people
        _INTERACTION_VERBS = re.compile(
            r'\b(handshake|shaking hands?|pitching to|presenting to|'
            r'handing (it )?to|passing (it )?to|turning to face|facing each other|'
            r'seated across from|across the table from|leans toward the other)\b',
            re.IGNORECASE,
        )
        solo_tags = [
            t.strip() for t in cast_tags.split(",")
            if t.strip() and t.strip().upper() != "NARRATOR_HANDS"
        ]
        if len(solo_tags) == 1 and _INTERACTION_VERBS.search(prompt):
            violations.append(
                "Interaction verb found but only ONE cast member in cast_tags. "
                "Either add the second cast member to cast_tags, or rewrite the action as a solo activity."
            )

        # Rule 11b: Figure count vs described figures mismatch
        # Count how many figures are actually described with wardrobe in the prompt
        _fc_match = re.search(r'EXACTLY\s+(\w+)', prompt, re.IGNORECASE)
        _WN = {"one":1,"two":2,"three":3,"four":4,"five":5,"six":6,"seven":7,"eight":8,"nine":9,"ten":10}
        figure_count_from_prefix = 1
        if _fc_match:
            _nw = _fc_match.group(1)
            figure_count_from_prefix = _WN.get(_nw.lower(), int(_nw) if _nw.isdigit() else 1)
        if figure_count_from_prefix > 1:
            # Count wardrobe mentions (suit, shirt, dress, blouse, coat, jumpsuit, robe, trousers, shoes)
            _wardrobe_words = re.findall(
                r'\b(suit|shirt|blouse|dress|coat|jumpsuit|robe|trousers|slacks|shoes|oxfords|boots|sneakers|skirt|cardigan)\b',
                prompt, re.IGNORECASE
            )
            # Each described figure needs at least one top garment — rough count
            _described_count = len(set(re.findall(
                r'(figure[^.]*?(?:suit|shirt|blouse|dress|coat|jumpsuit|robe|trousers|slacks|cardigan))',
                prompt, re.IGNORECASE
            )))
            if _described_count > 0 and _described_count < figure_count_from_prefix:
                violations.append(
                    f"Figure count says {figure_count_from_prefix} but only {_described_count} "
                    f"figure(s) have wardrobe described. Every figure needs wardrobe — "
                    f"undescribed figures render naked or as realistic humans."
                )

        # Rule 11c: Universal wardrobe check — any prompt with figures must have wardrobe
        # Catches ALL phrasing: "Multiple", "All figures", "busy", "crowd", "EXACTLY N", etc.
        # Match singular AND plural forms (coveralls, shirts, jackets, dresses).
        _has_any_figures = bool(re.search(r'\bfigure', prompt, re.IGNORECASE))
        _says_no_figures = bool(re.search(r'\bno\s+figures?\s+visible\b', prompt, re.IGNORECASE))
        if _has_any_figures and not _says_no_figures:
            _tops = len(re.findall(
                r'\b(suits?|shirts?|blouses?|dress(?:es)?|coats?|jumpsuits?|robes?|'
                r'polos?|hoodies?|jackets?|sweaters?|vests?|uniforms?|coveralls?|'
                r'tees?|jerseys?|tunics?|parkas?|windbreakers?|cardigans?|tops|'
                r'smocks?|aprons?|gowns?|kaftans?|waistcoats?)\b',
                prompt, re.IGNORECASE
            ))
            _bottoms = len(re.findall(
                r'\b(trousers|pants|slacks|jeans|shorts|skirts?|cargo\s+pants|'
                r'track\s+pants|overalls|chinos|khakis|leggings|joggers|breeches|'
                r'bottoms)\b',
                prompt, re.IGNORECASE
            ))
            if _tops < 1:
                violations.append(
                    "Figures present but NO top garment described (shirt, suit, jacket, polo, etc.). "
                    "Every figure needs wardrobe — figures without clothing render naked. "
                    "Use grouped wardrobe for crowds: 'all in dark business suits' or describe individually."
                )
            # Full-body one-piece garments cover both top and bottom — exempt from bottom check.
            _has_full_body = bool(re.search(
                r'\b(coveralls?|jumpsuits?|overalls|dress(?:es)?|robes?|gowns?|'
                r'kaftans?|cassocks?|habits?|tunics?|sari|kimonos?|smocks?)\b',
                prompt, re.IGNORECASE
            ))
            # Bottom garments required for wide/medium shots where legs are visible
            _is_closeup = role == "character_reaction" or "close-up" in prompt.lower() or "close up" in prompt.lower()
            if _tops >= 1 and _bottoms < 1 and not _is_closeup and not _has_full_body:
                violations.append(
                    "Figures have top garments but NO bottom garments described (trousers, pants, jeans, etc.). "
                    "Wide and medium shots show full or partial body — figures without described bottoms "
                    "render with bare legs or model-invented clothing."
                )

        words = len(prompt.split())
        # Scale word limit by figure count — grouped descriptions need less per figure
        figure_match = re.search(r'EXACTLY\s+(\w+)', prompt, re.IGNORECASE)
        figure_count = 1
        if figure_match:
            num_word = figure_match.group(1)
            _WORD_NUMS = {"one":1,"two":2,"three":3,"four":4,"five":5,"six":6,"seven":7,"eight":8,"nine":9,"ten":10}
            figure_count = _WORD_NUMS.get(num_word.lower(), int(num_word) if num_word.isdigit() else 1)
        max_words = 220 + max(0, (figure_count - 2)) * 10  # +10 per figure beyond 2
        if words > max_words:
            violations.append(f"content_prompt too long: {words} words (max {max_words} for {figure_count} figures). Shorten it.")
        elif words < 20:
            violations.append(f"content_prompt too short: {words} words (min 20). Expand it.")

        # Rule 12: Speech verbs — figures cannot speak
        _speech_verbs = re.search(r'\b(speaks?|talks?|says?|tells?|laughs?|whispers?|shouts?|smiles?|frowns?)\b', prompt, re.IGNORECASE)
        if _speech_verbs:
            violations.append(
                f"Speech verb '{_speech_verbs.group()}' found — figures cannot speak. "
                "Replace with body language: hand gestures, head orientation, posture."
            )

        # Rule 13: No audio references
        _audio_refs = re.search(r'\b(voiceover|narrator says|sound of|audio|dialogue)\b', prompt, re.IGNORECASE)
        if _audio_refs:
            violations.append(
                f"Audio reference '{_audio_refs.group()}' found — voiceover is added in post. "
                "Remove all audio/speech references from content_prompt."
            )

        # Rule 14: No fictional graphics
        _graphics = re.search(r'\b(infographic|timeline graphic|text overlay|title card|animated diagram|CGI)\b', prompt, re.IGNORECASE)
        if _graphics:
            violations.append(
                f"Fictional graphic '{_graphics.group()}' found — every shot must be a real filmed scene. "
                "Show physical evidence (documents, screens) not graphics."
            )

        # Rule 15: Missing light distribution line — critical for video color consistency
        if not re.search(r'(color grading|light distribution):', prompt, re.IGNORECASE):
            violations.append(
                "Missing 'Light distribution:' line. Add it as the LAST sentence of content_prompt. "
                "Example: 'Light distribution: warm overhead from brass fixtures pooling on the desk surface "
                "and the document, figures in half-shadow from the waist up — the weight of the room pressing down.' "
                "Describe WHERE light falls and WHERE shadow falls in THIS specific frame composition."
            )

        # Rule 16: Light distribution line uses light sources not in the location's palette
        _grading_match = re.search(r'(?:color grading|light distribution):\s*(.*)', prompt, re.IGNORECASE)
        if _grading_match and cluster_dict:
            _grading_text = _grading_match.group(1).lower()
            _location = (cluster_dict.get("location_tag") or "").lower()
            # Flag warm/natural light in locations that should be purely artificial
            _artificial_locations = ["vault", "interrogation", "storage", "security_room", "cafeteria"]
            _is_artificial = any(loc in _location for loc in _artificial_locations)
            if _is_artificial:
                _warm_sources = re.search(r'\b(sunlight|sunset|golden hour|daylight|candlelight|firelight|warm amber sun)\b', _grading_text)
                if _warm_sources:
                    violations.append(
                        f"Light distribution mentions '{_warm_sources.group()}' but location '{cluster_dict.get('location_tag')}' "
                        f"is an artificial-light interior. Use only the lighting sources defined in the location color lock."
                    )

        # Rule 17: Light distribution line quality — must have spatial terms describing where light falls
        if _grading_match:
            _gt = _grading_match.group(1).lower()
            _spatial_terms = re.findall(r'\b(foreground|background|overhead|pooling|falling|bleeding|flooding|spilling|casting|against|beneath|above|behind|through|across|onto|surface|half|corner|edge)\b', _gt)
            if not _spatial_terms:
                violations.append(
                    "Light distribution line missing LIGHT GEOGRAPHY — describe WHERE light falls. "
                    "'Overhead pool on the desk, figure in half-shadow from waist up' not just 'overhead light.'"
                )

            # Rule 17b: Shadow geography — must describe where shadow falls with depth language
            _shadow_depth = re.search(
                r'\b(near[- ]black|deep charcoal|soft mid[- ]grey|dense black|warm umber shadow|cool blue shadow|dark shadow|deep shadow|half[- ]shadow|full shadow|heavy shadow)\b',
                _gt,
            )
            if not _shadow_depth:
                violations.append(
                    "Light distribution line missing SHADOW GEOGRAPHY with depth language. "
                    "Every line must describe BOTH where light pools AND where shadow falls. "
                    "Use one of: 'near-black', 'deep charcoal', 'soft mid-grey', 'dense black', "
                    "'warm umber shadow', 'cool blue shadow', 'half-shadow'. "
                    "Example: 'brass lamp pooling warm amber on the desk, the wall behind the figure "
                    "falling into deep charcoal shadow.'"
                )

            # Rule 17c: Light must be grounded — either AMBIENT WASH language OR a
            # named fixture. Pure "warm amber glow" with no grounding is banned.
            # Ambient descriptors (interior ambient wash, overcast ambient, daylight
            # ambient, warm evening ambient, etc.) are the preferred pattern for
            # everyday interiors; a named fixture is acceptable but should be rare
            # (once or twice per cluster at most). The fixture list exists so narratively
            # distinctive sources still pass lint — it is NOT a requirement.
            _ambient_patterns = re.search(
                r'\b(ambient|wash|natural light|room light|soft light|interior light|'
                r'available light|atmospheric light|overcast|daylight|dusk light|'
                r'dawn light|morning light|evening light|afternoon light|night light|'
                r'backlight|rim[- ]light|off[- ]frame|ambient daylight|ambient dusk|'
                r'warm ambient|cool ambient|dim ambient|warm wash|cool wash)\b',
                _gt,
            )
            _fixture_patterns = re.search(
                r'\b(lamp|candle|chandelier|bulb|sconce|fixture|fluorescent|tube|'
                r'string lights|window|skylight|doorway|screen|monitor|headlight|'
                r'flashlight|torch|bonfire|fireplace|fire pit|lantern|neon sign|'
                r'marquee|spotlight|floodlight|streetlight|brazier|match|flame|'
                r'panel|overhead fluorescent|overhead fixture|sunlight|sun\b|sky|'
                r'open door)\b',
                _gt,
            )
            if not _ambient_patterns and not _fixture_patterns:
                violations.append(
                    "Light distribution line missing grounding. Use ambient wash language "
                    "('warm interior ambient wash', 'cool overcast ambient', 'dim bar ambient', "
                    "'warm evening ambient') — or, if the scene has one narratively distinctive "
                    "source, name the fixture subtly (off-frame, at edges, or small). "
                    "Disembodied 'warm amber glow' with no grounding is banned. "
                    "WRONG: 'warm amber pooling on the desk.' "
                    "RIGHT: 'warm interior ambient wash pooling across the desk.' "
                    "Also RIGHT: 'a single candle at the table edge catches the oxblood collar.'"
                )

        # Rule 18: Figures described through glass/windows/windshield
        # Image model composites poorly through transparent surfaces — renders facial features
        _through_glass = re.search(
            r'\b(through the windshield|through the glass|through the window|visible through|seen through)\b.*\bfigure',
            prompt, re.IGNORECASE
        )
        if not _through_glass:
            _through_glass = re.search(
                r'\bfigure.*\b(through the windshield|through the glass|through the window|visible through)\b',
                prompt, re.IGNORECASE
            )
        if _through_glass:
            violations.append(
                "Figures described through glass/windshield — image model renders facial features through "
                "transparent surfaces. Show the exterior without figures visible through glass, or make it "
                "a separate interior shot."
            )

        # Rule 20: Desaturation language in content_prompt — contradicts Style Lock Line
        _desat = re.search(
            r'\b(desaturated|muted.*color|drained.*tone|suppressed.*vibrance|washed.out|faded.*palette|crushed.*shadow|cold.*steel.blue.*grade)\b',
            prompt, re.IGNORECASE
        )
        if _desat:
            violations.append(
                f"Desaturation language '{_desat.group()}' in content_prompt — contradicts "
                "Style Lock Line ('Saturated vivid color — never muted, never desaturated'). "
                "Remove desaturation language. Use location color lock colors only."
            )

        # Rule 20: Beat text mentions figure/person but content_prompt has none
        beat = (shot.get("beat_text") or shot.get("visual_payoff") or "").lower()
        _beat_has_figure = any(w in beat for w in [
            'figure', 'guard', 'person', 'worker', 'crew', 'man', 'woman',
            'standing', 'seated', 'walking', 'kneeling', 'driver', 'officer',
            'investigator', 'agent', 'detective'
        ])
        _prompt_has_figure = 'figure' in prompt.lower() or 'faceless' in prompt.lower()
        _says_no_figures = bool(re.search(r'\bno\s+figures?\s+visible\b', prompt, re.IGNORECASE))
        if _beat_has_figure and not _prompt_has_figure and not _says_no_figures:
            violations.append(
                "Beat text describes a figure/person but content_prompt contains no figure. "
                "Add the figure described in the beat with full wardrobe and head formula."
            )

        # Rule 21: Head formula count must match figure count
        # Every figure needs "smooth blank head" or "smooth matte white" — background figures
        # without head formula render as real humans with facial features
        _head_formulas = len(re.findall(
            r'smooth\s+(?:blank\s+head|matte\s+white\s+completely\s+blank)',
            prompt, re.IGNORECASE
        ))
        _figure_refs = len(re.findall(r'\bfigure\b', prompt, re.IGNORECASE))
        # Subtract "no figures visible" references
        _no_fig_refs = len(re.findall(r'no\s+figures?\s+visible', prompt, re.IGNORECASE))
        _actual_figures = _figure_refs - _no_fig_refs
        if _actual_figures > 0 and _head_formulas > 0 and _head_formulas < _actual_figures:
            violations.append(
                f"Head formula count ({_head_formulas}) is less than figure count ({_actual_figures}). "
                f"EVERY figure needs 'smooth solid blank white head' — "
                f"background figures without head formula render as real humans. "
                f"For groups, use one formula after the count: 'Multiple figures, all with smooth solid blank white heads.'"
            )

        # Rule 22: Population anchor enforcement
        # When the cluster narration establishes a group count >=5, wide shots that
        # explicitly state a small EXACTLY N figure count (N < count - 3) are undershooting.
        # The script's stated group size must read in establishing/action_wide framing.
        if population_anchor:
            anchor_count, anchor_noun, anchor_phrase = population_anchor
            WIDE_ROLES = {"establish_wide", "action_wide", "reality_wide"}
            if role in WIDE_ROLES:
                _exact_match = re.search(r'\bEXACTLY\s+(\w+)', prompt, re.IGNORECASE)
                if _exact_match:
                    _WN_LINT = {
                        "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
                        "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
                        "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14,
                        "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18,
                        "nineteen": 19, "twenty": 20,
                    }
                    _nw = _exact_match.group(1)
                    shot_count = _WN_LINT.get(_nw.lower(), int(_nw) if _nw.isdigit() else 0)
                    # Threshold: undershooting by more than 3 is a violation
                    if shot_count > 0 and shot_count < anchor_count - 3:
                        violations.append(
                            f"Population anchor mismatch: wide shot states 'EXACTLY {_nw.upper()}' "
                            f"({shot_count} figures) but cluster narration establishes '{anchor_phrase}' "
                            f"({anchor_count} figures). Wide shots in this cluster must reflect the "
                            f"full {anchor_count}-figure population. Use 'busy/crowded/multiple white "
                            f"faceless 3D rendered figures' (no EXACTLY count) and describe grouped "
                            f"wardrobe ('varied faded work coveralls — some navy, some olive')."
                        )

        if violations:
            results.append((i, violations))

    # ── Cluster-level checks (run once after the per-shot loop) ───────────────

    # Rule 19: Aerial followed by exterior wide — redundant coverage
    for i in range(len(shots) - 1):
        this_role = (shots[i].get("shot_role") or "").lower()
        next_role = (shots[i + 1].get("shot_role") or "").lower()
        next_prompt = (shots[i + 1].get("content_prompt") or "").lower()
        if this_role == "aerial_wide" and next_role in ("establish_wide", "action_wide", "reality_wide"):
            # Check if the next shot is exterior (no interior indicators)
            _is_interior = any(w in next_prompt for w in [
                "interior", "inside", "windowless", "room", "office", "hallway",
                "corridor", "cafeteria", "vault", "kitchen", "living room",
                "desk", "table", "chair", "monitor", "ceiling"
            ])
            if not _is_interior:
                results.append((i + 1, [
                    "Exterior wide shot immediately after aerial — redundant. "
                    "After an aerial establishing shot, the next shot must go INSIDE. "
                    "The aerial already established the location exterior."
                ]))

    # Rule 23: Fixture-density check — at most 2 shots per cluster may lead with a
    # named fixture (bulb, lamp, candle, chandelier, sconce, headlamp, flashlight).
    # Competitor frames get color from wardrobe + props + material response, not from
    # visible fixtures. When most/all shots in a cluster name a fixture as the leading
    # light source, the cluster reads as over-lit. Flag shots 3+ that name a fixture
    # in the Light distribution line — surgical retry rewrites them to ambient wash.
    _FIXTURE_WORDS = (
        r'bare\s+bulb|bare\s+ceiling\s+bulb|ceiling\s+bulb|pendant\s+lamp|'
        r'desk\s+lamp|table\s+lamp|floor\s+lamp|wall\s+sconce|sconce|chandelier|'
        r'headlamp|yellow[- ]lensed\s+headlamp|flashlight|torch|lantern|'
        r'fluorescent\s+tube|fluorescent\s+panel|overhead\s+fluorescent|'
        r'neon\s+sign|marquee|spotlight|floodlight|streetlight|lamppost|'
        r'candle(?!light)|match\s+flame|fire\s+pit|brazier|fireplace|monitor\s+glow'
    )
    fixture_shots_in_cluster = []
    for idx, shot in enumerate(shots):
        _p = shot.get("content_prompt", "")
        _ld_idx = max(_p.lower().rfind("light distribution:"), _p.lower().rfind("color grading:"))
        _ld_tail = _p[_ld_idx:] if _ld_idx >= 0 else _p
        if re.search(_FIXTURE_WORDS, _ld_tail, re.IGNORECASE):
            fixture_shots_in_cluster.append(idx)

    if len(fixture_shots_in_cluster) > 2:
        # Keep the first 2 (they may be narratively distinctive); flag the rest
        for idx in fixture_shots_in_cluster[2:]:
            v = (
                f"Fixture overuse: this cluster has {len(fixture_shots_in_cluster)} shots that "
                f"name a visible light fixture (bulb/lamp/candle/headlamp/etc.) in the Light "
                f"distribution line. Competitor frames get color from wardrobe + props + material "
                f"response, NOT from visible fixtures. Rewrite this shot's Light distribution to "
                f"use AMBIENT WASH language only — 'warm interior ambient wash', 'cool overcast "
                f"ambient', 'dim bar ambient', 'warm evening ambient' — with no named fixture. "
                f"Keep the shadow geography with depth language."
            )
            # Merge into existing violations or append new
            merged = False
            for i_result, (r_idx, r_viols) in enumerate(results):
                if r_idx == idx:
                    r_viols.append(v)
                    merged = True
                    break
            if not merged:
                results.append((idx, [v]))

    # Cross-shot advisory: consecutive same-scale same-subject (warning, not violation)
    for i in range(1, len(shots)):
        prev = shots[i - 1]
        curr = shots[i]
        prev_role = prev.get("shot_role", "")
        curr_role = curr.get("shot_role", "")
        prev_fl = str(prev.get("focal_length_mm", ""))
        curr_fl = str(curr.get("focal_length_mm", ""))
        prev_cast = (prev.get("cast_tags") or "").strip()
        curr_cast = (curr.get("cast_tags") or "").strip()
        if prev_role == curr_role and prev_fl == curr_fl and prev_cast == curr_cast:
            # Log as warning — don't add to results (not a hard violation)
            print(f"    [ADVISORY] Shot {i+1}: same scale/subject as shot {i} "
                  f"({curr_role}, {curr_fl}mm, cast={curr_cast or 'none'})", flush=True)

    return results


# ── Pass 3: Prompt Audit ─────────────────────────────────────────────────────

AUDIT_PROMPT = """You are a quality auditor for AI-generated documentary shot prompts.

You will receive a list of shots (each with a shot number, beat_text, shot_role, and content_prompt).
Review every shot and flag violations. For each violation, rewrite the content_prompt.

CHECK FOR THESE VIOLATIONS:

1. STATIC STILL LIFE — An object "sits", "rests", "lies" with no action happening.
   Fix: add a hand interacting with it, or show it mid-motion, or reframe as a character
   shot where the object is visible but the figure is the subject.
   Exception: scene-scattered objects (things described as "scattered", "strewn", "dumped"
   across a floor/ground) should stay as floor-level camera shots WITHOUT hands — they are
   part of the scene dressing, not objects being examined.

2. SAME FIGURE + SAME ACTION + SAME ANGLE repeated in consecutive shots.
   Fix: change the angle, the action, or the framing. A figure walking in shot 5 and
   walking in shot 6 from the same angle is redundant — change one to a different view
   or a different action beat.

3. FIGURE FACING CAMERA while described as moving AWAY — creates the illusion of
   walking backward. Fix: specify "rear three-quarter angle" or "camera follows from behind"
   or "figure's back to camera" when the figure is moving away from the viewer.

4. DEAD PROMPT — content_prompt doesn't match the beat_text. The beat describes a specific
   story moment but the prompt shows something generic or unrelated.
   Fix: rewrite to directly visualize what the beat_text describes.

5. MISSING ENGAGEMENT — the prompt is technically correct but has no tension, no stakes,
   no specificity. "A figure stands in a room" is not engaging.
   Fix: add what the figure is DOING and what is at STAKE.

6. METAPHORICAL SHOT — the prompt explicitly states that a physical object or space
   represents a metaphor (e.g. "the ceiling becomes the metaphorical ceiling of the
   investigation", "the door represents the sealed barrier", "the room is a metaphor for
   institutional silence"). The image model renders only the literal physical object —
   the metaphor is invisible to the viewer and the shot reads as confusing or meaningless.
   Fix: delete the metaphor statement entirely and replace the shot with a concrete visual
   action that shows the same story beat through specific physical detail.

Return ONLY valid JSON — no prose, no markdown fences:

{"fixes": [
  {"shot_number": 3, "violation": "static still life", "fixed_content_prompt": "the corrected prompt text here"}
]}

If ALL shots pass the audit with no violations, return: {"fixes": []}

IMPORTANT: Do not change shots that are fine. Only flag and fix actual violations.
Preserve the exact wardrobe descriptions, mannequin prefixes, figure counts, and
architectural terms from the original prompts — only fix the composition and action.
"""


def audit_and_fix_shots(shots, cluster_text, cluster_id):
    """Pass 3: LLM reviews generated shots for quality violations and rewrites bad ones."""
    label = f"[{cluster_id}]"
    print(f"  {label} Prompt audit (pass 3)...", flush=True)

    # Build the audit input
    audit_lines = ["NARRATION:\n" + cluster_text, "", "SHOTS TO AUDIT:", ""]
    for i, shot in enumerate(shots):
        n = i + 1
        audit_lines.append(f"Shot {n}:")
        audit_lines.append(f"  beat_text: {shot.get('beat_text', '')}")
        audit_lines.append(f"  shot_role: {shot.get('shot_role', '')}")
        audit_lines.append(f"  content_prompt: {shot.get('content_prompt', '')}")
        audit_lines.append("")

    user_msg = "\n".join(audit_lines)
    raw = call_claude(AUDIT_PROMPT, user_msg, model=MODELS["audit"])

    # Parse response
    text = raw.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[1] if "\n" in text else text[3:]
        if text.endswith("```"):
            text = text[:-3]
        text = text.strip()
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1:
        text = text[start:end + 1]

    try:
        data = json.loads(text)
        fixes = data.get("fixes", [])
    except json.JSONDecodeError:
        print(f"  {label} Audit JSON parse failed — skipping audit")
        return shots

    if not fixes:
        print(f"  {label} Audit passed — all shots clean")
        return shots

    # Apply fixes
    applied = 0
    for fix in fixes:
        shot_num = fix.get("shot_number")
        new_prompt = fix.get("fixed_content_prompt", "")
        violation = fix.get("violation", "unknown")
        if shot_num and new_prompt and 1 <= shot_num <= len(shots):
            idx = shot_num - 1
            old_prompt = shots[idx].get("content_prompt", "")
            shots[idx]["content_prompt"] = new_prompt
            applied += 1
            print(f"    Shot {shot_num}: {violation} → rewritten")

    print(f"  {label} Audit: {len(fixes)} violations found, {applied} fixed")
    return shots


# ── Row assembly ──────────────────────────────────────────────────────────────

def assemble_rows(cluster_id, shots, cluster_dict, full_script_text="", enums=None):
    """Build full manifest rows by merging LLM output with cluster plan fields."""
    rows = []
    script_blocks_list = cluster_dict.get("script_blocks", [])
    default_timestamp = script_blocks_list[0] if script_blocks_list else ""

    for i, shot in enumerate(shots):
        row = {k: "" for k in MANIFEST_COLUMNS}  # initialize all fields

        # Map sentence_index to the correct script block timestamp
        sentence_idx = shot.get("sentence_index")
        if sentence_idx and isinstance(sentence_idx, int) and sentence_idx > 0:
            # sentence_index is 1-based, script_blocks_list is 0-based
            block_idx = sentence_idx - 1
            if block_idx < len(script_blocks_list):
                timestamp = script_blocks_list[block_idx]
            else:
                timestamp = default_timestamp
        else:
            timestamp = default_timestamp

        # Inherited from cluster plan
        row["timestamp"]            = timestamp
        row["act"]                  = cluster_dict.get("act", "")
        row["beat_text"]            = shot.get("visual_payoff", "")
        row["location_tag"]         = shot.get("location_tag") or cluster_dict.get("location_tag", "")
        row["lighting_mood"]        = cluster_dict.get("lighting_mood", "")
        row["needs_reference_lock"] = "true"
        row["scene_cluster_id"]     = cluster_id
        row["cluster_type"]         = shot.get("cluster_type") or cluster_dict.get("cluster_type", "")
        row["cluster_purpose"]      = cluster_dict.get("name", "")
        row["aspect_ratio"]         = cluster_dict.get("aspect_ratio", "2.39:1")

        # LLM-authored fields
        row["beat_type"]           = shot.get("beat_type", "")
        row["shot_role"]           = shot.get("shot_role", "")
        row["shot_type"]           = shot.get("shot_type", "")
        row["shot_priority"]       = shot.get("shot_priority", "supporting")
        row["lens_type"]           = shot.get("lens_type", "spherical")
        fl = shot.get("focal_length_mm")
        row["focal_length_mm"]     = str(fl) if fl is not None else ""
        row["camera_move"]         = shot.get("camera_move", "lockoff")
        row["motion_intensity"]    = shot.get("motion_intensity", "low")
        row["camera_relationship"] = shot.get("camera_relationship", "start")
        row["cast_tags"]           = shot.get("cast_tags", "")
        sf1, sf2 = get_project_state_fields(enums or {})
        row["character_state"]     = shot.get("character_state") or cluster_dict.get("character_state", "n/a")
        # Map project-specific state fields into the manifest's guidebook_state / camp_state columns.
        # Maps project-specific state fields into the manifest's generic columns.
        # For earlier projects: sf1=guidebook_state, sf2=camp_state.
        row["guidebook_state"]     = shot.get(sf1) or cluster_dict.get(sf1, "n/a")
        row["camp_state"]          = shot.get(sf2) or cluster_dict.get(sf2, "n/a")
        row["visual_payoff"]       = shot.get("visual_payoff", "")
        row["content_prompt"]      = shot.get("content_prompt", "")
        row["video_prompt"]        = shot.get("video_prompt", "")
        # aerial_wide = text-to-video (no ground image to animate from)
        # All other shots — including environment/crowd shots with empty cast_tags —
        # use image_to_video so the video animates from the generated source image.
        shot_role_val = shot.get("shot_role", "")
        if shot_role_val == "aerial_wide":
            row["video_mode"] = "prompt_to_video"
        else:
            row["video_mode"] = "image_to_video"
        row["duration_s"]          = str(shot.get("duration_s", 8))

        # Computed by automate.py
        row["shot_label"]    = str(i + 1)   # integer string, cluster-scoped
        row["coverage_order"] = str(i + 1)
        row["reuse_allowed"] = "no"

        # Defaults
        row["image_model"]  = "nano_banana_2"
        row["video_model"]  = "veo_3.1_fast"
        row["priority"]     = "normal"
        row["retry_count"]  = "0"
        row["image_status"] = "pending"
        row["video_status"] = "blocked"

        rows.append(row)

    # Reorder coverage_order so the first anchor-eligible shot generates first.
    # Anchor criteria: not aerial, has figures, fewer than 4 figures.
    # This ensures the cluster anchor image exists before other shots need it.
    _WORD_TO_NUM = {"ONE": 1, "TWO": 2, "THREE": 3, "FOUR": 4, "FIVE": 5,
                    "SIX": 6, "SEVEN": 7, "EIGHT": 8, "NINE": 9, "TEN": 10}
    def _count_figures(prompt):
        m = re.search(
            r'\bEXACTLY\s+(\d+|ONE|TWO|THREE|FOUR|FIVE|SIX|SEVEN|EIGHT|NINE|TEN)\b',
            prompt, re.IGNORECASE,
        )
        if m:
            val = m.group(1)
            return int(val) if val.isdigit() else _WORD_TO_NUM.get(val.upper(), 0)
        return 0

    first_anchor_idx = None
    for idx, row in enumerate(rows):
        role = row.get("shot_role", "")
        cast = (row.get("cast_tags") or "").strip()
        prompt = row.get("content_prompt", "")
        has_figures = bool(cast) or "faceless 3D rendered figure" in prompt
        if role != "aerial_wide" and has_figures and _count_figures(prompt) < 4:
            first_anchor_idx = idx
            break

    if first_anchor_idx is not None and first_anchor_idx > 0:
        # Swap coverage_order between the current order-1 shot and the anchor-eligible shot
        rows[0]["coverage_order"], rows[first_anchor_idx]["coverage_order"] = (
            rows[first_anchor_idx]["coverage_order"], rows[0]["coverage_order"]
        )

    return rows


# ── Manifest management ────────────────────────────────────────────────────────

def renumber_rows(all_rows):
    """Assign sequential global IDs and update file paths."""
    for i, row in enumerate(all_rows):
        row["id"] = str(i + 1).zfill(3)
        cid = row.get("scene_cluster_id", "")
        lbl = row.get("shot_label", str(i + 1))
        row["image_file"]        = f"images/{row['id']}_{cid}_{lbl}.png"
        row["video_file"]        = f"videos/{row['id']}_{cid}_{lbl}.mp4"
        row["video_source_image"] = row["image_file"]
    return all_rows


def load_existing_manifest(path):
    """Load manifest and return (rows, set of completed cluster IDs)."""
    if not path.exists():
        return [], set()
    rows = load_csv(path)
    done = set()
    clusters_with_rows = {}
    for row in rows:
        cid = row.get("scene_cluster_id", "")
        if cid:
            clusters_with_rows.setdefault(cid, []).append(row)
    # A cluster is "done" if ALL its rows have non-empty content_prompt
    for cid, crows in clusters_with_rows.items():
        if all(r.get("content_prompt", "").strip() for r in crows):
            done.add(cid)
    return rows, done


# ── AVF API calls ─────────────────────────────────────────────────────────────

def _merge_and_resolve(cid, rows, existing_rows, new_cluster_rows,
                       cluster_order, output_path,
                       cast_db=None, loc_db=None, style_lock=""):
    """Merge one cluster into manifest and resolve prompts inline. Does NOT sync to DB.
    Resolution is done in-memory — no subprocess, no file re-reading."""
    print(f"\n{'='*60}")
    print(f"Merging {cid} into manifest...")

    reprocessed = set(new_cluster_rows.keys())
    kept_rows = [r for r in existing_rows
                 if r.get("scene_cluster_id") not in reprocessed]

    all_rows = kept_rows[:]
    for c in cluster_order:
        if c in new_cluster_rows:
            all_rows.extend(new_cluster_rows[c])

    # Strip corrupted rows before sorting — LLM sometimes returns malformed JSON
    # that shifts columns (e.g. location_tag in shot_label, state value in cluster_id)
    _before = len(all_rows)
    all_rows = [r for r in all_rows
                if r.get("scene_cluster_id", "").startswith("C")
                and (r.get("shot_label", "0") or "0").replace(".", "").isdigit()]
    if len(all_rows) < _before:
        print(f"  WARNING: stripped {_before - len(all_rows)} corrupted row(s) from manifest")

    order_map = {c: i for i, c in enumerate(cluster_order)}
    all_rows.sort(key=lambda r: (
        order_map.get(r.get("scene_cluster_id", ""), 999),
        int(r.get("shot_label", "0") or "0"),
    ))

    all_rows = renumber_rows(all_rows)

    # ── Inline resolution (replaces prompt_resolver.py subprocess) ────────
    # Import resolution functions from prompt_resolver
    import sys as _sys
    _pipeline_str = str(PIPELINE_DIR)
    if _pipeline_str not in _sys.path:
        _sys.path.insert(0, _pipeline_str)
    from prompt_resolver import (
        resolve_image_prompt, build_image_subject_state,
        build_video_motion_plan, enrich_video_prompts,
        VIDEO_QUALITY_SUFFIX, VIDEO_MOTION_SUFFIX,
        _is_full_veo_prompt, _init_paths,
    )
    _init_paths(PROJECT_DIR)

    print(f"  Resolving prompts inline for {cid}...")
    cluster_rows = [r for r in all_rows if r.get("scene_cluster_id") == cid]

    for row in cluster_rows:
        # Image resolution: content_prompt + wardrobe lock + style lock
        row["resolved_image_prompt"] = resolve_image_prompt(
            row, cast_db or {}, loc_db or {}, style_lock
        )
        row["image_subject_state"] = build_image_subject_state(
            row, cast_db or {}, loc_db or {}
        )
        # Video: if automate already wrote a full Veo prompt, use it directly
        raw_vp = row.get("video_prompt", "")
        if _is_full_veo_prompt(raw_vp):
            row["resolved_video_prompt"] = raw_vp + "\n\n" + VIDEO_QUALITY_SUFFIX + "\n\n" + VIDEO_MOTION_SUFFIX
        row["video_motion_plan"] = build_video_motion_plan(row)

    # LLM video enrichment for shots that don't have full Veo prompts
    enriched, failed = enrich_video_prompts(cluster_rows, cast_db or {}, cluster_filter=cid)
    if enriched or failed:
        print(f"    Video enrichment: {enriched} enriched, {failed} failed")

    # Video prompt length check — optimal is 150-300 chars, flag over 300
    for row in cluster_rows:
        vp = row.get("resolved_video_prompt", "")
        if vp and len(vp) > 350:
            print(f"    [ADVISORY] Shot {row.get('shot_label', '?')}: video prompt {len(vp)} chars (max 300) — may contain scene descriptions that Veo already sees in the image", flush=True)

    if failed > 0 and enriched == 0:
        print(f"  ERROR: Video enrichment failed for ALL shots in {cid}. Manifest saved but NOT synced to dashboard.")
        save_manifest(all_rows, output_path)
        print(f"  Manifest saved: {output_path} ({len(all_rows)} total, {len(rows)} new for {cid})")
        return False  # Signal to caller not to sync

    save_manifest(all_rows, output_path)
    print(f"  Manifest saved: {output_path} ({len(all_rows)} total, {len(rows)} new for {cid})")
    print("  Prompts resolved OK")
    # Clean up Phase 2 cache — no longer needed after successful save
    _p2cache = PROJECT_DIR / f".phase2_cache_{cid}.json"
    _p2cache.unlink(missing_ok=True)


def _sync_to_dashboard():
    """Sync manifest to DB, clean bad rows, restart idle image worker."""
    print("\nSyncing to dashboard...")
    r = avf_post("/api/sync/import")
    if r is not None:
        print(f"  Import: OK")
        db_candidates = [
            PROJECT_DIR / "ai_video_factory" / "data" / "runtime" / "app.db",
            Path(__file__).parent.parent / "ai_video_factory" / "data" / "runtime" / "app.db",
        ]
        for db_path in db_candidates:
            if db_path.exists():
                import sqlite3 as _sqlite3
                _conn = _sqlite3.connect(str(db_path))
                _conn.execute("DELETE FROM shots WHERE scene_cluster_id='' OR shot_label='' OR shot_label IS NULL")
                _conn.commit()
                _conn.close()
                print(f"  Bad rows cleaned")
                break
        import urllib.request as _urllib_req, json as _json
        try:
            _status_raw = _urllib_req.urlopen("http://127.0.0.1:8420/api/workers/status", timeout=3).read()
            _status = _json.loads(_status_raw)
            if _status.get("image", {}).get("status") == "idle":
                avf_post("/api/workers/image/start")
                print(f"  Image worker restarted (was idle, new pending shots available)")
        except Exception:
            pass


def avf_post(endpoint):
    """POST to AVF API. Returns response dict or None on error."""
    url = f"{AVF_API}{endpoint}"
    req = urllib.request.Request(
        url, data=b"{}",
        headers={"Content-Type": "application/json"},
        method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        print(f"  [WARNING] AVF {endpoint} → HTTP {e.code}: {body[:200]}")
        return None
    except Exception as e:
        print(f"  [WARNING] AVF {endpoint} failed: {e}")
        return None


# ── Budget Trim ───────────────────────────────────────────────────────────────

SHOT_BUDGET = 350  # global target — never more than this across the full documentary

BUDGET_TRIM_SYSTEM_PROMPT = """You are a documentary shot editor. Your job is to trim a shot plan to hit a budget.

You will receive:
1. A shot plan covering all clusters — each sentence with its planned shots
2. Total shots planned and how many must be cut
3. Shots marked [PROTECTED] cannot be cut under any circumstances

CUT HIERARCHY — work through this in order:

SAFE cuts (mechanical redundancy — no story risk):
- Two or more consecutive shots at the SAME scale in the SAME cluster for the SAME sentence
- A second or third establish_wide within the same cluster (one wide per cluster is enough)
- A consecutive character_reaction within 2 shots of the first in the same cluster

REVIEW cuts (judgment calls — may carry narrative weight):
- Atmospheric/ambient shots with no direct narration attachment
- List items where adjacent shots are nearly identical visually
- A fourth or fifth shot on a sentence that already has 3

NEVER CUT:
- Any shot marked [PROTECTED]
- The only shot covering a specific narrative beat (if it's the sole shot for a sentence)
- The only shot covering a specific narrative beat

Stop exactly when you have identified [OVERAGE] cuts total. Do not over-cut.

Return ONLY valid JSON — no prose, no markdown fences:
{"cuts": [
  {"cluster_id": "C01", "sentence": "exact sentence text", "shot_description": "exact shot description to remove", "reason": "one-line reason", "confidence": "safe"},
  {"cluster_id": "C03", "sentence": "...", "shot_description": "...", "reason": "...", "confidence": "review"}
]}
"""


def _kw_overlap(a, b, min_overlap=2):
    """Return True if two strings share enough significant keywords."""
    STOP = {'the','a','an','of','in','on','at','to','and','or','is','are','was',
            'with','for','from','as','by','its','this','that','their','into','its'}
    wa = set(w.lower() for w in re.findall(r'\b\w{3,}\b', a) if w.lower() not in STOP)
    wb = set(w.lower() for w in re.findall(r'\b\w{3,}\b', b) if w.lower() not in STOP)
    return len(wa & wb) >= min_overlap


def mark_and_inject_director_shots(all_shot_maps, directors_notes):
    """Pre-trim: tag director key shots as protected; inject any not planned by Pass 1."""
    if not directors_notes:
        return all_shot_maps

    marked = 0
    injected = 0

    for cid, shot_map in all_shot_maps.items():
        if not shot_map:
            continue
        key_shots = directors_notes.get(cid, {}).get("key_shots", [])
        if not key_shots:
            continue

        for ks in key_shots:
            ks_desc = ks.get("description", "")
            if not ks_desc:
                continue

            # Find the shot map entry with the most keyword overlap
            best_entry = None
            best_score = 0
            for entry in shot_map:
                for shot_desc in entry.get("shots", []):
                    score = sum(
                        1 for w in re.findall(r'\b\w{3,}\b', ks_desc.lower())
                        if w in shot_desc.lower()
                    )
                    if score > best_score:
                        best_score = score
                        best_entry = entry

            if best_score >= 2 and best_entry is not None:
                best_entry["protected"] = True
                marked += 1
            else:
                # Director mandated a shot Pass 1 didn't plan — inject it
                shot_map.append({
                    "sentence": f"[DIRECTOR KEY SHOT] {ks_desc}",
                    "shot_count": 1,
                    "shots": [ks_desc],
                    "protected": True,
                    "source": "director",
                })
                injected += 1

    parts = []
    if marked:
        parts.append(f"{marked} protected")
    if injected:
        parts.append(f"{injected} injected")
    if parts:
        print(f"  Director's key shots: {', '.join(parts)}")

    return all_shot_maps


def _check_distribution(all_shot_maps):
    """Check shot distribution across sentences. Returns list of issues found.
    Always runs regardless of budget — catches uneven allocation."""
    issues = []
    for cid, shot_map in all_shot_maps.items():
        if not shot_map:
            continue
        for si, entry in enumerate(shot_map, 1):
            sentence = entry.get("sentence", "")[:60]
            planned = entry.get("shot_count", len(entry.get("shots", [])))
            actual = len(entry.get("shots", []))

            # Sentence with 0 shots — critical gap
            if actual == 0 and not entry.get("protected"):
                issues.append({
                    "type": "gap",
                    "cluster": cid,
                    "sentence_index": si,
                    "sentence": sentence,
                    "planned": planned,
                    "actual": actual,
                })

            # Sentence with excessive shots (4+ on a single sentence)
            if actual >= 4 and planned <= 2:
                issues.append({
                    "type": "dump",
                    "cluster": cid,
                    "sentence_index": si,
                    "sentence": sentence,
                    "planned": planned,
                    "actual": actual,
                })

    return issues


def run_budget_trim(all_shot_maps, existing_shot_count, budget=SHOT_BUDGET):
    """Check shot distribution AND total count. Always checks distribution even under budget."""
    new_shots = sum(
        sum(e.get("shot_count", len(e.get("shots", []))) for e in sm)
        for sm in all_shot_maps.values() if sm
    )
    total = existing_shot_count + new_shots

    # Always check distribution — regardless of budget
    dist_issues = _check_distribution(all_shot_maps)
    if dist_issues:
        gaps = [i for i in dist_issues if i["type"] == "gap"]
        dumps = [i for i in dist_issues if i["type"] == "dump"]
        print(f"\n  DISTRIBUTION CHECK: {len(gaps)} gaps, {len(dumps)} dumps")
        for issue in dist_issues:
            if issue["type"] == "gap":
                print(f"    GAP: {issue['cluster']} sentence {issue['sentence_index']}: "
                      f"\"{issue['sentence']}\" — 0 shots (planned {issue['planned']})")
            else:
                print(f"    DUMP: {issue['cluster']} sentence {issue['sentence_index']}: "
                      f"\"{issue['sentence']}\" — {issue['actual']} shots (planned {issue['planned']})")
        print(f"  Distribution issues will be caught in Phase 2 validation")
    else:
        print(f"  Distribution check: all sentences have shots — OK")

    if total <= budget:
        print(f"  Budget check: {total} shots total (budget: {budget}) — OK")
        return all_shot_maps

    overage = total - budget
    protected = sum(
        1 for sm in all_shot_maps.values() if sm
        for e in sm if e.get("protected")
    )
    print(f"  Budget check: {total} shots total (budget: {budget}) — {overage} over")
    print(f"  Protected: {protected} director shots | Trimming {overage} shots...")

    # Build compact shot map representation for the LLM
    lines = []
    for cid, shot_map in all_shot_maps.items():
        if not shot_map:
            continue
        c_total = sum(e.get("shot_count", len(e.get("shots", []))) for e in shot_map)
        lines.append(f"\nCLUSTER {cid} ({c_total} shots)")
        for ei, entry in enumerate(shot_map):
            prot = " [PROTECTED]" if entry.get("protected") else ""
            shots = entry.get("shots", [])
            lines.append(f"  {ei+1}. \"{entry.get('sentence','')}\" — {len(shots)} shot(s){prot}")
            for sd in shots:
                lines.append(f"       • {sd}")

    prompt = BUDGET_TRIM_SYSTEM_PROMPT.replace("[OVERAGE]", str(overage))
    user_msg = (
        f"TOTAL SHOTS PLANNED: {total}\nBUDGET: {budget}\nCUTS NEEDED: {overage}\n\n"
        f"SHOT PLAN:\n{''.join(lines)}"
    )

    raw = call_claude(prompt, user_msg, model=MODELS["budget_trim"])
    text = raw.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[1] if "\n" in text else text[3:]
        if text.endswith("```"):
            text = text[:-3]
        text = text.strip()
    s, ep = text.find("{"), text.rfind("}")
    if s != -1 and ep != -1:
        text = text[s:ep+1]

    try:
        cuts = json.loads(text).get("cuts", [])
    except json.JSONDecodeError:
        print("  [WARN] Budget trim: could not parse LLM response — skipping trim")
        return all_shot_maps

    if not cuts:
        print("  Budget trim: LLM found no cuts — proceeding over budget")
        return all_shot_maps

    safe_cuts   = [c for c in cuts if c.get("confidence") == "safe"]
    review_cuts = [c for c in cuts if c.get("confidence") == "review"]

    print(f"\n  BUDGET TRIM DIFF ({len(safe_cuts)} safe, {len(review_cuts)} review):")
    print(f"  {'─'*56}")

    if safe_cuts:
        print(f"  SAFE (applied automatically):")
        for i, cut in enumerate(safe_cuts, 1):
            print(f"    [{i}] {cut['cluster_id']}: \"{cut['shot_description'][:70]}\"")
            print(f"         {cut['reason']}")

    approved_review = []
    if review_cuts:
        is_tty = sys.stdin.isatty()
        print(f"\n  REVIEW ({'awaiting input' if is_tty else 'auto-approved — no TTY'}):")
        for i, cut in enumerate(review_cuts, 1):
            print(f"    [{i}] {cut['cluster_id']}: \"{cut['shot_description'][:70]}\"")
            print(f"         {cut['reason']}")
            if is_tty:
                ans = input("         Approve cut? [y/N]: ").strip().lower()
                if ans == "y":
                    approved_review.append(cut)
                    print("         → Approved")
                else:
                    print("         → Kept")
            else:
                approved_review.append(cut)
                print("         → Auto-approved")

    # Apply confirmed cuts to shot_maps
    all_confirmed = safe_cuts + approved_review
    applied = 0
    skipped_sole = 0
    for cut in all_confirmed:
        cid  = cut.get("cluster_id")
        sm   = all_shot_maps.get(cid)
        if not sm:
            continue
        t_sentence = cut.get("sentence", "")
        t_shot     = cut.get("shot_description", "")

        for entry in sm:
            if entry.get("protected"):
                continue
            if entry.get("sentence", "") == t_sentence or _kw_overlap(entry.get("sentence", ""), t_sentence):
                shots = entry.get("shots", [])
                # HARD FLOOR: never let a sentence drop below 1 shot. Every sentence
                # must have at least one visual moment — "NEVER CUT the sole shot for
                # a sentence" is in the trim prompt, but the LLM ignores it, so enforce
                # programmatically. Cuts that would zero a sentence are skipped.
                if len(shots) <= 1:
                    skipped_sole += 1
                    break
                best_idx, best_score = None, 0
                for si, sd in enumerate(shots):
                    sc = sum(1 for w in re.findall(r'\b\w{3,}\b', t_shot.lower()) if w in sd.lower())
                    if sc > best_score:
                        best_score, best_idx = sc, si
                if best_idx is not None and best_score >= 1:
                    shots.pop(best_idx)
                    entry["shot_count"] = len(shots)
                    applied += 1
                    break

    msg = f"\n  Applied {applied}/{len(all_confirmed)} cuts — new total: {total - applied} shots"
    if skipped_sole:
        msg += f"  ({skipped_sole} cuts blocked by sole-shot floor)"
    print(msg)
    return all_shot_maps


# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    import argparse
    parser = argparse.ArgumentParser(
        description="Automate script → manifest → image generation pipeline"
    )
    parser.add_argument("--project",     required=True,
                        help="Path to project folder (contains script.txt, cast.json, etc.)")
    parser.add_argument("--cluster",     help="Single cluster ID, e.g. C01")
    parser.add_argument("--clusters",    help="Comma-separated cluster IDs, e.g. C01,C02")
    parser.add_argument("--dry-run",     action="store_true",
                        help="Show cluster plan without generating shots")
    parser.add_argument("--replan",      action="store_true",
                        help="Regenerate clusters_plan.json even if it already exists")
    parser.add_argument("--no-start",    action="store_true",
                        help="Skip starting image worker after generation")
    parser.add_argument("--output",      help="Custom manifest path (default: manifest_v2.csv in project dir)")
    parser.add_argument("--force",       action="store_true",
                        help="Reprocess clusters already in manifest")
    parser.add_argument("--max-retries", type=int, default=2,
                        help="Max LLM retries per cluster (default: 2)")
    parser.add_argument("--no-trim",     action="store_true",
                        help="Skip global budget trim even if total exceeds budget")
    parser.add_argument("--budget",      type=int, default=None,
                        help="Shot budget (default: 350). Overrides interactive prompt.")
    parser.add_argument("--phase1-only", action="store_true",
                        help="Run Phase 1 (shot maps) + budget trim only, skip Phase 2 content generation")
    args = parser.parse_args()

    _init_paths(Path(args.project))
    output_path = Path(args.output) if args.output else MANIFEST_PATH

    # Determine target clusters
    if args.cluster:
        target_filter = {args.cluster.strip()}
    elif args.clusters:
        target_filter = {c.strip() for c in args.clusters.split(",")}
    else:
        target_filter = None  # all clusters

    # ── Step 1: Load reference data + script
    print("Loading reference data...")
    cast_raw      = load_json(CAST_PATH)
    cast_db       = {c["tag"]: c for c in cast_raw["cast"]}
    loc_raw       = load_json(LOCATIONS_PATH)
    loc_db        = {l["tag"]: l for l in loc_raw["locations"]}
    enums         = load_json(ENUMS_PATH)
    style_text    = STYLE_BIBLE.read_text(encoding="utf-8")
    # Extract Style Lock Line for inline resolution
    style_lock_line = ""
    for _marker in ["## 11. Style Lock Line", "## Style Lock Line"]:
        _idx = style_text.find(_marker)
        if _idx != -1:
            _after = style_text[_idx + len(_marker):].strip()
            _sll = []
            for _line in _after.splitlines():
                if _line.startswith("## "): break
                if _line.strip(): _sll.append(_line.strip())
            style_lock_line = " ".join(_sll)
            break
    script_blocks = load_script_blocks(SCRIPT_PATH)

    # Filter to recurring entries only for system prompt — one-time cast/locations
    # bloat the context without benefit (they won't be reused across clusters)
    cast_recurring = [c for c in cast_raw["cast"] if c.get("recurring", True)]
    loc_recurring  = [l for l in loc_raw["locations"] if l.get("recurring", True)]
    cast_prompt    = json.dumps({"cast": cast_recurring}, indent=2)
    loc_prompt     = json.dumps({"locations": loc_recurring}, indent=2)
    print(f"  Cast: {len(cast_recurring)} recurring ({len(cast_raw['cast'])} total)")
    print(f"  Locations: {len(loc_recurring)} recurring ({len(loc_raw['locations'])} total)")

    # Build shared system prompt (used for both planning and shot generation)
    planning_system_prompt = build_system_prompt(
        style_bible_text=style_text,
        cast_json_text=cast_prompt,
        locations_json_text=loc_prompt,
        enums_json_text=json.dumps(enums, indent=2),
        mode="planning",
        enums=enums,
    )
    # shots_system_prompt is built per-cluster inside the loop (filtered to relevant data)
    shots_system_prompt = None  # placeholder — set per cluster below

    # ── Step 1b: Load directors_notes.json (optional — silently skipped if absent)
    directors_notes = load_directors_notes()
    if directors_notes:
        print(f"  Director's notes: {len(directors_notes)} clusters covered")
    else:
        print("  Director's notes: not found (run direct.py for richer shot direction)")

    # ── Step 2: Get cluster plan (load cache or run LLM)
    clusters = load_or_plan_clusters(args.replan, script_blocks, planning_system_prompt)
    cluster_order = [c["cluster_id"] for c in clusters]
    clusters_meta = {c["cluster_id"]: c for c in clusters}

    if not cluster_order:
        print("[ERROR] No clusters in plan")
        sys.exit(1)

    # Apply cluster filter
    if target_filter:
        unknown = target_filter - set(cluster_order)
        if unknown:
            print(f"[ERROR] Unknown cluster IDs: {unknown}")
            print(f"Available: {cluster_order}")
            sys.exit(1)
        work_clusters = [c for c in cluster_order if c in target_filter]
    else:
        work_clusters = cluster_order

    # ── Step 3: Load existing manifest to find already-done clusters
    existing_rows, done_clusters = load_existing_manifest(output_path)
    if not args.force:
        already_done = [c for c in work_clusters if c in done_clusters]
        if already_done:
            print(f"Skipping {len(already_done)} already-done clusters (use --force to reprocess): "
                  f"{', '.join(already_done)}")
        work_clusters = [c for c in work_clusters if c not in done_clusters]

    if not work_clusters:
        print("Nothing to process — all target clusters are already in manifest.")
        print("Use --force to reprocess.")
        sys.exit(0)

    print(f"\nWill process {len(work_clusters)} clusters: {', '.join(work_clusters)}\n")

    if args.dry_run:
        print("[DRY RUN] Cluster plan:")
        for cid in work_clusters:
            c = clusters_meta[cid]
            full_text = assemble_cluster_text(c, script_blocks)
            aerial = beat_requires_aerial(full_text)
            print(f"  {cid} [{c.get('name','')}]: {len(c.get('script_blocks',[]))} blocks, "
                  f"{len(full_text.split())} words — "
                  f"location={c.get('location_tag','?')} — "
                  f"aerial={'YES' if aerial else 'no'}")
        return

    # Build full script for context — constant across clusters
    all_script_text = "\n\n".join(
        f"[{ts}] {txt}" for ts, txt in sorted(script_blocks.items()) if txt
    )

    # ── Step 4a: Phase 1 — Shot maps for ALL target clusters (unconstrained)
    print(f"\n{'='*60}")
    print(f"Phase 1: Shot maps ({len(work_clusters)} cluster(s))...")
    all_shot_maps = {}

    # Load cached shot maps if available
    shot_maps_cache_path = PROJECT_DIR / "shot_maps_cache.json"
    cached_maps = {}
    if shot_maps_cache_path.exists():
        try:
            cached_maps = json.loads(shot_maps_cache_path.read_text(encoding="utf-8"))
            print(f"  Loaded shot map cache: {len(cached_maps)} cluster(s) cached")
        except Exception:
            cached_maps = {}

    # Separate cached clusters from ones needing generation
    clusters_to_generate = []
    for cid in work_clusters:
        if cid in cached_maps:
            all_shot_maps[cid] = cached_maps[cid]
            def _count_shots(entry):
                s = entry.get("shots", 1)
                return len(s) if isinstance(s, list) else (s if isinstance(s, (int, float)) else 1)
            n_shots = sum(_count_shots(e) for e in cached_maps[cid])
            print(f"  [{cid}] Using cached shot map: {n_shots} shots" +
                  (" (--force: content prompts will be regenerated)" if args.force else ""))
        else:
            clusters_to_generate.append(cid)

    if clusters_to_generate:
        print(f"\n  Generating shot maps for {len(clusters_to_generate)} clusters (4 parallel)...")

        def _generate_one_shot_map(cid):
            """Generate shot map for one cluster — runs in thread pool."""
            cluster_dict = clusters_meta[cid]
            full_text = assemble_cluster_text(cluster_dict, script_blocks)
            aerial = beat_requires_aerial(full_text)

            print(f"  [{cid}] {cluster_dict.get('name','')} — {cluster_dict.get('location_tag','')} — "
                  f"aerial={'REQUIRED' if aerial else 'no'}", flush=True)

            dn_key_shots = (directors_notes or {}).get(cid, {}).get("key_shots", [])
            shot_map = generate_shot_map(
                full_text, cid,
                director_key_shots=dn_key_shots,
                cluster_dict=cluster_dict,
            )

            # Handle failed shot map — create minimal 1-shot-per-block map
            if not shot_map:
                print(f"  [WARN] {cid} shot map is empty — generating minimal coverage map", flush=True)
                cluster_blocks = cluster_dict.get("script_blocks", [])
                shot_map = []
                for bi, ts in enumerate(cluster_blocks, 1):
                    text = script_blocks.get(ts, "")[:200]
                    shot_map.append({
                        "sentence": text,
                        "sentence_index": bi,
                        "shot_count": 1,
                        "shots": [f"Coverage shot for [{ts}]: {text[:80]}"],
                        "source": "fallback",
                    })

            # Validate shot map coverage
            unmapped = validate_shot_map_coverage(shot_map, cluster_dict, script_blocks)
            if unmapped:
                shot_map = fix_shot_map_gaps(shot_map, unmapped, cluster_dict, script_blocks)
                still_unmapped = validate_shot_map_coverage(shot_map, cluster_dict, script_blocks)
                if still_unmapped:
                    print(f"  [{cid}] Programmatic fix: adding {len(still_unmapped)} entries", flush=True)
                    for ts in still_unmapped:
                        text = script_blocks.get(ts, "")[:200]
                        shot_map.append({
                            "sentence": text,
                            "sentence_index": len(shot_map) + 1,
                            "shot_count": 1,
                            "shots": [f"Coverage shot for [{ts}]: {text[:80]}"],
                            "source": "coverage_fix",
                        })

            return cid, shot_map

        from concurrent.futures import ThreadPoolExecutor, as_completed
        PARALLEL_SHOT_MAP_WORKERS = 4
        failed_maps = []

        with ThreadPoolExecutor(max_workers=PARALLEL_SHOT_MAP_WORKERS) as executor:
            futures = {
                executor.submit(_generate_one_shot_map, cid): cid
                for cid in clusters_to_generate
            }
            for future in as_completed(futures):
                cid = futures[future]
                try:
                    result_cid, shot_map = future.result()
                    all_shot_maps[result_cid] = shot_map
                    # Save cache incrementally
                    cached_maps[result_cid] = shot_map
                    shot_maps_cache_path.write_text(
                        json.dumps(cached_maps, indent=2, ensure_ascii=False), encoding="utf-8"
                    )
                    n = sum(len(e.get("shots", [])) if isinstance(e.get("shots"), list) else e.get("shot_count", 1) for e in shot_map)
                    print(f"  [{result_cid}] Shot map done: {n} shots", flush=True)
                except Exception as e:
                    print(f"  [{cid}] ERROR: Shot map failed — {e}", flush=True)
                    failed_maps.append(cid)

        if failed_maps:
            print(f"\n  WARNING: {len(failed_maps)} cluster(s) failed shot map generation: {', '.join(failed_maps)}")
            print(f"  These clusters will have no shots. Retry with: --clusters {','.join(failed_maps)}")

        if cid != work_clusters[-1]:
            time.sleep(2)  # brief pause between Phase 1 calls to avoid API rate limits

    # ── Step 4b: Pre-trim — mark director's key shots as protected; inject missing ones
    print(f"\n{'='*60}")
    all_shot_maps = mark_and_inject_director_shots(all_shot_maps, directors_notes)

    # ── Step 4c: Budget check and trim
    # When --no-trim: skip the LLM trim call, but still cap shot maps to previously trimmed counts
    if args.no_trim:
        trimmed_cache_path = PROJECT_DIR / "shot_maps_trimmed.json"
        if trimmed_cache_path.exists():
            try:
                prev_trimmed = json.loads(trimmed_cache_path.read_text(encoding="utf-8"))
                for cid, sm in all_shot_maps.items():
                    if sm and cid in prev_trimmed:
                        target = prev_trimmed[cid]
                        current = sum(
                            len(e.get("shots", [])) if isinstance(e.get("shots"), list) else e.get("shot_count", 1)
                            for e in sm
                        )
                        if current > target:
                            # Trim shots from the end to match the previously trimmed count
                            trimmed_sm = []
                            running = 0
                            for entry in sm:
                                sc = len(entry.get("shots", [])) if isinstance(entry.get("shots"), list) else entry.get("shot_count", 1)
                                if running + sc <= target:
                                    trimmed_sm.append(entry)
                                    running += sc
                                elif running < target:
                                    # Partial — trim shots list to fit
                                    remaining = target - running
                                    if isinstance(entry.get("shots"), list):
                                        entry["shots"] = entry["shots"][:remaining]
                                        entry["shot_count"] = remaining
                                    trimmed_sm.append(entry)
                                    running += remaining
                                    break
                                else:
                                    break
                            all_shot_maps[cid] = trimmed_sm
                            print(f"  [{cid}] Capped to trimmed count: {current} → {target} shots")
            except Exception:
                pass

    if not args.no_trim:
        existing_shot_count = sum(
            1 for r in existing_rows
            if r.get("scene_cluster_id") not in set(work_clusters)
        )
        new_shots = sum(
            sum(e.get("shot_count", len(e.get("shots", []))) for e in sm)
            for sm in all_shot_maps.values() if sm
        )
        total_planned = existing_shot_count + new_shots

        # Calculate sentence floor — one shot per sentence, across all clusters.
        # This is the hard minimum; the budget trim's sole-shot floor enforces it
        # programmatically. Setting a budget below this is rejected.
        sentence_floor = sum(
            len(sm) for sm in all_shot_maps.values() if sm
        ) + existing_shot_count

        # Calculate script duration and duration-based shot ranges.
        # True crime typically cuts at 3–5s per shot; ranges computed from runtime.
        script_words = sum(len(text.split()) for text in script_blocks.values())
        script_minutes = script_words / 150  # 150 wpm
        script_seconds = script_minutes * 60
        dur_3s = int(script_seconds / 3)
        dur_4s = int(script_seconds / 4)
        dur_5s = int(script_seconds / 5)

        # Recommended budget: midpoint between floor and planned, aligned with 4s pace
        floor_for_recommend = max(sentence_floor, dur_5s)
        recommended_default = min(total_planned, max(floor_for_recommend, dur_4s))

        print(f"\n{'='*60}")
        print(f"  SHOT BUDGET")
        print(f"  Script: ~{script_minutes:.0f} minutes ({script_words} words)")
        print(f"  Phase 1 planned: {total_planned} shots (content-demanded ceiling)")
        print(f"  Sentence floor: {sentence_floor} shots (one per sentence — cannot go below)")
        print(f"  Duration range (3–5s per shot): {dur_5s}–{dur_3s} shots")
        print(f"  Recommended: {max(sentence_floor, dur_4s)}–{total_planned}")

        # Set budget — from flag, TTY prompt, or recommended default
        if args.budget:
            budget = args.budget
            print(f"  Budget set to: {budget} (from --budget flag)")
            if budget < sentence_floor:
                print(f"  [WARNING] Budget {budget} is below sentence floor ({sentence_floor}). "
                      f"The sole-shot floor will block cuts; effective total will rise toward {sentence_floor}.")
        elif sys.stdin.isatty():
            while True:
                user_input = input(f"\n  Set shot budget [{recommended_default}, min {sentence_floor}]: ").strip()
                if not user_input:
                    budget = recommended_default
                    print(f"  Using recommended: {budget}")
                    break
                if not user_input.isdigit():
                    print(f"  Invalid input. Enter a number between {sentence_floor} and {total_planned}.")
                    continue
                budget = int(user_input)
                if budget < sentence_floor:
                    print(f"  Rejected — {budget} is below the sentence floor ({sentence_floor}). "
                          f"Every sentence must have at least one shot. Try again.")
                    continue
                print(f"  Budget set to: {budget}")
                break
        else:
            budget = recommended_default
            print(f"  No TTY — using recommended: {budget}")

        all_shot_maps = run_budget_trim(all_shot_maps, existing_shot_count, budget=budget)

        # Save trimmed shot maps back to cache so incremental --no-trim runs use correct counts
        shot_maps_cache_path.write_text(
            json.dumps({cid: all_shot_maps[cid] for cid in all_shot_maps}, indent=2, ensure_ascii=False),
            encoding="utf-8"
        )
        print(f"  Shot map cache updated with post-trim counts")

    # Save post-trim shot maps so we can verify actual vs planned
    trimmed_cache_path = PROJECT_DIR / "shot_maps_trimmed.json"
    # Load existing trim counts and merge — single-cluster reruns must not overwrite other clusters
    trimmed_counts = {}
    if trimmed_cache_path.exists():
        try:
            trimmed_counts = json.loads(trimmed_cache_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            pass
    for cid, sm in all_shot_maps.items():
        if sm:
            trimmed_counts[cid] = sum(
                len(e['shots']) if isinstance(e.get('shots'), list) else e.get('shots', 1)
                for e in sm
            )
    trimmed_cache_path.write_text(json.dumps(trimmed_counts, indent=2), encoding="utf-8")
    print(f"  Post-trim counts saved to {trimmed_cache_path.name}")

    # ── Phase 1 + trim complete. Exit if --phase1-only
    if args.phase1_only:
        total = sum(
            sum(len(e['shots']) if isinstance(e.get('shots'), list) else e.get('shots', 1) for e in sm)
            for sm in all_shot_maps.values() if sm
        )
        print(f"\n{'='*60}")
        print(f"Phase 1 complete: {total} shots across {len(all_shot_maps)} clusters")
        print(f"Shot maps cached. Run without --phase1-only to generate content.")
        print(f"{'='*60}")
        return

    # ── Step 4d: Phase 2 — Content generation per cluster
    print(f"\n{'='*60}")
    print(f"Phase 2: Content generation ({len(work_clusters)} cluster(s))...")
    new_cluster_rows = {}   # cluster_id → [rows]
    failed_clusters  = []
    # Lint feedback accumulator — track common violations across clusters
    # so subsequent clusters get warnings about mistakes the LLM keeps making
    _lint_feedback_counts = {}  # violation_type → count

    for cid in work_clusters:
        cluster_dict = clusters_meta[cid]
        full_text    = assemble_cluster_text(cluster_dict, script_blocks)
        aerial       = beat_requires_aerial(full_text)
        shot_map     = all_shot_maps.get(cid)  # use pre-planned (possibly trimmed) shot map
        # Scan cluster narration for explicit group counts (>=5) — passed to lint
        # so wide shots that undershoot the established crowd size are flagged.
        population_anchor = _extract_population_anchor(full_text)
        if population_anchor:
            _pac, _pan, _pap = population_anchor
            print(f"  [{cid}] Population anchor: '{_pap}' ({_pac} figures) — wide shots must reflect this")

        # Collect all clusters that come before this one in plan order (already shot)
        cid_index      = cluster_order.index(cid) if cid in cluster_order else 0
        prior_clusters = [clusters_meta[pid] for pid in cluster_order[:cid_index]
                          if pid in clusters_meta]

        print(f"\n{'='*60}")
        print(f"  [{cid}] {cluster_dict.get('name','')} — {cluster_dict.get('location_tag','')} — "
              f"aerial={'REQUIRED' if aerial else 'no'}")

        user_msg = build_cluster_user_msg(
            cluster_dict, cast_db, loc_db, aerial, full_text,
            full_script=all_script_text,
            enums=enums,
            prior_clusters=prior_clusters,
        )

        # Build per-cluster system prompt with filtered reference data
        shots_system_prompt = build_system_prompt(
            style_bible_text=style_text,
            cast_json_text=cast_prompt,
            locations_json_text=loc_prompt,
            enums_json_text=json.dumps(enums, indent=2),
            mode="shots",
            enums=enums,
            cluster_cast_tags=cluster_dict.get("cast_tags", ""),
            cluster_location_tag=cluster_dict.get("location_tag", ""),
            cast_db=cast_db,
            loc_db=loc_db,
        )

        # Inject lint feedback from previous clusters — warn about common mistakes
        if _lint_feedback_counts:
            top_violations = sorted(_lint_feedback_counts.items(), key=lambda x: -x[1])[:5]
            feedback_lines = ["\nCOMMON MISTAKES FROM PREVIOUS CLUSTERS — AVOID THESE:"]
            for vtype, count in top_violations:
                feedback_lines.append(f"  - {vtype} (occurred {count}x)")
            user_msg += "\n".join(feedback_lines) + "\n"

        # ── Pass 2: Inject approved shot map + per-shot briefs into generation prompt
        if shot_map:
            shot_briefs = build_shot_briefs(
                shot_map, cluster_dict, loc_db, cast_db, enums,
                directors_notes=directors_notes,
            )
            cluster_dir_notes = directors_notes.get(cid, {})
            key_shots = cluster_dir_notes.get("key_shots", [])
            shot_map_block = format_shot_map_for_generation(
                shot_map, shot_briefs,
                director_cluster_notes=cluster_dir_notes,
                director_key_shots=key_shots,
                existing_rows=existing_rows,
                current_cluster_id=cid,
            )
            user_msg += shot_map_block

        # Compute expected count before generation so call_with_retry can trim internally
        expected = None
        if shot_map:
            expected = sum(e.get("shot_count", len(e.get("shots", []))) for e in shot_map)
            if aerial:
                expected += 1

        # Check for cached Phase 2 output from a previous crashed run
        phase2_cache_path = PROJECT_DIR / f".phase2_cache_{cid}.json"
        if phase2_cache_path.exists() and args.force:
            try:
                cached_shots = json.loads(phase2_cache_path.read_text(encoding="utf-8"))
                if cached_shots and len(cached_shots) >= (expected or 1) * 0.8:
                    print(f"  [{cid}] Loaded {len(cached_shots)} shots from Phase 2 cache (skipping regeneration)")
                    shots = cached_shots
                    # Jump straight to lint
                    # (skip the batch/generation block below)
                    expected = len(shots)
                    goto_lint = True
                else:
                    goto_lint = False
                    phase2_cache_path.unlink(missing_ok=True)
            except Exception:
                goto_lint = False
                phase2_cache_path.unlink(missing_ok=True)
        else:
            goto_lint = False

        # Batch Phase 2 for large clusters — split into groups of PHASE2_BATCH_SIZE
        PHASE2_BATCH_SIZE = 12
        if goto_lint:
            pass  # Shots loaded from cache — skip generation
        elif expected and expected > PHASE2_BATCH_SIZE and shot_map:
            # Build all batch jobs up front, then run them concurrently.
            # Sentence order MUST be preserved — results are spliced back in
            # input-order regardless of completion order.
            print(f"  [{cid}] Batching: {expected} shots in batches of {PHASE2_BATCH_SIZE}")
            base_user_msg = user_msg.replace(shot_map_block, "")
            cluster_dir_notes = directors_notes.get(cid, {})

            # Pre-compute every batch's slice + user message
            batch_jobs = []
            batch_start = 0
            brief_idx = 0
            while batch_start < len(shot_map):
                batch_end = min(batch_start + PHASE2_BATCH_SIZE, len(shot_map))
                batch_map = shot_map[batch_start:batch_end]
                batch_brief_count = sum(e.get("shot_count", len(e.get("shots", []))) for e in batch_map)
                batch_briefs_slice = shot_briefs[brief_idx:brief_idx + batch_brief_count] if shot_briefs else None
                batch_expected = batch_brief_count
                batch_aerial = aerial if batch_start == 0 else False
                if batch_aerial:
                    batch_expected += 1

                batch_block = format_shot_map_for_generation(
                    batch_map, batch_briefs_slice,
                    director_cluster_notes=cluster_dir_notes,
                    director_key_shots=cluster_dir_notes.get("key_shots", []),
                    existing_rows=existing_rows,
                    current_cluster_id=cid,
                )
                batch_jobs.append({
                    "num": len(batch_jobs) + 1,
                    "sentence_range": (batch_start + 1, batch_end),
                    "expected": batch_expected,
                    "aerial": batch_aerial,
                    "user_msg": base_user_msg + batch_block,
                    "shot_map": batch_map,
                })
                brief_idx += batch_brief_count
                batch_start = batch_end

            total_batches = len(batch_jobs)
            print(f"  [{cid}] Running {total_batches} batches in parallel (max {PARALLEL_BATCH_WORKERS} concurrent)")

            def _run_phase2_batch(job):
                return call_with_retry(
                    shots_system_prompt, job["user_msg"], f"{cid}/B{job['num']}",
                    enums, cast_db, job["aerial"],
                    max_retries=args.max_retries,
                    expected=job["expected"],
                    shot_map=job["shot_map"],
                )

            batch_results = run_batches_in_parallel(batch_jobs, _run_phase2_batch, label="phase2")

            # Splice in input order (= sentence order)
            shots = []
            for idx, result, exc in batch_results:
                job = batch_jobs[idx]
                rng = job["sentence_range"]
                if exc is not None:
                    print(f"  [{cid}] Batch {job['num']} (sentences {rng[0]}-{rng[1]}) failed: "
                          f"{type(exc).__name__}: {str(exc)[:120]} — sentences will have gaps")
                    continue
                if result:
                    print(f"  [{cid}] Batch {job['num']} (sentences {rng[0]}-{rng[1]}): "
                          f"{len(result)}/{job['expected']} shots OK")
                    shots.extend(result)
                else:
                    print(f"  [{cid}] Batch {job['num']} (sentences {rng[0]}-{rng[1]}): "
                          f"returned no shots — sentences will have gaps")
        elif not goto_lint:
            shots = call_with_retry(
                shots_system_prompt, user_msg, cid,
                enums, cast_db, aerial,
                max_retries=args.max_retries,
                expected=expected,
                shot_map=shot_map,
            )

        # Post-generation check: warn only (trim already happened inside call_with_retry)
        if shots and expected:
            actual = len(shots)
            if actual < expected:
                print(f"  [{cid}] WARNING: shot map planned {expected} shots but LLM generated {actual} "
                      f"({expected - actual} missing)")
            elif actual > expected:
                # Shouldn't happen — call_with_retry trims — but keep as safety net
                shots = shots[:expected]
                print(f"  [{cid}] Trimmed to {expected} shots (safety net)")

        # ── Pass 3.4: Auto-fix atomic violations (word-level slips, deterministic)
        # Runs BEFORE lint so the lint retry only has to handle structural issues.
        # If all remaining violations become atomic-only after the lint, we save
        # one full LLM retry cycle on the common case.
        if shots:
            fix_count = auto_fix_atomic(shots, cast_db=cast_db)
            if fix_count:
                print(f"  [{cid}] Auto-fix: {fix_count} atomic correction(s) applied pre-lint")

        # Save Phase 2 output (post auto-fix) before lint/audit — if pipeline crashes
        # during lint or audit, these shots can be loaded on restart instead of
        # regenerating from scratch.
        if shots:
            phase2_cache_path = PROJECT_DIR / f".phase2_cache_{cid}.json"
            phase2_cache_path.write_text(json.dumps(shots, indent=2, ensure_ascii=False), encoding="utf-8")

        # ── Pass 3.5: Programmatic lint — fix deterministic violations before audit
        if shots:
            lint_results = lint_shots_content(shots, cluster_dict, population_anchor=population_anchor)
            if lint_results:
                total_viols = sum(len(v) for _, v in lint_results)
                print(f"  [{cid}] Lint: {total_viols} violations in {len(lint_results)} shots — retrying")
                # Accumulate violation types for feedback to next cluster
                for _, viols in lint_results:
                    for v in viols:
                        # Extract the violation type (first phrase before the detail)
                        vtype = v.split(".")[0].split("—")[0].strip()[:80]
                        _lint_feedback_counts[vtype] = _lint_feedback_counts.get(vtype, 0) + 1
                # Surgical retry: only regenerate the violating shots, not the whole array.
                # Batch the retry into chunks so the user message stays under SDK limits,
                # and run batches concurrently for speedup. Order doesn't matter — each
                # batch operates on disjoint shot indices, splice happens at the end.
                LINT_RETRY_BATCH = 10
                sorted_lint = sorted(lint_results, key=lambda x: x[0])
                violating_indices = {idx for idx, _ in lint_results}
                merged = list(shots)
                orig_viols_per_shot = {idx: viols for idx, viols in lint_results}
                improved = 0
                kept_original = 0
                batch_failures = 0

                # Build all batch jobs up front
                lint_batch_jobs = []
                for batch_start in range(0, len(sorted_lint), LINT_RETRY_BATCH):
                    batch = sorted_lint[batch_start:batch_start + LINT_RETRY_BATCH]
                    batch_indices = [idx for idx, _ in batch]

                    corrections = "\n\nLINT CORRECTIONS REQUIRED — regenerate ONLY the shots listed below.\n"
                    corrections += "Return a JSON array containing ONLY the corrected shots (same array index order).\n"
                    corrections += "Do NOT return the clean shots — they will be kept as-is.\n\n"
                    for shot_idx, viols in batch:
                        shot_json = json.dumps(merged[shot_idx], indent=2)
                        corrections += f"Shot {shot_idx + 1} (CURRENT):\n{shot_json}\n"
                        corrections += "Violations:\n"
                        for v in viols:
                            corrections += f"  - {v}\n"
                        corrections += "\n"
                    corrections += f"Return EXACTLY {len(batch_indices)} corrected shots as a JSON array."

                    lint_batch_jobs.append({
                        "num": len(lint_batch_jobs) + 1,
                        "indices": batch_indices,
                        "user_msg": user_msg + corrections,
                    })

                total_batches = len(lint_batch_jobs)
                if total_batches > 1:
                    print(f"  [{cid}] Lint retry: {total_batches} batches in parallel "
                          f"(max {PARALLEL_BATCH_WORKERS} concurrent)")

                def _run_lint_batch(job):
                    return call_with_retry(
                        shots_system_prompt, job["user_msg"],
                        cid, enums, cast_db, aerial, max_retries=1,
                        expected=len(job["indices"]),
                    )

                lint_results_parallel = run_batches_in_parallel(
                    lint_batch_jobs, _run_lint_batch, label="lint_retry"
                )

                # Splice each batch's results back. Order across batches doesn't matter
                # because each batch's indices are disjoint.
                for idx, corrected, exc in lint_results_parallel:
                    job = lint_batch_jobs[idx]
                    if exc is not None:
                        print(f"  [{cid}] Lint retry batch {job['num']} failed: "
                              f"{type(exc).__name__} — keeping originals for this batch")
                        batch_failures += 1
                        continue
                    if not corrected or len(corrected) != len(job["indices"]):
                        batch_failures += 1
                        continue
                    # Splice corrected shots back — but only keep corrections that improved
                    for new_shot, orig_idx in zip(corrected, job["indices"]):
                        new_viols = lint_shots_content([new_shot], cluster_dict, population_anchor=population_anchor)
                        new_count = sum(len(v) for _, v in new_viols) if new_viols else 0
                        old_count = len(orig_viols_per_shot.get(orig_idx, []))
                        if new_count <= old_count:
                            merged[orig_idx] = new_shot
                            improved += 1
                        else:
                            kept_original += 1

                # Re-apply trim and finalize
                if shot_map and len(merged) > expected:
                    merged = merged[:expected]
                shots = merged
                re_results = lint_shots_content(shots, cluster_dict, population_anchor=population_anchor)
                remaining = len(re_results)
                batch_note = f" ({batch_failures} batch(es) failed)" if batch_failures else ""
                print(f"  [{cid}] Lint retry: {improved} improved, {kept_original} kept original — "
                      f"{remaining} shot(s) still have violations{batch_note}")
            else:
                print(f"  [{cid}] Lint: all shots clean")

        if shots is None:
            failed_clusters.append(cid)
            partial_row = {k: "" for k in MANIFEST_COLUMNS}
            partial_row["scene_cluster_id"] = cid
            partial_row["beat_text"]        = full_text[:500]
            partial_row["notes"]            = "ENUM_INVALID: LLM failed after retries"
            partial_row["image_status"]     = "failed"
            save_partial([partial_row], cid)
        else:
            rows = assemble_rows(cid, shots, cluster_dict, full_script_text=full_text, enums=enums)
            # Cap: max 1 aerial_wide per cluster — one establishing aerial is enough
            aerial_indices = [i for i, r in enumerate(rows) if r.get("shot_role") == "aerial_wide"]
            if len(aerial_indices) > 1:
                drop = set(aerial_indices[1:])
                rows = [r for i, r in enumerate(rows) if i not in drop]
                print(f"  [{cid}] Capped aerial_wide: dropped {len(drop)} extra aerial(s), kept 1")
            # Fix corrupted rows in place — the correct values are known.
            # scene_cluster_id is always the current cid, shot_label is sequential.
            _fixed_count = 0
            for idx, r in enumerate(rows):
                sc = r.get("scene_cluster_id", "")
                sl = r.get("shot_label", "")
                if not sc.startswith("C"):
                    r["scene_cluster_id"] = cid
                    _fixed_count += 1
                if sl and not str(sl).replace(".", "").isdigit():
                    r["shot_label"] = str(idx + 1)
                    _fixed_count += 1
                # Ensure coverage_order matches shot_label
                r["coverage_order"] = str(idx + 1)
                r["shot_label"] = str(idx + 1)
            if _fixed_count:
                print(f"  [{cid}] Fixed {_fixed_count} corrupted field(s) in assembled rows")
            new_cluster_rows[cid] = rows
            print(f"  [{cid}] {len(rows)} rows assembled")

            # ── Pass 3: Audit FIRST, then resolve ONCE ──────────────────────
            # Audit runs before resolution so video enrichment only happens once.
            # Wrapped in try/except: transient SDK exceptions during audit must
            # not kill the cluster — the lint-retried shots are good enough to
            # ship without audit polish, and we still want video enrichment + sync.
            print(f"  [{cid}] Prompt audit (pass 3)...")
            try:
                audited_shots = audit_and_fix_shots(
                    [dict(s) for s in shots], full_text, cid
                )
            except Exception as e:
                print(f"  [{cid}] Audit failed: {type(e).__name__}: {str(e)[:120]} — skipping audit, "
                      f"shipping lint-retry shots as-is")
                audited_shots = None

            # Apply audit fixes if any
            if audited_shots:
                audit_fix_count = 0
                for i, (orig, audited) in enumerate(zip(shots, audited_shots)):
                    if i >= len(rows):
                        break
                    if orig.get("content_prompt") != audited.get("content_prompt"):
                        rows[i]["content_prompt"] = audited["content_prompt"]
                        audit_fix_count += 1
                        # Log what the audit changed for tracking
                        _old = orig.get("content_prompt", "")[:80]
                        _new = audited.get("content_prompt", "")[:80]
                        print(f"    Audit fix {audit_fix_count}: shot {i+1} — {_old}... → {_new}...")
                if audit_fix_count:
                    print(f"  [{cid}] Audit found {audit_fix_count} fixes")
                else:
                    print(f"  [{cid}] Audit passed — all shots clean")
            else:
                # audited_shots is None either because audit returned nothing OR audit crashed
                pass  # message already printed above (or "passed" if audit returned empty)

            # Merge + resolve (image + video enrichment). Wrapped because video
            # enrichment is another LLM call — same SDK transient risk. On failure
            # the rows still go to manifest with empty video_prompts; later
            # --enrich-video can fix them.
            try:
                _merge_and_resolve(
                    cid, rows, existing_rows, new_cluster_rows, cluster_order,
                    output_path, cast_db=cast_db, loc_db=loc_db,
                    style_lock=style_lock_line,
                )
            except Exception as e:
                print(f"  [{cid}] Merge/resolve failed: {type(e).__name__}: {str(e)[:120]} — "
                      f"saving rows without video enrichment (rerun --enrich-video later)")
                # Save rows directly to manifest without enrichment so the cluster
                # at least lands in the CSV
                new_cluster_rows[cid] = rows
                try:
                    all_rows = existing_rows + sum(
                        [new_cluster_rows[c] for c in cluster_order if c in new_cluster_rows], []
                    )
                    save_manifest(all_rows, output_path)
                except Exception:
                    pass

            # Now push to dashboard
            # Force filesystem flush so the server reads the latest CSV
            os.sync()
            _sync_to_dashboard()

            # Reload existing_rows so the next cluster sees this one
            existing_rows, _ = load_existing_manifest(output_path)

        # Brief pause between clusters to respect rate limits
        if cid != work_clusters[-1]:
            time.sleep(1)

    if not new_cluster_rows:
        print("\nNo new rows to write (all clusters failed or were skipped).")

    # ── Summary ────────────────────────────────────────────────────────────────
    print(f"\n{'='*60}")
    print("  DONE")
    print(f"{'='*60}")
    print(f"  Processed: {len(new_cluster_rows)} clusters")
    if failed_clusters:
        print(f"  FAILED:    {len(failed_clusters)} clusters — {', '.join(failed_clusters)}")
        print(f"  Partial rows saved to: {PARTIAL_OUT}")
        print(f"  To retry: python automate.py --clusters {','.join(failed_clusters)} --force")
    total_s = 0
    for rows in new_cluster_rows.values():
        for r in rows:
            try:
                total_s += int(r.get("duration_s") or 8)
            except (ValueError, TypeError):
                total_s += 8
    if total_s:
        print(f"  New footage: ~{total_s}s ({total_s // 60}m {total_s % 60}s raw)")
    if not args.no_start and new_cluster_rows:
        print(f"  Dashboard: http://127.0.0.1:8420")


if __name__ == "__main__":
    main()
