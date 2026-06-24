"""
Enrichment Engine — True Crime Video Factory

Pure inference functions + stateful tracker that auto-fill manifest columns
from beat text + reference data (cast.json, locations.json, state_enums.json).

Called by beat_extractor.py during generate_manifest() to produce "80% done" rows.
The user's role shifts from "author from blank" to "review and tweak."

Architecture:
    beat_extractor.py  = structure and coverage
    enrichment.py      = inference and autofill  (this file)
    prompt_resolver.py = final assembly and validation

Every function returns (value, confidence, source_reason) for transparency.
Confidence: HIGH = strong match, MEDIUM = reasonable inference, LOW = inherited/fallback.
"""

import json
import re
from pathlib import Path

PROJECT_DIR = Path(__file__).parent

# ─── Confidence Constants ────────────────────────────────────────────────────

HIGH = "HIGH"
MEDIUM = "MEDIUM"
LOW = "LOW"


# ─── Data Loaders ────────────────────────────────────────────────────────────

def load_cast():
    data = json.loads((PROJECT_DIR / "cast.json").read_text())
    return {c["tag"]: c for c in data["cast"]}


def load_locations():
    data = json.loads((PROJECT_DIR / "locations.json").read_text())
    return {loc["tag"]: loc for loc in data["locations"]}


def load_enums():
    return json.loads((PROJECT_DIR / "state_enums.json").read_text())


# ─── 1. Location Matching ────────────────────────────────────────────────────

def _build_location_index(locations):
    """Build keyword→location scoring index.
    Tag keywords weighted 3x, name words 2x, description/props 1x.
    Filters out character names and common stop words to prevent false matches."""
    # Words that should never match locations
    STOP_WORDS = {
        "the", "and", "for", "but", "not", "with", "from", "into", "that",
        "this", "was", "his", "her", "are", "were", "has", "had", "been",
        "will", "can", "who", "how", "what", "when", "where", "they",
        "them", "their", "its", "all", "each", "both", "more", "some",
        "one", "two", "out", "off", "over", "under", "before", "after",
        "side", "open", "new", "old", "man", "men", "woman", "women",
    }
    # Character names — must not be treated as location keywords
    CHARACTER_WORDS = {
        "hastie", "macgregor", "gregor", "bolivar", "simon",
        "wife", "child", "children", "narrator", "hands",
        "settlers", "clerks", "bankers",
    }
    BLOCKED = STOP_WORDS | CHARACTER_WORDS

    index = {}  # keyword → [(tag, weight)]
    for tag, loc in locations.items():
        # Tag keywords (split on underscores, lowercased)
        for word in tag.lower().split("_"):
            if len(word) > 2 and word not in BLOCKED:
                index.setdefault(word, []).append((tag, 3))

        # Name words
        for word in re.findall(r'[a-z]+', loc["name"].lower()):
            if len(word) > 2 and word not in BLOCKED:
                index.setdefault(word, []).append((tag, 2))

        # Description words
        for word in re.findall(r'[a-z]+', loc["description"].lower()):
            if len(word) > 3 and word not in BLOCKED:
                index.setdefault(word, []).append((tag, 1))

        # Props
        for prop in loc.get("props", []):
            for word in re.findall(r'[a-z]+', prop.lower()):
                if len(word) > 3 and word not in BLOCKED:
                    index.setdefault(word, []).append((tag, 1))

    return index


def infer_location_tag(beat_text, locations, previous_location=None):
    """Score beat_text against all locations. Return best match.

    Args:
        beat_text: The paragraph/cluster text to match
        locations: Dict of tag→location data
        previous_location: Previous cluster's location for continuity

    Returns:
        (tag, confidence, source_reason)
    """
    index = _build_location_index(locations)
    text_lower = beat_text.lower()
    words = set(re.findall(r'[a-z]+', text_lower))

    # Score each location
    scores = {}  # tag → total weighted score
    hits = {}    # tag → list of matched keywords
    for word in words:
        if word in index:
            for tag, weight in index[word]:
                scores[tag] = scores.get(tag, 0) + weight
                hits.setdefault(tag, []).append(word)

    if not scores:
        if previous_location:
            return (previous_location, LOW, "inherited from previous cluster")
        return ("", LOW, "no location evidence")

    best_tag = max(scores, key=scores.get)
    best_score = scores[best_tag]
    best_hits = hits[best_tag]

    # Deduplicate hit list for reason string
    unique_hits = sorted(set(best_hits))

    # Confidence thresholds based on raw hit count (unique keywords matched)
    raw_unique = len(unique_hits)

    if raw_unique >= 3:
        confidence = HIGH
    elif raw_unique >= 2:
        confidence = MEDIUM
    else:
        # Only 1 unique keyword — not confident enough
        if previous_location:
            return (previous_location, LOW, f"weak match '{unique_hits[0]}' for {best_tag}; inherited {previous_location}")
        return (best_tag, LOW, f"single keyword: {unique_hits[0]}")

    reason = f"matched: {', '.join(unique_hits)}"
    return (best_tag, confidence, reason)


# ─── 2. Cast Matching ────────────────────────────────────────────────────────

# Group keywords that map to SETTLERS
GROUP_KEYWORDS = [
    "people", "settlers", "families", "passengers", "emigrants",
    "colonists", "crowd", "group", "everyone", "they", "them",
]

# Character keywords — built dynamically from cast.json
def _build_cast_lookup(cast):
    """Build keyword→tag lookup from cast tags and names.

    Priority: full tag > name > tag parts.
    Uses a list of (tag, priority) per keyword so exact matches win.
    """
    lookup = {}  # lowercase keyword → [(tag, priority)]  (lower priority = better)

    for tag, char in cast.items():
        # Full tag (highest priority)
        lookup.setdefault(tag.lower(), []).append((tag, 0))

        # Full name (high priority)
        full_name = char["name"].lower()
        lookup.setdefault(full_name, []).append((tag, 1))

        # Name parts (medium priority, but skip very short words)
        for word in char["name"].lower().split():
            if len(word) > 3:  # skip "mrs", "sim" etc.
                lookup.setdefault(word, []).append((tag, 2))

        # Tag parts (low priority — only if tag has multiple parts)
        parts = tag.lower().split("_")
        if len(parts) > 1:
            for part in parts:
                if len(part) > 3:  # skip "child", "wife" etc. — keep "hastie"
                    lookup.setdefault(part, []).append((tag, 3))

    # Add common aliases (multi-character keywords)
    MULTI_ALIASES = {
        "mrs": ["HASTIE_WIFE"],
        "wife": ["HASTIE_WIFE"],
        "children": ["HASTIE_CHILD_1", "HASTIE_CHILD_2"],
        "child": ["HASTIE_CHILD_1"],
        "family": ["HASTIE", "HASTIE_WIFE", "HASTIE_CHILD_1", "HASTIE_CHILD_2"],
    }
    for keyword, tags in MULTI_ALIASES.items():
        for tag in tags:
            lookup.setdefault(keyword, []).append((tag, 2))

    # Resolve: for single-match keywords keep best priority;
    # store as list to support multi-character keywords
    resolved = {}  # keyword → [tags]
    for keyword, entries in lookup.items():
        entries.sort(key=lambda x: x[1])
        best_priority = entries[0][1]
        # Keep all tags at the best priority level
        resolved[keyword] = list(set(tag for tag, pri in entries if pri == best_priority))

    return resolved


def infer_cast_pool(beat_text, cast):
    """Cluster-level: find all characters referenced in the text.

    Returns:
        (matched_tags_set, confidence, source_reason)
    """
    lookup = _build_cast_lookup(cast)
    text_lower = beat_text.lower()
    words = set(re.findall(r'[a-z]+', text_lower))

    matched = set()
    reasons = []

    # Check for specific character matches
    for word in words:
        if word in lookup:
            for tag in lookup[word]:
                if tag not in matched:
                    matched.add(tag)
                    reasons.append(f"{tag}←'{word}'")

    # Check for group keywords → SETTLERS
    for kw in GROUP_KEYWORDS:
        if kw in text_lower:
            if "SETTLERS" not in matched:
                matched.add("SETTLERS")
                reasons.append(f"SETTLERS←'{kw}'")
            break

    if not matched:
        return (set(), LOW, "no character evidence")

    confidence = HIGH if len(reasons) >= 2 else MEDIUM
    return (matched, confidence, "; ".join(reasons))


# Narrative centrality for Act I — HASTIE is the protagonist
CENTRALITY_ORDER = ["HASTIE", "MACGREGOR", "HASTIE_WIFE", "HASTIE_CHILD_1",
                     "HASTIE_CHILD_2", "SETTLERS", "BOLIVAR", "CLERKS", "NARRATOR_HANDS"]


def refine_cast_for_shot(cast_pool, shot_role, beat_text=""):
    """Shot-level: refine the cluster cast pool based on shot_role.

    Args:
        cast_pool: Set of tags from infer_cast_pool
        shot_role: The shot's role (establish_wide, character_medium, etc.)
        beat_text: For additional context

    Returns:
        (tags_str, primary_tag, secondary_tags, confidence, source_reason)
    """
    # Insert shots default to NARRATOR_HANDS
    insert_roles = {"object_insert", "detail_symbol", "progression_insert", "environment_detail"}
    if shot_role in insert_roles:
        if not cast_pool or cast_pool == {"SETTLERS"}:
            return ("NARRATOR_HANDS", "NARRATOR_HANDS", [], HIGH, f"{shot_role} → NARRATOR_HANDS")

    # Character-focused shots: prefer specific character over group
    character_roles = {"character_medium", "character_reaction", "descent_medium",
                       "body_collapse", "payoff_hold"}
    if shot_role in character_roles and cast_pool:
        # Pick most narratively central character
        for tag in CENTRALITY_ORDER:
            if tag in cast_pool and tag != "SETTLERS":
                primary = tag
                secondary = sorted(cast_pool - {primary})
                all_tags = [primary] + secondary
                return (
                    ",".join(all_tags),
                    primary,
                    secondary,
                    HIGH if len(cast_pool) >= 2 else MEDIUM,
                    f"{shot_role} → primary {primary}"
                )

    # Wide shots: keep full pool
    if cast_pool:
        sorted_tags = sorted(cast_pool, key=lambda t: CENTRALITY_ORDER.index(t) if t in CENTRALITY_ORDER else 99)
        primary = sorted_tags[0]
        secondary = sorted_tags[1:]
        return (
            ",".join(sorted_tags),
            primary,
            secondary,
            HIGH if len(cast_pool) >= 2 else MEDIUM,
            f"full pool: {','.join(sorted_tags)}"
        )

    # Empty pool
    return ("", "", [], LOW, "no cast matched")


# ─── 3. State Tracker ────────────────────────────────────────────────────────

# Location → character_state mapping
LOCATION_TO_STATE = {
    "SHIP_DECK": "ship",
    "HONDURAS_COAST_APPROACH": "ship",
    "LONGBOAT": "landing",
    "JUNGLE_RUINS": "ruins",
    "BEACH_CAMP": "beach_early",
    "HASTIE_STUDY": "ship",       # pre-journey
    "MACGREGOR_OFFICE": "london_fraud",
    "LONDON_GUILDHALL": "london_fraud",
    "LONDON_COUNTING_HOUSE": "london_fraud",
    "PRINTING_PRESS": "london_fraud",
    "SCOTTISH_HIGHLANDS": "military_glory",
    "VENEZUELAN_JUNGLE": "military_glory",
    "BATTLEFIELD_MARSH": "military_glory",
    "PARIS_SALON": "paris_fraud",
    "FRENCH_COURTROOM": "paris_fraud",
    "CARACAS_CATHEDRAL": "venezuela_final",
    "HURRICANE_COAST": "beach_early",
    "MUSEUM_DISPLAY": "n/a",
}

# Character state ordering (can only advance forward in this list)
STATE_ORDER = [
    "ship", "landing", "ruins", "beach_early", "beach_late", "affidavit",
    "military_glory", "london_fraud", "paris_fraud", "porto_bello_disgrace",
    "venezuela_final",
]

# Guidebook state progression keywords — conservative, require specific phrases
GUIDEBOOK_EVIDENCE = {
    "new": ["guidebook pristine", "new guidebook", "new book"],
    "held_open": ["guidebook open", "book open", "held open", "open book", "reading the guidebook", "pages visible"],
    "hanging_at_side": ["book at his side", "guidebook hanging", "book hanging", "hangs at his side"],
    "clutched_to_chest": ["clutch", "clutched", "pressed to chest", "held tight", "against his chest", "like a shield"],
    "damp_on_lap": ["damp on lap", "book on his lap", "guidebook on lap", "pages damp", "pages curling"],
    "discarded_in_mud": ["discarded", "guidebook in mud", "book in mud", "book face-down", "tossed the book"],
}

# Characters that carry the guidebook
GUIDEBOOK_CARRIERS = {"HASTIE", "NARRATOR_HANDS"}

# Camp state progression
CAMP_PROGRESSION = ["initial", "deteriorating", "grave_expansion", "abandoned"]

# Camp evidence keywords
CAMP_EVIDENCE = {
    "initial": ["camp", "shelter", "fire", "signal"],
    "deteriorating": ["deteriorat", "sagging", "worse", "failing"],
    "grave_expansion": ["grave", "cross", "crosses", "bury", "buried", "dead", "die"],
    "abandoned": ["abandon", "empty", "collapse", "left", "gone"],
}


class StateTracker:
    """Sequential state tracker. Conservative and sticky — advances only on
    strong evidence, never jumps backward."""

    def __init__(self, enums, cast, locations):
        self.enums = enums
        self.cast = cast
        self.locations = locations

        # Current sticky states
        self.character_state = "ship"
        self.guidebook_state = "new"
        self.camp_state = "n/a"

        # Cluster counter for beach_early→beach_late transition
        self.beach_cluster_count = 0

    def advance(self, beat_text, act, location_tag, cast_tags_str=""):
        """Advance states based on new evidence. Returns dict of states + confidence.

        Args:
            beat_text: Cluster text
            act: Current act (I, II, etc.)
            location_tag: Inferred location for this cluster
            cast_tags_str: Comma-separated cast tags

        Returns:
            {
                'character_state': (value, confidence, reason),
                'guidebook_state': (value, confidence, reason),
                'camp_state': (value, confidence, reason),
            }
        """
        text_lower = beat_text.lower()
        cast_set = set(t.strip() for t in cast_tags_str.split(",") if t.strip())

        # ── Character State ──
        char_result = self._advance_character_state(location_tag, text_lower)

        # ── Guidebook State ──
        gb_result = self._advance_guidebook_state(text_lower, cast_set)

        # ── Camp State ──
        camp_result = self._advance_camp_state(location_tag, text_lower)

        return {
            "character_state": char_result,
            "guidebook_state": gb_result,
            "camp_state": camp_result,
        }

    def _advance_character_state(self, location_tag, text_lower):
        """Character state driven primarily by location."""
        if location_tag and location_tag in LOCATION_TO_STATE:
            new_state = LOCATION_TO_STATE[location_tag]

            # Only advance — never go backward
            if new_state in STATE_ORDER and self.character_state in STATE_ORDER:
                new_idx = STATE_ORDER.index(new_state)
                cur_idx = STATE_ORDER.index(self.character_state)
                if new_idx > cur_idx:
                    old = self.character_state
                    self.character_state = new_state
                    return (new_state, HIGH, f"location {location_tag} → {new_state} (was {old})")
                elif new_idx == cur_idx:
                    return (self.character_state, HIGH, f"location confirms {self.character_state}")
                else:
                    # Would go backward — stay sticky
                    return (self.character_state, MEDIUM, f"location {location_tag} suggests {new_state} but staying at {self.character_state}")
            elif new_state != self.character_state:
                # Different track (e.g., military_glory vs ship) — allow if location is explicit
                old = self.character_state
                self.character_state = new_state
                return (new_state, MEDIUM, f"location {location_tag} → {new_state} (track switch from {old})")

        # No location evidence — stay sticky
        return (self.character_state, LOW, f"inherited (no new evidence)")

    def _advance_guidebook_state(self, text_lower, cast_set):
        """Guidebook state driven by keywords. n/a when no carrier in frame."""
        # If no guidebook carrier in cast, return n/a
        if cast_set and not cast_set.intersection(GUIDEBOOK_CARRIERS):
            return ("n/a", HIGH, "no guidebook carrier in frame")

        # Check for advancement evidence (scan in reverse order — highest state first)
        states_ordered = list(GUIDEBOOK_EVIDENCE.keys())
        current_idx = states_ordered.index(self.guidebook_state) if self.guidebook_state in states_ordered else -1

        for state in reversed(states_ordered):
            state_idx = states_ordered.index(state)
            if state_idx <= current_idx:
                continue  # Only advance
            keywords = GUIDEBOOK_EVIDENCE[state]
            for kw in keywords:
                if kw in text_lower:
                    old = self.guidebook_state
                    self.guidebook_state = state
                    return (state, HIGH, f"keyword '{kw}' → {state} (was {old})")

        # Stay sticky
        if self.guidebook_state != "n/a" and cast_set.intersection(GUIDEBOOK_CARRIERS):
            return (self.guidebook_state, LOW, f"inherited {self.guidebook_state}")
        return (self.guidebook_state, LOW, "no guidebook evidence")

    def _advance_camp_state(self, location_tag, text_lower):
        """Camp state: n/a until BEACH_CAMP, then timeline-driven."""
        if location_tag != "BEACH_CAMP" and self.camp_state == "n/a":
            return ("n/a", HIGH, "not at BEACH_CAMP")

        if location_tag == "BEACH_CAMP":
            self.beach_cluster_count += 1

            # If first time at beach camp
            if self.camp_state == "n/a":
                self.camp_state = "initial"
                return ("initial", HIGH, "first arrival at BEACH_CAMP")

            # Check for keyword-driven advancement
            current_idx = CAMP_PROGRESSION.index(self.camp_state) if self.camp_state in CAMP_PROGRESSION else 0
            for state in CAMP_PROGRESSION[current_idx + 1:]:
                keywords = CAMP_EVIDENCE[state]
                for kw in keywords:
                    if kw in text_lower:
                        old = self.camp_state
                        self.camp_state = state
                        return (state, HIGH, f"keyword '{kw}' → {state} (was {old})")

            # Time-based fallback: after 3+ clusters at beach, advance to deteriorating
            if self.camp_state == "initial" and self.beach_cluster_count >= 3:
                self.camp_state = "deteriorating"
                return ("deteriorating", MEDIUM, f"time-based: {self.beach_cluster_count} clusters at BEACH_CAMP")

            return (self.camp_state, LOW, f"inherited {self.camp_state}")

        # Not at BEACH_CAMP but camp_state already set — stay sticky
        return (self.camp_state, LOW, f"not at BEACH_CAMP, inherited {self.camp_state}")


# ─── Shot-Level State Filtering ──────────────────────────────────────────────

# Characters that have distress_progression (and thus need character_state)
STATEFUL_CHARACTERS = {"HASTIE", "HASTIE_WIFE", "HASTIE_CHILD_1", "HASTIE_CHILD_2",
                        "MACGREGOR", "SETTLERS"}


def filter_state_for_shot(character_state, guidebook_state, camp_state, cast_tags_str):
    """Apply shot-level filtering to states from the cluster tracker.

    Rules:
    - character_state → "n/a" if no stateful character in shot cast
    - guidebook_state → "n/a" if no guidebook carrier in shot cast
    - camp_state stays as-is (it's location-driven, not cast-driven)
    """
    cast_set = set(t.strip() for t in (cast_tags_str or "").split(",") if t.strip())

    # Character state: only meaningful when a named character is in frame
    if not cast_set.intersection(STATEFUL_CHARACTERS):
        character_state = "n/a"

    # Guidebook state: only meaningful when a carrier is in frame
    if not cast_set.intersection(GUIDEBOOK_CARRIERS):
        guidebook_state = "n/a"

    return character_state, guidebook_state, camp_state


# ─── 4. Content Prompt Assembly ──────────────────────────────────────────────

def assemble_content_prompt(shot_type, shot_label, lens_type, focal_length_mm,
                             location_tag, locations_db, cast_tags_str, cast_db,
                             character_state, shot_role, beat_text):
    """Assemble content_prompt from structured blocks. Predictable, modular, tight.

    Block priority (trim from bottom if over 80 words):
        1. Framing     (~10 words)
        2. Core scene  (~15-20 words)
        3. Subject     (~15-20 words)
        4. Props       (~5-10 words)
        5. Lighting    (~5-10 words)

    Returns:
        (prompt, confidence, source_reason)
    """
    blocks = []
    reasons = []
    confidence_inputs = []

    # ── Block 1: Framing ──
    framing = _build_framing_block(shot_type, lens_type, focal_length_mm)
    blocks.append(framing)
    reasons.append("framing")

    # ── Block 2: Core Scene ──
    scene_block, scene_conf = _build_scene_block(location_tag, locations_db, beat_text)
    if scene_block:
        blocks.append(scene_block)
        confidence_inputs.append(scene_conf)
        reasons.append(f"scene({scene_conf})")

    # ── Block 3: Primary Subject ──
    subject_block, subj_conf = _build_subject_block(
        cast_tags_str, cast_db, character_state, shot_role
    )
    if subject_block:
        blocks.append(subject_block)
        confidence_inputs.append(subj_conf)
        reasons.append(f"subject({subj_conf})")

    # ── Block 4: Props ──
    props_block = _build_props_block(location_tag, locations_db, cast_tags_str, cast_db, shot_role)
    if props_block:
        blocks.append(props_block)
        reasons.append("props")

    # ── Block 5: Lighting ──
    lighting_block = _build_lighting_block(location_tag, locations_db)
    if lighting_block:
        blocks.append(lighting_block)
        reasons.append("lighting")

    # Assemble and trim
    prompt = " ".join(blocks)
    word_count = len(prompt.split())

    # Trim from bottom if over 110 words
    while word_count > 110 and len(blocks) > 2:
        blocks.pop()  # Remove last block (lighting first, then props, etc.)
        prompt = " ".join(blocks)
        word_count = len(prompt.split())

    # Overall confidence
    if not confidence_inputs:
        overall = LOW
    elif all(c == HIGH for c in confidence_inputs):
        overall = HIGH
    elif any(c == LOW for c in confidence_inputs):
        overall = LOW
    else:
        overall = MEDIUM

    return (prompt, overall, f"blocks: {', '.join(reasons)} | {word_count} words")


def _build_framing_block(shot_type, lens_type, focal_length_mm):
    """Block 1: Camera framing."""
    parts = []
    if shot_type == "Insert":
        parts.append("Extreme close-up")
    elif shot_type == "Close":
        parts.append("Close shot")
    elif shot_type == "Medium":
        parts.append("Medium shot")
    elif shot_type == "Wide":
        parts.append("Cinematic wide shot")
    else:
        parts.append(f"{shot_type} shot")

    if focal_length_mm:
        parts.append(f"{focal_length_mm}mm")
    if lens_type:
        parts.append(f"{lens_type} lens.")
    else:
        parts[-1] += "."

    return ", ".join(parts) if len(parts) > 1 else parts[0]


def _build_scene_block(location_tag, locations_db, beat_text):
    """Block 2: Location/scene description. 1-2 key sentences."""
    if not location_tag or location_tag not in locations_db:
        # Fallback: extract scene from beat text
        if beat_text:
            return (beat_text[:80].rstrip(".") + ".", LOW)
        return ("", LOW)

    loc = locations_db[location_tag]
    desc = loc["description"]

    # Take first 1-2 sentences (up to ~25 words)
    sentences = re.split(r'(?<=[.!?])\s+', desc)
    scene = sentences[0]
    if len(sentences) > 1 and len((scene + " " + sentences[1]).split()) <= 30:
        scene += " " + sentences[1]

    return (scene, HIGH)


def _build_subject_block(cast_tags_str, cast_db, character_state, shot_role):
    """Block 3: Primary subject description with mannequin phrasing."""
    if not cast_tags_str:
        return ("", LOW)

    tags = [t.strip() for t in cast_tags_str.split(",") if t.strip()]
    if not tags:
        return ("", LOW)

    primary_tag = tags[0]

    # NARRATOR_HANDS — special case
    if primary_tag == "NARRATOR_HANDS":
        return ("White mannequin hands only — wrist and coat cuff visible.", HIGH)

    if primary_tag not in cast_db:
        return ("", LOW)

    char = cast_db[primary_tag]

    # Get appearance based on character state
    if (character_state and character_state != "n/a"
            and char.get("distress_progression")
            and character_state in char["distress_progression"]):
        appearance = char["distress_progression"][character_state]
    else:
        appearance = char["wardrobe"]

    # Lowercase appearance if it starts with a capital (distress descriptions)
    if appearance and appearance[0].isupper():
        appearance = appearance[0].lower() + appearance[1:]

    # Build description
    if primary_tag == "SETTLERS":
        desc = f"A group of white faceless mannequins in {appearance}."
    else:
        desc = f"A white faceless mannequin in {appearance}."

    # Add secondary cast briefly (wardrobe-based, not raw descriptions)
    if len(tags) > 1:
        secondary_parts = []
        for t in tags[1:]:
            if t in cast_db and t != "NARRATOR_HANDS":
                c = cast_db[t]
                if t == "SETTLERS":
                    secondary_parts.append("other settlers nearby")
                else:
                    # Use silhouette anchor for brief identification
                    anchor = c.get("silhouette_anchor", c.get("wardrobe", ""))
                    brief = anchor.split("—")[0].strip() if "—" in anchor else anchor.split(",")[0].strip()
                    secondary_parts.append(brief.lower())
        if secondary_parts:
            desc += " Beside: " + ", ".join(secondary_parts) + "."

    return (desc, HIGH if character_state and character_state != "n/a" else MEDIUM)


def _build_props_block(location_tag, locations_db, cast_tags_str, cast_db, shot_role):
    """Block 4: Relevant props from location + cast."""
    props = []

    # Location props (pick 1-2 most relevant)
    if location_tag and location_tag in locations_db:
        loc_props = locations_db[location_tag].get("props", [])
        if loc_props:
            props.extend(loc_props[:2])

    # Character props (for insert shots especially)
    insert_roles = {"object_insert", "detail_symbol", "progression_insert"}
    if shot_role in insert_roles and cast_tags_str:
        for tag in cast_tags_str.split(","):
            tag = tag.strip()
            if tag in cast_db:
                char_props = cast_db[tag].get("props", [])
                if char_props:
                    props.extend(char_props[:1])  # Just the primary prop

    if not props:
        return ""

    # Format as a brief phrase, capitalize first letter
    phrase = ", ".join(props[:3])
    return phrase[0].upper() + phrase[1:] + "."


def _build_lighting_block(location_tag, locations_db):
    """Block 5: Lighting from location time_of_day."""
    if not location_tag or location_tag not in locations_db:
        return ""
    loc = locations_db[location_tag]
    tod = loc.get("time_of_day", "")
    if not tod:
        return ""
    return tod + "."


# ─── 5. Video Prompt Assembly ────────────────────────────────────────────────

# Fixed motion templates — predictable, not freestyle
MOTION_TEMPLATES = {
    "lockoff": "Locked-off hold with only ambient environmental motion.",
    "slow dolly forward": "Slow dolly forward through the scene.",
    "slow dolly back": "Slow dolly pulling back from the subject.",
    "slow dolly right": "Slow dolly tracking right across the scene.",
    "slow dolly left": "Slow dolly tracking left across the scene.",
    "slow dolly follow": "Slow dolly tracking alongside the subject.",
    "slow dolly around": "Slow dolly orbiting around the subject.",
    "slow pan right": "Slow cinematic pan right across the scene.",
    "slow pan left": "Slow cinematic pan left across the scene.",
    "slow push-in": "Slow push-in toward the subject.",
    "very slow push-in": "Very slow, deliberate push-in toward the subject.",
    "slow zoom out": "Slow zoom pulling back to reveal the wider scene.",
    "slow tilt up": "Slow tilt up revealing the scene from bottom to top.",
    "slow tilt down": "Slow tilt down from above toward the subject.",
    "slow tracking": "Slow lateral tracking shot across the scene.",
    "crane up": "Crane rising up to reveal the scene from above.",
    "crane down": "Crane descending into the scene from above.",
    "slow crane up": "Slow crane rising to reveal the wider environment.",
    "handheld subtle": "Handheld with subtle organic movement — slightly alive.",
    "handheld shake": "Handheld with visible shake — urgent, unstable.",
    "slow rack focus": "Slow rack focus shifting between foreground and background.",
    "lockoff with subtle sway": "Locked-off with subtle organic sway — ship deck movement.",
}

# Stability mapping from motion_intensity
STABILITY_MAP = {
    "still": "perfectly stable",
    "low": "stable",
    "medium": "smooth",
    "high": "dynamic",
}

# Ambient motion keywords from location atmosphere
AMBIENT_PATTERNS = {
    "wind": "Wind in the environment.",
    "wave": "Gentle water movement.",
    "smoke": "Smoke drifting in the air.",
    "fire": "Firelight flickering.",
    "rain": "Rain falling.",
    "creak": "Creaking ambient sounds.",
    "insect": "Insects in the air.",
    "bird": "Distant bird movement.",
    "still": "",
    "silent": "",
}


def assemble_video_prompt(camera_move, duration_s, motion_intensity,
                           location_tag, locations_db):
    """Assemble video_prompt from fixed templates.

    Returns:
        (prompt, confidence, source_reason)
    """
    parts = []
    reasons = []

    # Motion template
    template = MOTION_TEMPLATES.get(camera_move, "")
    if template:
        parts.append(template)
        reasons.append(f"motion: {camera_move}")
    else:
        parts.append(f"{camera_move.capitalize()} camera movement.")
        reasons.append(f"motion: fallback for '{camera_move}'")

    # Ambient motion from location atmosphere
    if location_tag and location_tag in locations_db:
        atmo = locations_db[location_tag].get("atmosphere", "").lower()
        for keyword, ambient in AMBIENT_PATTERNS.items():
            if keyword in atmo and ambient:
                parts.append(ambient)
                reasons.append(f"ambient: {keyword}")
                break  # Only one ambient line

    # Duration + stability
    stability = STABILITY_MAP.get(motion_intensity, "stable")
    parts.append(f"{duration_s}s, {stability} cinematic motion.")
    reasons.append(f"stability: {stability}")

    prompt = " ".join(parts)
    confidence = HIGH if template else MEDIUM

    return (prompt, confidence, " | ".join(reasons))


# ─── 6. Lighting Mood ────────────────────────────────────────────────────────

# Cluster mood modifiers
MOOD_MODIFIERS = {
    "collapse": "harsh",
    "threat": "cold",
    "reveal": "dimming",
    "decision": "shifting",
    "establishment": "",
    "process": "clinical",
}


def infer_lighting_mood(location_tag, cluster_type, locations_db):
    """Produce a short normalized lighting phrase.

    Returns:
        (mood_phrase, confidence, source_reason)
    """
    if not location_tag or location_tag not in locations_db:
        return ("natural light", LOW, "no location data")

    loc = locations_db[location_tag]
    tod = loc.get("time_of_day", "")

    if not tod:
        return ("natural light", LOW, "no time_of_day in location")

    # Collapse time_of_day to 3-5 words
    # Remove filler words
    short = tod.lower()
    for filler in ["with", "from", "the", "and", "a", "an"]:
        short = short.replace(f" {filler} ", " ")
    # Take first meaningful phrase (before comma or dash)
    short = re.split(r'[,\-—]', short)[0].strip()
    # Cap at 5 words
    words = short.split()
    if len(words) > 5:
        short = " ".join(words[:5])

    # Add cluster mood modifier
    modifier = MOOD_MODIFIERS.get(cluster_type, "")
    if modifier and modifier not in short:
        short = f"{modifier} {short}"

    return (short, HIGH, f"location.time_of_day + {cluster_type} modifier")


# ─── 7. Cluster Purpose ──────────────────────────────────────────────────────

PURPOSE_TEMPLATES = {
    "establishment": "Establish {what} — {context}",
    "reveal": "Expose the gap between {what} and {context}",
    "decision": "Commit to {what} — {context}",
    "collapse": "{what} — {context}",
    "process": "Show the machinery of {what}",
    "threat": "Danger from {what}",
}


def _extract_key_nouns(text, max_words=6):
    """Extract the most meaningful phrase from beat text."""
    # Take first clause
    clause = re.split(r'[.!?,;—]', text)[0].strip()
    words = clause.split()
    if len(words) > max_words:
        return " ".join(words[:max_words])
    return clause


def infer_cluster_purpose(cluster_type, beat_type, beat_text):
    """Generate a cluster purpose description from template.

    Returns:
        (purpose, confidence, source_reason)
    """
    template = PURPOSE_TEMPLATES.get(cluster_type, "Describe {what}")
    what = _extract_key_nouns(beat_text)

    # Build context from the rest of the beat text
    sentences = re.split(r'(?<=[.!?])\s+', beat_text)
    context = sentences[1][:40] if len(sentences) > 1 else "point of no return"

    purpose = template.format(what=what, context=context)
    return (purpose, MEDIUM, f"template({cluster_type}) + beat_text nouns")


# ─── 8. Visual Payoff ────────────────────────────────────────────────────────

PAYOFF_TEMPLATES = {
    "establish_wide": "{subject} dominates the frame",
    "character_medium": "Character in context — {state}",
    "character_reaction": "Response to {event}",
    "object_insert": "The {object} as evidence",
    "detail_symbol": "The {object} tells the story",
    "contrast_reveal": "Gap between expected and actual",
    "payoff_hold": "The emotional truth lands",
    "action_wide": "{subject} in motion",
    "reality_wide": "The reality — unfiltered",
    "descent_medium": "Moving toward {what}",
    "body_collapse": "Physical cost made visible",
    "static_hold": "Silence holds the weight",
    "environment_detail": "The environment speaks",
    "progression_insert": "Change made visible",
    "isolation_wide": "Alone in the frame",
    "spatial_reset": "The space reoriented",
    "vision_reveal": "The promise shown — then broken",
}


def infer_visual_payoff(shot_role, cluster_type, beat_text):
    """Generate visual payoff description from template.

    Returns:
        (payoff, confidence, source_reason)
    """
    template = PAYOFF_TEMPLATES.get(shot_role, "Visual truth of {what}")
    subject = _extract_key_nouns(beat_text, max_words=4)

    # Extract key elements for template filling
    payoff = template.format(
        subject=subject,
        state=subject,
        event=subject,
        object=subject,
        what=subject,
    )

    return (payoff, MEDIUM, f"template({shot_role})")


# ─── 9. Continuity Notes ─────────────────────────────────────────────────────

def infer_continuity(prev_shot, current_shot, next_shot):
    """Descriptive continuity notes between adjacent shots.

    Does NOT auto-mutate fields — informational only.

    Returns:
        (continuity_in, continuity_out)
    """
    cont_in = ""
    cont_out = ""

    if prev_shot:
        parts = []
        # Same location?
        if prev_shot.get("location_tag") == current_shot.get("location_tag"):
            parts.append(f"Same location ({current_shot.get('location_tag', '')})")
        else:
            parts.append(f"From {prev_shot.get('location_tag', '?')}")

        # Shared cast?
        prev_cast = set(t.strip() for t in (prev_shot.get("cast_tags") or "").split(",") if t.strip())
        curr_cast = set(t.strip() for t in (current_shot.get("cast_tags") or "").split(",") if t.strip())
        shared = prev_cast & curr_cast
        if shared:
            parts.append(f"shared cast: {','.join(sorted(shared))}")

        # Guidebook continuity
        if prev_shot.get("guidebook_state", "n/a") != "n/a":
            parts.append(f"guidebook: {prev_shot['guidebook_state']}")

        cont_in = "; ".join(parts)

    if next_shot:
        parts = []
        if next_shot.get("location_tag") == current_shot.get("location_tag"):
            parts.append(f"Same location continues")
        else:
            parts.append(f"Transitions to {next_shot.get('location_tag', '?')}")

        next_cast = set(t.strip() for t in (next_shot.get("cast_tags") or "").split(",") if t.strip())
        curr_cast = set(t.strip() for t in (current_shot.get("cast_tags") or "").split(",") if t.strip())
        shared = next_cast & curr_cast
        if shared:
            parts.append(f"carries: {','.join(sorted(shared))}")

        cont_out = "; ".join(parts)

    return (cont_in, cont_out)


# ─── 10. Confidence Reporting ────────────────────────────────────────────────

def compute_row_confidence(location_conf, cast_conf, state_conf, prompt_conf):
    """Compute overall row confidence and needs_review flag.

    Returns:
        (overall_confidence, needs_review)
    """
    confs = [location_conf, cast_conf, state_conf, prompt_conf]

    if all(c == HIGH for c in confs):
        return (HIGH, False)
    if any(c == LOW for c in confs):
        return (LOW, True)
    return (MEDIUM, True)


def build_enrichment_report(rows_data):
    """Build enrichment_report.json data structure.

    Args:
        rows_data: List of dicts with enrichment results per row

    Returns:
        Report dict ready for JSON serialization
    """
    summary = {"total": len(rows_data), "high": 0, "medium": 0, "low": 0, "needs_review": 0}

    for row in rows_data:
        conf = row.get("overall_confidence", LOW)
        if conf == HIGH:
            summary["high"] += 1
        elif conf == MEDIUM:
            summary["medium"] += 1
        else:
            summary["low"] += 1
        if row.get("needs_review", True):
            summary["needs_review"] += 1

    return {
        "rows": rows_data,
        "summary": summary,
    }
