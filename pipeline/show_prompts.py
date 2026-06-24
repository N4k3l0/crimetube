"""
Prompt Viewer — poyais_project

Prints resolved image and video prompts for every shot in the manifest,
grouped by scene cluster. Useful for reviewing and manually editing prompts
before running the factory.

Usage:
    python3 show_prompts.py                  # all shots
    python3 show_prompts.py --row 002        # single shot
    python3 show_prompts.py --cluster C01    # all shots in one cluster
    python3 show_prompts.py --manifest manifest_test.csv   # alt manifest

Output:
    ── SHOT 002 · character_medium · C01 (establishment) ──────────────────
    Beat: Bay of Honduras. Autumn, 1822. The ship slows...
    Cast: HASTIE, HASTIE_WIFE | State: ship | Location: SHIP_DECK

    IMAGE PROMPT (206 words):
      Medium shot, 35mm lens, eye level. A white faceless mannequin...

    VIDEO PROMPT:
      Camera: Slow push-in, 35mm, medium to medium-close.
      - 0s: white faceless 3D rendered figure...
      - 1-3s: The figure opens the guidebook...
      - 4-6s: Behind the lead figure...
      - 7-8s: End on the figure settled...
"""

import csv
import sys
import textwrap
from pathlib import Path

PROJECT_DIR = Path(__file__).parent
MANIFEST_PATH = PROJECT_DIR / "manifest.csv"

DIVIDER_WIDE  = "─" * 80
DIVIDER_THIN  = "·" * 80


def wrap(text, width=76, indent="  "):
    return "\n".join(
        textwrap.fill(line, width=width, initial_indent=indent, subsequent_indent=indent)
        if line.strip() else ""
        for line in text.splitlines()
    )


def print_shot(row):
    shot_id   = row.get("id", "???")
    role      = row.get("shot_role", "")
    cluster   = row.get("scene_cluster_id", "")
    ctype     = row.get("cluster_type", "")
    beat      = (row.get("beat_text") or "").strip()[:120]
    cast      = row.get("cast_tags", "")
    state     = row.get("character_state", "n/a")
    location  = row.get("location_tag", "")
    beat_type = row.get("beat_type", "")
    img_p     = (row.get("resolved_image_prompt") or row.get("content_prompt") or "").strip()
    vid_p     = (row.get("resolved_video_prompt") or row.get("video_prompt") or "").strip()
    img_words = len(img_p.split()) if img_p else 0

    cluster_str = f"{cluster} ({ctype})" if ctype else cluster

    print()
    print(DIVIDER_WIDE)
    print(f"  SHOT {shot_id}  ·  {role}  ·  {cluster_str}  ·  {beat_type}")
    print(DIVIDER_WIDE)
    print(f"  Beat:     {beat}{'…' if len(row.get('beat_text','')) > 120 else ''}")
    print(f"  Cast:     {cast or '(none)'}  |  State: {state}  |  Location: {location}")
    print()

    # ── Image prompt ──────────────────────────────────────────────────────────
    print(f"  IMAGE PROMPT  ({img_words} words)")
    print(f"  {'─' * 60}")
    if img_p:
        print(wrap(img_p))
    else:
        print("  (empty)")
    print()

    # ── Video prompt ──────────────────────────────────────────────────────────
    print(f"  VIDEO PROMPT")
    print(f"  {'─' * 60}")
    if vid_p:
        for line in vid_p.splitlines():
            print(f"  {line}")
    else:
        print("  (empty)")
    print()


def main():
    global MANIFEST_PATH

    single_row = None
    cluster_filter = None

    if "--row" in sys.argv:
        idx = sys.argv.index("--row")
        if idx + 1 < len(sys.argv):
            single_row = sys.argv[idx + 1]

    if "--cluster" in sys.argv:
        idx = sys.argv.index("--cluster")
        if idx + 1 < len(sys.argv):
            cluster_filter = sys.argv[idx + 1]

    if "--manifest" in sys.argv:
        idx = sys.argv.index("--manifest")
        if idx + 1 < len(sys.argv):
            MANIFEST_PATH = PROJECT_DIR / sys.argv[idx + 1]

    if not MANIFEST_PATH.exists():
        print(f"ERROR: manifest not found at {MANIFEST_PATH}")
        sys.exit(1)

    with open(MANIFEST_PATH, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))

    # Apply filters
    if single_row:
        rows = [r for r in rows if r["id"] == single_row]
        if not rows:
            print(f"ERROR: no shot with id={single_row}")
            sys.exit(1)
    elif cluster_filter:
        rows = [r for r in rows if r.get("scene_cluster_id") == cluster_filter]
        if not rows:
            print(f"ERROR: no shots in cluster {cluster_filter}")
            sys.exit(1)

    print(f"\nShowing {len(rows)} shot(s) from {MANIFEST_PATH.name}")

    # Group by cluster for nicer output
    current_cluster = None
    for row in rows:
        c = row.get("scene_cluster_id", "")
        if c != current_cluster and not single_row:
            current_cluster = c
        print_shot(row)

    print(DIVIDER_WIDE)
    print(f"  {len(rows)} shot(s) shown.")
    print(DIVIDER_WIDE)
    print()


if __name__ == "__main__":
    main()
