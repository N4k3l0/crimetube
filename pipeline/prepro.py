"""
Pre-Production Runner — True Crime Video Factory

Single command that chains the entire pre-production pipeline:
    script.txt → beat extraction → validation → prompt resolution

Usage:
    python prepro.py script.txt                  # full pipeline
    python prepro.py script.txt --act I          # single act only
    python prepro.py script.txt --validate-only  # stop after validation
    python prepro.py script.txt --dry-run        # preview beats, no writes
    python prepro.py script.txt --skip-extract   # skip beat extraction, just validate + resolve

Steps:
    1. Beat extraction:  script.txt → manifest.csv (skeleton)
    2. Validation:       manifest.csv checked against enums + cast + locations
    3. Prompt resolution: manifest.csv rows → resolved image + video prompts

After this completes, the manifest is ready for:
    python pipeline_runner.py --images
    python pipeline_runner.py --videos
"""

import subprocess
import sys
import os
from pathlib import Path

PROJECT_DIR = Path(__file__).parent


def run_step(label, cmd, allow_fail=False):
    """Run a pipeline step and report result."""
    print(f"\n{'='*60}")
    print(f"  STEP: {label}")
    print(f"{'='*60}\n")

    result = subprocess.run(
        cmd,
        cwd=str(PROJECT_DIR),
        capture_output=False,
    )

    if result.returncode != 0 and not allow_fail:
        print(f"\n  FAILED: {label} (exit code {result.returncode})")
        print(f"  Fix the errors above, then re-run.")
        sys.exit(result.returncode)

    return result.returncode


def main():
    args = sys.argv[1:]

    # Parse arguments
    script_file = None
    act_filter = None
    validate_only = '--validate-only' in args
    dry_run = '--dry-run' in args
    skip_extract = '--skip-extract' in args

    if '--act' in args:
        idx = args.index('--act')
        if idx + 1 < len(args):
            act_filter = args[idx + 1]

    # Find script file argument (first arg that doesn't start with --)
    for arg in args:
        if not arg.startswith('--') and arg != act_filter:
            script_file = arg
            break

    # Header
    print("\n" + "="*60)
    print("  TRUE CRIME VIDEO FACTORY — Pre-Production")
    print("="*60)

    # ─── Step 1: Beat Extraction ──────────────────────────────────────────
    if not skip_extract:
        if not script_file:
            print("\nUsage: python prepro.py <script.txt> [options]")
            print("\nOptions:")
            print("  --act I            Process single act only")
            print("  --validate-only    Stop after validation")
            print("  --dry-run          Preview beats without writing CSV")
            print("  --skip-extract     Skip extraction, just validate + resolve")
            sys.exit(1)

        script_path = PROJECT_DIR / script_file
        if not script_path.exists():
            print(f"\nERROR: Script not found: {script_path}")
            sys.exit(1)

        # Build beat_extractor command
        extract_cmd = [sys.executable, str(PROJECT_DIR / 'beat_extractor.py')]
        if act_filter:
            extract_cmd.extend(['--act', act_filter])
        if dry_run:
            extract_cmd.append('--dry-run')

        run_step("Cluster Extraction (script → cluster-structured manifest)", extract_cmd)

        if dry_run:
            print("\n  Dry run complete. No files written.")
            sys.exit(0)

        print("\n  Cluster extraction complete.")
        print("  REVIEW manifest.csv now and fill in:")
        print("    - location_tag, cast_tags for each row")
        print("    - cluster_purpose (dramatic intent for each cluster)")
        print("    - visual_payoff (what truth lands in each shot)")
        print("    - character_state, guidebook_state, camp_state")
        print("    - content_prompt and video_prompt (replace [TODO] placeholders)")
        print("\n  Then re-run with --skip-extract to validate and resolve.")
        sys.exit(0)

    # ─── Step 2: Validation ───────────────────────────────────────────────
    validate_cmd = [sys.executable, str(PROJECT_DIR / 'prompt_resolver.py'), '--validate-only']
    rc = run_step("Validation (enums + cast + locations)", validate_cmd, allow_fail=True)

    if rc != 0:
        print("\n  Validation found errors.")
        print("  Fix the issues above in manifest.csv, then re-run.")
        if validate_only:
            sys.exit(1)
        print("  Continuing to resolution despite errors...\n")

    if validate_only:
        print("\n  Validation complete. Stopping here (--validate-only).")
        sys.exit(0 if rc == 0 else 1)

    # ─── Step 3: Prompt Resolution ────────────────────────────────────────
    resolve_cmd = [sys.executable, str(PROJECT_DIR / 'prompt_resolver.py')]
    run_step("Prompt Resolution (two-pass: image maximal + video lean)", resolve_cmd)

    # ─── Summary ──────────────────────────────────────────────────────────
    print("\n" + "="*60)
    print("  PRE-PRODUCTION COMPLETE")
    print("="*60)
    print()
    print("  Manifest is resolved and ready for generation.")
    print()
    print("  Next steps:")
    print("    1. Preview the queue:")
    print("       python pipeline_runner.py --images --dry-run")
    print()
    print("    2. Generate images:")
    print("       python pipeline_runner.py --images")
    print()
    print("    3. Generate videos:")
    print("       python pipeline_runner.py --videos")
    print()
    print("    Or run both sequentially:")
    print("       python pipeline_runner.py --both")
    print()


if __name__ == "__main__":
    main()
