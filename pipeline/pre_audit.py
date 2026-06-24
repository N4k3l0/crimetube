#!/usr/bin/env python3
"""
pre_audit.py — Pre-generation prompt auditor (rule-based, instant).

Checks all pending shots for structural prompt issues before any API credit
is spent. Runs in milliseconds — no LLM calls needed.

Checks performed:
  MANNEQUIN_PREFIX  — figure shots must start with the mannequin sentence
  FIGURE_LEAK       — figure-free shots must not contain figure language
  WARDROBE          — named figures must have wardrobe described
  BODY_MOVEMENT     — figure video prompts must have physical body action
  HAND_MOVEMENT     — NARRATOR_HANDS object_insert must have hand action
  EMPTY_VIDEO       — video prompt must not be empty

Usage:
    python3 pipeline/pre_audit.py --project poyais_project/
    python3 pipeline/pre_audit.py --project poyais_project/ --cluster C01
    python3 pipeline/pre_audit.py --project poyais_project/ --dry-run
    python3 pipeline/pre_audit.py --project poyais_project/ --all
"""

import argparse
import re
import sqlite3
import sys
from pathlib import Path

# ── Patterns ───────────────────────────────────────────────────────────────────

MANNEQUIN_PREFIX = "All humans are white faceless 3D mannequin figures with smooth blank heads."

# Words that indicate figures are being rendered — bad in figure-free shots
FIGURE_WORDS = re.compile(
    r'\b(figure|mannequin|person|people|settler|settlers|soldier|soldiers|'
    r'character|characters|standing|crouching|seated|sitting|figure\b)',
    re.IGNORECASE
)

# Words that confirm specific body movement — required in figure video prompts
BODY_WORDS = re.compile(
    r'\b(sag|sags|sagging|tilt|tilts|tilting|lean|leans|leaning|raise|raises|'
    r'raising|lower|lowers|lowering|drop|drops|dropping|shift|shifts|shifting|'
    r'press|presses|pressing|grip|grips|gripping|reach|reaches|reaching|'
    r'curl|curls|curling|collapse|collapses|collapsing|freeze|freezes|frozen|'
    r'bow|bows|bowing|nod|nods|nodding|turn|turns|turning|step|steps|stepping|'
    r'haul|hauls|hauling|pull|pulls|pulling|push|pushes|pushing|brace|braces|'
    r'clench|clenches|clenching|extend|extends|extending|close|closes|closing|'
    r'open|opens|opening|lift|lifts|lifting|hold|holds|holding|hang|hangs|'
    r'angle|angles|angling|orient|orients|orienting|rotate|rotates|rotating|'
    r'spine|shoulder|shoulders|posture|weight|rigid|stiff|slack|limp|'
    r'sphere head|smooth sphere|blank head)\b',
    re.IGNORECASE
)

# Words confirming hand action — required in NARRATOR_HANDS object_insert
HAND_ACTION_WORDS = re.compile(
    r'\b(fan|fans|fanning|lift|lifts|lifting|raise|raises|rotate|rotates|'
    r'rotating|trace|traces|tracing|press|presses|pressing|turn|turns|turning|'
    r'spread|spreads|spreading|withdraw|withdraws|withdrawing|place|places|'
    r'placing|pick|picks|picking|hold|holds|holding|slide|slides|sliding|'
    r'reveal|reveals|revealing|open|opens|opening|close|closes|closing|'
    r'seal|seals|sealing|sign|signs|signing|write|writes|writing)\b',
    re.IGNORECASE
)

# Wardrobe indicators — any of these confirms wardrobe is present
WARDROBE_WORDS = re.compile(
    r'\b(coat|overcoat|jacket|dress|gown|uniform|waistcoat|shirt|trousers|'
    r'skirt|breeches|tunic|cloak|cape|hat|bonnet|cap|helmet|tricorn|boots|'
    r'shoes|footwear|stockings|gloves|cravat|collar|lapel|epaulette|medal|'
    r'wool|linen|silk|leather|cotton|broadcloth)\b',
    re.IGNORECASE
)

FIGURE_FREE_ROLES = {'aerial_wide'}
OBJECT_INSERT_ROLE = 'object_insert'

# ── Fix helpers ────────────────────────────────────────────────────────────────

def fix_mannequin_prefix(prompt: str) -> str:
    """Prepend mannequin sentence if missing."""
    return f"{MANNEQUIN_PREFIX} {prompt}"


def fix_figure_leak(prompt: str) -> str:
    """
    Remove sentences containing figure language from figure-free prompts.
    Keeps the style lock (last sentence) intact.
    """
    sentences = [s.strip() for s in re.split(r'(?<=[.!?])\s+', prompt) if s.strip()]
    cleaned = [s for s in sentences if not FIGURE_WORDS.search(s)]
    return ' '.join(cleaned) if cleaned else prompt


def fix_body_movement(image_prompt: str, video_prompt: str) -> str:
    """
    Append a generic body movement instruction derived from image prompt posture cues.
    Inserted as the second sentence (after the camera sentence).
    """
    sentences = [s.strip() for s in video_prompt.split('.') if s.strip()]
    camera = sentences[0] + '.' if sentences else 'Static hold.'

    # Derive a body cue from the image prompt
    img_lower = image_prompt.lower()
    if 'collapsed' in img_lower or 'sag' in img_lower or 'broken' in img_lower:
        body = 'The figure\'s shoulders sag slowly forward, weight settling into grief.'
    elif 'rigid' in img_lower or 'straight' in img_lower or 'erect' in img_lower or 'upright' in img_lower:
        body = 'The figure holds its posture rigid — spine straight, no movement.'
    elif 'crouch' in img_lower or 'kneel' in img_lower:
        body = 'The figure remains low, smooth sphere head oriented downward.'
    elif 'lean' in img_lower:
        body = 'The figure leans incrementally forward, weight shifting onto the front foot.'
    elif 'guidebook' in img_lower or 'book' in img_lower or 'document' in img_lower:
        body = 'The figure\'s smooth sphere head tilts slowly toward the document at its side.'
    elif 'hand' in img_lower or 'arm' in img_lower:
        body = 'One smooth flat matte white mannequin hand shifts position slightly.'
    else:
        body = 'The figure\'s weight shifts subtly — a barely perceptible adjustment of posture.'

    # Rebuild: camera + body + rest of original sentences
    rest = (' ' + '. '.join(sentences[1:]) + '.') if len(sentences) > 1 else ''
    return f"{camera} {body}{rest}"


def fix_hand_movement(image_prompt: str, video_prompt: str) -> str:
    """Add a specific hand action sentence to NARRATOR_HANDS video prompts."""
    sentences = [s.strip() for s in video_prompt.split('.') if s.strip()]
    camera = sentences[0] + '.' if sentences else 'Static hold.'

    img_lower = image_prompt.lower()
    if 'fan' in img_lower or 'spread' in img_lower or 'banknote' in img_lower or 'certificate' in img_lower:
        action = 'The smooth flat matte white mannequin hand fans the documents apart slowly, revealing each piece in sequence.'
    elif 'medal' in img_lower:
        action = 'The smooth flat matte white mannequin hand rotates the medal slowly, candlelight catching the engraved surface.'
    elif 'seal' in img_lower or 'wax' in img_lower:
        action = 'The smooth flat matte white mannequin hand traces the edge of the wax seal, then withdraws slowly.'
    elif 'cross' in img_lower or 'driftwood' in img_lower:
        action = 'The smooth flat matte white mannequin hand presses the driftwood cross gently upright into the ground.'
    elif 'quill' in img_lower or 'writing' in img_lower or 'sign' in img_lower:
        action = 'The smooth flat matte white mannequin hand draws the quill slowly across the page, ink marking the paper.'
    elif 'newspaper' in img_lower or 'broadsheet' in img_lower:
        action = 'The smooth flat matte white mannequin hands hold the broadsheet steady, then fold it slowly in half.'
    else:
        action = 'The smooth flat matte white mannequin hand lifts the object slightly, tilting it toward the light.'

    rest = (' ' + '. '.join(sentences[1:]) + '.') if len(sentences) > 1 else ''
    return f"{camera} {action}{rest}"


# ── DB helpers ─────────────────────────────────────────────────────────────────

def load_shots(db_path: Path, cluster: str = None, all_shots: bool = False) -> list[dict]:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    q = "SELECT id, scene_cluster_id, shot_label, shot_role, cast_tags, beat_text, resolved_image_prompt, resolved_video_prompt FROM shots WHERE 1=1"
    params = []
    if not all_shots:
        q += " AND image_status = 'pending'"
    if cluster:
        q += " AND scene_cluster_id = ?"
        params.append(cluster)
    q += " ORDER BY id"
    rows = conn.execute(q, params).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def apply_fixes(db_path: Path, fixes: list[dict]):
    conn = sqlite3.connect(str(db_path))
    for f in fixes:
        updates = {}
        if f.get('fix_image'):
            updates['resolved_image_prompt'] = f['fix_image']
        if f.get('fix_video'):
            updates['resolved_video_prompt'] = f['fix_video']
        if updates:
            cols = ', '.join(f"{k}=?" for k in updates)
            conn.execute(f"UPDATE shots SET {cols} WHERE id=?", list(updates.values()) + [f['id']])
    conn.commit()
    conn.close()


# ── Core audit ─────────────────────────────────────────────────────────────────

def audit_shot(shot: dict) -> dict | None:
    """
    Run all rule checks on one shot.
    Returns issue dict if any problems found, None if clean.
    """
    sid = shot['id']
    role = (shot.get('shot_role') or '').strip()
    cast = (shot.get('cast_tags') or '').strip()
    img = (shot.get('resolved_image_prompt') or '').strip()
    vid = (shot.get('resolved_video_prompt') or '').strip()

    has_figures = bool(cast)
    is_object_insert = role == OBJECT_INSERT_ROLE
    is_figure_free_role = role in FIGURE_FREE_ROLES
    has_narrator_hands = 'NARRATOR_HANDS' in cast.upper()

    issues = []
    reasons = []
    fix_image = None
    fix_video = None

    # 1. MANNEQUIN_PREFIX
    if has_figures and not is_object_insert and not is_figure_free_role:
        if not img.startswith('All humans are white faceless mannequin figures'):
            issues.append('MANNEQUIN_PREFIX')
            reasons.append('Missing mannequin prefix')
            fix_image = fix_mannequin_prefix(img)

    # 2. FIGURE_LEAK
    if not has_figures and not is_object_insert:
        if FIGURE_WORDS.search(img):
            issues.append('FIGURE_LEAK')
            reasons.append('Figure language in figure-free shot')
            fix_image = fix_figure_leak(fix_image or img)

    # 3. WARDROBE (named character shots only, skip aerial and object)
    if has_figures and not is_object_insert and not is_figure_free_role:
        if not WARDROBE_WORDS.search(img):
            issues.append('WARDROBE')
            reasons.append('No wardrobe described for figures')
            # Don't auto-fix wardrobe — needs specific period clothing knowledge

    # 4. EMPTY_VIDEO
    if not vid:
        issues.append('EMPTY_VIDEO')
        reasons.append('Video prompt is empty')
        fix_video = 'Camera holds still on the scene.'

    # 5. BODY_MOVEMENT
    if has_figures and not is_object_insert and not is_figure_free_role and vid:
        if not BODY_WORDS.search(vid):
            issues.append('BODY_MOVEMENT')
            reasons.append('Video prompt has no figure body movement')
            fix_video = fix_body_movement(img, fix_video or vid)

    # 6. HAND_MOVEMENT
    if is_object_insert and has_narrator_hands and vid:
        if not HAND_ACTION_WORDS.search(vid):
            issues.append('HAND_MOVEMENT')
            reasons.append('NARRATOR_HANDS video prompt has no hand action')
            fix_video = fix_hand_movement(img, fix_video or vid)

    if not issues:
        return None

    return {
        'id': sid,
        'cluster': shot.get('scene_cluster_id', ''),
        'issues': issues,
        'reasons': reasons,
        'fix_image': fix_image,
        'fix_video': fix_video,
    }


# ── Main ───────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description='Pre-generation prompt auditor (rule-based)')
    parser.add_argument('--project', required=True)
    parser.add_argument('--cluster', help='Audit only this cluster')
    parser.add_argument('--dry-run', action='store_true', help='Report only, no fixes')
    parser.add_argument('--all', action='store_true', help='Include non-pending shots')
    args = parser.parse_args()

    project_dir = Path(args.project).resolve()
    avf_dir = project_dir.parent / 'ai_video_factory'
    db_path = avf_dir / 'data' / 'runtime' / 'app.db'
    if not db_path.exists():
        print(f'ERROR: DB not found at {db_path}')
        sys.exit(1)

    print(f'[PRE-AUDIT] Project: {project_dir.name}')
    if args.dry_run:
        print('[PRE-AUDIT] DRY RUN — no fixes will be written')

    shots = load_shots(db_path, cluster=args.cluster, all_shots=args.all)
    if not shots:
        print('[PRE-AUDIT] No pending shots found. Done.')
        return

    print(f'[PRE-AUDIT] Checking {len(shots)} shots...')

    flagged = []
    for shot in shots:
        result = audit_shot(shot)
        if result:
            flagged.append(result)

    total = len(shots)
    n_flagged = len(flagged)
    n_fixable = sum(1 for f in flagged if f.get('fix_image') or f.get('fix_video'))

    print(f'[PRE-AUDIT] {n_flagged} issue(s) found in {total} shots ({total - n_flagged} clean)')

    if not flagged:
        print('[PRE-AUDIT] All prompts passed. Ready to generate.')
        return

    for f in flagged:
        issues_str = ', '.join(f['issues'])
        reasons_str = '; '.join(f['reasons'])
        fix_note = []
        if f.get('fix_image'): fix_note.append('image')
        if f.get('fix_video'): fix_note.append('video')
        fix_str = f" → fixed: {', '.join(fix_note)}" if fix_note else ' → manual review needed'
        print(f"  SHOT {f['id']} [{f['cluster']}] [{issues_str}]: {reasons_str}{fix_str}")

    if args.dry_run:
        print('[PRE-AUDIT] Dry run complete. Re-run without --dry-run to apply fixes.')
        return

    if n_fixable:
        print(f'[PRE-AUDIT] Applying {n_fixable} fix(es)...')
        apply_fixes(db_path, flagged)

        sys.path.insert(0, str(avf_dir))
        try:
            from app.db.manifest_sync import export_csv
            export_csv()
            print('[PRE-AUDIT] CSV exported.')
        except Exception as e:
            print(f'[PRE-AUDIT] Warning: CSV export failed: {e}')

    unfixable = [f for f in flagged if not f.get('fix_image') and not f.get('fix_video')]
    if unfixable:
        print(f'[PRE-AUDIT] {len(unfixable)} shot(s) need manual review (WARDROBE):')
        for f in unfixable:
            print(f"  SHOT {f['id']} [{f['cluster']}]: {'; '.join(f['reasons'])}")

    print('[PRE-AUDIT] Done.')


if __name__ == '__main__':
    main()
