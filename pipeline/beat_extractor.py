"""
Beat Extractor — True Crime Video Factory

Cluster-first scene extraction: converts a narration script (script.txt)
into a manifest of directed shots organized by scene clusters.

Instead of: sentence → random shot
It does:    paragraph / dramatic unit → cluster → 3-5 structured shots

Each cluster answers: where are we, who is here, what object matters,
what changes, what emotional truth lands.

Inputs:
    script.txt       — The narration script (plain text, with act markers)
    cast.json        — Character reference (tags and descriptions)
    locations.json   — Location reference (tags and descriptions)
    state_enums.json — Controlled vocabularies

Output:
    manifest.csv     — Skeleton manifest with cluster structure, ready for review

Usage:
    python beat_extractor.py                          # full script with enrichment
    python beat_extractor.py --act I                  # single act
    python beat_extractor.py --dry-run                # preview clusters + enrichment confidence
    python beat_extractor.py --no-enrich              # skeleton mode (no auto-fill)
    python beat_extractor.py --output beats_draft.csv # custom output path

Cluster Types:
    establishment  — entering a new place or time
    decision       — character processing, choosing, committing
    threat         — danger, tension, social pressure
    process        — research, money, paperwork, fraud construction
    collapse       — emotional or practical consequences hit
    reveal         — new information, truth exposed, fantasy destroyed
"""

import csv
import json
import re
import sys
from pathlib import Path

PROJECT_DIR = Path(__file__).parent
SCRIPT_PATH = PROJECT_DIR / "script.txt"
CAST_PATH = PROJECT_DIR / "cast.json"
LOCATIONS_PATH = PROJECT_DIR / "locations.json"
ENUMS_PATH = PROJECT_DIR / "state_enums.json"

# ─── Manifest Column Schema ──────────────────────────────────────────────────

FIELDNAMES = [
    'id', 'timestamp', 'act', 'beat_text', 'beat_type', 'location_tag', 'cast_tags',
    'shot_type', 'shot_label', 'lens_type', 'focal_length_mm', 'camera_move', 'lighting_mood', 'duration_s',
    'character_state', 'guidebook_state', 'camp_state', 'motion_intensity', 'needs_reference_lock',
    'scene_cluster_id', 'cluster_type', 'cluster_purpose',
    'camera_relationship', 'shot_role', 'visual_payoff', 'coverage_order', 'reuse_allowed',
    'continuity_in', 'continuity_out', 'coverage_tier', 'cut_value',
    'content_prompt', 'video_prompt',
    'image_file', 'video_file', 'video_source_image',
    'aspect_ratio', 'image_model', 'video_model', 'video_mode', 'priority',
    'retry_count', 'image_job_id', 'video_job_id', 'image_error', 'video_error',
    'resolved_image_prompt', 'resolved_video_prompt',
    'image_subject_state', 'video_motion_plan',
    'image_status', 'video_status'
]


# ─── Script Parsing ──────────────────────────────────────────────────────────

def parse_script(script_path):
    """Parse script.txt into paragraph blocks with act markers."""
    text = script_path.read_text(encoding='utf-8')
    paragraphs = []
    current_act = 'I'

    blocks = re.split(r'\n\s*\n', text)

    for block in blocks:
        block = block.strip()
        if not block:
            continue

        act_match = re.match(
            r'^[\-\s]*(?:ACT|Act)\s+([IVX]+|\d+)[\s\-]*$',
            block, re.IGNORECASE
        )
        if act_match:
            act_raw = act_match.group(1).upper()
            arabic_to_roman = {'1': 'I', '2': 'II', '3': 'III', '4': 'IV', '5': 'V'}
            current_act = arabic_to_roman.get(act_raw, act_raw)
            continue

        timestamp = ''
        ts_match = re.match(r'[\[\(]?(\d{1,2}:\d{2})[\]\)]?\s*[-–—]?\s*', block)
        if ts_match:
            timestamp = ts_match.group(1)
            block = block[ts_match.end():]

        paragraphs.append({
            'act': current_act,
            'text': block,
            'timestamp': timestamp,
        })

    return paragraphs


# ─── Cluster Detection ────────────────────────────────────────────────────────

# Keywords for cluster type classification
CLUSTER_KEYWORDS = {
    'establishment': [
        'arrive', 'enter', 'stand', 'appear', 'introduce', 'present',
        'office', 'room', 'hall', 'ship', 'deck', 'coast',
    ],
    'reveal': [
        'discover', 'realize', 'find', 'reveal', 'truth', 'actually',
        'wasn\'t', 'didn\'t', 'never', 'empty', 'nothing', 'no city',
        'contrast', 'but', 'instead',
    ],
    'decision': [
        'choose', 'decide', 'commit', 'nod', 'agree', 'accept',
        'anchor', 'drop', 'launch', 'board', 'row', 'depart',
        'close the book', 'sign',
    ],
    'collapse': [
        'die', 'dead', 'death', 'storm', 'hurricane', 'destroy',
        'strand', 'lose', 'lost', 'collapse', 'fail', 'grave',
        'fewer', 'survive', 'bury',
    ],
    'process': [
        'print', 'stamp', 'sign', 'write', 'ledger', 'bank',
        'currency', 'bond', 'certificate', 'document', 'newspaper',
        'raise', 'sell', 'fund',
    ],
    'threat': [
        'chase', 'pursue', 'confront', 'attack', 'danger',
        'arrest', 'trial', 'court', 'sentence',
    ],
}


def classify_cluster_type(text):
    """Classify a text block into a cluster type."""
    text_lower = text.lower()
    scores = {}
    for ctype, keywords in CLUSTER_KEYWORDS.items():
        scores[ctype] = sum(1 for kw in keywords if kw in text_lower)
    best = max(scores, key=scores.get)
    return best if scores[best] > 0 else 'establishment'


# Beat type classification (kept for per-shot metadata)
BEAT_KEYWORDS = {
    'PROOF': ['document', 'certificate', 'bond', 'banknote', 'book', 'map',
              'letter', 'ledger', 'newspaper', 'stamp', 'seal', 'evidence',
              'guidebook', 'flag', 'coat of arms', 'affidavit'],
    'CONSEQUENCE': ['die', 'died', 'dead', 'death', 'collapse', 'destroy',
                    'lost', 'fail', 'strand', 'abandon', 'bury', 'fewer'],
    'REVEAL': ['discover', 'realize', 'reveal', 'truth', 'wasn\'t',
               'never', 'empty', 'nothing', 'turns out', 'in reality'],
    'ESCALATION': ['arrive', 'approach', 'sail', 'march', 'build',
                   'grow', 'worse', 'storm', 'raise', 'sell', 'print'],
    'REFLECTION': ['pause', 'silence', 'quiet', 'still', 'empty',
                   'alone', 'remember', 'this story', 'that nod'],
}


def classify_beat_type(text):
    """Classify text into a beat type."""
    text_lower = text.lower()
    scores = {}
    for btype, keywords in BEAT_KEYWORDS.items():
        scores[btype] = sum(1 for kw in keywords if kw in text_lower)
    best = max(scores, key=scores.get)
    return best if scores[best] > 0 else 'SETUP'


def detect_clusters(paragraphs):
    """Group paragraphs into scene clusters.
    A new cluster starts when:
      - A new paragraph begins (each paragraph = 1 cluster by default)
      - Explicit location change is detected
      - Significant time gap in timestamps
    """
    clusters = []
    cluster_num = 1

    for para in paragraphs:
        text = para['text']
        cluster_type = classify_cluster_type(text)

        # Split very long paragraphs (>80 words) into multiple clusters
        sentences = re.split(r'(?<=[.!?])\s+', text)
        chunks = []
        current_chunk = []
        current_words = 0

        for sentence in sentences:
            word_count = len(sentence.split())
            if current_words + word_count > 80 and current_chunk:
                chunks.append(' '.join(current_chunk))
                current_chunk = [sentence]
                current_words = word_count
            else:
                current_chunk.append(sentence)
                current_words += word_count

        if current_chunk:
            chunks.append(' '.join(current_chunk))

        for chunk in chunks:
            # Re-classify if we split
            chunk_type = classify_cluster_type(chunk) if len(chunks) > 1 else cluster_type
            beat_type = classify_beat_type(chunk)

            cluster_id = f'C{cluster_num:02d}'
            clusters.append({
                'cluster_id': cluster_id,
                'cluster_type': chunk_type,
                'cluster_purpose': f'[TODO: Describe dramatic purpose of {cluster_id}]',
                'act': para['act'],
                'timestamp': para['timestamp'],
                'text': chunk,
                'beat_type': beat_type,
            })
            cluster_num += 1

    return clusters


# ─── Cluster Merge Layer ─────────────────────────────────────────────────────

# Compatible type pairs (symmetric — either direction)
# Liberal: most types within the same dramatic arc can share a cluster.
# The other 3 conditions (location, cast, transition) provide enough discrimination.
COMPATIBLE_TYPE_PAIRS = {
    frozenset({'establishment', 'reveal'}),
    frozenset({'establishment', 'decision'}),
    frozenset({'establishment', 'collapse'}),
    frozenset({'establishment', 'threat'}),
    frozenset({'establishment', 'process'}),
    frozenset({'decision', 'threat'}),
    frozenset({'decision', 'collapse'}),
    frozenset({'decision', 'reveal'}),
    frozenset({'process', 'reveal'}),
    frozenset({'process', 'decision'}),
    frozenset({'process', 'collapse'}),
    frozenset({'collapse', 'reveal'}),
    frozenset({'collapse', 'threat'}),
    frozenset({'reveal', 'threat'}),
}

# Drama weight for tiebreaking dominant type (higher = more dramatic)
TYPE_DRAMA_WEIGHT = {
    'establishment': 1,
    'process': 2,
    'decision': 3,
    'threat': 4,
    'reveal': 5,
    'collapse': 6,
}

MAX_BEATS_PER_CLUSTER = 6

# Location names that force a new cluster when they open a beat
_TRANSITION_LOCATIONS = [
    'london', 'paris', 'edinburgh', 'venezuela', 'honduras',
    'caracas', 'scotland', 'florida', 'porto bello', 'rio de la hacha',
    'bay of honduras',
]


def _has_hard_transition(beat_text):
    """Check if beat text opens with a hard transition phrase.
    Hard transitions force a new cluster boundary."""
    text = beat_text.strip().lower()
    first_sentence = re.split(r'[.!?]', text)[0]

    # Year in first sentence (e.g., "1822", "Early 1812")
    if re.search(r'\b1[0-9]{3}\b', first_sentence):
        return True

    # Location name at start of text
    for loc in _TRANSITION_LOCATIONS:
        if text.startswith(loc) or text.startswith(f'in {loc}') or text.startswith(f'on {loc}'):
            return True

    # Strong temporal markers in first sentence
    for marker in ['years later', 'months later', 'christmas eve', 'meanwhile']:
        if marker in first_sentence:
            return True

    return False


def _types_compatible(type_a, type_b):
    """Check if two cluster types can merge."""
    if type_a == type_b:
        return True
    return frozenset({type_a, type_b}) in COMPATIBLE_TYPE_PAIRS


def _pick_dominant_type(beats):
    """Pick the dominant cluster type from merged beats.
    Most common wins; ties broken by drama weight."""
    type_counts = {}
    for b in beats:
        t = b['cluster_type']
        type_counts[t] = type_counts.get(t, 0) + 1

    max_count = max(type_counts.values())
    candidates = [t for t, c in type_counts.items() if c == max_count]

    if len(candidates) == 1:
        return candidates[0]
    return max(candidates, key=lambda t: TYPE_DRAMA_WEIGHT.get(t, 0))


def merge_clusters(micro_beats):
    """Merge adjacent micro-beats into editorial scene clusters.

    Uses 3-of-4 heuristic:
      1. Same location guess
      2. Overlapping cast pool
      3. Compatible cluster type
      4. No hard transition phrase

    Merge if score >= 3. Never merge across acts. Soft cap at 6 beats.

    Args:
        micro_beats: List of beat dicts from detect_clusters()

    Returns:
        List of merged cluster dicts
    """
    if not micro_beats:
        return []

    # Load enrichment for location/cast guessing (merge decisions only)
    from enrichment import load_locations, load_cast, infer_location_tag, infer_cast_pool
    locations_db = load_locations()
    cast_db = load_cast()

    # ── Annotate each micro-beat with location + cast guesses ──
    prev_loc = None
    for beat in micro_beats:
        loc, _, _ = infer_location_tag(beat['text'], locations_db, prev_loc)
        beat['_loc'] = loc
        prev_loc = loc if loc else prev_loc

        pool, _, _ = infer_cast_pool(beat['text'], cast_db)
        beat['_cast'] = pool if pool else set()

    # ── Sequential merge pass ──
    groups = [[micro_beats[0]]]
    group_casts = [micro_beats[0]['_cast'].copy()]

    for i in range(1, len(micro_beats)):
        current = micro_beats[i]
        prev_group = groups[-1]
        prev_beat = prev_group[-1]

        # Never merge across act boundaries
        if current['act'] != prev_beat['act']:
            groups.append([current])
            group_casts.append(current['_cast'].copy())
            continue

        # Soft cap on group size
        if len(prev_group) >= MAX_BEATS_PER_CLUSTER:
            groups.append([current])
            group_casts.append(current['_cast'].copy())
            continue

        # ── Score the 4 merge conditions ──
        score = 0

        # 1. Same location guess (vs last beat — prevents location drift)
        if current['_loc'] and prev_beat['_loc'] and current['_loc'] == prev_beat['_loc']:
            score += 1

        # 2. Overlapping cast pool (vs cumulative group pool)
        if current['_cast'] and group_casts[-1] and current['_cast'] & group_casts[-1]:
            score += 1

        # 3. Compatible cluster type (vs last beat)
        if _types_compatible(current['cluster_type'], prev_beat['cluster_type']):
            score += 1

        # 4. No hard transition phrase at start of current beat
        if not _has_hard_transition(current['text']):
            score += 1

        if score >= 3:
            prev_group.append(current)
            group_casts[-1] |= current['_cast']
        else:
            groups.append([current])
            group_casts.append(current['_cast'].copy())

    # ── Build merged clusters from groups ──
    merged = []
    for num, group in enumerate(groups, 1):
        combined_text = ' '.join(b['text'] for b in group)
        cluster_type = _pick_dominant_type(group)
        cluster_id = f'C{num:02d}'

        merged.append({
            'cluster_id': cluster_id,
            'cluster_type': cluster_type,
            'cluster_purpose': f'[TODO: Describe dramatic purpose of {cluster_id}]',
            'act': group[0]['act'],
            'timestamp': group[0]['timestamp'],
            'text': combined_text,
            'beat_type': group[0]['beat_type'],
            '_micro_beat_count': len(group),
        })

    return merged


# ─── Shot Expansion ──────────────────────────────────────────────────────────

# Coverage templates by cluster type — HIGH-RETENTION STRUCTURE
# Each cluster gets ~10-12 shots for retention-friendly editing (2-3s cuts)
# Structure: Hero (2-3) + Support (3-4) + Objects (2-3) + Motion/Bridge (2-3)
#
# COVERAGE TIERS (coverage_tier field):
#   tier_1_hero     = Must-have. Episode fails without these. (~2-3 shots)
#   tier_2_support  = Should-have. Significantly improves edit. (~3-4 shots)
#   tier_3_detail   = Nice-to-have. Provides object inserts and evidence. (~2-3 shots)
#   tier_4_bridge   = Optional. Transitions and flexibility. (~2-3 shots)
#
# EXPECTED CUT VALUE (cut_value field):
#   high   = Very likely to make final edit (70-90% chance)
#   medium = Likely to be useful (40-60% chance)
#   low    = Backup/flexibility (10-30% chance)
#
# PHASED GENERATION:
#   Fast pass (tight deadline):  tier_1_hero only → ~60 shots
#   Standard pass (normal):       tier_1 + tier_2 → ~140 shots
#   Full pass (full coverage):    all tiers → ~258 shots

COVERAGE_TEMPLATES = {
    'establishment': [
        # TIER 1: HERO SHOTS (must-have)
        {'shot_role': 'establish_wide', 'shot_type': 'Wide', 'shot_label': 'A',
         'lens_type': 'anamorphic', 'focal_length_mm': '24', 'duration_s': '5',
         'camera_move': 'slow dolly forward', 'camera_relationship': 'start',
         'coverage_tier': 'tier_1_hero', 'cut_value': 'high'},
        {'shot_role': 'character_medium', 'shot_type': 'Medium', 'shot_label': 'A',
         'lens_type': 'spherical', 'focal_length_mm': '35', 'duration_s': '4',
         'camera_move': 'lockoff', 'camera_relationship': 'push_closer',
         'coverage_tier': 'tier_1_hero', 'cut_value': 'high'},
        {'shot_role': 'emotional_context', 'shot_type': 'Close', 'shot_label': 'B',
         'lens_type': 'spherical', 'focal_length_mm': '50', 'duration_s': '3',
         'camera_move': 'slow push-in', 'camera_relationship': 'payoff_hold',
         'coverage_tier': 'tier_1_hero', 'cut_value': 'high'},
        # TIER 2: SUPPORT SHOTS (should-have)
        {'shot_role': 'alternate_wide', 'shot_type': 'Wide', 'shot_label': 'B',
         'lens_type': 'anamorphic', 'focal_length_mm': '24', 'duration_s': '4',
         'camera_move': 'slow pan right', 'camera_relationship': 'coverage',
         'coverage_tier': 'tier_2_support', 'cut_value': 'medium'},
        {'shot_role': 'character_reaction', 'shot_type': 'Medium', 'shot_label': 'B',
         'lens_type': 'spherical', 'focal_length_mm': '50', 'duration_s': '3',
         'camera_move': 'lockoff', 'camera_relationship': 'reaction',
         'coverage_tier': 'tier_2_support', 'cut_value': 'medium'},
        {'shot_role': 'over_shoulder', 'shot_type': 'Medium', 'shot_label': 'C',
         'lens_type': 'spherical', 'focal_length_mm': '35', 'duration_s': '3',
         'camera_move': 'lockoff', 'camera_relationship': 'coverage',
         'coverage_tier': 'tier_2_support', 'cut_value': 'medium'},
        # TIER 3: DETAIL/OBJECT SHOTS (nice-to-have)
        {'shot_role': 'object_insert', 'shot_type': 'Insert', 'shot_label': 'C',
         'lens_type': 'macro', 'focal_length_mm': '', 'duration_s': '2',
         'camera_move': 'slow push-in', 'camera_relationship': 'insert_detail',
         'coverage_tier': 'tier_3_detail', 'cut_value': 'high'},
        {'shot_role': 'environment_detail', 'shot_type': 'Insert', 'shot_label': 'C',
         'lens_type': 'macro', 'focal_length_mm': '', 'duration_s': '2',
         'camera_move': 'lockoff', 'camera_relationship': 'insert_detail',
         'coverage_tier': 'tier_3_detail', 'cut_value': 'medium'},
        {'shot_role': 'prop_focus', 'shot_type': 'Insert', 'shot_label': 'D',
         'lens_type': 'macro', 'focal_length_mm': '', 'duration_s': '2',
         'camera_move': 'slow rack focus', 'camera_relationship': 'insert_detail',
         'coverage_tier': 'tier_3_detail', 'cut_value': 'low'},
        # TIER 4: BRIDGE SHOTS (optional)
        {'shot_role': 'environment_motion', 'shot_type': 'Wide', 'shot_label': 'C',
         'lens_type': 'anamorphic', 'focal_length_mm': '24', 'duration_s': '3',
         'camera_move': 'slow dolly left', 'camera_relationship': 'bridge',
         'coverage_tier': 'tier_4_bridge', 'cut_value': 'low'},
        {'shot_role': 'action_medium', 'shot_type': 'Medium', 'shot_label': 'D',
         'lens_type': 'spherical', 'focal_length_mm': '50', 'duration_s': '3',
         'camera_move': 'slow dolly follow', 'camera_relationship': 'action',
         'coverage_tier': 'tier_4_bridge', 'cut_value': 'low'},
    ],
    'reveal': [
        # HERO SHOTS
        {'shot_role': 'establish_wide', 'shot_type': 'Wide', 'shot_label': 'A',
         'lens_type': 'anamorphic', 'focal_length_mm': '24', 'duration_s': '5',
         'camera_move': 'slow pan right', 'camera_relationship': 'start',
         'coverage_tier': 'tier_1_hero', 'cut_value': 'high'},
        {'shot_role': 'character_reaction', 'shot_type': 'Medium', 'shot_label': 'B',
         'lens_type': 'spherical', 'focal_length_mm': '50', 'duration_s': '4',
         'camera_move': 'lockoff', 'camera_relationship': 'reaction',
         'coverage_tier': 'tier_1_hero', 'cut_value': 'high'},
        {'shot_role': 'contrast_reveal', 'shot_type': 'Close', 'shot_label': 'A',
         'lens_type': 'spherical', 'focal_length_mm': '85', 'duration_s': '4',
         'camera_move': 'slow rack focus', 'camera_relationship': 'hard_contrast',
         'coverage_tier': 'tier_1_hero', 'cut_value': 'high'},
        # SUPPORT SHOTS
        {'shot_role': 'reality_wide', 'shot_type': 'Wide', 'shot_label': 'B',
         'lens_type': 'anamorphic', 'focal_length_mm': '24', 'duration_s': '4',
         'camera_move': 'lockoff', 'camera_relationship': 'payoff_hold',
         'coverage_tier': 'tier_2_support', 'cut_value': 'medium'},
        {'shot_role': 'character_descent', 'shot_type': 'Medium', 'shot_label': 'C',
         'lens_type': 'spherical', 'focal_length_mm': '50', 'duration_s': '3',
         'camera_move': 'slow push-in', 'camera_relationship': 'push_closer',
         'coverage_tier': 'tier_2_support', 'cut_value': 'medium'},
        {'shot_role': 'isolation_wide', 'shot_type': 'Wide', 'shot_label': 'C',
         'lens_type': 'spherical', 'focal_length_mm': '24', 'duration_s': '4',
         'camera_move': 'crane up', 'camera_relationship': 'coverage',
         'coverage_tier': 'tier_2_support', 'cut_value': 'medium'},
        # OBJECT SHOTS
        {'shot_role': 'detail_symbol', 'shot_type': 'Insert', 'shot_label': 'C',
         'lens_type': 'macro', 'focal_length_mm': '', 'duration_s': '2',
         'camera_move': 'lockoff', 'camera_relationship': 'insert_detail',
         'coverage_tier': 'tier_3_detail', 'cut_value': 'medium'},
        {'shot_role': 'object_compare', 'shot_type': 'Insert', 'shot_label': 'D',
         'lens_type': 'macro', 'focal_length_mm': '', 'duration_s': '2',
         'camera_move': 'slow rack focus', 'camera_relationship': 'hard_contrast',
         'coverage_tier': 'tier_3_detail', 'cut_value': 'medium'},
        # MOTION/BRIDGE
        {'shot_role': 'vision_reveal', 'shot_type': 'Medium', 'shot_label': 'D',
         'lens_type': 'spherical', 'focal_length_mm': '35', 'duration_s': '3',
         'camera_move': 'slow dolly back', 'camera_relationship': 'bridge',
         'coverage_tier': 'tier_4_bridge', 'cut_value': 'low'},
        {'shot_role': 'spatial_reset', 'shot_type': 'Wide', 'shot_label': 'D',
         'lens_type': 'anamorphic', 'focal_length_mm': '24', 'duration_s': '3',
         'camera_move': 'slow crane down', 'camera_relationship': 'reset',
         'coverage_tier': 'tier_4_bridge', 'cut_value': 'low'},
    ],
    'decision': [
        # HERO SHOTS
        {'shot_role': 'character_medium', 'shot_type': 'Medium', 'shot_label': 'A',
         'lens_type': 'spherical', 'focal_length_mm': '50', 'duration_s': '4',
         'camera_move': 'lockoff', 'camera_relationship': 'start',
         'coverage_tier': 'tier_1_hero', 'cut_value': 'high'},
        {'shot_role': 'payoff_hold', 'shot_type': 'Close', 'shot_label': 'A',
         'lens_type': 'spherical', 'focal_length_mm': '85', 'duration_s': '4',
         'camera_move': 'very slow push-in', 'camera_relationship': 'payoff_hold',
         'coverage_tier': 'tier_1_hero', 'cut_value': 'high'},
        # SUPPORT SHOTS
        {'shot_role': 'establish_wide', 'shot_type': 'Wide', 'shot_label': 'A',
         'lens_type': 'anamorphic', 'focal_length_mm': '24', 'duration_s': '4',
         'camera_move': 'slow dolly forward', 'camera_relationship': 'start',
         'coverage_tier': 'tier_2_support', 'cut_value': 'medium'},
        {'shot_role': 'character_reaction', 'shot_type': 'Medium', 'shot_label': 'B',
         'lens_type': 'spherical', 'focal_length_mm': '50', 'duration_s': '3',
         'camera_move': 'lockoff', 'camera_relationship': 'reaction',
         'coverage_tier': 'tier_2_support', 'cut_value': 'medium'},
        {'shot_role': 'descent_medium', 'shot_type': 'Medium', 'shot_label': 'C',
         'lens_type': 'spherical', 'focal_length_mm': '35', 'duration_s': '3',
         'camera_move': 'slow push-in', 'camera_relationship': 'push_closer',
         'coverage_tier': 'tier_2_support', 'cut_value': 'medium'},
        # OBJECT SHOTS
        {'shot_role': 'object_insert', 'shot_type': 'Insert', 'shot_label': 'C',
         'lens_type': 'macro', 'focal_length_mm': '', 'duration_s': '2',
         'camera_move': 'slow push-in', 'camera_relationship': 'insert_detail',
         'coverage_tier': 'tier_3_detail', 'cut_value': 'medium'},
        {'shot_role': 'detail_symbol', 'shot_type': 'Insert', 'shot_label': 'D',
         'lens_type': 'macro', 'focal_length_mm': '', 'duration_s': '2',
         'camera_move': 'lockoff', 'camera_relationship': 'insert_detail',
         'coverage_tier': 'tier_3_detail', 'cut_value': 'medium'},
        {'shot_role': 'prop_focus', 'shot_type': 'Insert', 'shot_label': 'E',
         'lens_type': 'macro', 'focal_length_mm': '', 'duration_s': '2',
         'camera_move': 'slow rack focus', 'camera_relationship': 'insert_detail',
         'coverage_tier': 'tier_3_detail', 'cut_value': 'medium'},
        # MOTION/BRIDGE
        {'shot_role': 'action_medium', 'shot_type': 'Medium', 'shot_label': 'D',
         'lens_type': 'spherical', 'focal_length_mm': '50', 'duration_s': '3',
         'camera_move': 'slow dolly follow', 'camera_relationship': 'action',
         'coverage_tier': 'tier_4_bridge', 'cut_value': 'low'},
        {'shot_role': 'environment_motion', 'shot_type': 'Wide', 'shot_label': 'B',
         'lens_type': 'spherical', 'focal_length_mm': '24', 'duration_s': '3',
         'camera_move': 'slow pan left', 'camera_relationship': 'bridge',
         'coverage_tier': 'tier_4_bridge', 'cut_value': 'low'},
    ],
    'collapse': [
        # HERO SHOTS
        {'shot_role': 'action_wide', 'shot_type': 'Wide', 'shot_label': 'A',
         'lens_type': 'anamorphic', 'focal_length_mm': '24', 'duration_s': '5',
         'camera_move': 'handheld shake', 'camera_relationship': 'start',
         'coverage_tier': 'tier_1_hero', 'cut_value': 'high'},
        {'shot_role': 'body_collapse', 'shot_type': 'Medium', 'shot_label': 'A',
         'lens_type': 'spherical', 'focal_length_mm': '50', 'duration_s': '4',
         'camera_move': 'slow push-in', 'camera_relationship': 'push_closer',
         'coverage_tier': 'tier_1_hero', 'cut_value': 'high'},
        {'shot_role': 'static_hold', 'shot_type': 'Wide', 'shot_label': 'B',
         'lens_type': 'spherical', 'focal_length_mm': '24', 'duration_s': '5',
         'camera_move': 'lockoff', 'camera_relationship': 'payoff_hold',
         'coverage_tier': 'tier_1_hero', 'cut_value': 'high'},
        # SUPPORT SHOTS
        {'shot_role': 'character_reaction', 'shot_type': 'Medium', 'shot_label': 'B',
         'lens_type': 'spherical', 'focal_length_mm': '50', 'duration_s': '3',
         'camera_move': 'handheld subtle', 'camera_relationship': 'reaction',
         'coverage_tier': 'tier_2_support', 'cut_value': 'medium'},
        {'shot_role': 'isolation_wide', 'shot_type': 'Wide', 'shot_label': 'C',
         'lens_type': 'anamorphic', 'focal_length_mm': '24', 'duration_s': '4',
         'camera_move': 'slow crane up', 'camera_relationship': 'coverage',
         'coverage_tier': 'tier_2_support', 'cut_value': 'medium'},
        {'shot_role': 'descent_medium', 'shot_type': 'Medium', 'shot_label': 'C',
         'lens_type': 'spherical', 'focal_length_mm': '35', 'duration_s': '3',
         'camera_move': 'slow push-in', 'camera_relationship': 'push_closer',
         'coverage_tier': 'tier_2_support', 'cut_value': 'medium'},
        # OBJECT SHOTS
        {'shot_role': 'detail_symbol', 'shot_type': 'Insert', 'shot_label': 'C',
         'lens_type': 'macro', 'focal_length_mm': '', 'duration_s': '2',
         'camera_move': 'lockoff', 'camera_relationship': 'insert_detail',
         'coverage_tier': 'tier_3_detail', 'cut_value': 'medium'},
        {'shot_role': 'object_abandoned', 'shot_type': 'Insert', 'shot_label': 'D',
         'lens_type': 'macro', 'focal_length_mm': '', 'duration_s': '2',
         'camera_move': 'slow push-in', 'camera_relationship': 'insert_detail',
         'coverage_tier': 'tier_3_detail', 'cut_value': 'medium'},
        {'shot_role': 'environment_detail', 'shot_type': 'Insert', 'shot_label': 'E',
         'lens_type': 'macro', 'focal_length_mm': '', 'duration_s': '2',
         'camera_move': 'lockoff', 'camera_relationship': 'insert_detail',
         'coverage_tier': 'tier_3_detail', 'cut_value': 'medium'},
        # MOTION/BRIDGE
        {'shot_role': 'action_chaos', 'shot_type': 'Medium', 'shot_label': 'D',
         'lens_type': 'spherical', 'focal_length_mm': '50', 'duration_s': '3',
         'camera_move': 'handheld shake', 'camera_relationship': 'action',
         'coverage_tier': 'tier_4_bridge', 'cut_value': 'low'},
        {'shot_role': 'spatial_reset', 'shot_type': 'Wide', 'shot_label': 'D',
         'lens_type': 'anamorphic', 'focal_length_mm': '24', 'duration_s': '3',
         'camera_move': 'slow pan right', 'camera_relationship': 'reset',
         'coverage_tier': 'tier_4_bridge', 'cut_value': 'low'},
    ],
    'process': [
        # HERO SHOTS
        {'shot_role': 'establish_wide', 'shot_type': 'Wide', 'shot_label': 'A',
         'lens_type': 'anamorphic', 'focal_length_mm': '24', 'duration_s': '4',
         'camera_move': 'slow dolly forward', 'camera_relationship': 'start',
         'coverage_tier': 'tier_1_hero', 'cut_value': 'high'},
        {'shot_role': 'character_medium', 'shot_type': 'Medium', 'shot_label': 'A',
         'lens_type': 'spherical', 'focal_length_mm': '35', 'duration_s': '4',
         'camera_move': 'slow push-in', 'camera_relationship': 'start',
         'coverage_tier': 'tier_1_hero', 'cut_value': 'high'},
        # SUPPORT SHOTS
        {'shot_role': 'character_reaction', 'shot_type': 'Medium', 'shot_label': 'B',
         'lens_type': 'spherical', 'focal_length_mm': '50', 'duration_s': '3',
         'camera_move': 'lockoff', 'camera_relationship': 'reaction',
         'coverage_tier': 'tier_2_support', 'cut_value': 'medium'},
        {'shot_role': 'over_shoulder', 'shot_type': 'Medium', 'shot_label': 'C',
         'lens_type': 'spherical', 'focal_length_mm': '35', 'duration_s': '3',
         'camera_move': 'lockoff', 'camera_relationship': 'coverage',
         'coverage_tier': 'tier_2_support', 'cut_value': 'medium'},
        {'shot_role': 'alternate_angle', 'shot_type': 'Medium', 'shot_label': 'D',
         'lens_type': 'spherical', 'focal_length_mm': '50', 'duration_s': '3',
         'camera_move': 'slow dolly right', 'camera_relationship': 'coverage',
         'coverage_tier': 'tier_2_support', 'cut_value': 'medium'},
        # OBJECT SHOTS (CRITICAL for process — show the machinery)
        {'shot_role': 'object_insert', 'shot_type': 'Insert', 'shot_label': 'C',
         'lens_type': 'macro', 'focal_length_mm': '', 'duration_s': '2',
         'camera_move': 'slow push-in', 'camera_relationship': 'insert_detail',
         'coverage_tier': 'tier_3_detail', 'cut_value': 'medium'},
        {'shot_role': 'progression_insert', 'shot_type': 'Insert', 'shot_label': 'C',
         'lens_type': 'macro', 'focal_length_mm': '', 'duration_s': '2',
         'camera_move': 'slow tracking', 'camera_relationship': 'push_closer',
         'coverage_tier': 'tier_3_detail', 'cut_value': 'medium'},
        {'shot_role': 'detail_symbol', 'shot_type': 'Insert', 'shot_label': 'D',
         'lens_type': 'macro', 'focal_length_mm': '', 'duration_s': '2',
         'camera_move': 'lockoff', 'camera_relationship': 'insert_detail',
         'coverage_tier': 'tier_3_detail', 'cut_value': 'medium'},
        {'shot_role': 'prop_focus', 'shot_type': 'Insert', 'shot_label': 'E',
         'lens_type': 'macro', 'focal_length_mm': '', 'duration_s': '2',
         'camera_move': 'slow rack focus', 'camera_relationship': 'insert_detail',
         'coverage_tier': 'tier_3_detail', 'cut_value': 'medium'},
        # MOTION/BRIDGE
        {'shot_role': 'action_medium', 'shot_type': 'Medium', 'shot_label': 'E',
         'lens_type': 'spherical', 'focal_length_mm': '50', 'duration_s': '3',
         'camera_move': 'slow dolly follow', 'camera_relationship': 'action',
         'coverage_tier': 'tier_4_bridge', 'cut_value': 'low'},
        {'shot_role': 'environment_motion', 'shot_type': 'Wide', 'shot_label': 'B',
         'lens_type': 'spherical', 'focal_length_mm': '24', 'duration_s': '3',
         'camera_move': 'slow pan left', 'camera_relationship': 'bridge',
         'coverage_tier': 'tier_4_bridge', 'cut_value': 'low'},
    ],
    'threat': [
        # HERO SHOTS
        {'shot_role': 'establish_wide', 'shot_type': 'Wide', 'shot_label': 'A',
         'lens_type': 'anamorphic', 'focal_length_mm': '24', 'duration_s': '5',
         'camera_move': 'handheld subtle', 'camera_relationship': 'start',
         'coverage_tier': 'tier_1_hero', 'cut_value': 'high'},
        {'shot_role': 'character_medium', 'shot_type': 'Medium', 'shot_label': 'A',
         'lens_type': 'spherical', 'focal_length_mm': '50', 'duration_s': '4',
         'camera_move': 'slow push-in', 'camera_relationship': 'push_closer',
         'coverage_tier': 'tier_1_hero', 'cut_value': 'high'},
        {'shot_role': 'character_reaction', 'shot_type': 'Close', 'shot_label': 'B',
         'lens_type': 'spherical', 'focal_length_mm': '85', 'duration_s': '3',
         'camera_move': 'lockoff', 'camera_relationship': 'reaction',
         'coverage_tier': 'tier_1_hero', 'cut_value': 'high'},
        # SUPPORT SHOTS
        {'shot_role': 'isolation_wide', 'shot_type': 'Wide', 'shot_label': 'B',
         'lens_type': 'anamorphic', 'focal_length_mm': '24', 'duration_s': '4',
         'camera_move': 'slow crane up', 'camera_relationship': 'coverage',
         'coverage_tier': 'tier_2_support', 'cut_value': 'medium'},
        {'shot_role': 'descent_medium', 'shot_type': 'Medium', 'shot_label': 'C',
         'lens_type': 'spherical', 'focal_length_mm': '35', 'duration_s': '3',
         'camera_move': 'handheld subtle', 'camera_relationship': 'push_closer',
         'coverage_tier': 'tier_2_support', 'cut_value': 'medium'},
        {'shot_role': 'over_shoulder', 'shot_type': 'Medium', 'shot_label': 'D',
         'lens_type': 'spherical', 'focal_length_mm': '35', 'duration_s': '3',
         'camera_move': 'lockoff', 'camera_relationship': 'coverage',
         'coverage_tier': 'tier_2_support', 'cut_value': 'medium'},
        # OBJECT SHOTS
        {'shot_role': 'detail_symbol', 'shot_type': 'Insert', 'shot_label': 'C',
         'lens_type': 'macro', 'focal_length_mm': '', 'duration_s': '2',
         'camera_move': 'lockoff', 'camera_relationship': 'insert_detail',
         'coverage_tier': 'tier_3_detail', 'cut_value': 'medium'},
        {'shot_role': 'object_threat', 'shot_type': 'Insert', 'shot_label': 'D',
         'lens_type': 'macro', 'focal_length_mm': '', 'duration_s': '2',
         'camera_move': 'slow push-in', 'camera_relationship': 'insert_detail',
         'coverage_tier': 'tier_3_detail', 'cut_value': 'medium'},
        # MOTION/BRIDGE
        {'shot_role': 'action_medium', 'shot_type': 'Medium', 'shot_label': 'E',
         'lens_type': 'spherical', 'focal_length_mm': '50', 'duration_s': '3',
         'camera_move': 'handheld shake', 'camera_relationship': 'action',
         'coverage_tier': 'tier_4_bridge', 'cut_value': 'low'},
        {'shot_role': 'environment_motion', 'shot_type': 'Wide', 'shot_label': 'C',
         'lens_type': 'anamorphic', 'focal_length_mm': '24', 'duration_s': '3',
         'camera_move': 'slow dolly back', 'camera_relationship': 'bridge',
         'coverage_tier': 'tier_4_bridge', 'cut_value': 'low'},
        {'shot_role': 'spatial_reset', 'shot_type': 'Wide', 'shot_label': 'D',
         'lens_type': 'anamorphic', 'focal_length_mm': '24', 'duration_s': '3',
         'camera_move': 'slow pan right', 'camera_relationship': 'reset',
         'coverage_tier': 'tier_4_bridge', 'cut_value': 'low'},
    ],
}


def expand_cluster_to_shots(cluster, tier_filter=None):
    """Expand a cluster into its coverage template shots.

    Args:
        cluster: Cluster dict
        tier_filter: Optional list of tiers to include [1, 2, 3, 4] or None for all
                    Examples: [1] = hero only, [1,2] = hero+support, [1,2,3] = hero+support+detail

    Returns:
        List of shot dicts filtered by tier
    """
    template = COVERAGE_TEMPLATES.get(cluster['cluster_type'], COVERAGE_TEMPLATES['establishment'])
    shots = []

    for i, tmpl in enumerate(template):
        # Check tier filter
        if tier_filter is not None:
            tier_str = tmpl.get('coverage_tier', 'tier_1_hero')  # default to tier 1 if not specified
            tier_num = int(tier_str.split('_')[1]) if '_' in tier_str else 1
            if tier_num not in tier_filter:
                continue  # Skip this shot

        shot = dict(tmpl)
        shot['coverage_order'] = str(i + 1)
        shot['reuse_allowed'] = 'no'
        shots.append(shot)

    return shots


# ─── Manifest Generation ─────────────────────────────────────────────────────

def generate_manifest(clusters, output_path, enrich=True, tier_filter=None):
    """Generate a manifest CSV from detected clusters.

    Args:
        clusters: List of cluster dicts from detect_clusters()
        output_path: Where to write the CSV
        enrich: If True, auto-fill location, cast, states, prompts via enrichment.py
        tier_filter: Optional list of tiers to generate [1,2,3,4] or None for all
    """
    # Load enrichment if enabled
    enrichment_data = []  # Per-row confidence data for report
    if enrich:
        from enrichment import (
            load_cast, load_locations, load_enums,
            infer_location_tag, infer_cast_pool, refine_cast_for_shot,
            StateTracker, filter_state_for_shot,
            infer_lighting_mood, infer_cluster_purpose,
            infer_visual_payoff, assemble_content_prompt, assemble_video_prompt,
            infer_continuity, compute_row_confidence, build_enrichment_report,
        )
        cast_db = load_cast()
        locations_db = load_locations()
        enums = load_enums()
        tracker = StateTracker(enums, cast_db, locations_db)
        prev_location = None

    all_shots = []
    shot_id = 1

    for cluster in clusters:
        shots = expand_cluster_to_shots(cluster, tier_filter=tier_filter)

        # ── Cluster Pass (enrichment) ──
        if enrich:
            # Location
            loc_tag, loc_conf, loc_reason = infer_location_tag(
                cluster['text'], locations_db, prev_location
            )
            prev_location = loc_tag if loc_tag else prev_location

            # Cast pool
            cast_pool, cast_pool_conf, cast_pool_reason = infer_cast_pool(
                cluster['text'], cast_db
            )

            # Cluster purpose
            purpose, purpose_conf, purpose_reason = infer_cluster_purpose(
                cluster['cluster_type'], cluster['beat_type'], cluster['text']
            )

            # Lighting mood
            lighting, lighting_conf, lighting_reason = infer_lighting_mood(
                loc_tag, cluster['cluster_type'], locations_db
            )

        for shot in shots:
            row = {fn: '' for fn in FIELDNAMES}

            # Beat info
            row['id'] = f'{shot_id:03d}'
            row['timestamp'] = cluster['timestamp']
            row['act'] = cluster['act']
            row['beat_text'] = cluster['text'][:120]
            row['beat_type'] = cluster['beat_type']

            # Cluster info
            row['scene_cluster_id'] = cluster['cluster_id']
            row['cluster_type'] = cluster['cluster_type']

            # Shot direction from template
            row['shot_type'] = shot['shot_type']
            row['shot_label'] = shot['shot_label']
            row['lens_type'] = shot['lens_type']
            row['focal_length_mm'] = shot['focal_length_mm']
            row['camera_move'] = shot['camera_move']
            row['duration_s'] = shot['duration_s']
            row['camera_relationship'] = shot['camera_relationship']
            row['shot_role'] = shot['shot_role']
            row['coverage_order'] = shot['coverage_order']
            row['reuse_allowed'] = shot['reuse_allowed']
            row['coverage_tier'] = shot.get('coverage_tier', 'tier_1_hero')
            row['cut_value'] = shot.get('cut_value', 'medium')

            # Defaults
            row['motion_intensity'] = 'low'
            row['needs_reference_lock'] = 'false'
            row['aspect_ratio'] = '16:9'
            row['image_model'] = 'nano_banana_2'
            row['video_model'] = 'veo_3.1_fast'
            row['video_mode'] = 'image_to_video'
            row['priority'] = 'normal'
            row['retry_count'] = '0'
            row['image_status'] = 'pending'
            row['video_status'] = 'blocked'

            # File paths
            row['image_file'] = f'images/{row["id"]}_{shot["shot_label"]}.png'
            row['video_file'] = f'videos/{row["id"]}_{shot["shot_label"]}.mp4'
            row['video_source_image'] = f'images/{row["id"]}_{shot["shot_label"]}.png'

            if enrich:
                # ── Shot Pass (enrichment) ──

                # Location (from cluster pass)
                row['location_tag'] = loc_tag

                # Cast (refined per shot_role)
                cast_str, primary, secondary, cast_conf, cast_reason = refine_cast_for_shot(
                    cast_pool, shot['shot_role'], cluster['text']
                )
                row['cast_tags'] = cast_str

                # States (advance tracker)
                states = tracker.advance(
                    cluster['text'], cluster['act'], loc_tag, cast_str
                )
                char_val, char_conf, char_reason = states['character_state']
                gb_val, gb_conf, gb_reason = states['guidebook_state']
                camp_val, camp_conf, camp_reason = states['camp_state']

                # Shot-level filtering: n/a when character not in frame
                char_val, gb_val, camp_val = filter_state_for_shot(
                    char_val, gb_val, camp_val, cast_str
                )

                row['character_state'] = char_val
                row['guidebook_state'] = gb_val
                row['camp_state'] = camp_val

                # State confidence — worst of the three
                state_conf_vals = [char_conf, gb_conf, camp_conf]
                if 'LOW' in state_conf_vals:
                    state_conf = 'LOW'
                elif 'MEDIUM' in state_conf_vals:
                    state_conf = 'MEDIUM'
                else:
                    state_conf = 'HIGH'

                # Cluster purpose (from cluster pass)
                row['cluster_purpose'] = purpose

                # Lighting mood
                row['lighting_mood'] = lighting

                # Visual payoff
                payoff, payoff_conf, payoff_reason = infer_visual_payoff(
                    shot['shot_role'], cluster['cluster_type'], cluster['text']
                )
                row['visual_payoff'] = payoff

                # Needs reference lock (characters with continuity)
                if primary and primary not in ("SETTLERS", "NARRATOR_HANDS"):
                    row['needs_reference_lock'] = 'true'

                # Content prompt
                prompt, prompt_conf, prompt_reason = assemble_content_prompt(
                    shot['shot_type'], shot['shot_label'],
                    shot['lens_type'], shot['focal_length_mm'],
                    loc_tag, locations_db, cast_str, cast_db,
                    char_val, shot['shot_role'], cluster['text']
                )
                row['content_prompt'] = prompt

                # Video prompt
                vid_prompt, vid_conf, vid_reason = assemble_video_prompt(
                    shot['camera_move'], shot['duration_s'],
                    row['motion_intensity'], loc_tag, locations_db
                )
                row['video_prompt'] = vid_prompt

                # Confidence tracking
                overall_conf, needs_review = compute_row_confidence(
                    loc_conf, cast_conf, state_conf, prompt_conf
                )
                enrichment_data.append({
                    "id": row['id'],
                    "location": {"value": loc_tag, "confidence": loc_conf, "reason": loc_reason},
                    "cast": {"value": cast_str, "confidence": cast_conf, "reason": cast_reason},
                    "state": {
                        "character": {"value": char_val, "confidence": char_conf, "reason": char_reason},
                        "guidebook": {"value": gb_val, "confidence": gb_conf, "reason": gb_reason},
                        "camp": {"value": camp_val, "confidence": camp_conf, "reason": camp_reason},
                    },
                    "prompt_confidence": prompt_conf,
                    "overall_confidence": overall_conf,
                    "needs_review": needs_review,
                    "warnings": [],
                })
            else:
                # Skeleton mode — placeholders
                row['character_state'] = 'n/a'
                row['guidebook_state'] = 'n/a'
                row['camp_state'] = 'n/a'
                row['cluster_purpose'] = cluster['cluster_purpose']
                row['visual_payoff'] = f'[TODO: What visual truth lands in this shot]'
                row['content_prompt'] = f'[TODO: Image prompt for {cluster["cluster_id"]} / {shot["shot_role"]}]'
                row['video_prompt'] = f'[TODO: Video prompt — {shot["camera_move"]}, {shot["duration_s"]}s]'

            all_shots.append(row)
            shot_id += 1

    # ── Continuity Pass ──
    if enrich:
        for i, row in enumerate(all_shots):
            prev_shot = all_shots[i - 1] if i > 0 else None
            next_shot = all_shots[i + 1] if i < len(all_shots) - 1 else None
            cont_in, cont_out = infer_continuity(prev_shot, row, next_shot)
            row['continuity_in'] = cont_in
            row['continuity_out'] = cont_out

    # Write CSV
    with open(output_path, 'w', newline='', encoding='utf-8') as f:
        writer = csv.DictWriter(f, fieldnames=FIELDNAMES, quoting=csv.QUOTE_ALL)
        writer.writeheader()
        writer.writerows(all_shots)

    # Write enrichment report
    if enrich and enrichment_data:
        report = build_enrichment_report(enrichment_data)
        report_path = output_path.parent / 'enrichment_report.json'
        with open(report_path, 'w') as f:
            json.dump(report, f, indent=2)
        print(f"  Enrichment report: {report_path}")

    return all_shots


# ─── Main ─────────────────────────────────────────────────────────────────────

def main():
    dry_run = '--dry-run' in sys.argv
    enrich = '--no-enrich' not in sys.argv
    target_act = None
    if '--act' in sys.argv:
        idx = sys.argv.index('--act')
        if idx + 1 < len(sys.argv):
            target_act = sys.argv[idx + 1].upper()

    # Tier filtering for phased generation
    tier_filter = None  # None = all tiers
    if '--tier' in sys.argv:
        idx = sys.argv.index('--tier')
        if idx + 1 < len(sys.argv):
            tier_arg = sys.argv[idx + 1]
            # Support formats: "1", "1-2", "1-3", "all"
            if tier_arg == "all":
                tier_filter = None
            elif '-' in tier_arg:
                # Range like "1-2"
                start, end = tier_arg.split('-')
                tier_filter = list(range(int(start), int(end) + 1))
            else:
                tier_filter = [int(tier_arg)]

    output_path = PROJECT_DIR / 'manifest.csv'
    if '--output' in sys.argv:
        idx = sys.argv.index('--output')
        if idx + 1 < len(sys.argv):
            output_path = Path(sys.argv[idx + 1])

    if not SCRIPT_PATH.exists():
        print(f"ERROR: Script not found at {SCRIPT_PATH}")
        print("Create a script.txt file in the project directory.")
        sys.exit(1)

    # Parse script
    print(f"Parsing script: {SCRIPT_PATH}")
    paragraphs = parse_script(SCRIPT_PATH)
    print(f"  Found {len(paragraphs)} paragraph blocks")

    if target_act:
        paragraphs = [p for p in paragraphs if p['act'] == target_act]
        print(f"  Filtered to Act {target_act}: {len(paragraphs)} paragraphs")

    # Detect micro-beats
    print("\nDetecting micro-beats...")
    micro_beats = detect_clusters(paragraphs)
    print(f"  Detected {len(micro_beats)} micro-beats")

    # Merge into scene clusters
    print("\nMerging into scene clusters...")
    clusters = merge_clusters(micro_beats)
    print(f"  Merged {len(micro_beats)} micro-beats → {len(clusters)} scene clusters")

    # Summary by type
    type_counts = {}
    for c in clusters:
        type_counts[c['cluster_type']] = type_counts.get(c['cluster_type'], 0) + 1
    for ct, count in sorted(type_counts.items()):
        print(f"    {ct}: {count}")

    if enrich:
        print(f"\n  Enrichment: ENABLED")
    else:
        print(f"\n  Enrichment: DISABLED (skeleton mode)")

    if dry_run:
        tier_label = "all tiers" if tier_filter is None else f"tier {tier_filter}"
        print(f"\n--- DRY RUN: {len(micro_beats)} micro-beats → {len(clusters)} scene clusters ({tier_label}) ---")

        if enrich:
            # Run enrichment to show confidence report
            from enrichment import (
                load_cast, load_locations, load_enums,
                infer_location_tag, infer_cast_pool, infer_cluster_purpose,
                infer_lighting_mood,
            )
            cast_db = load_cast()
            locations_db = load_locations()
            prev_loc = None
            print()
            for c in clusters:
                shots = expand_cluster_to_shots(c, tier_filter=tier_filter)
                shot_count = len(shots)
                loc, loc_conf, _ = infer_location_tag(c['text'], locations_db, prev_loc)
                prev_loc = loc if loc else prev_loc
                pool, pool_conf, _ = infer_cast_pool(c['text'], cast_db)
                cast_str = ",".join(sorted(pool)) if pool else "-"
                purpose, _, _ = infer_cluster_purpose(c['cluster_type'], c['beat_type'], c['text'])
                mbc = c.get('_micro_beat_count', 1)
                print(f"  [{c['cluster_id']}] {c['cluster_type']:13s} | {mbc} beats | {loc or '???':25s} ({loc_conf:6s}) | {cast_str:20s} ({pool_conf:6s}) | {shot_count} shots")
                print(f"           {purpose[:80]}")
        else:
            for c in clusters:
                shots = expand_cluster_to_shots(c, tier_filter=tier_filter)
                shot_count = len(shots)
                mbc = c.get('_micro_beat_count', 1)
                print(f"  [{c['cluster_id']}] {c['cluster_type']:13s} | {mbc} beats | {shot_count} shots | {c['text'][:70]}")

        total_shots = sum(len(expand_cluster_to_shots(c, tier_filter=tier_filter)) for c in clusters)
        print(f"\n  Total: {len(clusters)} clusters → {total_shots} shots")
        print("  No CSV written (dry run).")
        sys.exit(0)

    # Expand clusters to shots and generate manifest
    tier_label = "all tiers" if tier_filter is None else f"tier {tier_filter}"
    print(f"\nExpanding {len(clusters)} scene clusters to shots ({tier_label})...")
    shots = generate_manifest(clusters, output_path, enrich=enrich, tier_filter=tier_filter)
    print(f"  Generated {len(shots)} shots from {len(clusters)} scene clusters ({len(micro_beats)} micro-beats)")

    # Shot distribution
    shot_types = {}
    for s in shots:
        st = s['shot_type']
        shot_types[st] = shot_types.get(st, 0) + 1
    for st, count in sorted(shot_types.items()):
        print(f"    {st}: {count}")

    # Cluster coverage
    from collections import defaultdict
    cluster_shots = defaultdict(list)
    for s in shots:
        cluster_shots[s['scene_cluster_id']].append(s['id'])
    print(f"\n  Cluster coverage:")
    for cid, sids in cluster_shots.items():
        ctype = [s for s in shots if s['scene_cluster_id'] == cid][0]['cluster_type']
        print(f"    {cid:6s} [{ctype:13s}] → {len(sids)} shots")

    print(f"\nManifest written to: {output_path}")

    if enrich:
        print("\nNEXT STEPS:")
        print("  1. Review enrichment_report.json for LOW confidence rows")
        print("  2. Open manifest CSV and verify/fix flagged rows")
        print("  3. Run: python prompt_resolver.py --validate-only")
        print("  4. Run: python prompt_resolver.py")
    else:
        print("\nNEXT STEPS:")
        print("  1. Open manifest.csv and fill in:")
        print("     - location_tag, cast_tags for each row")
        print("     - cluster_purpose (describe the dramatic intent)")
        print("     - visual_payoff (what truth lands in each shot)")
        print("     - character_state, guidebook_state, camp_state")
        print("     - content_prompt and video_prompt (replace [TODO] placeholders)")
        print("  2. Run: python prepro.py --skip-extract")


if __name__ == "__main__":
    main()
