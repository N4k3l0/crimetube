"""
Cull manifest_draft.csv to selected clusters only.
Renumbers IDs sequentially, preserves all columns.
"""

import csv
from pathlib import Path

PROJECT_DIR = Path(__file__).parent
DRAFT_PATH = PROJECT_DIR / "manifest_draft.csv"
OUTPUT_PATH = PROJECT_DIR / "manifest_culled.csv"

# ─── Selected clusters (editorial picks) ─────────────────────────────────────
KEEP_CLUSTERS = {
    # Act I — Honduras arrival
    "C01",  # Ship approach — opening image
    "C03",  # "He lowers the book" — first reveal
    "C04",  # Jungle ruins — visual shift
    "C06",  # Beach camp deaths — the collapse
    "C09",  # "On deck, a man laughed" — thesis

    # Act II — MacGregor backstory (compressed)
    "C11",  # "To understand Poyais" — MacGregor intro
    "C19",  # Venezuela / Barcelona march — real glory
    "C25",  # Bolívar orders death — exile
    "C27",  # Mosquito Coast land grant — fraud origin

    # Act III — Fraud construction
    "C29",  # "Cazique of Poyais" — fraud begins
    "C31",  # Offices selling land certificates — machinery
    "C34",  # The guidebook — central prop
    "C36",  # Hastie reads guidebook — commitment
    "C39",  # "He boarded with wife and children" — point of no return

    # Act IV — Honduras reality + paradox
    "C40",  # Hurricane — dramatic pivot
    "C44",  # Settlers decide to stay — collapse
    "C46",  # Fewer than 50 survivors — death toll
    "C50",  # Survivors defend MacGregor — the paradox
    "C52",  # "What truth required of Hastie" — emotional core

    # Act V — Aftermath + coda
    "C64",  # Institutional damage — systemic collapse
    "C66",  # MacGregor dies with honors — final irony
    "C68",  # Hastie's children, museum — emotional close
}


def main():
    # Read draft
    with open(DRAFT_PATH, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        fieldnames = reader.fieldnames
        all_rows = list(reader)

    print(f"Draft: {len(all_rows)} rows, {len(set(r['scene_cluster_id'] for r in all_rows))} clusters")

    # Filter to kept clusters
    kept = [r for r in all_rows if r["scene_cluster_id"] in KEEP_CLUSTERS]
    kept_clusters = sorted(set(r["scene_cluster_id"] for r in kept))

    print(f"Keeping {len(KEEP_CLUSTERS)} clusters: {', '.join(sorted(KEEP_CLUSTERS))}")
    print(f"Matched: {len(kept_clusters)} clusters, {len(kept)} shots")

    # Check for any requested clusters not found
    found = set(r["scene_cluster_id"] for r in kept)
    missing = KEEP_CLUSTERS - found
    if missing:
        print(f"WARNING: Clusters not found in draft: {missing}")

    # Renumber IDs sequentially
    for i, row in enumerate(kept):
        row["id"] = f"{i + 1:03d}"
        # Update file paths to match new ID
        label = row["shot_label"]
        row["image_file"] = f"images/{row['id']}_{label}.png"
        row["video_file"] = f"videos/{row['id']}_{label}.mp4"
        row["video_source_image"] = f"images/{row['id']}_{label}.png"

    # Write output
    with open(OUTPUT_PATH, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, quoting=csv.QUOTE_ALL)
        writer.writeheader()
        writer.writerows(kept)

    print(f"\nOutput: {OUTPUT_PATH}")
    print(f"  {len(kept)} shots across {len(kept_clusters)} clusters")

    # Summary by act
    acts = {}
    for r in kept:
        act = r["act"]
        acts.setdefault(act, {"clusters": set(), "shots": 0})
        acts[act]["clusters"].add(r["scene_cluster_id"])
        acts[act]["shots"] += 1

    print("\n  Per act:")
    for act in sorted(acts):
        a = acts[act]
        print(f"    Act {act}: {len(a['clusters'])} clusters, {a['shots']} shots")

    # Summary by cluster
    print("\n  Per cluster:")
    cluster_shots = {}
    for r in kept:
        cid = r["scene_cluster_id"]
        cluster_shots.setdefault(cid, []).append(r)

    for cid in sorted(cluster_shots):
        rows = cluster_shots[cid]
        act = rows[0]["act"]
        ctype = rows[0]["cluster_type"]
        loc = rows[0]["location_tag"]
        beat = rows[0]["beat_text"][:60]
        print(f"    {cid} [{ctype:13s}] Act {act} | {loc:25s} | {len(rows)} shots | {beat}")


if __name__ == "__main__":
    main()
