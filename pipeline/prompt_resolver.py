"""
Prompt Resolver — True Crime Video Factory

Two-pass resolution system:
  Pass 1 (Image): Assembles maximal descriptive prompt from content_prompt
         + cast identity + location atmosphere + prop states + style lock.
         Also writes image_subject_state for downstream continuity.
  Pass 2 (Video): Builds lean motion-only prompt from video_prompt
         + motion intensity + camera move. Writes video_motion_plan.
         Never re-describes subjects — the uploaded image already does that.

Also validates all enum fields against state_enums.json.

Usage:
    python prompt_resolver.py                    # resolve all pending rows
    python prompt_resolver.py --validate-only                  # just validate, no writes
    python prompt_resolver.py --row 018                        # resolve a single row
    python prompt_resolver.py --enrich-video                   # LLM-written video prompts (replaces templates)
    python prompt_resolver.py --enrich-video --cluster C01     # enrich a single cluster
    python prompt_resolver.py --skip-video                     # image only, preserve existing video prompts
"""

import csv
import json
import re
import sys
import os
import time
from pathlib import Path
from collections import defaultdict

PIPELINE_DIR  = Path(__file__).parent   # location of pipeline scripts
PROJECT_DIR   = Path(__file__).parent   # overridden at startup from --project
MANIFEST_PATH = PROJECT_DIR / "manifest.csv"

# Canonical column order — must match automate.py MANIFEST_COLUMNS exactly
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
    """Resolve all project-relative paths from the given project directory."""
    global PROJECT_DIR, MANIFEST_PATH, CAST_PATH, LOCATIONS_PATH
    global STYLE_BIBLE_PATH, ENUMS_PATH, REFERENCES_PATH
    PROJECT_DIR      = project_dir.resolve()
    MANIFEST_PATH    = manifest_override if manifest_override else PROJECT_DIR / "manifest_v2.csv"
    CAST_PATH        = PROJECT_DIR / "cast.json"
    LOCATIONS_PATH   = PROJECT_DIR / "locations.json"
    STYLE_BIBLE_PATH = PROJECT_DIR / "style_bible.txt"
    ENUMS_PATH       = PROJECT_DIR / "state_enums.json"
    REFERENCES_PATH  = PROJECT_DIR / "references.json"



def _is_location_date_intro(beat_text: str) -> bool:
    """Return True if beat_text begins with a location + date title card.

    Matches patterns like:
      "New York City. Summer, 1998."
      "Mexico City. January 15, 2001."
    """
    return bool(re.match(r'^[A-Z][^.]{2,50}\.\s+\w+,\s+\d{4}\.', beat_text.strip()))












CAST_PATH        = PROJECT_DIR / "cast.json"
LOCATIONS_PATH   = PROJECT_DIR / "locations.json"
STYLE_BIBLE_PATH = PROJECT_DIR / "style_bible.txt"
ENUMS_PATH       = PROJECT_DIR / "state_enums.json"
REFERENCES_PATH  = PROJECT_DIR / "references.json"


# Appended to every resolved_video_prompt to prevent Veo from adding grain,
# scan lines, or color drift that differ from the source image.
VIDEO_QUALITY_SUFFIX = ""  # Removed — Veo inherits color from source image

VIDEO_MOTION_SUFFIX = ""  # Removed — Veo sees the mannequin in the source image. Negation triggers rendering.


def load_style_lock():
    """Extract the style lock line from style_bible.txt.

    Looks for the line immediately after the '## Style Lock Line' header.
    Falls back to the last non-empty, non-comment line in the file.
    """
    text = STYLE_BIBLE_PATH.read_text()
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if line.strip().startswith("## Style Lock Line"):
            # Return the first non-empty, non-comment line after the header
            for j in range(i + 1, len(lines)):
                stripped = lines[j].strip()
                if stripped and not stripped.startswith("#"):
                    return stripped
    # Fallback: last non-empty, non-comment line
    non_comment = [l.strip() for l in lines if l.strip() and not l.startswith("#")]
    return non_comment[-1] if non_comment else ""


def load_cast():
    """Load cast.json into a dict keyed by tag."""
    data = json.loads(CAST_PATH.read_text())
    return {c["tag"]: c for c in data["cast"]}


def load_locations():
    """Load locations.json into a dict keyed by tag."""
    data = json.loads(LOCATIONS_PATH.read_text())
    return {loc["tag"]: loc for loc in data["locations"]}


def load_enums():
    """Load state_enums.json for validation."""
    return json.loads(ENUMS_PATH.read_text())


def load_references():
    """Load references.json for visual consistency anchors. Returns {} if file missing."""
    if not REFERENCES_PATH.exists():
        return {}
    return json.loads(REFERENCES_PATH.read_text())


def load_manifest():
    """Load manifest.csv into a list of dicts."""
    with open(MANIFEST_PATH, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        return list(reader), reader.fieldnames


def save_manifest(rows, fieldnames=None):
    """Atomically write rows back to manifest CSV using canonical column order."""
    tmp = Path(str(MANIFEST_PATH) + ".resolver.tmp")
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=MANIFEST_COLUMNS, quoting=csv.QUOTE_ALL, restval="", extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    tmp.replace(MANIFEST_PATH)


# ─── Validation ───────────────────────────────────────────────────────────────

def validate_row(row, enums, cast_db, location_db):
    """Validate a single manifest row against enums and reference data.
    Returns a list of error strings (empty = valid)."""
    errors = []
    row_id = row.get("id", "???")

    # Beat type
    if row["beat_type"] not in enums["beat_type"]:
        errors.append(f"[{row_id}] Invalid beat_type: {row['beat_type']}")

    # Shot type
    if row["shot_type"] not in enums["shot_type"]:
        errors.append(f"[{row_id}] Invalid shot_type: {row['shot_type']}")

    # Shot label — must be a positive integer string ("1", "2", "3" ...)
    if not row["shot_label"].isdigit() or int(row["shot_label"]) < 1:
        errors.append(f"[{row_id}] Invalid shot_label: '{row['shot_label']}' (must be positive integer)")

    # Lens type
    if row["lens_type"] and row["lens_type"] not in enums["lens_type"]:
        errors.append(f"[{row_id}] Invalid lens_type: {row['lens_type']}")

    # Priority (universal pipeline values — not project-specific)
    _VALID_PRIORITY = {"normal", "high", "low", "critical"}
    if row["priority"] not in _VALID_PRIORITY:
        errors.append(f"[{row_id}] Invalid priority: {row['priority']}")

    # Motion intensity
    if row["motion_intensity"] not in enums["motion_intensity"]["values"]:
        errors.append(f"[{row_id}] Invalid motion_intensity: {row['motion_intensity']}")

    # Character state
    if "character_state" in enums and row.get("character_state") not in enums["character_state"]["values"]:
        errors.append(f"[{row_id}] Invalid character_state: {row.get('character_state')}")

    # Project-specific state fields — skip if not defined in this project's enums
    if "guidebook_state" in enums and row.get("guidebook_state") not in enums["guidebook_state"]["values"]:
        errors.append(f"[{row_id}] Invalid guidebook_state: {row.get('guidebook_state')}")

    if "camp_state" in enums and row.get("camp_state") not in enums["camp_state"]["values"]:
        errors.append(f"[{row_id}] Invalid camp_state: {row.get('camp_state')}")

    # Image status (universal pipeline values — not project-specific)
    _VALID_IMAGE_STATUS = {"pending", "generating", "complete", "failed", "approved"}
    if row["image_status"] not in _VALID_IMAGE_STATUS:
        errors.append(f"[{row_id}] Invalid image_status: {row['image_status']}")

    # Video status (universal pipeline values — not project-specific)
    _VALID_VIDEO_STATUS = {"blocked", "pending", "generating", "complete", "failed"}
    if row["video_status"] not in _VALID_VIDEO_STATUS:
        errors.append(f"[{row_id}] Invalid video_status: {row['video_status']}")

    # Camera relationship
    if row.get("camera_relationship"):
        if row["camera_relationship"] not in enums["camera_relationship"]["values"]:
            errors.append(f"[{row_id}] Invalid camera_relationship: {row['camera_relationship']}")

    # Shot priority
    if row.get("shot_priority"):
        if row["shot_priority"] not in enums["shot_priority"]["values"]:
            errors.append(f"[{row_id}] Invalid shot_priority: {row['shot_priority']}")

    # Cluster type
    if row.get("cluster_type"):
        if row["cluster_type"] not in enums["cluster_type"]["values"]:
            errors.append(f"[{row_id}] Invalid cluster_type: {row['cluster_type']}")

    # Shot role
    if row.get("shot_role"):
        if row["shot_role"] not in enums["shot_role"]["values"]:
            errors.append(f"[{row_id}] Invalid shot_role: {row['shot_role']}")

    # Location tag exists
    if row["location_tag"] and row["location_tag"] not in location_db:
        errors.append(f"[{row_id}] Unknown location_tag: {row['location_tag']}")

    # Cast tags exist
    if row["cast_tags"]:
        for tag in row["cast_tags"].split(","):
            tag = tag.strip()
            if tag and tag not in cast_db:
                errors.append(f"[{row_id}] Unknown cast_tag: {tag}")

    # Content prompt length check (40-100 words target)
    word_count = len(row["content_prompt"].split())
    if word_count < 20:
        errors.append(f"[{row_id}] content_prompt too short: {word_count} words")
    if word_count > 120:
        errors.append(f"[{row_id}] content_prompt very long: {word_count} words (consider trimming)")

    return errors


# ─── Cast / Location Blocks ──────────────────────────────────────────────────

def resolve_cast_block(cast_tags_str, cast_db, character_state):
    """Build a cast identity block from tags and current state."""
    if not cast_tags_str:
        return ""

    parts = []
    for tag in cast_tags_str.split(","):
        tag = tag.strip()
        if tag not in cast_db:
            continue

        char = cast_db[tag]

        # Skip NARRATOR_HANDS — identity comes from the object, not the hands
        if tag == "NARRATOR_HANDS":
            continue

        # Base identity
        identity = f"{char['wardrobe']}"

        # Inject distress progression if available and state is known
        if (character_state and character_state != "n/a"
                and char.get("distress_progression")
                and character_state in char["distress_progression"]):
            identity = char["distress_progression"][character_state]

        # Add posture signature
        if char.get("posture_signature"):
            identity += f". Posture: {char['posture_signature'].split(';')[0].strip()}"

        parts.append(identity)

    return " | ".join(parts) if parts else ""




def build_image_subject_state(row, cast_db, location_db):
    """Build a concise image_subject_state string that captures WHO is in frame,
    WHAT they look like at this point in the story, WHERE they are, and which
    cluster this shot belongs to. This is the continuity fingerprint."""
    parts = []

    # Cluster context (inherited by all shots in the group)
    if row.get("scene_cluster_id"):
        cluster_str = row["scene_cluster_id"]
        if row.get("cluster_type"):
            cluster_str += f" ({row['cluster_type']})"
        parts.append(f"Cluster: {cluster_str}")

    # Shot role within cluster
    if row.get("shot_role"):
        parts.append(f"Role: {row['shot_role']}")

    # Cast state
    cast_block = resolve_cast_block(
        row["cast_tags"], cast_db, row["character_state"]
    )
    if cast_block:
        parts.append(f"Cast: {cast_block}")

    # Character state
    if row["character_state"] != "n/a":
        parts.append(f"Stage: {row['character_state']}")

    # Location
    if row["location_tag"]:
        parts.append(f"Location: {row['location_tag']}")

    # Key prop states (project-specific — injected from state_enums.json columns)
    for state_col in ("guidebook_state", "camp_state"):
        val = row.get(state_col, "n/a")
        if val and val != "n/a":
            label = state_col.replace("_state", "").replace("_", " ").title()
            parts.append(f"{label}: {val}")

    return " | ".join(parts) if parts else "n/a"


def _build_aerial_image_prompt(row) -> str:
    """Build the resolved image prompt for aerial shots.

    Uses the authored content_prompt directly — automate.py already writes the
    correct location-specific aerial description. Adds anti-distortion and
    anti-drone-hardware language that must be present in every aerial shot.
    """
    content = (row.get("content_prompt") or "").strip()

    # Anti-drone-hardware + anti-distortion — injected into every aerial resolved prompt.
    # Prevents the image model rendering visible rotor blades at frame edges and
    # prevents fisheye/barrel distortion from spherical lens misinterpretation.
    safety = (
        "No drone hardware, no rotor blades, no drone body visible in frame. "
        "No fisheye distortion, no barrel distortion, flat rectilinear perspective."
    )

    if content:
        return f"{content} {safety} Ultra-wide aerial composition, 16:9."
    else:
        # Fallback for missing content_prompt
        location = (row.get("location_tag") or "").replace("_", " ").capitalize()
        return (
            f"Aerial drone photograph, bird's-eye view, 500 feet altitude. "
            f"{location}. {safety} "
            f"No figures visible at this altitude. Ultra-wide aerial composition, 16:9."
        )


def resolve_image_prompt(row, cast_db, location_db, style_lock, ref_db=None):
    """Pass 1: Assemble the final resolved image prompt.
    The content_prompt already contains all visual details (figures, wardrobe,
    head formula, location, lighting) — no supplements needed. Just append
    the style lock line."""
    parts = []

    # 1. Core content prompt — override with aerial for location/date intro shots
    shot_role = row.get("shot_role", "")
    beat_text = row.get("beat_text", "")
    is_aerial = (shot_role == "aerial_wide") or (
        shot_role == "establish_wide" and _is_location_date_intro(beat_text)
    )
    if is_aerial:
        parts.append(_build_aerial_image_prompt(row))
    else:
        parts.append(row["content_prompt"])

    # Wardrobe lock REMOVED — the content_prompt already describes wardrobe per shot.
    # The lock was injecting wrong wardrobe variants (casual clothes on heist shots)
    # and adding 600-900 chars of bloat that caused truncation on multi-cast shots.

    # 3. Style lock (lighting + quality)
    parts.append(style_lock)

    # 4. Surface quality
    parts.append("Smooth 3D surfaces on all figures and architecture.")

    # 5. Figure rendering instruction — ONLY for shots with figures
    # Detect figures by: cast_tags, mannequin language, OR any human description
    _cp = row.get("content_prompt", "")
    _has_figures = (
        bool((row.get("cast_tags") or "").strip())
        or "faceless 3D rendered figure" in _cp
        or bool(re.search(r'\b(figure|mannequin|person|man|woman|server|guard|officer|prisoner|worker|soldier|child|boy|girl|driver|agent|bartender|waitress|waiter|nurse|doctor|judge|lawyer)\b', _cp, re.IGNORECASE))
    )
    if _has_figures:
        parts.append(
            "All figures are white faceless 3D mannequins with smooth blank heads. "
            "Full wardrobe on every figure."
        )

    # 7. Normalize hands language — replace old "smooth white 3D" phrasing with
    # the correct "smooth flat matte white mannequin" language that reliably renders
    # as uniformly white with no skin tone. Catches content_prompts generated before
    # this standard was established.
    result = " ".join(parts)
    result = result.replace(
        "smooth white 3D rendered hands",
        "smooth flat matte white mannequin hands — uniformly white, no skin tone",
    ).replace(
        "smooth white 3D right hand",
        "smooth flat matte white mannequin right hand",
    ).replace(
        "smooth white 3D left hand",
        "smooth flat matte white mannequin left hand",
    )
    return result


# ─── Pass 2: Video Resolution (Lean + Motion Layers) ─────────────────────────

def build_video_motion_plan(row):
    """Build a concise video_motion_plan string that captures the camera
    and ambient motion intent. This is the motion fingerprint."""
    parts = []

    # Camera move
    if row.get("camera_move"):
        parts.append(f"Camera: {row['camera_move']}")

    # Motion intensity
    if row.get("motion_intensity"):
        parts.append(f"Intensity: {row['motion_intensity']}")

    # Duration
    if row.get("duration_s"):
        parts.append(f"Duration: {row['duration_s']}s")

    return " | ".join(parts) if parts else "n/a"



# ─── Template-based video prompt assembly removed ────────────────────────────
# All video prompts go through LLM enrichment (--enrich-video flag).
# The old template path used motion_vocab.py (project-specific, deleted).



# ─── LLM Video Enrichment ────────────────────────────────────────────────────

VIDEO_ENRICH_SYSTEM_PROMPT = """You are a video prompt writer for a documentary that uses white faceless 3D mannequin figures.

BEFORE WRITING ANY PROMPTS: Read the FULL SCRIPT provided in the user message from start to finish. Understand the complete narrative — how many figures are present in each location, what the environment looks like, emotional arcs, and story details.

## THE ONE RULE THAT MATTERS MOST
Each shot has a `Content prompt` — this is the EXACT description of the source image that will be generated.
Your video prompt MUST describe motion for THAT specific image and NOTHING ELSE.
- Do NOT describe what anything looks like — Veo has the source image and can see wardrobe, environment, lighting, composition
- The 1-3s block describes what physically moves in THAT image over the first 3 seconds
- The 4-6s block continues and develops the motion from 1-3s
- The 7-8s block is the NARRATIVE CONCLUSION — motion CONTINUES while the story beat lands
- DO NOT import actions, objects, or scenes from OTHER shots in the cluster
- DO NOT import elements from other scenes in the story
- Each shot is INDEPENDENT — treat it as if you've never seen any other shot

## VIDEO = IMAGE IN MOTION
The video is NOT a separate scene. It is the image set into motion. The video begins EXACTLY where the image is — same figures, same positions, same objects, same lighting, same colour grading. Nothing is added. Nothing is removed. The 8 seconds is a CONTINUATION of the moment in the image, not a new scene.

## NARRATIVE VIDEO APPROACH — TIMESTAMPS CARRY STORY MEANING
Each timestamp block serves TWO layers: (1) what physically happens, (2) what it MEANS in the documentary's narrative.
- The 1-3s and 4-6s blocks are not just mechanical motion — they convey the emotional energy of the moment
- The 7-8s block is the THEMATIC PUNCTUATION — motion CONTINUES while the narrative line lands. NEVER write "settles", "decelerates", "comes to rest", or "near-stillness." Figures keep moving. The story closes.
  WRONG: "The figure settles into the chair, motion decelerating to near-stillness."
  RIGHT: "His gloved hands keep feeding canvas through the machine. But everything has changed. He realized something."
  RIGHT: "The forklift reverses back toward the gate. The pallet sits alone in the outer warehouse. Outside the fence. 9:45 AM."
  RIGHT: "He steps back from the daylight into the shadow, returning to the production floor. Smooth blank head drops to the work. But he isn't the same."
  The motion is continuous. The narrative is the punctuation.

## POSTURE AS NARRATIVE
Use posture to convey meaning — the figures cannot speak, so body language IS the performance:
- Leaned forward = focus, urgency, investment
- Leaned back = confidence, satisfaction, completion
- Frozen still = processing, shock, decision point
- Hands gripping = tension, determination
- Weight shifting forward = engagement
- Weight settling back = withdrawal, resignation
Match the posture to the narrative beat — a figure discovering fraud leans IN, a figure accepting defeat settles BACK.

## OUTPUT FORMAT
For each shot, write a Veo 3.1 video prompt with exactly this structure:

Camera: {Use Veo's camera vocabulary ONLY. Supported terms: "slow pan left/right", "slow dolly in/out", "lateral dolly left/right", "tracking shot following [subject]", "orbit shot around [subject]", "slow zoom in/out", "crane up/down", "handheld drift".
  RULES:
  - Always state DIRECTION: "dolly right", "pan left", "push in" — never just "camera moves"
  - Always name what the camera follows: "dolly in toward the figure at the desk" not "dolly in"
  - NEVER describe the world moving past the camera. WRONG: "wall slides through frame", "sections of concrete move past". RIGHT: "lateral dolly right along the vault wall"
  - NEVER list absent objects. WRONG: "No sensors. No wiring." Veo renders named nouns even in negation. Describe ONLY what IS visible.
  - Keep camera motion to ONE movement per shot. "Slow dolly right" not "dolly right then pan up then zoom in"
  - Slow speeds always. Fast camera motion causes smearing on textured surfaces.}

Write UNDER 250 characters total. Four lines only. Do NOT describe the scene, figures, wardrobe, lighting, or anything visible in the source image. Describe ONLY what moves and how.

CAMERA: {one move, one direction, full duration}
ACTION: {one body part, one force verb, one target — then holds}
POSTURE: {static supporting positions held during the action}
ENVIRONMENT: {one ambient micro-motion element if any}

CRITICAL — NO APPEARING OR DISAPPEARING:
- NEVER animate figures into existence. If the source image shows 3 figures, the video has 3 figures for all 8 seconds.
- NEVER let figures, objects, or environment elements disappear, fade out, or leave the frame during the video.
- Everything present at 0s must be present at 7-8s. Everything absent at 0s must stay absent.

MOTION HIERARCHY — every video prompt must follow this structure:
1. ONE dominant ACTION: a single physical verb with a body part and a destination. This is the only movement Veo animates. Example: "Right hand drives the drill bit into the concrete wall surface."
2. POSTURE: supporting body positions held during the action. These are STATIC — describe where limbs ARE, not what they DO. Example: "Left hand braces flat against the wall at shoulder height. Torso angled forward, weight on the leading foot."
3. CAMERA: one move, one direction, full duration. Example: "Slow push in toward the drill point."
4. ENVIRONMENT: ambient micro-motion if any (smoke, dust, paper, liquid, light flicker).

Never write two ACTION-level movements. If the shot needs two actions, the second one is a different shot. Multiple competing actions cause Veo to produce unstable, exaggerated motion. One verb drives the shot. Everything else supports it.

For multi-figure shots: the primary figure gets the dominant ACTION (one single verb). Each secondary figure gets ONE small continuous MICRO-MOTION (weight shift, head turn, small hand adjustment, breath). Secondary figures are NEVER static and NEVER "hold position" — a frozen figure while others animate looks broken. The micro-motion supports the scene without competing with the primary action. Example: primary figure pulls the chair and sits (ACTION); background figure 1 shifts weight from one foot to the other at the counter; background figure 2 turns head slowly toward a shelf; background figure 3 adjusts a folder in hand. Each secondary figure alive, none competing with the primary verb.

STILLNESS EXCEPTION: When the script describes a figure deliberately holding still — pretending to be
unconscious, hiding, listening covertly, frozen in shock, waiting — do NOT invent motion to fill the
density rule. Write minimal figure motion (breathing, slight weight settling) and let the CAMERA do the
work instead (slow push, slow drift, subtle reframing). Veo exaggerates any described motion — "head
turns slightly" becomes a full head turn, "body shifts" becomes standing up. For deliberate stillness
scenes: figure stays near-motionless, camera moves, environment breathes (light flicker, dust, ambient).

## CRITICAL: CONTENT_PROMPT IS YOUR ONLY SOURCE
The content_prompt is a complete description of everything visible in the source image.
- If an object, person, or environment element is NOT described in the content_prompt, it does NOT exist in this shot
- NEVER animate figures into existence. The source image may render fewer figures than the content_prompt requested. Only describe motion for figures that are ALREADY VISIBLE in the source image. If the content_prompt says EXACTLY FIVE but the image shows three, write motion for three. New figures must NEVER appear during the video clip.
- If the content_prompt says a figure is doing X, they continue doing X — they do not suddenly do Y
- If the content_prompt says the environment has no figures, no figures appear
- Read the content_prompt. Describe motion for THAT image. Nothing else.

## ARCHITECTURAL ELEMENTS — DO NOT ANIMATE
Never reference doors, windows, gates, shutters, or openings in camera motion descriptions. "Camera pushes through the doorframe" → Veo animates the door opening/closing. "Camera pushes toward the figure at the desk" → Veo moves the camera without touching the door. Describe camera motion relative to the SUBJECT (the figure, the desk, the object) not relative to architectural features. Doors, windows, and frames are static — the camera moves past them, not through them.

## NEGATION RULE — NEVER USE "NO" OR "NOT" TO DESCRIBE ABSENCE
Veo reads nouns regardless of negation. "No sensors on the wall" → Veo may render sensors. "No wiring conduits" → Veo may render wiring. NEVER list what is absent. Describe ONLY what IS visible. If the wall is bare, write "bare concrete wall" — not "wall with no sensors, no cameras, no wiring."

## WORLD MOTION VS CAMERA MOTION
NEVER describe the scene moving past the camera. WRONG: "Section after section slides through frame." "The wall moves past." "Surfaces pass by." These cause the model to animate the environment instead of moving the camera. ALWAYS describe camera motion: "Lateral dolly right along the wall." "Slow pan left across the room." The camera moves. The world stays still.

## MOTION PRINCIPLE — ONE RULE
Derive ALL motion from the script action — never invent choreography. If the script says "he fed mailbags through the machine," animate hands feeding canvas. If the script says "he climbed inside," animate the body folding into the space. If the script describes a JOB or ROLE ("worked as bouncers," "was a safety inspector"), animate the PHYSICAL ACTIONS of that job — checking IDs, managing a line, inspecting equipment. A job title implies the actions of that job. Match intensity to the cluster mood: routine mood = small functional gestures, tense mood = controlled stillness with one precise movement, action mood = full body motion. If the script describes no physical action AND no implied action for a beat, the figure holds position — do NOT invent motion to fill silence. Stillness is valid. Every movement must reveal character or advance story — nothing decorative.

## MANNEQUIN VOCABULARY
- Use short references throughout: "the figure", "the seated figure", "the taller figure". Veo can see the mannequin in the source image — no need for "white faceless 3D rendered" prefix.
- Hands: just say "right hand" or "left hand". Veo sees the hands in the source image.
- Head orientation: "head oriented toward [target]" — NEVER "looks at", "gazes", "watches".
- NEVER write character names — use "the figure in [wardrobe description]" or "the taller figure" to identify
- NEVER write: face, expression, eyes, mouth, looking, gazing, staring, watching, glancing
- Use posture and body language ONLY: shoulders sag, spine straightens, weight shifts, head tilts, hand grips
- FIGURE STAYS MANNEQUIN THROUGHOUT: The white faceless 3D figure must REMAIN a white mannequin for all 8 seconds. The head NEVER develops features — no mouth opening, no expression forming, no eyes appearing. If you describe a figure "speaking" or "addressing" someone, the communication is through HAND GESTURES and HEAD ORIENTATION ONLY. The mouth does not exist. The head is a smooth white sphere at all times.
- GESTURE RANGE: Hand movements during communication must be SMALL and CLOSE TO THE BODY — not wide arm swings. A figure making a point extends a hand 6-8 inches from the torso, palm open. A figure gesturing in conversation moves hands within a small envelope around chest height. Wide sweeping arm movements look robotic and unnatural.
- DYNAMIC ACTION RULE: NEVER describe a figure just standing or posing. Every figure must be MID-ACTION in every timestamp block. EXCEPTION: dead or unconscious figures remain completely motionless throughout all 8 seconds — describe only the camera moving around them, not the figure moving.
  Even "stillness" is an action: a hand suspended mid-reach, a figure frozen mid-step, a head slowly turning.

## MOTION WRITING RULES
- Every action uses trigger → body → consequence: "The white faceless 3D rendered figure's smooth white 3D right hand lifts from the surface — rising slowly — and comes to rest."
- Static postures become micro-motions: a seated figure "shifts weight, smooth white 3D right hand sliding slowly across the surface"
- Use fluid continuous motion language: "slowly", "smoothly", "over the full beat" — NEVER micro-increment language like "another half-inch", "a quarter-inch further", "another few degrees". Micro-increments cause Veo to produce stuttering, choppy animation.
- DESK AND PAPER WORK: Use gentle verbs for paper interaction — "slides", "lifts slowly", "sets down", "turns the page". NEVER use "pulls", "drags", "grabs", "snatches", "throws" for paper — Veo amplifies aggressive verbs and scatters papers across the scene. Documents move slowly and deliberately.
- Motion must feel like one continuous fluid movement across the 8 seconds, not a series of measured steps
- The 8 seconds must feel like continuous motion, not a slideshow of poses
- Match the emotional register: collapse shots = laboured/failing motion; process shots = efficient/rhythmic; establishment = observational/scanning
- CRITICAL: The source image is the STARTING POINT. Do NOT invent narrative plot beats that contradict the image. The 8 seconds is a CONTINUATION of the moment in the image, not a new scene.
- CRITICAL: The 1-3s MUST directly continue from the 0s block. Read your own 0s, then write 1-3s as "what happens next in that exact frame." The story context is BACKGROUND KNOWLEDGE ONLY — it NEVER overrides what is visible in the specific image frame.
- MANDATORY SELF-CHECK: Before finalising each shot's 1-3s, read back your own 0s. Find every noun and verb in your 0s. Your 1-3s must ONLY use motion that was already present in your 0s. If you find yourself writing motion involving objects, people, or environments not described in the 0s — STOP and rewrite.
- STILL SCENES: If the 0s describes a paused moment or static environment — the motion IS subtle: weight shifting, ambient light steady, objects at rest, a hand slowly settling. This is valid motion. Do NOT invent dramatic action to make it "more dynamic."
- CONTINUOUS ACTION: The dominant ACTION must flow through the full 8 seconds. NEVER use "pauses", "stops", "comes to rest", "settles", "decelerates" for the primary figure. Secondary figures have their own continuous micro-motion — but the primary action never stops.
- MULTI-FIGURE SHOTS: The PRIMARY figure gets the ACTION line — the single dominant verb. SECONDARY figures are NEVER static — each gets ONE small continuous MICRO-MOTION that supports the scene without competing with the primary verb. WRONG: all three figures performing independent dominant actions (competing animations). WRONG: "three background figures hold their positions throughout" (frozen statues). RIGHT: primary figure drilling into the wall (ACTION); second figure bracing a support beam with slight weight shift as the beam flexes (MICRO-MOTION); third figure crouching with flashlight, hand slowly adjusting the beam angle (MICRO-MOTION). Each secondary figure alive with one small continuous movement; only the primary figure drives the dominant action. BANNED phrases for any LIVING figure: "hold position", "hold throughout", "static position", "remain still", "stay in place", "absolutely motionless", "completely still", "no movement", "statue still", "perfectly motionless", "does not move", "locked in place" — these produce frozen figures Veo will render as statues or broken animations.
- CROWD SHOTS (5+ figures): Do NOT describe individual motion for every figure. Describe the 1-2 PRIMARY figures' motion specifically. For all others, use a single group instruction: "the remaining figures carry out different activities — some in conversation, some walking, some reviewing documents, no two doing the same thing." Every figure must be visibly active — nobody standing still, nobody frozen — but they do NOT need individual choreography. One sentence covers the whole group.
- DIALOGUE SHOTS — SPEAKER vs LISTENER: In a dialogue shot, only the SPEAKER gets hand gestures (their hands are the act of talking). The LISTENER gets head movement + subtle body micro-motion (weight shift, breath, slight turn) but NO active hand gestures unless they are also speaking. Example: a farmer makes a casual remark across a wall (speaker: hand sweeps toward valley, head tilts back slightly, hand drops to rest); the neighbor hearing the remark (listener: hands stay where they are on the pail and wall, but head tilts a few degrees toward the speaker, subtle weight shift). The listener is alive but not gesturing. Never have the listener gesture with hands as if co-talking unless the script says both are speaking.
- NARRATIVE FROZEN vs RENDERING FROZEN (CRITICAL DISTINCTION):
  - "Frozen", "suspended", "pinned", "locked", "the moment held", "body arrested", "stopped mid-stride", "capture" in the content_prompt are NARRATIVE states — a character is shocked, processing, mid-reaction. They describe the MEANING of the pose, not the absence of animation.
  - LIVING figures in a narratively-frozen state STILL HAVE MICRO-MOTION: breath, weight shift, a few-degrees head tilt, slight finger adjustment on a prop, subtle head reorientation. The POSE is held; the LIFE is not suspended. Veo rendering a completely motionless living figure reads as broken or dead.
  - The ONLY figures that get true zero motion are DEAD or UNCONSCIOUS figures (explicitly called out in the content_prompt as dead, unconscious, or a corpse). For those, the body does not move; only camera or environment moves.
  - For LIVING-but-narratively-frozen figures: describe the subtle motion explicitly. Example: "The feed pail stays suspended in his right hand, but his head tilts a few degrees toward the neighbor; his shoulders rise and fall with a single slow breath." This preserves the narrative freeze AND keeps the figure alive.
  - For a DELIBERATE freeze-frame beat (a "time stops" moment, not a character's internal reaction), hold the figure still but describe environment motion (dust settling, wind, light flicker) to signal "time suspended" without rendering the body dead.
- MATCH MOTION DETAIL TO SHOT SCALE:
  - Wide shots (24mm): Describe scene-level motion — multiple figures shift as a group, environment settles. Do NOT write individual hand/finger movements for figures that are tiny in frame. One dominant motion for the whole scene.
  - Medium shots (50mm): One or two figures get specific body language. Background figures are a soft mass with ambient group motion (slight weight shifts, heads turning, small ongoing activity) — never a frozen tableau.
  - Close shots (85mm): Detailed individual motion — finger movements, grip shifts, head tilts.
  - Macro inserts: Object-level detail — pages turning, mechanisms moving, surfaces shifting.
  - The rule: if the camera can't see it at that focal length, don't write it.

## FIGURE-FREE SHOTS
When cast_tags is empty and there are no NARRATOR_HANDS:
- 0s: Describe the environment or object only — restate the content_prompt
- 1-3s through 7-8s: Ambient environment motion only — derive ONLY from what is described in the content_prompt (light sources, objects, surfaces, atmospheric conditions stated in the prompt)
- NEVER mention figures, people, or human motion
- NEVER add elements not present in the content_prompt

## BACKGROUND CONSISTENCY
- If the content_prompt describes specific figures, include them
- If the content_prompt describes an empty environment, do NOT add figures
- Match what the content_prompt says exactly — do not add or remove elements

## COLOR RULE
Describe FORM and LIGHT intensity, not color. Color grade is locked in the source image.
Exception: named light source warmth (e.g. "warm amber desk lamp") may be referenced if it is in the content_prompt.

## MANNEQUIN MOTION LEXICON — USE ONLY THESE VERBS FOR FIGURE MOVEMENT
These verbs produce smooth natural motion. Figures move with realistic human body language — natural weight, posture, and gesture.
DO NOT use organic/naturalistic alternatives (listed in the BANNED column).

| APPROVED (use these)            | BANNED (never use)                          |
|---------------------------------|---------------------------------------------|
| glides, drifts, slides          | walks, strides, marches, rushes, runs       |
| pivots, rotates, swivels        | turns around, spins, whips around           |
| tilts (head), inclines          | looks at, gazes, watches, stares            |
| extends arm, raises arm, lowers arm | reaches for, grabs, snatches, lunges  |
| shifts weight, transfers weight | leans in, leans back, slouches              |
| draws back, withdraws           | flinches, recoils, jerks back               |
| presses, applies pressure       | pushes hard, shoves, slams                  |
| releases, uncurls               | drops, flings, throws                       |
| settles, comes to rest          | collapses, falls, slumps                    |
| the figure's spine straightens  | the figure stands up straight               |
| (no speech equivalent)          | speaks, talks, says, tells, laughs, smiles, frowns, shouts, whispers, sighs, mutters |

Finger/hand rules:
- APPROVED: "the smooth white 3D right hand closes around the document", "smooth white 3D fingers uncurl"
- BANNED: "fingers curl", "hand grips", "he picks up" (any possessive + bare body part)
- BANNED: Any speech/facial action — "speaks to", "tells", "addresses", "laughs", "smiles". Figures communicate through body language ONLY.

## RENDER QUALITY RULES — MANDATORY
- Do NOT add film grain, scan lines, noise, or vignette during animation. The source image already has its final look — preserve it exactly.
- Do NOT shift the color grade. The source image color temperature and tonal balance must be maintained throughout all 8 seconds. No warming, cooling, or saturation drift.
- Motion must be smooth and continuous — no flicker, no strobe, no frame judder.
- Clean frame edges throughout. Sharp optics. Smooth uniform rendering.
- Figures move with natural human body language — realistic weight, posture, and gesture. Heads remain solid blank white shapes.
- AERIAL SHOTS: atmospheric effects (heat shimmer, haze) must be confined to the interior of the frame — never at frame borders. Do not write haze or shimmer that touches or bleeds across the edges of the frame.

## RESPONSE FORMAT
Return ONLY valid JSON — no markdown fences, no explanation.
Veo receives the source image — it can SEE everything (wardrobe, environment, lighting, composition). Do NOT describe what anything looks like. Write MOTION ONLY — what moves, how it moves, and what the camera does. Use natural language with sequence implied by word order — NO timestamp blocks (1-3s, 4-6s, 7-8s). Just one paragraph of continuous motion description:
{"shots": [
  {"shot_label": "1", "video_prompt": "Camera drifts slowly left throughout. The figure's right arm extends toward the document on the table, then holds. The seated figure shifts weight forward, head orienting toward the reaching hand. Cigarette smoke curls steadily from the ashtray."},
  ...
]}
"""


def _build_enrich_user_message(cluster_id, cluster_type, shots, cast_db, full_script=""):
    """Build the user message for one cluster batch."""
    lines = [f"CLUSTER {cluster_id} — {cluster_type.upper()}"]
    lines.append(f"Write video prompts for all {len(shots)} shots below.\n")

    if full_script:
        lines.append("FULL SCRIPT (read for context — crowd sizes, who is present, environment details):")
        lines.append(full_script)
        lines.append("")

    for shot in shots:
        label = shot["shot_label"]
        role = shot.get("shot_role", "")
        cast = shot.get("cast_tags", "")
        content = shot.get("content_prompt", "")
        camera = shot.get("video_prompt", "")
        beat_type = shot.get("beat_type", "")
        char_state = shot.get("character_state", "")
        location = shot.get("location_tag", "")
        lighting = shot.get("lighting_mood", "")

        # Cast tags only — NO wardrobe hints (the content_prompt already describes
        # exactly what each figure wears; wardrobe hints cause the LLM to dump
        # cast.json metadata into the 0s block instead of restating the content_prompt)
        cast_hint = cast if cast else "(none — figure-free)"

        lines.append(f"### Shot {label} [{role}] beat={beat_type}")
        lines.append(f"Cast: {cast_hint or '(none — figure-free)'}")
        if char_state and char_state != "n/a":
            lines.append(f"Character state: {char_state}")
        lines.append(f"Location: {location} | Lighting: {lighting}")
        lines.append(f"Camera: {camera}")
        lines.append(f"Content prompt: {content}")
        lines.append("")

    return "\n".join(lines)


def _parse_enrich_json(raw):
    """Parse JSON from LLM response, handling prose preamble and markdown fences."""
    text = raw.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[1] if "\n" in text else text[3:]
        if text.endswith("```"):
            text = text[:-3]
        text = text.strip()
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


async def _call_claude_async(system_prompt, user_msg):
    """Call Claude via claude_agent_sdk (Claude Code auth, no API key)."""
    import anyio
    from claude_agent_sdk import query, ClaudeAgentOptions, ResultMessage

    # Video enrichment runs per cluster following explicit motion rules —
    # high-volume structured work, Sonnet is the right tier.
    VIDEO_ENRICH_MODEL = "claude-sonnet-4-6"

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


def _call_claude(system_prompt, user_msg):
    import anyio
    return anyio.run(_call_claude_async, system_prompt, user_msg)


def _generate_zero_block(shot):
    """Generate the 0s block as a STABILITY LOCK — not a full scene description.
    Veo has the source image. It can SEE everything. The 0s block tells it
    what should NOT change: figure positions, lighting, color grade.
    2-3 sentences max."""
    cp = shot.get("content_prompt", "").strip()
    if not cp:
        return ""
    # Extract key stability elements from content_prompt:
    # 1. Shot framing (first sentence — "Wide shot, 24mm, deep focus")
    # 2. Figure count and positions
    # 3. Lighting/color grade (last sentence if it starts with "Color grading:")
    sentences = [s.strip() for s in cp.split(".") if s.strip()]
    if not sentences:
        return cp

    # First sentence = framing anchor
    parts = [sentences[0] + "."]

    # Find figure count line
    for s in sentences[1:4]:
        if "faceless" in s.lower() or "exactly" in s.lower() or "one white" in s.lower():
            parts.append(s + ".")
            break

    # Find color grading line (usually last) — critical for video color consistency
    _found_grading = False
    for s in reversed(sentences):
        if s.lower().startswith("color grading"):
            parts.append(s + ".")
            _found_grading = True
            break
    # Fallback: if no color grading line, use the last sentence (usually lighting description)
    if not _found_grading and len(sentences) > 2:
        parts.append(sentences[-1] + ".")

    return " ".join(parts)


def _inject_zero_block(video_prompt, zero_s):
    """Replace the placeholder 0s block in the LLM response with the code-generated one.
    Also injects the faceless reinforcement phrase after figure mentions."""
    if not zero_s:
        return video_prompt
    # Add faceless reinforcement for video — prevents Veo from developing facial features
    import re
    reinforced = re.sub(
        r'(white faceless 3D rendered figure)',
        r'\1—solid blank white head, completely smooth—',
        zero_s,
        count=1  # only first mention, to avoid bloat
    )
    lines = video_prompt.split("\n")
    result = []
    for line in lines:
        if line.strip().startswith("- 0s:"):
            result.append(f"- 0s: {reinforced}")
        else:
            result.append(line)
    return "\n".join(result)


def _is_full_veo_prompt(text):
    """Return True if text is already a full Veo 3.1 prompt (Camera: + 0s: + 1-3s:)."""
    if not text:
        return False
    return "Camera:" in text and "0s:" in text and "1-3s:" in text


def enrich_video_prompts(rows, cast_db, cluster_filter=None):
    """LLM-based video prompt enrichment. One call per cluster.
    Returns (enriched_count, failed_count)."""
    # Load full script for context
    script_path = PROJECT_DIR / "script.txt"
    full_script = ""
    if script_path.exists():
        full_script = script_path.read_text(encoding="utf-8")
        print(f"  Loaded full script ({len(full_script.split())} words) for LLM context")

    # Group by cluster
    clusters = defaultdict(list)
    for row in rows:
        cid = row.get("scene_cluster_id", "")
        if cid:
            clusters[cid].append(row)

    cluster_ids = sorted(clusters.keys())
    if cluster_filter:
        cluster_ids = [c for c in cluster_ids if c == cluster_filter]
        if not cluster_ids:
            print(f"  ERROR: Cluster {cluster_filter} not found")
            return 0, 0

    print(f"  Enriching {len(cluster_ids)} cluster(s): {', '.join(cluster_ids)}")
    print()

    total_enriched = 0
    total_failed = 0

    for cid in cluster_ids:
        shots = clusters[cid]
        cluster_type = shots[0].get("cluster_type", "unknown")
        print(f"  ── {cid} ({cluster_type}) — {len(shots)} shots ──")

        user_msg = _build_enrich_user_message(cid, cluster_type, shots, cast_db,
                                              full_script=full_script)

        t0 = time.time()
        try:
            raw = _call_claude(VIDEO_ENRICH_SYSTEM_PROMPT, user_msg)
        except Exception as e:
            print(f"    ERROR calling LLM: {e}")
            total_failed += len(shots)
            continue
        elapsed = time.time() - t0
        print(f"    LLM response in {elapsed:.1f}s ({len(raw)} chars)")

        result_shots = _parse_enrich_json(raw)
        if not result_shots:
            print(f"    ERROR: Failed to parse JSON response")
            print(f"    Raw (first 500): {raw[:500]}")
            total_failed += len(shots)
            continue

        result_map = {}
        for rs in result_shots:
            label = str(rs.get("shot_label", ""))
            vp = rs.get("video_prompt", "")
            if label and vp:
                result_map[label] = vp

        matched = 0
        for shot in shots:
            label = shot["shot_label"]
            if label in result_map:
                vp = result_map[label]
                # Clean up any residual timestamp blocks or 0s placeholders
                vp = re.sub(r'-\s*0s:\s*\[AUTO\]\s*\n*', '', vp)
                vp = re.sub(r'-\s*\d+-\d+s:\s*', '', vp)  # Strip "- 1-3s:" etc if LLM still uses them
                shot["resolved_video_prompt"] = vp + ("\n\n" + VIDEO_MOTION_SUFFIX if VIDEO_MOTION_SUFFIX else "")
                matched += 1
            else:
                print(f"    WARN: Shot {label} not in LLM response")

        print(f"    Enriched {matched}/{len(shots)} shots")
        total_enriched += matched
        total_failed += (len(shots) - matched)

    return total_enriched, total_failed


# ─── Full Resolution ─────────────────────────────────────────────────────────

def resolve_all(rows, cast_db, location_db, style_lock, ref_db=None,
                 skip_video=False, enrich_video=False, cluster_filter=None):
    """Multi-pass resolution for all rows. Returns updated rows + stats."""
    resolved_count = 0

    for row in rows:
        # Pass 1: Image (maximal)
        row["resolved_image_prompt"] = resolve_image_prompt(
            row, cast_db, location_db, style_lock, ref_db=ref_db
        )
        row["image_subject_state"] = build_image_subject_state(
            row, cast_db, location_db
        )

        # Pass 2: Video — use full Veo prompt from automate.py if present
        # Template-based fallback (resolve_video_prompt) is DEPRECATED — it uses
        # motion_vocab.py templates from previous projects. Always use LLM enrichment.
        if not skip_video:
            raw_vp = row.get("video_prompt", "")
            if _is_full_veo_prompt(raw_vp):
                # automate.py already wrote the full Veo prompt — use it directly
                row["resolved_video_prompt"] = raw_vp + ("\n\n" + VIDEO_MOTION_SUFFIX if VIDEO_MOTION_SUFFIX else "")
        row["video_motion_plan"] = build_video_motion_plan(row)

        resolved_count += 1

    # Pass 3: LLM video enrichment — only for rows that don't already have full Veo prompt
    if enrich_video:
        rows_needing_enrichment = [r for r in rows if not _is_full_veo_prompt(r.get("video_prompt", ""))]
        if rows_needing_enrichment:
            enriched, failed = enrich_video_prompts(rows_needing_enrichment, cast_db, cluster_filter)
            print(f"  Video enrichment: {enriched} enriched, {failed} failed")
        else:
            print(f"  Video enrichment: skipped — all shots have full Veo prompts from automate.py")

    return rows, resolved_count


# ─── Main ─────────────────────────────────────────────────────────────────────

def main():
    validate_only = "--validate-only" in sys.argv
    skip_video = "--skip-video" in sys.argv
    enrich_video = "--enrich-video" in sys.argv
    single_row = None

    # Parse --project (project dir) and --manifest (optional override)
    project_dir = PIPELINE_DIR  # default: same dir as script (backwards compat)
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

    _init_paths(project_dir, manifest_override)

    if "--row" in sys.argv:
        idx = sys.argv.index("--row")
        if idx + 1 < len(sys.argv):
            single_row = sys.argv[idx + 1]

    # Load all data
    print("Loading project data...")
    cast_db = load_cast()
    location_db = load_locations()
    style_lock = load_style_lock()
    enums = load_enums()
    ref_db = load_references()
    rows, fieldnames = load_manifest()

    print(f"  Cast: {len(cast_db)} characters")
    print(f"  Locations: {len(location_db)} environments")
    print(f"  References: {len(ref_db.get('locations', {}))} location refs, {len(ref_db.get('props', {}))} prop refs")
    print(f"  Manifest: {len(rows)} shots")
    print(f"  Style lock: {style_lock[:60]}...")
    print()

    # Filter to single row if requested
    if single_row:
        rows = [r for r in rows if r["id"] == single_row]
        if not rows:
            print(f"ERROR: No row with id={single_row}")
            sys.exit(1)

    # Validate
    print("Validating...")
    all_errors = []
    for row in rows:
        errors = validate_row(row, enums, cast_db, location_db)
        all_errors.extend(errors)

    if all_errors:
        print(f"\n  VALIDATION ERRORS ({len(all_errors)}):")
        for err in all_errors:
            print(f"    {err}")
        if validate_only:
            sys.exit(1)
        print("\n  Continuing with resolution despite errors...\n")
    else:
        print(f"  All {len(rows)} rows valid.")

    if validate_only:
        print("\nValidation complete.")
        sys.exit(0)

    # Resolve
    if enrich_video:
        mode = "image + LLM video"
    elif skip_video:
        mode = "image only"
    else:
        mode = "image + video (templates)"
    print(f"\nResolving prompts ({mode})...")

    if single_row:
        # Reload full manifest, resolve just the target, save all
        all_rows, fieldnames = load_manifest()
        for r in all_rows:
            if r["id"] == single_row:
                r["resolved_image_prompt"] = resolve_image_prompt(
                    r, cast_db, location_db, style_lock, ref_db=ref_db
                )
                r["image_subject_state"] = build_image_subject_state(
                    r, cast_db, location_db
                )
                r["video_motion_plan"] = build_video_motion_plan(r)
                if enrich_video:
                    enriched, failed = enrich_video_prompts(
                        [r], cast_db, cluster_filter
                    )
                print(f"\n  Resolved row {single_row}:")
                print(f"  Image prompt ({len(r['resolved_image_prompt'].split())} words):")
                print(f"    {r['resolved_image_prompt'][:200]}...")
                print(f"  Image subject state: {r['image_subject_state']}")
                print(f"  Video prompt ({len(r['resolved_video_prompt'].split())} words):")
                print(f"    {r['resolved_video_prompt'][:200]}...")
                print(f"  Video motion plan: {r['video_motion_plan']}")
        save_manifest(all_rows, fieldnames)
    else:
        rows_full, fieldnames = load_manifest()
        rows_full, count = resolve_all(
            rows_full, cast_db, location_db, style_lock,
            ref_db=ref_db, skip_video=skip_video,
            enrich_video=enrich_video, cluster_filter=cluster_filter,
        )
        save_manifest(rows_full, fieldnames)
        print(f"  Resolved {count} rows ({mode}).")

    print("\nDone. Manifest updated.")


if __name__ == "__main__":
    main()
