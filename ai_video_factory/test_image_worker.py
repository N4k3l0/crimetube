"""
Test image worker with a single shot
"""
from app.workers.image_worker import run

print("[TEST] Running image worker in single-row debug mode...")
print("[TEST] Generating shot ID: 003")
print()

# Run worker on shot 003
run(single_row="003", dry_run=False)

print()
print("[TEST] Complete! Check the images directory and database.")
