#!/usr/bin/env python3
"""
extract_project_data.py — Extract locations, cast, and props from script.txt

Run FIRST before automate.py for any new project:
    python3 pipeline/extract_project_data.py --project my_project/

For existing projects, use --update to add missing entries without overwriting:
    python3 pipeline/extract_project_data.py --project poyais_project/ --update
"""

import sys
import json
import time
import asyncio
import pathlib

PIPELINE_DIR = pathlib.Path(__file__).parent.resolve()

# ─── LLM call ────────────────────────────────────────────────────────────────

# Extraction sets up cast/locations/props/style_bible that every shot references.
# Runs once per project — quality compounds across hundreds of downstream shots.
EXTRACT_MODEL = "claude-opus-4-7"

async def _call_claude_async(system_prompt, user_msg):
    import os
    from claude_agent_sdk import query, ClaudeAgentOptions, ResultMessage
    old_val = os.environ.pop("CLAUDECODE", None)
    try:
        result = ""
        async for message in query(
            prompt=user_msg,
            options=ClaudeAgentOptions(
                allowed_tools=[],
                system_prompt=system_prompt,
                model=EXTRACT_MODEL,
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

def _parse_json(raw):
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
        return json.loads(text)
    except json.JSONDecodeError:
        return None

# ─── System prompts ───────────────────────────────────────────────────────────

LOCATION_SYSTEM_PROMPT = """You are a production designer extracting all physical locations from a documentary script.

STEP 1 — SCAN EVERY BLOCK FIRST:
Read through the script block by block (each [M:SS] paragraph is one block). For every block, write one line:
  [M:SS] → location name (e.g. "operating room", "casino entrance", "street exterior")
Do this for ALL blocks before writing any JSON. Do not skip blocks. Do not stop early.

STEP 2 — DEDUPLICATE:
From your block list, identify distinct physical spaces. If the same space appears in multiple blocks, merge into one entry.

STEP 3 — OUTPUT JSON for every distinct location identified in Step 1.

Per-location rules:
- Create one entry per DISTINCT PHYSICAL SPACE (not per scene). If a location appears in 3 scenes, one entry.
- tag: SCREAMING_SNAKE_CASE, specific and descriptive (PORTO_BELLO_PORT not CARIBBEAN_TOWN)
- name: short human-readable name with context dash description (e.g. "Porto Bello — Caribbean port town, 1819")
- description: 3-5 sentences. This is the VISUAL ANCHOR injected into every image prompt for this location.
  It must be specific enough that an image model renders the same room/space every time. Include:
  * Exact wall material and color (e.g. "teal-painted concrete walls", "rough-hewn stone walls")
  * Floor material (concrete, wood planks, dirt, stone)
  * Key architectural features (barred doors, windows, arches, columns)
  * Scale and dimensions if relevant (narrow corridor, vast hall, small cell)
  * Dominant props permanently in the space (cot, desk, fireplace)
  Vague descriptions ("a prison cell", "a harbour") produce inconsistent renders — be specific.
  CRITICAL: Describe ONLY physical architecture and materials — what you can TOUCH.
  Walls, floors, ceilings, furniture, fixtures, dimensions, materials.
  NEVER include lighting language (no "fluorescent overhead", "warm glow", "harsh light",
  "casting shadows", "illuminated by"). Lighting is handled separately by the pipeline.
  NEVER include atmosphere, mood, or emotional register. Just the physical space.
  NEVER include story events or things that change across scenes.
  The description must read like an architectural inventory, not a mood board.
- time_of_day: the primary time this location appears (or "varies")
- props: list of notable physical objects permanently associated with this location
- recurring: true for ANY location with meaningful visual content — even if it appears only once.
  Set false ONLY for purely incidental mentions (e.g. "he drove past a gas station") with no narrative weight.
  When in doubt, use true.

Return ONLY valid JSON (no prose before or after the JSON block):
{"locations": [
  {
    "tag": "LOCATION_TAG",
    "name": "Short name — context",
    "description": "Physical architecture and materials only — no lighting, no mood...",
    "time_of_day": "Morning / Afternoon / Evening / Night / varies",
    "props": ["prop1", "prop2"],
    "recurring": true
  }
]}"""

CAST_SYSTEM_PROMPT = """You are a casting director extracting all characters from a documentary script.

For every named person or significant recurring figure, output a JSON entry.

Rules:
- tag: SURNAME or ROLE in SCREAMING_SNAKE_CASE (MACGREGOR, HASTIE, BOLIVAR, KING_GEORGE_FREDERIC)
- name: full name as used in the script
- description: physical build/age impression + role in the story. 1-2 sentences.
- silhouette_anchor: what makes this figure visually distinctive in a crowd — height, build, wardrobe signature
- posture_signature: how they carry themselves, and how that changes across the story
- wardrobe: primary wardrobe for their main scenes. Follow the SIGNATURE COLOR RULE below.
- props: objects strongly associated with this character
- appears_in_acts: list of act numbers (Roman numerals as strings) where they appear
- recurring: true if this character appears in 2 or more distinct script blocks, false if mentioned only once

SIGNATURE COLOR RULE (mandatory):
Every named character must have ONE or TWO SATURATED color accents as their visual signature — NEVER all-neutral wardrobe. Neutral base (dark suit, white shirt, black coat) is fine, but you MUST add at least one saturated accent element that cascades through every shot they appear in.

Formula: [neutral base] + [saturated signature accent]

Signature accents can be:
  - A specific-colored tie, scarf, pocket square, or neckerchief (burgundy silk tie, rust-orange neckerchief, claret pocket square)
  - A specific-colored bag or accessory carried across scenes (oxblood leather camera strap, burgundy leather briefcase)
  - A period-accurate insignia with saturated color (crimson magistrate's sash, red-piped police seam, brass pinkie ring)
  - A saturated garment layer (oxblood leather jacket, mustard-tan car coat, deep-maroon turtleneck, olive-drab field jacket)
  - Warm metal jewelry (gold wedding band, brushed-gold watch, silver tie pin) — counts as a minor accent

Rules:
- Colors must be SPECIFIC and SATURATED — "burgundy silk tie", "rust-orange knit tie", "oxblood leather jacket", "deep-maroon turtleneck", "crimson sash", "garnet bead on gold chain". Never "dark tie" or "a colourful scarf" or "bright jacket."
- Accents must be PERIOD-ACCURATE to the scene's era. Don't put neon colors on a 1970s Frenchman.
- Character signature should PERSIST across scenes where plausible. If the lead wears a burgundy camera bag in scene 1, they should still wear it in scene 4.
- A mostly-muted character (a nurse, a librarian, a widow) still gets ONE small saturated detail — a single piece of jewelry, a scarf tie, a handbag lining. The muted note is respected; the one pop anchors them visually.
- Multi-scene characters with changing wardrobe (1976 → 2010, civilian → arrest) get a signature per era, not identical wardrobe. Consistency of CHARACTER, variation of specifics.

All figures are WHITE FEATURELESS 3D MANNEQUINS — never describe faces. Describe physique, posture, and wardrobe only. The mannequin rendering is neutral; the SATURATED WARDROBE is what carries color through every shot.

Return ONLY valid JSON:
{"cast": [
  {
    "tag": "CHARACTER_TAG",
    "name": "Full Name",
    "description": "Build and role...",
    "silhouette_anchor": "What makes them distinct...",
    "posture_signature": "How they carry themselves...",
    "wardrobe": "Specific wardrobe...",
    "props": ["prop1"],
    "appears_in_acts": ["I", "II"],
    "recurring": true
  }
]}"""

PROPS_SYSTEM_PROMPT = """You are a props master extracting all notable objects from a documentary script.

For every significant physical object mentioned, output a JSON entry.

Rules:
- tag: SCREAMING_SNAKE_CASE (GUIDEBOOK, POYAIS_DOLLAR, LAND_CERTIFICATE)
- name: human-readable name
- description: physical appearance. What does it look like, feel like, how big is it?
- significance: why this object matters to the story. 1 sentence.
- associated_characters: list of character tags who handle it
- appears_in_acts: list of act numbers where it appears

Return ONLY valid JSON:
{"props": [
  {
    "tag": "PROP_TAG",
    "name": "Prop name",
    "description": "Physical description...",
    "significance": "Why it matters...",
    "associated_characters": ["CHAR_TAG"],
    "appears_in_acts": ["I", "III"]
  }
]}"""

LOCATION_VERIFY_PROMPT = """You are a script supervisor auditing a location extraction for completeness.

You will be given:
1. A documentary script
2. A list of locations already extracted

Your job: find any physical locations that appear in the script but are MISSING from the extracted list.

STEP 1 — Go through the script block by block ([M:SS] markers). For EACH block write one line:
  [M:SS] → location (covered by: TAG or "NOT COVERED")

STEP 2 — Focus especially on these easy-to-miss location types:
  - Brief but visually specific events: deaths, surgeries, discoveries, murders — even if described in one sentence
  - Arrest scenes: each distinct city or country where arrests happen (limo interior, street exterior, foreign country)
  - Disposal sites: anywhere a body, evidence, or object is found or dumped
  - Foreign locations: any scene set outside the primary country
  - Institutional interiors: courtrooms, operating rooms, prison cells, archive vaults

STEP 3 — For every "NOT COVERED" block, produce a full JSON location entry.

Rules:
- If nothing is missing, return: {"locations": []}
- Do NOT re-output locations already in the list. New entries only.
- Each missing location needs its own entry — do not merge distinct physical spaces.
- recurring: true for anything requiring dedicated shots.

Return ONLY valid JSON:
{"locations": [
  {
    "tag": "LOCATION_TAG",
    "name": "Short name — context",
    "description": "Physical architecture and materials only — no lighting, no mood...",
    "time_of_day": "Morning / Afternoon / Evening / Night / varies",
    "props": ["prop1", "prop2"],
    "recurring": true
  }
]}"""

# ─── Extraction ───────────────────────────────────────────────────────────────

def extract_locations(script_text):
    print("  Extracting locations (pass 1)...")
    t0 = time.time()
    raw = _call_claude(LOCATION_SYSTEM_PROMPT, f"SCRIPT:\n\n{script_text}")
    elapsed = time.time() - t0
    data = _parse_json(raw)
    if not data or "locations" not in data:
        print(f"  ERROR: Failed to parse locations JSON. Raw: {raw[:300]}")
        return []
    locs = data["locations"]
    print(f"  Pass 1: {len(locs)} locations in {elapsed:.1f}s")

    # Pass 2 — verification
    print("  Verifying locations (pass 2)...")
    t1 = time.time()
    existing_summary = json.dumps({"locations": [{"tag": l["tag"], "name": l["name"]} for l in locs]}, indent=2)
    verify_msg = f"SCRIPT:\n\n{script_text}\n\nALREADY EXTRACTED:\n{existing_summary}"
    raw2 = _call_claude(LOCATION_VERIFY_PROMPT, verify_msg)
    elapsed2 = time.time() - t1
    data2 = _parse_json(raw2)
    if data2 and "locations" in data2 and data2["locations"]:
        added = data2["locations"]
        existing_tags = {l["tag"] for l in locs}
        new_locs = [l for l in added if l["tag"] not in existing_tags]
        if new_locs:
            print(f"  Pass 2: {len(new_locs)} additional location(s) found in {elapsed2:.1f}s")
            for l in new_locs:
                print(f"    + {l['tag']}")
            locs = locs + new_locs
        else:
            print(f"  Pass 2: nothing missed ({elapsed2:.1f}s)")
    else:
        print(f"  Pass 2: nothing missed ({elapsed2:.1f}s)")

    print(f"  Total: {len(locs)} locations")
    return locs

def extract_cast(script_text):
    print("  Extracting cast...")
    t0 = time.time()
    raw = _call_claude(CAST_SYSTEM_PROMPT, f"SCRIPT:\n\n{script_text}")
    elapsed = time.time() - t0
    data = _parse_json(raw)
    if not data or "cast" not in data:
        print(f"  ERROR: Failed to parse cast JSON. Raw: {raw[:300]}")
        return []
    cast = data["cast"]
    # Remove NARRATOR_HANDS if LLM added it — no disembodied hands in the pipeline
    cast = [c for c in cast if c.get("tag") != "NARRATOR_HANDS"]
    print(f"  Extracted {len(cast)} cast members in {elapsed:.1f}s")
    return cast

def extract_props(script_text):
    print("  Extracting props...")
    t0 = time.time()
    raw = _call_claude(PROPS_SYSTEM_PROMPT, f"SCRIPT:\n\n{script_text}")
    elapsed = time.time() - t0
    data = _parse_json(raw)
    if not data or "props" not in data:
        print(f"  ERROR: Failed to parse props JSON. Raw: {raw[:300]}")
        return []
    props = data["props"]
    print(f"  Extracted {len(props)} props in {elapsed:.1f}s")
    return props

# ─── Merge ────────────────────────────────────────────────────────────────────

def merge_locations(existing_path, new_locs, update_mode):
    if existing_path.exists():
        existing = json.loads(existing_path.read_text())
        existing_tags = {loc["tag"] for loc in existing.get("locations", [])}
        if update_mode:
            added = [loc for loc in new_locs if loc["tag"] not in existing_tags]
            merged = existing.get("locations", []) + added
            print(f"  Locations: {len(added)} new entries added ({len(existing_tags)} existing preserved)")
        else:
            merged = new_locs
            print(f"  Locations: {len(merged)} entries written (overwrite mode)")
    else:
        merged = new_locs
        print(f"  Locations: {len(merged)} entries written (new file)")
    existing_path.write_text(json.dumps({"locations": merged}, indent=2, ensure_ascii=False))

def merge_cast(existing_path, new_cast, update_mode):
    if existing_path.exists():
        existing = json.loads(existing_path.read_text())
        existing_tags = {c["tag"] for c in existing.get("cast", [])}
        if update_mode:
            added = [c for c in new_cast if c["tag"] not in existing_tags]
            merged = existing.get("cast", []) + added
            print(f"  Cast: {len(added)} new entries added ({len(existing_tags)} existing preserved)")
        else:
            merged = new_cast
            print(f"  Cast: {len(merged)} entries written (overwrite mode)")
    else:
        merged = new_cast
        print(f"  Cast: {len(merged)} entries written (new file)")
    existing_path.write_text(json.dumps({"cast": merged}, indent=2, ensure_ascii=False))

def merge_props(existing_path, new_props, update_mode):
    if existing_path.exists():
        existing = json.loads(existing_path.read_text())
        existing_tags = {p["tag"] for p in existing.get("props", [])}
        if update_mode:
            added = [p for p in new_props if p["tag"] not in existing_tags]
            merged = existing.get("props", []) + added
            print(f"  Props: {len(added)} new entries added ({len(existing_tags)} existing preserved)")
        else:
            merged = new_props
            print(f"  Props: {len(merged)} entries written (overwrite mode)")
    else:
        merged = new_props
        print(f"  Props: {len(merged)} entries written (new file)")
    existing_path.write_text(json.dumps({"props": merged}, indent=2, ensure_ascii=False))

# ─── Style Bible ──────────────────────────────────────────────────────────────

STYLE_BIBLE_SYSTEM_PROMPT = """You are a Hollywood cinematographer and production designer writing a visual style bible for an AI-generated documentary.

You will be given a script and a list of locations. Produce a complete style_bible.txt covering:

1. **Logline** — one sentence: what happened and what it means
2. **Tone Reference** — 2 real films this should visually resemble, and why
3. **Color Grade** — primary palette, per-location grading rules, forbidden color descriptions
4. **Grain and Texture** — film stock feel, period accuracy
5. **Contrast** — shadow depth, highlight control
6. **Depth of Field** — lens-specific rules
7. **Aspect Ratio** — when to use 2.39:1 anamorphic vs 16:9, mapped to location types
8. **Lighting Moods Table** — one row per location with: location tag | mood tag | key source | quality description
   - Write every lighting description like a Hollywood cinematographer's lighting plan
   - Name the EXACT fixture: "recessed fluorescent troffers behind frosted acrylic diffusers" not "fluorescent light"
   - Describe the KEY source, FILL (or absence of fill), PRACTICAL sources, SHADOW quality, COLOR TEMPERATURE, and FALLOFF
   - Example: "Overhead fluorescent troffers behind frosted acrylic diffusers casting even shadowless white with slight green-blue cast, no fill, CRT monitor faces adding cold blue undertones from below"
   - "Good lighting" or "natural light" is NOT acceptable — be cinematic and specific
   - Every location must have a row — no exceptions
9. **Figure Rules** — mannequin standard, hand language, no-facial-feature rules, wardrobe era
10. **Environment Consistency Rules** — for every RECURRING location: exact architectural phrases to copy verbatim + the lighting phrase to repeat in every shot
11. **Style Lock Line** — one paragraph appended verbatim to every image prompt. Must include:
    - Color grade descriptor
    - Shadow/highlight instruction
    - Clean digital clarity, sharp optics, smooth uniform surfaces
    - Mannequin figure instruction (white 3D rendered mannequins with smooth solid blank white heads, like unfinished sculptures)

Rules:
- Write for a TRUE CRIME documentary — darkness, institutional weight, moral gravity
- Lighting must be Hollywood-grade and specific. "Good lighting" is not acceptable — name the source, color, and quality
- The Style Lock Line is injected into every single image prompt, so it must be dense with actionable visual instructions
- Output plain text with markdown headers (##). No JSON.
- Output the COMPLETE style bible text directly. Do NOT summarize, do NOT describe what you would write, do NOT ask for permission — write the full document.
- Your response MUST start with "## 1. Logline" — the first line of the actual style bible. If your response starts with anything else (a summary, a description, "Here's what I've produced", "The style bible is ready"), you have failed the task.
"""

CANONICAL_STYLE_LOCK_LINE = (
    "Saturated vivid color — never muted, never desaturated, never washed out. "
    "Colors true to their light sources: amber reads rich amber, fluorescent reads "
    "green-white, daylight reads warm natural gold. Clean digital render — no film "
    "grain, no noise, no lens flare, no bloom, no chromatic aberration."
)


def generate_style_bible(script_text, locations_data):
    print("  Generating style bible...")
    t0 = time.time()
    loc_summary = json.dumps({"locations": [{"tag": l["tag"], "name": l["name"]} for l in locations_data]}, indent=2)
    user_msg = f"SCRIPT:\n\n{script_text}\n\nLOCATIONS:\n{loc_summary}"
    for attempt in range(3):
        raw = _call_claude(STYLE_BIBLE_SYSTEM_PROMPT, user_msg)
        result = raw.strip()
        # Validate: must start with actual content, not a meta-response
        if result.startswith("## 1.") or result.startswith("## 1 "):
            elapsed = time.time() - t0
            print(f"  Style bible generated in {elapsed:.1f}s")
            # Replace whatever Style Lock Line the LLM wrote with the canonical one
            result = _enforce_canonical_style_lock(result)
            # Append universal rendering template
            result = _append_rendering_template(result)
            return result
        print(f"  Style bible attempt {attempt+1}: got meta-response, retrying...")
    # Final fallback — return whatever we got
    elapsed = time.time() - t0
    print(f"  WARNING: Style bible may be a summary (retries exhausted) in {elapsed:.1f}s")
    result = raw.strip()
    result = _enforce_canonical_style_lock(result)
    result = _append_rendering_template(result)
    return result


def _append_rendering_template(bible_text):
    """Append the universal rendering template to the style bible.
    This template contains rendering rules that are identical across ALL projects."""
    from pathlib import Path
    template_path = Path(__file__).parent / "rendering_template.txt"
    if template_path.exists():
        template = template_path.read_text(encoding="utf-8")
        # Only append if not already present
        if "## Universal Rendering Rules" not in bible_text:
            bible_text = bible_text.rstrip() + "\n\n" + template
    return bible_text


def _enforce_canonical_style_lock(bible_text):
    """Replace the LLM-generated Style Lock Line with the canonical version.
    The Style Lock Line controls rendering quality and must be consistent across
    all projects. The LLM cannot be trusted to write it correctly."""
    import re
    # Find the Style Lock Line section
    pattern = r'(## (?:11\.\s*)?Style Lock Line\s*\n)(.*?)(?=\n## |\Z)'
    match = re.search(pattern, bible_text, re.DOTALL)
    if match:
        header = match.group(1)
        replacement = header + "\n" + CANONICAL_STYLE_LOCK_LINE + "\n"
        bible_text = bible_text[:match.start()] + replacement + bible_text[match.end():]
    return bible_text

# ─── Color Lock Generation ────────────────────────────────────────────────────

def generate_color_locks(locations):
    """Generate color_lock for each location using one LLM call."""
    if not locations:
        return locations

    # Skip if all locations already have color_lock
    missing = [l for l in locations if not l.get("color_lock")]
    if not missing:
        print("  Color locks: all locations already have color_lock, skipping")
        return locations

    print(f"  Generating color locks for {len(missing)} locations...")
    t0 = time.time()

    loc_summaries = []
    for loc in missing:
        loc_summaries.append(
            f"TAG: {loc['tag']}\n"
            f"NAME: {loc.get('name', '')}\n"
            f"DESCRIPTION: {loc.get('description', '')}\n"
            f"TIME_OF_DAY: {loc.get('time_of_day', 'varies')}\n"
            f"PROPS: {', '.join(loc.get('props', []))}"
        )

    # Load the project's lighting_mood values from state_enums so color_lock keys
    # match exactly. Without this alignment, color locks don't fire in automate.py's
    # _resolve_color_lock() because the cluster's lighting_mood doesn't match any key.
    lighting_mood_values = []
    try:
        enums_path = PROJECT_DIR / "state_enums.json"
        if enums_path.exists():
            enums = json.loads(enums_path.read_text(encoding="utf-8"))
            lm = enums.get("lighting_mood", {})
            lighting_mood_values = lm.get("values", []) if isinstance(lm, dict) else (lm if isinstance(lm, list) else [])
    except Exception:
        pass

    lighting_mood_list = "\n".join(f"  - {v}" for v in lighting_mood_values) if lighting_mood_values else "  (state_enums.json not found — use naturalistic keys)"

    system_prompt = f"""You are a cinematographer defining color palettes for documentary locations.

For each location, produce a color_lock with two parts:

1. material_palette — what color each material surface reads as. Be specific: "mahogany reads dark warm brown", "concrete reads cold grey", "canvas reads off-white to cream". Include "Mannequin surfaces read warm ivory" for locations with figures.

2. light_response — how the materials look under each relevant lighting condition. **You MUST key the light_response entries EXACTLY against the project's lighting_mood values below.** Each cluster's lighting_mood must match a key in the location's light_response dict, or the color lock won't fire in downstream shot generation.

PROJECT LIGHTING_MOOD VALUES (use these EXACT keys in light_response):
{lighting_mood_list}

For each location, produce a light_response entry for EVERY lighting_mood that plausibly applies to that location. If a location is never used with certain moods, you can omit those keys — but every mood that IS used must have a matching key.

TWO-SOURCE LIGHTING RULE (mandatory for interiors):
Every interior that is NOT narratively cold (prison, morgue, institutional fluorescent-only, sewer, autopsy room) must define a light_response that names TWO sources:
  - A PRIMARY AMBIENT source (overhead lamp, daylight through window, fluorescent panels, firelight)
  - A WARM PRACTICAL accent source (desk lamp, candle, brass sconce, reading lamp, fireplace, chandelier, table lamp, warm pendant)

Example for a warm villa interior under 'suburban_incandescent' mood:
  "suburban_incandescent": "Two sources: a brass table lamp with warm amber bulb casting directional pool onto the reading chair and side table, and soft overhead pendants in cream with warm white bulbs filling the room with gentle ambient. Walls read warm cream, wooden floors read rich honey-brown, upholstery reads deep forest-green in the lamp pool and soft sage in the ambient fill. Shadows fall into warm umber behind the bookshelf and into deep charcoal under the coffee table."

Narratively-cold locations (prisons, morgues, institutional records offices) keep single-source cold lighting — that's correct for their mood. Don't force warm accents into a scene that's scripted to feel clinical and indifferent.

Return ONLY valid JSON — no prose, no markdown fences:
{{
  "color_locks": {{
    "LOCATION_TAG": {{
      "material_palette": "string",
      "light_response": {{
        "<lighting_mood_from_list_above>": "string describing two-source or deliberate-single-source lighting"
      }}
    }}
  }}
}}"""

    user_msg = "Generate color_lock for each location:\n\n" + "\n\n---\n\n".join(loc_summaries)
    raw = _call_claude(system_prompt, user_msg)
    data = _parse_json(raw)

    if data and "color_locks" in data:
        locks = data["color_locks"]
        applied = 0
        for loc in locations:
            if loc["tag"] in locks and not loc.get("color_lock"):
                loc["color_lock"] = locks[loc["tag"]]
                applied += 1
        elapsed = time.time() - t0
        print(f"  Color locks: {applied} locations updated in {elapsed:.1f}s")
    else:
        print(f"  WARNING: Failed to parse color locks JSON")

    return locations


# ─── State Enums Generation ──────────────────────────────────────────────────

def generate_state_enums(script_text, locations):
    """Generate project-specific state_enums.json by merging base template with LLM-generated fields."""
    print("  Generating state_enums.json...")
    t0 = time.time()

    # Load base template — universal fields that never change
    template_path = Path(__file__).parent / "templates" / "state_enums.json"
    base = json.loads(template_path.read_text(encoding="utf-8"))
    base.pop("_comment", None)

    # LLM only generates the project-specific fields
    loc_tags = [l.get("tag", "") for l in (locations or [])]

    system_prompt = """You are a production designer. Generate ONLY the project-specific enum fields for this documentary.

Return ONLY valid JSON with these fields:
{
  "character_state": {"values": [...], "notes": "..."},
  "lighting_mood": {"values": [...], "notes": "one note per value explaining the lighting condition"},
  "project_state_fields": [
    {"name": "field_name", "values": [...], "notes": "what each state means in this story"}
  ]
}

- character_state: emotional/physical states relevant to this story's characters
- lighting_mood: one value per distinct lighting condition across all locations
- project_state_fields: 1-2 fields tracking this story's unique progression (e.g. heist_state, investigation_state)

LIGHTING_MOOD NOTES FORMAT (CRITICAL):
Each lighting_mood note describes a FEELING and ambient quality — NOT a prescriptive fixture instruction.
Downstream shot generation reads these notes and copies the language; prescriptive fixture names
("harsh downward yellow cone from a bare ceiling bulb") will appear in every shot's Light
distribution line and over-light the cluster. Write notes that describe what the LIGHT FEELS LIKE
and what COLOR it carries — not what produces it.

WRONG note: "Harsh downward yellow cone, deep shadows on walls."
  (The LLM copies "harsh downward yellow cone" into every shot.)
RIGHT note: "Warm dim interior ambient with strong fall-off — deep shadow between pools of light."
  (Describes feeling; downstream shots use ambient language.)

WRONG note: "Bright fluorescent panels in a grid across the ceiling."
RIGHT note: "Cool institutional ambient with slight green cast — flat, unmemorable, public."

Also pair each intended use-context in the note so the cluster planner picks the right mood:
  - bare_bulb: "Single warm dim source with harsh top-down fall-off. Use for cellars, basements,
    tunnels, interrogation rooms — NEVER bars, restaurants, or cafés (use professional_warm or
    suburban_incandescent instead)."
  - professional_warm: "Warm evening interior ambient — rich amber wash on wood, jewel-toned
    props, the viewer feels warmth without seeing the fixture. Use for bars, restaurants, parlors."
  - fluorescent_institutional: "Cool flat ambient with slight green cast — even lighting across
    the whole scene. Use for offices, courthouses, banks, institutional interiors."
  - etc.

The notes SHAPE the output. Prescriptive fixture descriptions produce over-lit, fixture-dominated
frames; ambient/feeling descriptions produce competitor-grade frames where color comes from
wardrobe + props + materials.

Return ONLY valid JSON — no prose, no markdown fences."""

    user_msg = (
        f"SCRIPT (first 2000 chars):\n\n{script_text[:2000]}\n\n"
        f"LOCATIONS: {', '.join(loc_tags)}\n\n"
        f"Generate project-specific enum fields only."
    )

    raw = _call_claude(system_prompt, user_msg)
    project_fields = _parse_json(raw)

    if project_fields:
        # Merge: base template + project-specific fields
        if "character_state" in project_fields:
            base["character_state"] = project_fields["character_state"]
        if "lighting_mood" in project_fields:
            base["lighting_mood"] = project_fields["lighting_mood"]
        # Add any project-specific state fields
        for pf in project_fields.get("project_state_fields", []):
            if pf.get("name") and pf.get("values"):
                base[pf["name"]] = {"values": pf["values"], "notes": pf.get("notes", "")}
    else:
        print(f"  WARNING: Failed to parse project fields, using base template only")
        base["character_state"] = {"values": ["neutral", "tense", "resolved"]}
        base["lighting_mood"] = {"values": ["daylight", "fluorescent", "night_ambient"]}

    elapsed = time.time() - t0
    print(f"  State enums generated in {elapsed:.1f}s")
    return base


def _default_enums():
    """Fallback default enums if LLM generation fails."""
    return {
        "shot_type": ["narrative", "expository", "atmospheric", "transitional"],
        "shot_role": {"values": ["establish_wide", "action_wide", "reality_wide", "character_medium", "character_reaction", "object_insert", "aerial_wide"]},
        "shot_priority": {"values": ["anchor", "supporting", "accent"]},
        "cluster_type": {"values": ["establishment", "reveal", "process", "collapse", "decision", "threat"]},
        "lens_type": ["anamorphic", "spherical", "macro"],
        "focal_length_mm": [24, 35, 50, 85, None],
        "camera_move": ["static", "slow_push", "slow_pull", "slow_pan", "slow_tilt", "tracking", "crane_down", "crane_up", "handheld_drift", "dolly_in", "dolly_out", "orbit"],
        "motion_intensity": {"values": ["still", "low", "medium", "high"]},
        "camera_relationship": {"values": ["objective", "subjective", "surveillance", "documentary", "intimate"]},
        "video_mode": ["image_to_video", "prompt_to_video"],
        "beat_type": ["scene", "exposition", "transition", "montage", "beat", "climax", "denouement"],
        "character_state": {"values": ["alert", "frustrated", "resigned", "determined", "defeated", "formal", "calculating", "urgent"]},
        "lighting_mood": {
            "values": ["fluorescent", "daylight", "sodium_night", "night_ambient", "incandescent", "fire", "civic_bright"],
            "notes": {}
        }
    }


# ─── Main ─────────────────────────────────────────────────────────────────────

def main():
    update_mode = "--update" in sys.argv
    only_locations = "--locations-only" in sys.argv
    only_cast = "--cast-only" in sys.argv
    only_props = "--props-only" in sys.argv
    only_style = "--style-only" in sys.argv

    project_dir = PIPELINE_DIR
    if "--project" in sys.argv:
        idx = sys.argv.index("--project")
        if idx + 1 < len(sys.argv):
            project_dir = pathlib.Path(sys.argv[idx + 1]).resolve()

    script_path = project_dir / "script.txt"
    if not script_path.exists():
        print(f"ERROR: script.txt not found at {script_path}")
        sys.exit(1)

    script_text = script_path.read_text(encoding="utf-8")
    print(f"Script loaded: {len(script_text.split())} words from {script_path}")
    print(f"Mode: {'update (merge)' if update_mode else 'overwrite'}")
    print()

    run_all = not (only_locations or only_cast or only_props or only_style)

    if run_all or only_locations:
        locs = extract_locations(script_text)
        if locs:
            # Generate color locks before saving
            locs = generate_color_locks(locs)
            merge_locations(project_dir / "locations.json", locs, update_mode)
    else:
        # Load existing locations for style bible generation
        loc_path = project_dir / "locations.json"
        locs = json.loads(loc_path.read_text())["locations"] if loc_path.exists() else []

    if run_all or only_cast:
        cast = extract_cast(script_text)
        if cast:
            merge_cast(project_dir / "cast.json", cast, update_mode)

    if run_all or only_props:
        props = extract_props(script_text)
        if props:
            merge_props(project_dir / "props.json", props, update_mode)

    # Style bible — generate if running all, or if --style-only, skip if --update (preserve manual edits)
    style_path = project_dir / "style_bible.txt"
    if (run_all or only_style) and (not update_mode or not style_path.exists()):
        bible = generate_style_bible(script_text, locs)
        if bible:
            style_path.write_text(bible, encoding="utf-8")
            print(f"  Style bible written to {style_path}")

    # State enums — generate if not present
    enums_path = project_dir / "state_enums.json"
    if run_all and not enums_path.exists():
        enums = generate_state_enums(script_text, locs)
        if enums:
            enums_path.write_text(
                json.dumps(enums, indent=2, default=str) + "\n", encoding="utf-8"
            )
            print(f"  State enums written to {enums_path}")

    print()
    print("Done. Review the generated files before running automate.py.")
    print("Recommended: check each entry, adjust wardrobe details, add reference images.")

if __name__ == "__main__":
    main()
