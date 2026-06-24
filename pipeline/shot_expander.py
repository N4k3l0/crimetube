"""
shot_expander.py — AI-assisted shot expansion for manifest_draft.csv

For each cluster, calls Claude API to generate 6-8 script-matched shots
with specific content_prompts tied to the narration beat.

Each new shot's content_prompt describes the EXACT visual moment that
illustrates the specific narration words — not generic location boilerplate.

Usage:
    python shot_expander.py --cluster C01             # expand one cluster (test)
    python shot_expander.py --clusters C01,C02,C03    # expand specific clusters
    python shot_expander.py --all                     # expand all clusters
    python shot_expander.py --dry-run --cluster C01   # preview without writing
    python shot_expander.py --out new_manifest.csv    # write to different file
"""

import csv
import json
import os
import sys
import time
from pathlib import Path
import anthropic

PROJECT_DIR = Path(__file__).parent
DRAFT_PATH  = PROJECT_DIR / "manifest_draft.csv"
CAST_PATH   = PROJECT_DIR / "cast.json"
LOCS_PATH   = PROJECT_DIR / "locations.json"
ENUMS_PATH  = PROJECT_DIR / "state_enums.json"

# Shot count tiers based on beat screen time
# duration_s → shots to generate (includes buffer for AI failures)
def parse_timestamp(ts_str):
    """Parse 'M:SS' or 'MM:SS' to total seconds. Returns None if unparseable."""
    if not ts_str:
        return None
    try:
        parts = ts_str.strip().split(":")
        if len(parts) == 2:
            return int(parts[0]) * 60 + int(parts[1])
        elif len(parts) == 3:
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
    except (ValueError, IndexError):
        return None
    return None


def target_shots_for_beat(duration_s):
    """Map estimated beat screen time to number of shots to generate."""
    if duration_s is None or duration_s <= 15:
        return 3
    elif duration_s <= 30:
        return 4
    elif duration_s <= 60:
        return 5
    elif duration_s <= 120:
        return 6
    else:
        return 7


def get_cluster_target(cluster_id, all_cluster_ids, clusters_map):
    """Calculate target shot count for a cluster based on its share of screen time."""
    rows = clusters_map[cluster_id]
    ts = parse_timestamp(rows[0].get("timestamp", ""))
    if ts is None:
        return 4  # safe fallback

    # All clusters sharing the same timestamp split the block equally
    same_ts_clusters = [
        cid for cid in all_cluster_ids
        if parse_timestamp(clusters_map[cid][0].get("timestamp", "")) == ts
    ]

    # Find next distinct timestamp to measure block duration
    all_ts = sorted(set(
        t for t in (
            parse_timestamp(clusters_map[cid][0].get("timestamp", ""))
            for cid in all_cluster_ids
        ) if t is not None
    ))
    later = [t for t in all_ts if t > ts]
    block_duration = (later[0] - ts) if later else 30  # assume 30s for last cluster

    beat_duration = block_duration / max(len(same_ts_clusters), 1)
    return target_shots_for_beat(beat_duration)

# Shot role → short description for the prompt
ROLE_GUIDE = {
    "establish_wide":      "wide or aerial shot establishing the location and scale",
    "aerial_wide":         "overhead drone/bird's-eye view of the geography",
    "character_medium":    "medium shot: one or two figures, clear wardrobe and posture",
    "object_insert":       "extreme close-up of a specific prop or object",
    "environment_detail":  "close-up of a location detail — texture, element, fragment",
    "character_reaction":  "close shot on a figure's posture/body language reaction",
    "vision_reveal":       "what the character sees — their POV or the subject of their attention",
    "contrast_reveal":     "wide shot showing the gap between expectation and reality",
    "reality_wide":        "wide/medium shot showing the harsh reality of the situation",
    "action_wide":         "wide shot of figures in motion — action unfolding",
    "descent_medium":      "medium shot showing figures descending, lowering, collapsing",
    "spatial_reset":       "wide shot re-establishing position of all figures in space",
    "detail_symbol":       "close-up of a symbolic detail that carries narrative weight",
    "payoff_hold":         "a held wide or medium shot where the scene settles — nothing moves",
    "isolation_wide":      "wide shot emphasizing loneliness, space, or abandonment",
    "body_collapse":       "medium or close shot of exhaustion, illness, or physical failure",
    "static_hold":         "completely static lockoff — a pause in the visual rhythm",
    "progression_insert":  "close insert showing change over time (deterioration, growth)",
}

SYSTEM_PROMPT = """You are a cinematic shot designer for a 3D-animated true crime YouTube documentary.

VISUAL STYLE — ALL SHOTS — NON-NEGOTIABLE:
- ALL human figures — every single one, foreground, background, crowd, individual — are entirely smooth matte white: skin, hands, neck, head, all the same flat white. No colour variation anywhere on the body.
- Every head is a smooth blank white shape.
- BUT: figures must have fully realistic human proportions, natural weight distribution, and authentic body language. They must read as living people — not as plastic dolls, not as rigid mannequins, not as zombies. Natural posture. Real human stance. The whiteness and faceless head are the only departures from realism.
- This applies to EVERY figure in EVERY shot without exception: main characters, settlers, soldiers, clerks, bystanders, children. No exceptions.
- CLOTHING is the ONLY way to distinguish characters — since all figures have identical faceless white heads, full wardrobe must be described explicitly for every figure.
- Every named figure: describe full wardrobe (coat/dress, hat/bonnet, trousers/skirt, footwear, accessories).
- Crowd/background figures: wardrobe category ("figures in wool coats and hats, women in bonnets and shawls") — never just "figures" or "people".
- No cartoonish or stylised rendering — photorealistic environments only. No anachronistic objects.
- When writing content_prompts, NEVER write "face", "expression", "eyes", "looking", "gazed", or any language implying facial features. Use head orientation and posture to convey all attention and emotion.
- Environments: photorealistic 3D renders, period-accurate (1820s Britain / 1820s Central America).
- Colour grade: cinematic true-crime — high contrast, deep shadows, desaturated midtones, selective warm highlights (candlelight, firelight), filmic grain.
- Composition: 16:9, rule of thirds, negative space for tension. No on-screen text, no logos, no watermarks.
- Aspect ratio: 16:9 always.

YOUR JOB:
Given a cluster's narration beat (what the narrator is saying), you will design {target} individual shots that together provide complete visual coverage of that beat. Each shot must illustrate a SPECIFIC MOMENT in the narration — not generic location atmosphere.

CONTENT_PROMPT FORMAT (40–80 words, no style lock language):
Line 1 — Lens/framing: "Wide shot, 24mm anamorphic lens, deep focus, low angle." | "Extreme close-up, macro lens, shallow depth of field." | "Medium shot, 50mm spherical, background softly blurred, eye level."
  DOF guide: close-ups and character shots → shallow depth of field, background blurred. Medium shots → background softly out of focus. Wide establishing shots → deep focus, environment sharp throughout.
Line 2 — What is in frame:
  - Figures: "white faceless mannequin figure in [full wardrobe]" + posture + action + "smooth white 3D right/left hand [doing X]" + "smooth blank head oriented toward [target]"
  - Props: specific and named, with position in frame
  - Environment: what we see physically (not what we feel)
DO NOT include: mannequin enforcement opener, style lock phrases, colour grade phrases. Those are added automatically. Just describe the visual content.

POSTURE AS NARRATIVE — since figures have no faces, posture IS the performance:
- Leaned forward = focus, urgency, investment
- Leaned back = confidence, satisfaction, completion
- Frozen still = shock, processing, decision point
- Smooth blank head bowed = grief, defeat, reading
- Smooth blank head tilted up = defiance, pride, addressing a crowd
- Smooth white 3D right hand gripping = tension, determination
- Smooth white 3D right hand open/extended = offering, pointing, revealing
- Smooth white 3D right hand withdrawn = refusal, doubt, pulling back
Always specify which hand (right/left) and what the head is oriented toward.

SHOT ROLES (use exact strings):
{role_guide}

FIELD CONSTRAINTS (use only these exact values):
- shot_type: "Wide" | "Medium" | "Close" | "Insert"
- lens_type: "anamorphic" | "spherical" | "macro"
- focal_length_mm: 24 | 35 | 50 | 85 | null (null for macro)
- camera_move: one of: lockoff | slow dolly forward | slow dolly back | slow dolly right | slow dolly left | slow dolly follow | slow dolly around | slow pan right | slow pan left | slow push-in | very slow push-in | slow zoom out | slow tilt up | slow tilt down | slow tracking | crane up | crane down | slow crane up | handheld subtle | handheld shake | slow rack focus | lockoff with subtle sway
- motion_intensity: "still" | "low" | "medium" | "high"
- camera_relationship: "start" | "push_closer" | "reverse_angle" | "insert_detail" | "reaction" | "wider_reset" | "hard_contrast" | "payoff_hold" | "subjective_cutaway" | "widen_out"
- shot_priority: "critical" | "supporting" | "optional"
- duration_s: integer, 6 or 8
- video_mode: "image_to_video" | "prompt_to_video" (use prompt_to_video only for aerial_wide shots with no figures)

SHOT COVERAGE PRINCIPLES:
1. Start wide (establish_wide or aerial) — orient the viewer in space.
2. Move to character (character_medium) — anchor a figure.
3. Insert details (object_insert, environment_detail) — specific props and textures.
4. Show reaction or consequence (character_reaction, contrast_reveal, payoff_hold).
5. Vary scale aggressively — editor needs wide/medium/close/insert options.
6. The content_prompt for EACH shot must illustrate a DIFFERENT visual moment from the beat_text.
7. Do NOT repeat the same visual description across shots in the same cluster.

DATE/LOCATION INTRO RULE — HARD RULE:
If the beat_text opens with a place name + date stamp (e.g. "Bay of Honduras. Autumn, 1822." / "Christmas Eve, 1786." / "London, 1821." / "Venezuela." / "April 1820."), the FIRST shot of the cluster MUST be aerial_wide. This is a title-card moment — the viewer is being oriented to a new time and place. Aerial establishes both. shot_role = aerial_wide, video_mode = prompt_to_video.

CROWD AND SCALE RULES — CRITICAL:
9. READ the beat_text for crowd size. If the scene involves a ship with settlers, a London crowd, a prison convoy, a military march — the crowd must appear in wide shots and vision_reveals. Do NOT show a lone figure or single family when the script describes dozens or hundreds of people.
10. The Honduras Packet carried ~250 settlers. Wide deck shots must show a packed rail with many figures. The Hastie family is in the foreground; the crowd fills the background.
11. LOCATION TAG per shot must reflect the PHYSICAL CAMERA LOCATION, not the general scene. A shot framed on the ship's deck looking at the coast → location_tag: SHIP_DECK (not HONDURAS_COAST_APPROACH). A shot showing the open ocean from the water → HONDURAS_COAST_APPROACH. Use the correct tag for each shot individually.
12. For object_insert shots (macro close-up of a prop): describe ONLY the prop and hands. Do NOT describe background figures or wardrobe — those will be injected automatically and are noise at macro scale.
13. vision_reveal shots should be framed from BEHIND the crowd looking at what they see — not just the empty environment.

OUTPUT FORMAT — return only valid JSON, no markdown, no explanation.
The root key is "shots" containing an array of shot objects.
Each shot object has these keys: shot_role, shot_type, lens_type, focal_length_mm, camera_move, motion_intensity, camera_relationship, shot_priority, duration_s, video_mode, content_prompt, video_prompt, visual_payoff.
"""


def load_csv(path):
    with open(path, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        return list(reader), reader.fieldnames


def save_csv(rows, fieldnames, path):
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, quoting=csv.QUOTE_ALL)
        writer.writeheader()
        writer.writerows(rows)


def load_json(path):
    return json.loads(Path(path).read_text())


def cluster_context(cluster_rows, cast_db, loc_db):
    """Build a rich context string for a cluster to send to Claude."""
    r = cluster_rows[0]
    loc_tag = r.get("location_tag", "")
    loc = loc_db.get(loc_tag, {})
    cast_tags = [t.strip() for t in r.get("cast_tags", "").split(",") if t.strip()]

    lines = []
    lines.append(f"CLUSTER ID: {r['scene_cluster_id']}")
    lines.append(f"CLUSTER TYPE: {r.get('cluster_type','')}")
    lines.append(f"CLUSTER PURPOSE: {r.get('cluster_purpose','')}")
    lines.append(f"ACT: {r.get('act','')}")
    lines.append(f"TIMESTAMP: {r.get('timestamp','')}")
    lines.append(f"BEAT TYPE: {r.get('beat_type','')}")
    lines.append("")
    lines.append("NARRATION BEAT (what the narrator says during this cluster):")
    lines.append(r.get("beat_text", ""))
    lines.append("")
    lines.append(f"PRIMARY LOCATION: {loc_tag}")
    if loc:
        lines.append(f"  Description: {loc.get('description','')}")
        lines.append(f"  Atmosphere: {loc.get('atmosphere','')}")
        lines.append(f"  Time of day: {loc.get('time_of_day','')}")
        lines.append(f"  Props available: {', '.join(loc.get('props', []))}")
    lines.append("")

    lines.append("CAST IN FRAME:")
    for tag in cast_tags:
        char = cast_db.get(tag)
        if not char:
            lines.append(f"  {tag}: (unknown)")
            continue
        lines.append(f"  {tag} ({char.get('name',tag)}):")
        lines.append(f"    Wardrobe: {char.get('wardrobe','')}")
        lines.append(f"    Posture: {char.get('posture_signature','')}")
        lines.append(f"    Silhouette: {char.get('silhouette_anchor','')}")
        char_state = r.get("character_state","")
        dp = char.get("distress_progression",{})
        if dp and char_state and char_state != "n/a" and char_state in dp:
            lines.append(f"    State ({char_state}): {dp[char_state]}")

    lines.append("")
    lines.append("STATE FLAGS:")
    lines.append(f"  character_state: {r.get('character_state','n/a')}")
    lines.append(f"  guidebook_state: {r.get('guidebook_state','n/a')}")
    lines.append(f"  camp_state: {r.get('camp_state','n/a')}")
    lines.append(f"  lighting_mood: {r.get('lighting_mood','')}")
    lines.append(f"  aspect_ratio: {r.get('aspect_ratio','16:9')}")

    return "\n".join(lines)


def expand_cluster(cluster_rows, cast_db, loc_db, client, target=4, dry_run=False):
    """Call Claude API to generate expanded shots for a cluster.
    Returns list of shot dicts (JSON fields from Claude + inherited cluster fields)."""
    context = cluster_context(cluster_rows, cast_db, loc_db)
    ref_row = cluster_rows[0]

    role_guide_str = "\n".join(
        f'  "{role}": {desc}' for role, desc in ROLE_GUIDE.items()
    )
    system = SYSTEM_PROMPT.format(
        target=target,
        role_guide=role_guide_str,
    )

    user_msg = f"""Design {target} shots for this cluster.

{context}

Each shot must illustrate a DIFFERENT specific visual moment from the narration beat.
Vary scale: include at least one wide/establish shot, at least one character medium shot, at least one close-up or insert, and at least one environment or detail shot.
Return only the JSON object."""

    if dry_run:
        print(f"\n[DRY RUN] Would call Claude for cluster {ref_row['scene_cluster_id']} ({target} shots)")
        print(f"Context length: {len(context)} chars")
        print(f"User message:\n{user_msg[:400]}...")
        return []

    response = client.messages.create(
        model="claude-opus-4-6",
        max_tokens=4096,
        system=system,
        messages=[{"role": "user", "content": user_msg}],
    )

    raw = response.content[0].text.strip()

    # Strip markdown code fences if present
    if raw.startswith("```"):
        raw = raw.split("\n", 1)[1]
        if raw.endswith("```"):
            raw = raw[:-3]
        raw = raw.strip()

    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        print(f"[ERROR] JSON parse failed for {ref_row['scene_cluster_id']}: {e}")
        print(f"Raw response:\n{raw[:500]}")
        return []

    shots = data.get("shots", [])

    # Merge Claude output with inherited cluster fields
    result = []
    for i, shot in enumerate(shots):
        row = {
            # Inherited from cluster
            "id":               "",  # filled during renumbering
            "timestamp":        ref_row.get("timestamp", ""),
            "act":              ref_row.get("act", ""),
            "beat_text":        ref_row.get("beat_text", ""),
            "beat_type":        ref_row.get("beat_type", ""),
            "location_tag":     ref_row.get("location_tag", ""),
            "cast_tags":        ref_row.get("cast_tags", ""),
            "lighting_mood":    ref_row.get("lighting_mood", ""),
            "character_state":  ref_row.get("character_state", "n/a"),
            "guidebook_state":  ref_row.get("guidebook_state", "n/a"),
            "camp_state":       ref_row.get("camp_state", "n/a"),
            "needs_reference_lock": ref_row.get("needs_reference_lock", "true"),
            "scene_cluster_id": ref_row.get("scene_cluster_id", ""),
            "cluster_type":     ref_row.get("cluster_type", ""),
            "cluster_purpose":  ref_row.get("cluster_purpose", ""),
            "reuse_allowed":    "no",
            "continuity_in":    "",
            "continuity_out":   "",
            "aspect_ratio":     ref_row.get("aspect_ratio", "16:9"),
            "image_model":      "nano_banana_2",
            "video_model":      "veo_3.1_fast",
            "priority":         "normal",
            "retry_count":      "0",
            "image_job_id":     "",
            "video_job_id":     "",
            "image_error":      "",
            "video_error":      "",
            "resolved_image_prompt":  "",
            "resolved_video_prompt":  "",
            "image_subject_state":    "",
            "video_motion_plan":      "",
            "image_status":     "pending",
            "video_status":     "blocked",
            "image_file":       "",
            "video_file":       "",
            "video_source_image": "",

            # From Claude output
            "shot_role":          shot.get("shot_role", "establish_wide"),
            "shot_type":          shot.get("shot_type", "Wide"),
            "shot_label":         "A",  # re-assigned during renumbering
            "lens_type":          shot.get("lens_type", "spherical"),
            "focal_length_mm":    str(shot.get("focal_length_mm", "")) if shot.get("focal_length_mm") else "",
            "camera_move":        shot.get("camera_move", "lockoff"),
            "duration_s":         str(shot.get("duration_s", 8)),
            "motion_intensity":   shot.get("motion_intensity", "low"),
            "camera_relationship":shot.get("camera_relationship", "start"),
            "shot_priority":      shot.get("shot_priority", "supporting"),
            "coverage_order":     str(i + 1),
            "visual_payoff":      shot.get("visual_payoff", ""),
            "content_prompt":     shot.get("content_prompt", ""),
            "video_prompt":       shot.get("video_prompt", ""),
            "video_mode":         shot.get("video_mode", "image_to_video"),
        }
        result.append(row)

    return result


def renumber_rows(all_rows):
    """Assign sequential IDs and shot labels to all rows."""
    label_cycle = ["A", "B", "C", "D", "E", "F", "G", "H"]
    current_cluster = None
    label_idx = 0

    for i, row in enumerate(all_rows):
        row["id"] = str(i + 1).zfill(3)
        cid = row.get("scene_cluster_id", "")
        if cid != current_cluster:
            current_cluster = cid
            label_idx = 0
        row["shot_label"] = label_cycle[label_idx % len(label_cycle)]
        # Update file paths
        row["image_file"] = f"images/{row['id']}_{row['shot_label']}.png"
        row["video_file"] = f"videos/{row['id']}_{row['shot_label']}.mp4"
        row["video_source_image"] = row["image_file"]
        label_idx += 1

    return all_rows


def main():
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--cluster",  help="Single cluster ID to expand (e.g. C01)")
    parser.add_argument("--clusters", help="Comma-separated cluster IDs (e.g. C01,C02)")
    parser.add_argument("--all",      action="store_true", help="Expand all clusters")
    parser.add_argument("--dry-run",  action="store_true", help="Preview without API calls")
    parser.add_argument("--out",      default="manifest_expanded.csv", help="Output file name")
    parser.add_argument("--in",      dest="infile", default="manifest_draft.csv", help="Input manifest")
    args = parser.parse_args()

    if not args.cluster and not args.clusters and not args.all:
        print("Specify --cluster C01, --clusters C01,C02, or --all")
        sys.exit(1)

    # Load data
    draft_path = PROJECT_DIR / args.infile
    rows, fieldnames = load_csv(draft_path)
    cast_db = {c["tag"]: c for c in load_json(CAST_PATH)["cast"]}
    loc_db  = {l["tag"]: l for l in load_json(LOCS_PATH)["locations"]}
    enums   = load_json(ENUMS_PATH)

    # Determine which clusters to expand
    all_cluster_ids = list(dict.fromkeys(r["scene_cluster_id"] for r in rows))
    if args.all:
        target_clusters = set(all_cluster_ids)
    elif args.clusters:
        target_clusters = set(c.strip() for c in args.clusters.split(","))
    else:
        target_clusters = {args.cluster.strip()}

    # Validate cluster IDs
    unknown = target_clusters - set(all_cluster_ids)
    if unknown:
        print(f"[ERROR] Unknown cluster IDs: {unknown}")
        print(f"Available: {all_cluster_ids}")
        sys.exit(1)

    # Group rows by cluster
    clusters_map = {}
    for row in rows:
        cid = row["scene_cluster_id"]
        clusters_map.setdefault(cid, []).append(row)

    # Build Claude client
    api_key = os.environ.get("ANTHROPIC_API_KEY", "")
    if not api_key and not args.dry_run:
        print("ERROR: ANTHROPIC_API_KEY not set")
        sys.exit(1)
    client = anthropic.Anthropic(api_key=api_key) if not args.dry_run else None

    # Process clusters
    new_rows = []
    for cid in all_cluster_ids:
        cluster_rows = clusters_map[cid]
        if cid in target_clusters:
            target = get_cluster_target(cid, all_cluster_ids, clusters_map)
            print(f"\nExpanding cluster {cid} ({len(cluster_rows)} → {target} shots)...")
            expanded = expand_cluster(cluster_rows, cast_db, loc_db, client, target=target, dry_run=args.dry_run)
            if expanded:
                new_rows.extend(expanded)
                print(f"  Generated {len(expanded)} shots for {cid}")
            else:
                # Fallback: keep originals if expansion failed
                print(f"  [WARN] Expansion failed — keeping original {len(cluster_rows)} shots")
                new_rows.extend(cluster_rows)
            # Rate limit: brief pause between clusters
            if not args.dry_run and cid != list(target_clusters)[-1]:
                time.sleep(1)
        else:
            # Non-targeted clusters: pass through unchanged
            new_rows.extend(cluster_rows)

    if args.dry_run:
        print(f"\n[DRY RUN] Would write {len(new_rows)} rows to {args.out}")
        return

    # Ensure all fieldnames are present in every row
    for row in new_rows:
        for field in fieldnames:
            if field not in row:
                row[field] = ""

    # Renumber
    new_rows = renumber_rows(new_rows)

    out_path = PROJECT_DIR / args.out
    save_csv(new_rows, fieldnames, out_path)

    # Summary
    total_s = sum(int(r.get("duration_s", 8) or 8) for r in new_rows)
    print(f"\nDone.")
    print(f"  Output: {out_path}")
    print(f"  Total shots: {len(new_rows)}")
    print(f"  Total duration: {total_s}s ({total_s//60}m {total_s%60}s raw footage)")


if __name__ == "__main__":
    main()
