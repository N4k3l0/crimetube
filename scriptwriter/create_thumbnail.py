#!/usr/bin/env python3
"""
create_thumbnail.py — Generate YouTube thumbnail base image from a script

Flow:
  1. LLM reads script → outputs thumbnail brief (scene concept, image prompt, text labels)
  2. Image model generates base image from brief
  3. Open base image in Canva → add text labels manually (60 seconds)

Usage:
  python3 scriptwriter/create_thumbnail.py --project kitkat_heist_project/
  python3 scriptwriter/create_thumbnail.py --project kitkat_heist_project/ --brief-only
"""

import sys
import os
import json
import argparse
import pathlib

SCRIPTWRITER_DIR = pathlib.Path(__file__).parent.resolve()
PROJECT_ROOT = SCRIPTWRITER_DIR.parent


# ─── LLM call ────────────────────────────────────────────────────────────────

async def _call_claude_async(system_prompt, user_msg):
    from claude_agent_sdk import query, ClaudeAgentOptions, ResultMessage, AssistantMessage
    old_val = os.environ.pop("CLAUDECODE", None)
    try:
        result = ""
        longest_text = ""
        async for message in query(
            prompt=user_msg,
            options=ClaudeAgentOptions(
                allowed_tools=[],
                disallowed_tools=["Write", "Edit", "NotebookEdit", "Bash"],
                system_prompt=system_prompt,
            ),
        ):
            if isinstance(message, ResultMessage):
                result = message.result
            elif isinstance(message, AssistantMessage):
                for block in getattr(message, "content", []):
                    if hasattr(block, "text") and block.text:
                        if len(block.text) > len(longest_text):
                            longest_text = block.text
        return result if result else longest_text
    finally:
        if old_val is not None:
            os.environ["CLAUDECODE"] = old_val


def _call_claude(system_prompt, user_msg):
    import anyio
    return anyio.run(_call_claude_async, system_prompt, user_msg)


# ─── Step 1: Generate thumbnail brief ────────────────────────────────────────

THUMBNAIL_BRIEF_PROMPT = """You are a YouTube thumbnail designer for true crime documentary channels.

Your job: read the script and design ONE thumbnail that tells the story in a single image.

The thumbnail style is:
- 3D rendered colored mannequin figures (NOT white faceless — full colored)
- The PROTAGONIST/SUBJECT wears a BOLD RED suit with a smooth red head (no facial features)
- Supporting characters wear contrasting colors — dark navy suits, black tactical gear, blue uniforms
- Clean bright background — white floors, minimal architecture, maximum contrast
- Dramatic camera angle — high angle, low angle, over-the-edge, never boring eye-level
- The composition tells the ENTIRE story concept in one frame
- 1-3 bold text labels identify who's who (e.g. "SPY", "CIA", "POLICE", "$18.9M")
  These will be added manually in Canva — just specify what they should say and roughly where

RULES:
- Pick the single most dramatic/impossible/absurd moment from the story
- The thumbnail must make someone scrolling YouTube STOP and click
- Show the CONTRAST — the criminal vs the system, the small vs the large
- No text in the image prompt — text labels are added in Canva afterward

OUTPUT FORMAT (JSON only, no prose):
{
  "concept": "one sentence describing the thumbnail scene",
  "image_prompt": "the full prompt for the image model — describe the scene with colored 3D figures, environment, camera angle, lighting. NO text.",
  "labels": [
    {"text": "LABEL", "color": "red|green|black", "placement": "above the red figure's head | on the truck body | above the blue figures"},
    ...
  ],
  "aspect_ratio": "16:9"
}"""


def generate_thumbnail_brief(script_text):
    """Read the script and output a thumbnail design brief."""
    print("  Generating thumbnail brief...", flush=True)

    user_msg = (
        "Read this script and design a YouTube thumbnail for it.\n\n"
        f"SCRIPT:\n\n{script_text}"
    )

    raw = _call_claude(THUMBNAIL_BRIEF_PROMPT, user_msg)

    # Parse JSON
    text = raw.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[1] if "\n" in text else text[3:]
        if text.endswith("```"):
            text = text[:-3]
        text = text.strip()
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1:
        text = text[start:end + 1]

    try:
        brief = json.loads(text)
        print(f"  Concept: {brief.get('concept', '')}", flush=True)
        print(f"  Labels: {[l['text'] for l in brief.get('labels', [])]}", flush=True)
        return brief
    except json.JSONDecodeError:
        print(f"  ERROR: Failed to parse brief JSON", file=sys.stderr)
        print(f"  Raw: {raw[:500]}", file=sys.stderr)
        return None


# ─── Step 2: Generate base image ─────────────────────────────────────────────

def generate_base_image(brief, project_dir):
    """Generate the base thumbnail image using genaipro."""
    project_dir = pathlib.Path(project_dir)
    print("  Generating base image...", flush=True)

    prompt = brief["image_prompt"]
    aspect_ratio = brief.get("aspect_ratio", "16:9")

    ar_map = {
        "16:9": "IMAGE_ASPECT_RATIO_LANDSCAPE",
        "9:16": "IMAGE_ASPECT_RATIO_PORTRAIT",
        "1:1": "IMAGE_ASPECT_RATIO_SQUARE",
    }
    ar = ar_map.get(aspect_ratio, "IMAGE_ASPECT_RATIO_LANDSCAPE")

    sys.path.insert(0, str(PROJECT_ROOT / "ai_video_factory"))
    from app.workers.api_client import GenAIProClient
    from app.core.config import GENAIPRO_API_KEY

    client = GenAIProClient(GENAIPRO_API_KEY)

    try:
        result = client.start_create_image(prompt, ar, number_of_images=1)
        task_id = result["task_id"]
        print(f"  Task submitted: {task_id}", flush=True)

        poll_result = client.poll_task(task_id, max_wait=600)
        if poll_result["status"] == "completed":
            file_urls = poll_result.get("file_urls", [])
            if not file_urls:
                file_url = poll_result.get("file_url", "")
                file_urls = [file_url] if file_url else []

            if file_urls:
                output_path = project_dir / "thumbnail_base.png"
                client.download_file(file_urls[0], output_path)
                print(f"  Base image saved: {output_path}", flush=True)
                return output_path
            else:
                print("  ERROR: No file URLs in response", file=sys.stderr)
                return None
        else:
            print(f"  ERROR: Generation failed: {poll_result.get('error', 'unknown')}", file=sys.stderr)
            return None
    except Exception as e:
        print(f"  ERROR: {e}", file=sys.stderr)
        return None


# ─── Main ─────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Generate YouTube thumbnail base image from script")
    parser.add_argument("--project", required=True, help="Project directory")
    parser.add_argument("--brief-only", action="store_true", help="Only generate the brief, don't render")
    parser.add_argument("--regenerate", action="store_true", help="Regenerate base image even if it exists")
    args = parser.parse_args()

    project_dir = pathlib.Path(args.project).resolve()
    script_path = project_dir / "script.txt"

    if not script_path.exists():
        script_path = project_dir / "draft_final.md"
    if not script_path.exists():
        print(f"ERROR: No script found in {project_dir}", file=sys.stderr)
        sys.exit(1)

    script_text = script_path.read_text(encoding="utf-8")
    print(f"Script: {len(script_text.split())} words from {script_path.name}")

    # Step 1: Generate brief
    brief_path = project_dir / "thumbnail_brief.json"
    if brief_path.exists() and not args.regenerate:
        print(f"  Loading existing brief from {brief_path.name}")
        brief = json.loads(brief_path.read_text(encoding="utf-8"))
    else:
        brief = generate_thumbnail_brief(script_text)
        if not brief:
            sys.exit(1)
        brief_path.write_text(json.dumps(brief, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"  Brief saved: {brief_path}")

    if args.brief_only:
        print(f"\n  Brief only — stopping here.")
        print(f"  Concept: {brief.get('concept', '')}")
        print(f"  Prompt: {brief.get('image_prompt', '')[:200]}...")
        print(f"  Labels for Canva:")
        for l in brief.get("labels", []):
            print(f"    - \"{l['text']}\" ({l['color']} badge) → {l.get('placement', 'position TBD')}")
        return

    # Step 2: Generate base image
    base_path = project_dir / "thumbnail_base.png"
    if base_path.exists() and not args.regenerate:
        print(f"  Base image exists: {base_path}")
    else:
        base_path = generate_base_image(brief, project_dir)
        if not base_path:
            print("ERROR: Base image generation failed", file=sys.stderr)
            sys.exit(1)

    # Done — text labels added in Canva
    print(f"\n  Done.")
    print(f"  Base image: {base_path}")
    print(f"  Labels to add in Canva:")
    for l in brief.get("labels", []):
        print(f"    - \"{l['text']}\" ({l['color']} badge) → {l.get('placement', 'position TBD')}")


if __name__ == "__main__":
    main()
