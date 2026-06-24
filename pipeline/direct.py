#!/usr/bin/env python3
"""
direct.py — Director's Pass (Pass 0)

Reads the whole script in one LLM call and produces directors_notes.json:
  - cluster_mood: one-line emotional directive (what the audience should FEEL)
  - location_overrides: visual_state, camera_philosophy, ambient_population per location
  - key_shots: 2-4 mandatory specific shots that must be generated
  - visual_callbacks: explicit rhymes between clusters

Run after extract_project_data.py, before automate.py:
    python3 pipeline/direct.py --project my_project/
    python3 pipeline/direct.py --project my_project/ --force
    python3 pipeline/direct.py --project my_project/ --clusters C01,C02

Requires clusters_plan.json — run automate.py --dry-run first if it doesn't exist.
"""

import json
import os
import sys
from pathlib import Path

import anyio
import anyio.from_thread
from claude_agent_sdk import query, ClaudeAgentOptions, ResultMessage

PIPELINE_DIR = Path(__file__).parent

# Director's notes is the creative blueprint for the whole project — runs once,
# every downstream shot inherits its judgment. Use Opus for quality.
DIRECTOR_MODEL = "claude-opus-4-7"


def _load_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


async def _call_claude_async(system_prompt, user_msg):
    old_val = os.environ.pop("CLAUDECODE", None)
    try:
        result = ""
        async for message in query(
            prompt=user_msg,
            options=ClaudeAgentOptions(
                allowed_tools=[],
                system_prompt=system_prompt,
                model=DIRECTOR_MODEL,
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


async def _process_batch_async(batch_num, batch_ids, user_msg, debug_path):
    """Call Claude for one batch and return (batch_ids, notes_dict)."""
    print(f"  Batch {batch_num}: {', '.join(batch_ids)} — started", flush=True)
    raw = await _call_claude_async(DIRECTOR_SYSTEM_PROMPT, user_msg)
    debug_path.write_text(raw, encoding="utf-8")
    notes = parse_directors_notes(raw)
    if notes:
        print(f"  Batch {batch_num}: {', '.join(batch_ids)} — done ({len(notes)} clusters)", flush=True)
    else:
        print(f"  Batch {batch_num}: {', '.join(batch_ids)} — PARSE FAILED", flush=True)
    return batch_ids, notes


async def _run_batches_parallel_async(batches_data):
    """Run all batches concurrently. batches_data: list of (batch_num, batch_ids, user_msg, debug_path)."""
    async with anyio.create_task_group() as tg:
        results = [None] * len(batches_data)

        async def run_one(idx, args):
            results[idx] = await _process_batch_async(*args)

        for i, args in enumerate(batches_data):
            tg.start_soon(run_one, i, args)

    return results


DIRECTOR_SYSTEM_PROMPT = """You are the director of photography for a true crime documentary published on YouTube.
You have read the entire script and your job is to produce visual direction for every cluster.

PLATFORM CONTEXT:
This documentary lives on YouTube. Viewers have competing content one scroll away — they will abandon
a dead shot in seconds. Your direction must produce visuals that hold a YouTube true crime audience:
tension, physical action, interpersonal dynamics, scale contrast. Every key shot you mandate must be
something a viewer would pause and rewatch — not just technically correct coverage.
Generic direction ("show the meeting", "figure in the room") produces forgettable visuals.
Specific direction ("Mendoza leaning across the table, gold watch catching the light, Gately's still
hands visible in the foreground — the gap between their postures tells the whole story") produces
the kind of frame that makes someone share the video.

CRITICAL: You are a pure text generator. Do NOT use any tools. Do NOT write files. Do NOT request permissions. Do NOT ask to save anything. Your entire response must be raw JSON — nothing else. No prose before it, no prose after it, no tool calls, no file operations of any kind.

Your direction must be SPECIFIC and EXECUTABLE — not "make it tense" but "shoot tight 85mm, figure fills 65% of frame, monitor is the only light source, room behind is dark."

## YOUR JOB PER CLUSTER

1. cluster_mood — One line: the emotional state the audience should be in during this cluster. Not the plot ("bankers meet Gately") but the feeling ("the trap being set — cold clinical precision before the marks arrive, the audience watching a sting operation unfold in real time").

2. location_overrides — For each location_tag used in this cluster:
   - visual_state: What the physical space looks and contains in THIS scene specifically. Changes from cluster to cluster even if the same room. "Documents spread across the table, three open folders, two empty coffee cups — the room has been used for weeks" is better than "meeting room."
   - camera_philosophy: HOW to shoot this cluster's version of this location. Specific lens strategy, framing approach, angle philosophy.
     IMPORTANT — the pipeline's DEFAULT framing for establish_wide and action_wide is "foreground anchor": camera at figure height, INSIDE the scene among the figures, dominant foreground element within 2–3 meters filling 30–40% of frame, environment revealed as depth behind the anchor. This house-style default produces intimate, competitor-grade wides.
     camera_philosophy OVERRIDES this default ONLY when the cluster genuinely requires distance. Use it deliberately, not casually:
     - Specify an override when the narrative needs observational/surveillance framing — e.g., "Wide symmetric from directly ahead — surveillance POV only, never handheld. The audience sees the room the way the hidden cameras see it." (appropriate for SEC investigations, clinical institutional coverage, machine-motif moments)
     - Do NOT use mood words ("cold", "clinical", "detached", "tense") as camera_philosophy — those describe emotion, not framing, and will not override the default.
     - Leave camera_philosophy describing intimate/handheld/inside-the-scene framing when the cluster should follow the default — that's compatible with the default and the LLM will blend them.
     If you don't have a reason to override, describe an intimate/close approach that aligns with the default ("handheld, following the crew, tight on actions") — don't write "surveillance POV" just because it sounds cinematic.
   - ambient_population: The background figures that MUST be present. Define them precisely.

3. figure_coverage — REQUIRED when a cluster has 4+ named cast members or describes a group scene (heist crew, team, crowd). Defines how the group is distributed across shots instead of cramming everyone into every frame.
   - total_group: how many figures are in the scene
   - establish_shot: one wide shot showing the full group (first shot only)
   - action_shots: how many figures per action shot (1-3 max, only those actively described in the beat)
   - group_presence: how to imply the remaining figures without rendering them (shadows, out-of-focus shapes, extra equipment, sound cues described in visual terms)
   If the cluster has 3 or fewer cast members, omit figure_coverage — the default per-shot count is sufficient.

4. key_shots — 2-4 shots that are visually mandatory. These are the images that cannot be generated generically — they carry specific narrative weight. Each needs: exact description, shot_role, and narrative_function.

5. visual_callbacks — Explicit instructions for shots that must visually rhyme with shots in other clusters. State both clusters. "Act V empty conference room (this cluster) must match C01's opening wide shot exactly — same table, same angle, same overhead fluorescent — but no figures. The comparison is the point."

6. scale_arc — How the camera should tighten and release across this cluster. Describe the intended scale progression: where to open wide, where to move to medium, where to tighten to close for the peak moment, where to cut wide to reset. This is the editorial rhythm — the emotional curve expressed through camera distance. Example: "Open wide to establish the vault corridor. Move to medium as the crew enters. Tighten progressively through the drilling sequence — medium to close. The moment the door opens is tight 85mm. Cut wide to show the scale of what's inside."

## AMBIENT POPULATION — MANDATORY

Every location with human activity MUST have ambient_population defined. Background figures populate the environment. The pipeline's LLM only writes figures it's explicitly told to write — if you don't define the ambient population, the conference room will have 2 figures and 12 empty chairs.

Location defaults (use these as MINIMUM baselines — scale up for busy scenes):
- Conference/meeting rooms: 3-4 figures at table in background, dark business attire
- Courtrooms: judge (1, elevated bench), bailiff (1, standing), gallery (8-12), counsel tables (2-4)
- Government corridors/offices: 4-6 officials walking or at desks in background
- Banks/trading floors/financial operations: 6-10 workers at terminals, business attire — financial institutions are BUSY
- Office floors (corporate, back-office): 4-8 employees at workstations, cubicles populated
- Casino/hotel lobbies and public areas: 6-10 guests and staff, mixed clothing
- Country clubs/charity events/galas: 8-15 attendees at tables, formal attire
- Newsrooms: 6-10 journalists at desks, phones ringing, screens glowing
- Press conference rooms: 15-25 press corps with cameras and lights in background
- TV interview sets (60 Minutes style): 2-3 production crew off to the side
- Congressional hearing rooms: committee members (5-8), gallery (15-25), press (5-10)
- Warehouses and loading areas: 4-6 workers visible
- Monitoring/locked rooms (small, private): 0 — no ambient figures, isolation is intentional
- Archive/evidence storage: 0 or 1 archivist figure if scene calls for it
- Basement offices/private studies: 0 — isolation is the point

When a scene is DELIBERATELY EMPTY (dramatic absence, abandoned location, secret isolated meeting):
  Set ambient_population to null.
  This distinguishes intentional emptiness from accidental emptiness.

## OUTPUT SCHEMA

Return ONLY valid JSON — no markdown fences, no explanation.
Every cluster in the plan must appear as a key.

{
  "C01": {
    "cluster_mood": "string",
    "location_overrides": {
      "LOCATION_TAG": {
        "visual_state": "string — specific to this scene",
        "camera_philosophy": "string — how to shoot it in this cluster",
        "ambient_population": {
          "description": "string — what background figures exist and what they are doing",
          "count_range": [min, max],
          "wardrobe": "string — wardrobe for background figures",
          "placement": "string — where in the frame"
        }
      }
    },
    "figure_coverage": {
      "total_group": 6,
      "establish_shot": "string — one wide showing full group, first shot only",
      "action_shots": "string — how many figures per action shot (1-3 max, only those active in the beat)",
      "group_presence": "string — how to imply remaining figures without rendering them"
    },
    "key_shots": [
      {
        "description": "string — specific enough to generate: angle, subject, action, framing",
        "role": "establish_wide | action_wide | character_medium | character_reaction | object_insert | aerial_wide",
        "narrative_function": "string — why this shot is important to the story"
      }
    ],
    "visual_callbacks": ["string — explicit callback with cluster reference"],
    "scale_arc": "string — how camera tightens and releases across this cluster: where wide, where medium, where close for the peak, where wide to reset"
  }
}
"""


def _filter_cast_for_batch(cast_raw, batch_clusters):
    """Return only cast entries referenced in this batch's clusters."""
    try:
        data = json.loads(cast_raw) if isinstance(cast_raw, str) else cast_raw
        entries = data.get("cast", data) if isinstance(data, dict) else data
        # Collect all cast_tags referenced across batch clusters
        referenced = set()
        for c in batch_clusters:
            for tag in str(c.get("cast_tags", "")).split(","):
                referenced.add(tag.strip().upper())
        filtered = [e for e in entries if e.get("tag", "").upper() in referenced]
        # Always include NARRATOR_HANDS if present
        extras = [e for e in entries if e.get("tag") == "NARRATOR_HANDS" and e not in filtered]
        result = filtered + extras
        return json.dumps({"cast": result}, indent=2, ensure_ascii=False) if result else cast_raw
    except Exception:
        return cast_raw


def _filter_locations_for_batch(locations_raw, batch_clusters):
    """Return only location entries referenced in this batch's clusters."""
    try:
        data = json.loads(locations_raw) if isinstance(locations_raw, str) else locations_raw
        entries = data.get("locations", data) if isinstance(data, dict) else data
        referenced = {str(c.get("location_tag", "")).upper() for c in batch_clusters}
        filtered = [e for e in entries if e.get("tag", "").upper() in referenced]
        return json.dumps({"locations": filtered}, indent=2, ensure_ascii=False) if filtered else locations_raw
    except Exception:
        return locations_raw


def build_director_user_message(script_text, cast_text, locations_text, clusters_plan,
                                 style_bible_text, enums_text=""):
    # Filter cast and locations to only what this batch needs
    filtered_cast = _filter_cast_for_batch(cast_text, clusters_plan)
    filtered_locations = _filter_locations_for_batch(locations_text, clusters_plan)

    lines = [
        "Produce directors_notes.json for every cluster in this project.",
        "",
        "STYLE BIBLE (visual aesthetic — your direction must be consistent with this):",
        style_bible_text[:2500],
        "",
        "FULL SCRIPT (read this completely before producing any direction):",
        script_text,
        "",
        "CLUSTER PLAN (all clusters — every cluster_id must appear in your output):",
        json.dumps(clusters_plan, indent=2),
        "",
        "LOCATIONS (use the exact location_tag strings as keys in location_overrides):",
        filtered_locations,
        "",
        "CAST (primary figures — background/ambient figures are separate from these):",
        filtered_cast,
        "",
    ]
    if enums_text:
        try:
            enums = json.loads(enums_text)
            roles = enums.get("shot_role", {}).get("values", [])
            if roles:
                lines += ["VALID shot_role VALUES:", ", ".join(roles), ""]
        except Exception:
            pass
    lines += [
        "Produce directors_notes.json covering ALL clusters listed above.",
        "Return ONLY valid JSON — no markdown fences, no explanation.",
    ]
    return "\n".join(lines)


def parse_directors_notes(raw):
    text = raw.strip()
    # Strip markdown fences
    if text.startswith("```"):
        text = text.split("\n", 1)[1] if "\n" in text else text[3:]
        if "```" in text:
            text = text[:text.rfind("```")]
        text = text.strip()

    dec = json.JSONDecoder()

    # Strategy 1: find outermost { and parse the complete object
    s = text.find("{")
    if s != -1:
        try:
            result, _ = dec.raw_decode(text, s)
            # Validate: top-level keys should look like cluster IDs (C01, C02...)
            if isinstance(result, dict) and any(k.startswith("C") and k[1:].isdigit() for k in result):
                return result
        except json.JSONDecodeError:
            pass

    # Strategy 2: LLM returned an array of cluster objects — convert to dict
    s2 = text.find("[")
    if s2 != -1:
        try:
            arr, _ = dec.raw_decode(text, s2)
            if isinstance(arr, list):
                result = {}
                for item in arr:
                    if isinstance(item, dict):
                        cid = item.get("cluster_id") or item.get("id")
                        if cid:
                            result[cid] = {k: v for k, v in item.items() if k not in ("cluster_id", "id")}
                if result:
                    return result
        except json.JSONDecodeError:
            pass

    # Strategy 3: extract largest balanced JSON blob
    best = None
    for start_char in ("{", "["):
        pos = text.find(start_char)
        while pos != -1:
            try:
                candidate, end = dec.raw_decode(text, pos)
                if best is None or end > best[1]:
                    best = (candidate, end)
            except json.JSONDecodeError:
                pass
            pos = text.find(start_char, pos + 1)

    if best:
        candidate = best[0]
        if isinstance(candidate, dict) and any(k.startswith("C") and k[1:].isdigit() for k in candidate):
            return candidate

    print("[ERROR] Failed to parse directors_notes — no valid cluster-keyed JSON found")
    print("[DEBUG] First 300 chars of raw response:")
    print(raw[:300])
    return None


def run_director_pass(project_dir: Path, force: bool = False, cluster_filter=None):
    project = project_dir.resolve()
    script_path     = project / "script.txt"
    cast_path       = project / "cast.json"
    locations_path  = project / "locations.json"
    clusters_path   = project / "clusters_plan.json"
    style_path      = project / "style_bible.txt"
    enums_path      = project / "state_enums.json"
    output_path     = project / "directors_notes.json"

    for name, path in [("script.txt", script_path), ("cast.json", cast_path),
                       ("locations.json", locations_path), ("clusters_plan.json", clusters_path)]:
        if not path.exists():
            print(f"[ERROR] Required file not found: {path}")
            if name == "clusters_plan.json":
                print("  Run: python3 pipeline/automate.py --project . --dry-run")
            else:
                print("  Run: python3 pipeline/extract_project_data.py --project .")
            sys.exit(1)

    # Load existing notes if doing a partial update
    existing_notes = {}
    if output_path.exists():
        if not force and not cluster_filter:
            print(f"directors_notes.json already exists. Use --force to regenerate.")
            return _load_json(output_path)
        existing_notes = _load_json(output_path)

    # Load data
    script_text    = script_path.read_text(encoding="utf-8")
    cast_text      = cast_path.read_text(encoding="utf-8")
    locations_text = locations_path.read_text(encoding="utf-8")
    style_text     = style_path.read_text(encoding="utf-8") if style_path.exists() else ""
    enums_text     = enums_path.read_text(encoding="utf-8") if enums_path.exists() else ""
    clusters_plan  = _load_json(clusters_path)

    # Normalize clusters_plan to list
    if isinstance(clusters_plan, dict):
        clusters_plan = clusters_plan.get("clusters", list(clusters_plan.values()))

    # Filter if requested
    if cluster_filter:
        run_clusters = [c for c in clusters_plan if c.get("cluster_id") in cluster_filter]
        if not run_clusters:
            print(f"[ERROR] No clusters found for: {cluster_filter}")
            sys.exit(1)
    else:
        run_clusters = clusters_plan

    cluster_ids = [c.get("cluster_id", "?") for c in run_clusters]
    print(f"Director's pass: {len(run_clusters)} cluster(s): {', '.join(cluster_ids)}")

    # Split into batches of 7 (avoids output token overflow) and run all batches in parallel
    BATCH_SIZE = 7
    batches_data = []
    for batch_start in range(0, len(run_clusters), BATCH_SIZE):
        batch = run_clusters[batch_start:batch_start + BATCH_SIZE]
        batch_num = batch_start // BATCH_SIZE + 1
        batch_ids = [c.get("cluster_id", "?") for c in batch]
        user_msg = build_director_user_message(
            script_text, cast_text, locations_text, batch,
            style_text, enums_text,
        )
        debug_path = project / f"directors_notes_raw_batch{batch_num}.txt"
        batches_data.append((batch_num, batch_ids, user_msg, debug_path))

    print(f"  Running {len(batches_data)} batches in parallel...", flush=True)
    batch_results = anyio.run(_run_batches_parallel_async, batches_data)

    notes = dict(existing_notes)
    failed = []
    for batch_ids, batch_notes in batch_results:
        if not batch_notes:
            failed.append(batch_ids)
        else:
            notes.update(batch_notes)

    if failed:
        # Save whatever succeeded before reporting failure — allows --clusters retry
        if notes:
            output_path.write_text(json.dumps(notes, indent=2, ensure_ascii=False), encoding="utf-8")
            print(f"  Partial save: {len(notes)} clusters written to {output_path.name}")
        print(f"[ERROR] Failed batches: {failed}. Raw responses saved as directors_notes_raw_batchN.txt")
        print(f"  Retry failed clusters with: --clusters {','.join(c for ids in failed for c in ids)}")
        sys.exit(1)

    output_path.write_text(json.dumps(notes, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"Saved: {output_path}")
    print(f"  Clusters covered: {', '.join(sorted(notes.keys()))}")
    return notes


def main():
    import argparse
    parser = argparse.ArgumentParser(
        description="Director's pass — produce directors_notes.json for a project"
    )
    parser.add_argument("--project",  required=True, help="Path to project folder")
    parser.add_argument("--force",    action="store_true",
                        help="Regenerate even if directors_notes.json already exists")
    parser.add_argument("--clusters", help="Only regenerate specific clusters, e.g. C01,C02")
    args = parser.parse_args()

    cluster_filter = None
    if args.clusters:
        cluster_filter = {c.strip() for c in args.clusters.split(",")}

    run_director_pass(Path(args.project), force=args.force, cluster_filter=cluster_filter)


if __name__ == "__main__":
    main()
