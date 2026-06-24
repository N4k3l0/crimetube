#!/usr/bin/env python3
"""
AI Video Factory — Entry Point

Usage:
    python run.py                    # Start the dashboard server
    python run.py --import-csv       # Import manifest.csv into SQLite
    python run.py --reset-db         # Reset the database (destructive!)
    python run.py --status           # Print shot status summary

Single-row worker mode (for debugging):
    python run.py --image-row 015    # Generate image for shot 015 only
    python run.py --video-row 015    # Generate video for shot 015 only
"""

import sys
import os

# Add project root to path so imports work
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def cmd_import():
    """Import manifest.csv into SQLite."""
    from app.db.connection import init_db
    from app.db.manifest_sync import import_csv

    init_db()
    count = import_csv()
    print(f"Imported {count} shots from manifest.csv")


def cmd_reset():
    """Reset the database."""
    from app.db.connection import reset_db
    confirm = input("This will delete the database. Type 'yes' to confirm: ")
    if confirm.strip().lower() == "yes":
        reset_db()
        print("Database reset.")
    else:
        print("Cancelled.")


def cmd_status():
    """Print a quick status summary."""
    from app.db.connection import init_db, get_db
    from app.db.manifest_sync import import_csv

    init_db()
    import_csv()

    conn = get_db()
    total = conn.execute("SELECT COUNT(*) FROM shots").fetchone()[0]

    print(f"\n{'='*50}")
    print(f"  SHOT STATUS — {total} total")
    print(f"{'='*50}")

    print("\n  Images:")
    for row in conn.execute("SELECT image_status, COUNT(*) as cnt FROM shots GROUP BY image_status ORDER BY cnt DESC"):
        bar = "#" * row["cnt"]
        print(f"    {row['image_status']:12s}  {row['cnt']:3d}  {bar}")

    print("\n  Videos:")
    for row in conn.execute("SELECT video_status, COUNT(*) as cnt FROM shots GROUP BY video_status ORDER BY cnt DESC"):
        bar = "#" * row["cnt"]
        print(f"    {row['video_status']:12s}  {row['cnt']:3d}  {bar}")

    print("\n  Priority:")
    for row in conn.execute("SELECT priority, COUNT(*) as cnt FROM shots GROUP BY priority ORDER BY cnt DESC"):
        print(f"    {row['priority']:12s}  {row['cnt']:3d}")

    print("\n  Clusters:")
    for row in conn.execute("SELECT scene_cluster_id, COUNT(*) as cnt FROM shots GROUP BY scene_cluster_id ORDER BY scene_cluster_id"):
        print(f"    {row['scene_cluster_id']:20s}  {row['cnt']:3d}")

    conn.close()
    print()


def cmd_image_row(shot_id):
    """Generate image for a single shot."""
    from app.db.connection import init_db
    from app.db.manifest_sync import import_csv

    init_db()
    import_csv()

    print(f"\n  Image Worker — Single Row: {shot_id}")
    print(f"  {'='*40}\n")

    from app.workers.image_worker import run
    run(single_row=shot_id)


def cmd_video_row(shot_id):
    """Generate video for a single shot."""
    from app.db.connection import init_db
    from app.db.manifest_sync import import_csv

    init_db()
    import_csv()

    print(f"\n  Video Worker — Single Row: {shot_id}")
    print(f"  {'='*40}\n")

    from app.workers.video_worker import run
    run(single_row=shot_id)


def cmd_server():
    """Start the FastAPI dashboard server."""
    from app.core.config import API_HOST, API_PORT

    print(f"\n  AI Video Factory Dashboard")
    print(f"  http://{API_HOST}:{API_PORT}")
    print(f"  Press Ctrl+C to stop\n")

    import uvicorn
    uvicorn.run(
        "app.api.main:app",
        host=API_HOST,
        port=API_PORT,
        reload=False,
        log_level="info",
    )


def get_arg_value(args, flag):
    """Get the value after a flag, or None."""
    if flag in args:
        idx = args.index(flag)
        if idx + 1 < len(args):
            return args[idx + 1]
    return None


def main():
    args = sys.argv[1:]

    if "--import-csv" in args:
        cmd_import()
    elif "--reset-db" in args:
        cmd_reset()
    elif "--status" in args:
        cmd_status()
    elif "--image-row" in args:
        shot_id = get_arg_value(args, "--image-row")
        if not shot_id:
            print("Usage: python run.py --image-row <shot_id>")
            sys.exit(1)
        cmd_image_row(shot_id)
    elif "--video-row" in args:
        shot_id = get_arg_value(args, "--video-row")
        if not shot_id:
            print("Usage: python run.py --video-row <shot_id>")
            sys.exit(1)
        cmd_video_row(shot_id)
    elif "--help" in args or "-h" in args:
        print(__doc__)
    else:
        cmd_server()


if __name__ == "__main__":
    main()
