#!/usr/bin/env python3
"""
compile.py — Post-production pipeline: voiceover + scene config + Remotion render

Flow:
  Phase 1: Parse script → generate TTS audio per beat → timing.json
  Phase 2: Read manifest + timing → extract key facts → scene_config.json
  Phase 3: Call Remotion render (if Node.js + Remotion installed)

Usage:
  python3 pipeline/compile.py --project kitkat_heist_project/
  python3 pipeline/compile.py --project kitkat_heist_project/ --music path/to/track.mp3
  python3 pipeline/compile.py --project kitkat_heist_project/ --voiceover-only
  python3 pipeline/compile.py --project kitkat_heist_project/ --config-only
"""

import sys
import os
import re
import json
import csv
import argparse
import subprocess
import pathlib

PIPELINE_DIR = pathlib.Path(__file__).parent.resolve()
PROJECT_ROOT = PIPELINE_DIR.parent


# ─── Config ───────────────────────────────────────────────────────────────────

# ai33pro TTS config
def _ai33_key():
    val = os.environ.get("AI33_API_KEY")
    if val:
        return val
    try:
        import secrets_local
        return getattr(secrets_local, "AI33_API_KEY", "")
    except Exception:
        return ""


AI33_API_KEY = _ai33_key()
AI33_TTS_VOICE = os.environ.get("AI33_TTS_VOICE", "uju3wxzG5OhpWcoi3SMy")
AI33_TTS_MODEL = os.environ.get("AI33_TTS_MODEL", "eleven_multilingual_v2")

# Compilation defaults
TRIM_START_OFFSET = 0.5       # Skip first 0.5s of Veo clips (settling period)
MUSIC_VOLUME_SPEECH = 0.15    # Music volume during narration
MUSIC_VOLUME_GAPS = 0.80      # Music volume during quiet beats
DUCK_CROSSFADE = 0.8          # Seconds for music volume transitions
MAX_OVERLAYS = 20             # Maximum text overlays per video
FPS = 30
WIDTH = 1920
HEIGHT = 1080


# ─── LLM call ────────────────────────────────────────────────────────────────

# compile.py runs scene-config extraction (max 20 key facts) and audio planning —
# structured extraction with little judgment. Haiku is fast and cheap enough for this.
COMPILE_MODEL = "claude-haiku-4-5-20251001"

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
                model=COMPILE_MODEL,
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


# ─── Phase 1: Voiceover Generation ───────────────────────────────────────────

def parse_script_beats(script_text):
    """Parse script.txt into beats: [(timestamp_str, timestamp_s, text), ...]
    Handles [M:SS] markers, quiet beats, and stage directions."""
    beats = []
    lines = script_text.strip().splitlines()

    for line in lines:
        line = line.strip()
        if not line:
            continue

        # Skip ACT headers, title, metadata
        if line.startswith("ACT ") or line.startswith("# ") or line.startswith("### "):
            continue
        if line.startswith("---"):
            continue

        # Quiet beat
        quiet_match = re.match(r'\[(\d+:\d+)\]\s*\[QUIET BEAT\s*[—–-]\s*(\d+)\s*seconds?\]', line, re.IGNORECASE)
        if quiet_match:
            ts_str = quiet_match.group(1)
            duration = int(quiet_match.group(2))
            parts = ts_str.split(":")
            ts_s = int(parts[0]) * 60 + int(parts[1])
            beats.append({
                "timestamp": ts_str,
                "timestamp_s": ts_s,
                "text": "",
                "type": "quiet_beat",
                "duration_s": duration,
            })
            continue

        # Regular beat with timestamp
        ts_match = re.match(r'\[(\d+:\d+)\]\s*(.*)', line)
        if ts_match:
            ts_str = ts_match.group(1)
            text = ts_match.group(2).strip()
            if not text:
                continue
            # Skip stage directions like [SPIKE], [ANCHOR], etc.
            if text.startswith("[") and text.endswith("]"):
                continue
            parts = ts_str.split(":")
            ts_s = int(parts[0]) * 60 + int(parts[1])
            beats.append({
                "timestamp": ts_str,
                "timestamp_s": ts_s,
                "text": text,
                "type": "narration",
            })

    return beats


def generate_voiceover(beats, project_dir, voice_id=None):
    """Generate TTS audio for each narration beat."""
    from tts_client import TTSClient

    audio_dir = project_dir / "audio"
    audio_dir.mkdir(exist_ok=True)

    voice = voice_id or AI33_TTS_VOICE
    if not voice:
        print("ERROR: No voice ID set. Use --voice or set AI33_TTS_VOICE env var.", file=sys.stderr)
        sys.exit(1)

    client = TTSClient(AI33_API_KEY, voice, AI33_TTS_MODEL)
    timing = {}

    narration_beats = [b for b in beats if b["type"] == "narration"]
    print(f"  Generating voiceover for {len(narration_beats)} beats...", flush=True)

    for i, beat in enumerate(narration_beats):
        ts = beat["timestamp"].replace(":", "")
        output_path = audio_dir / f"beat_{ts}.mp3"

        if output_path.exists() and output_path.stat().st_size > 100:
            # Already generated — measure duration
            duration = client.get_audio_duration(output_path)
            print(f"  [{i+1}/{len(narration_beats)}] {beat['timestamp']} — exists ({duration:.1f}s)", flush=True)
        else:
            print(f"  [{i+1}/{len(narration_beats)}] {beat['timestamp']} — generating...", flush=True)
            try:
                client.generate(beat["text"], output_path)
                duration = client.get_audio_duration(output_path)
                print(f"    Done ({duration:.1f}s)", flush=True)
            except Exception as e:
                print(f"    ERROR: {e}", file=sys.stderr, flush=True)
                duration = len(beat["text"].split()) / 2.5  # Estimate ~150 wpm
                timing[beat["timestamp"]] = {
                    "file": str(output_path.relative_to(project_dir)),
                    "duration_s": duration,
                    "text": beat["text"],
                    "error": str(e),
                }
                continue

        timing[beat["timestamp"]] = {
            "file": str(output_path.relative_to(project_dir)),
            "duration_s": round(duration, 2),
            "text": beat["text"],
        }

    # Save timing map
    timing_path = audio_dir / "timing.json"
    timing_path.write_text(json.dumps(timing, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"  Timing saved: {timing_path} ({len(timing)} beats)", flush=True)

    # Concatenate all beats into narration_full.mp3
    concat_voiceover(timing, beats, project_dir)

    return timing


def concat_voiceover(timing, beats, project_dir):
    """Concatenate individual beat audio files into narration_full.mp3"""
    audio_dir = project_dir / "audio"
    output = audio_dir / "narration_full.mp3"

    # Build ordered list of audio files (including silent gaps for quiet beats)
    audio_files = []
    for beat in beats:
        if beat["type"] == "narration" and beat["timestamp"] in timing:
            t = timing[beat["timestamp"]]
            if "error" not in t:
                audio_files.append(project_dir / t["file"])
        # Quiet beats would need silence injection — handled by Remotion

    if not audio_files:
        print("  No audio files to concatenate", flush=True)
        return

    # Try ffmpeg concat
    try:
        concat_list = audio_dir / "concat_list.txt"
        with open(concat_list, "w") as f:
            for af in audio_files:
                f.write(f"file '{af}'\n")
        subprocess.run(
            [_find_ffmpeg(), "-y", "-f", "concat", "-safe", "0", "-i", str(concat_list),
             "-c", "copy", str(output)],
            capture_output=True, timeout=120
        )
        if output.exists():
            print(f"  Full narration: {output} ({output.stat().st_size // 1024}KB)", flush=True)
            return
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass

    # Fallback: pydub
    try:
        from pydub import AudioSegment
        combined = AudioSegment.empty()
        for af in audio_files:
            combined += AudioSegment.from_mp3(str(af))
        combined.export(str(output), format="mp3")
        print(f"  Full narration (pydub): {output} ({output.stat().st_size // 1024}KB)", flush=True)
    except ImportError:
        print("  WARNING: ffmpeg and pydub not available — skipping concatenation", flush=True)


# ─── Phase 2: Scene Config Generation ─────────────────────────────────────────

def load_manifest(project_dir):
    """Load manifest_v2.csv as list of dicts."""
    manifest_path = project_dir / "manifest_v2.csv"
    if not manifest_path.exists():
        print(f"ERROR: manifest not found: {manifest_path}", file=sys.stderr)
        return []
    with open(manifest_path, "r") as f:
        return list(csv.DictReader(f))


def _build_shot_log(manifest_rows):
    """Build a compact shot log for the editorial LLM — one line per clip."""
    entries = []
    for row in manifest_rows:
        vf = row.get("video_file", "")
        if not vf:
            continue
        source = f"videos/{vf.split('/')[-1]}" if "/" in vf else f"videos/{vf}"
        entries.append({
            "id": row.get("id", ""),
            "source": source,
            "cluster": row.get("scene_cluster_id", ""),
            "timestamp": row.get("timestamp", ""),
            "shot_role": row.get("shot_role", ""),
            "location": row.get("location_tag", ""),
            "beat_text": row.get("beat_text", "")[:100],
            "motion": row.get("motion_intensity", ""),
            "camera": row.get("camera_move", ""),
            "usable": row.get("usable", "1"),
        })
    return entries


def generate_music(project_dir, beats, timing):
    """LLM plans mood-matched music per act, then ai33pro generates instrumental tracks."""
    music_dir = project_dir / "audio" / "music"
    music_dir.mkdir(parents=True, exist_ok=True)

    music_plan_path = music_dir / "music_plan.json"
    if music_plan_path.exists():
        plan = json.loads(music_plan_path.read_text(encoding="utf-8"))
        print(f"  Loading existing music plan: {len(plan.get('tracks', []))} tracks", flush=True)
    else:
        print("  Planning music from script...", flush=True)
        script_path = project_dir / "script.txt"
        script_text = script_path.read_text(encoding="utf-8") if script_path.exists() else ""

        music_system = """You are a music supervisor for a true crime documentary. Plan the background music.

RULES:
- Generate as many instrumental tracks as the script's emotional arc demands — every distinct mood shift gets its own track
- Tracks will be played sequentially, crossfading between them at mood transitions
- Describe the mood, tempo, instruments, and feeling — NOT lyrics (these are instrumental)
- Each track covers a specific time range in the documentary
- Keep descriptions specific and cinematic: "Dark minimal piano with distant sub-bass pulses, slow tempo, sparse — the sound of watching and waiting" NOT "sad music"
- If a mood repeats later in the script (e.g. tension returns in Act IV), generate a NEW track for it — don't reuse the earlier one. The instrumentation can echo the earlier mood but should feel like a progression.

Return ONLY valid JSON:
{
  "tracks": [
    {
      "idea": "Dark atmospheric tension, sparse piano notes over deep sub-bass drone, minimal percussion, cold and clinical — surveillance footage feeling",
      "title": "The Setup",
      "start_s": 0,
      "end_s": 240,
      "mood": "tension"
    },
    ...
  ]
}"""

        # Build timing reference
        running_time = 0.0
        timing_ref = []
        for beat in beats:
            if beat["type"] == "narration" and beat["timestamp"] in timing:
                dur = timing[beat["timestamp"]]["duration_s"]
                timing_ref.append(f"[{running_time:.1f}s] {beat['text'][:80]}")
                running_time += dur
            elif beat["type"] == "quiet_beat":
                running_time += beat["duration_s"]

        user_msg = (
            f"Plan background music for this {running_time/60:.0f}-minute documentary.\n\n"
            f"TIMING REFERENCE:\n" + "\n".join(timing_ref) +
            f"\n\nFULL SCRIPT:\n\n{script_text}"
        )

        raw = _call_claude(music_system, user_msg)
        text = raw.strip()
        if text.startswith("```"):
            text = text.split("\n", 1)[1] if "\n" in text else text[3:]
            if text.endswith("```"):
                text = text[:-3]
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end != -1:
            text = text[start:end + 1]
        try:
            plan = json.loads(text)
        except json.JSONDecodeError:
            print("  WARNING: Music planning failed — no background music", flush=True)
            return []

        music_plan_path.write_text(json.dumps(plan, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"  Music plan: {len(plan.get('tracks', []))} tracks", flush=True)

    # Generate the music tracks
    from tts_client import TTSClient
    client = TTSClient(AI33_API_KEY, AI33_TTS_VOICE, AI33_TTS_MODEL)

    music_tracks = []
    for i, track in enumerate(plan.get("tracks", [])):
        filename = f"track_{i:02d}_{track.get('mood', 'unknown')}.mp3"
        filepath = music_dir / filename
        if filepath.exists() and filepath.stat().st_size > 10000:
            print(f"  Track {i} ({track.get('title', '')}): exists — {filename}", flush=True)
        else:
            print(f"  Track {i} ({track.get('title', '')}): generating — {track['idea'][:60]}...", flush=True)
            try:
                client.generate_music(
                    idea=track["idea"],
                    output_path=filepath,
                    title=track.get("title", f"Track {i}"),
                    instrumental=True,
                )
                print(f"    Done", flush=True)
            except Exception as e:
                print(f"    ERROR: {e}", flush=True)
                continue

        music_tracks.append({
            "file": f"audio/music/{filename}",
            "start_s": track.get("start_s", 0),
            "end_s": track.get("end_s", 300),
            "mood": track.get("mood", ""),
            "title": track.get("title", ""),
        })

    print(f"  Music generated: {len(music_tracks)} tracks", flush=True)
    return music_tracks


def generate_sfx(project_dir, beats, timing):
    """LLM plans SFX, then ai33pro generates them. Returns (ambient_beds, sfx_list)."""
    sfx_dir = project_dir / "audio" / "sfx"
    sfx_dir.mkdir(parents=True, exist_ok=True)

    # Check if SFX already generated
    sfx_plan_path = sfx_dir / "sfx_plan.json"
    if sfx_plan_path.exists():
        plan = json.loads(sfx_plan_path.read_text(encoding="utf-8"))
        print(f"  Loading existing SFX plan: {len(plan.get('ambient', []))} ambient, {len(plan.get('spot', []))} spot", flush=True)
    else:
        # LLM plans the SFX
        print("  Planning SFX from script...", flush=True)
        script_path = project_dir / "script.txt"
        script_text = script_path.read_text(encoding="utf-8") if script_path.exists() else ""

        # Build timing reference
        running_time = 0.0
        timing_ref = []
        for beat in beats:
            if beat["type"] == "narration" and beat["timestamp"] in timing:
                dur = timing[beat["timestamp"]]["duration_s"]
                timing_ref.append(f"[{running_time:.1f}s] {beat['text'][:80]}")
                running_time += dur
            elif beat["type"] == "quiet_beat":
                running_time += beat["duration_s"]

        sfx_system = """You are a sound designer for a documentary. Plan the sound effects needed.

TWO TYPES:
1. AMBIENT BEDS — continuous background loops per location. Highway traffic, office hum, warehouse echo, courtroom murmur, rain, crowd noise. These run UNDER the voiceover at low volume (0.05-0.10) and provide continuity across cuts. Generate as LOOPING sounds (loop: true), 10-15 seconds each. Every distinct location in the script should have its own ambient bed.

2. SPOT SFX — single punctuation sounds at specific moments. Door slam, paper shuffle, car engine, zip tie cinch, phone notification. These play ONCE at a specific timestamp. 2-5 seconds each. Include as many as the script's action demands — every physical action that the audience should hear.

RULES:
- One ambient bed per distinct location in the script
- Spot SFX for every significant physical action (not every sentence — just the ones that carry weight)
- Ambient prompts should be subtle background textures, not dramatic
- Spot SFX should be realistic, not cinematic whooshes

Return ONLY valid JSON:
{
  "ambient": [
    {"prompt": "Subtle highway traffic with distant cars passing, wind", "location": "HIGHWAY", "start_s": 0, "end_s": 60, "volume": 0.07, "duration_seconds": 12, "loop": true},
    ...
  ],
  "spot": [
    {"prompt": "Single car door slamming shut on gravel", "timestamp_s": 15.0, "volume": 0.25, "duration_seconds": 3},
    ...
  ]
}"""

        user_msg = (
            f"Plan sound effects for this documentary.\n\n"
            f"TIMING REFERENCE:\n" + "\n".join(timing_ref[:50]) +
            f"\n\nFULL SCRIPT:\n\n{script_text}"
        )

        raw = _call_claude(sfx_system, user_msg)
        text = raw.strip()
        if text.startswith("```"):
            text = text.split("\n", 1)[1] if "\n" in text else text[3:]
            if text.endswith("```"):
                text = text[:-3]
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end != -1:
            text = text[start:end + 1]
        try:
            plan = json.loads(text)
        except json.JSONDecodeError:
            print("  WARNING: SFX planning failed — no SFX", flush=True)
            return [], []

        sfx_plan_path.write_text(json.dumps(plan, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"  SFX plan: {len(plan.get('ambient', []))} ambient, {len(plan.get('spot', []))} spot", flush=True)

    # Generate the audio files
    from tts_client import TTSClient
    client = TTSClient(AI33_API_KEY, AI33_TTS_VOICE, AI33_TTS_MODEL)

    ambient_beds = []
    for i, amb in enumerate(plan.get("ambient", [])):
        filename = f"ambient_{i:02d}_{amb.get('location', 'unknown').lower()}.mp3"
        filepath = sfx_dir / filename
        if filepath.exists() and filepath.stat().st_size > 100:
            print(f"  Ambient {i}: exists — {filename}", flush=True)
        else:
            print(f"  Ambient {i}: generating — {amb['prompt'][:60]}...", flush=True)
            try:
                client.generate_sfx(
                    amb["prompt"],
                    filepath,
                    duration_seconds=amb.get("duration_seconds", 12),
                    loop=amb.get("loop", True),
                )
                print(f"    Done", flush=True)
            except Exception as e:
                print(f"    ERROR: {e}", flush=True)
                continue

        ambient_beds.append({
            "file": f"audio/sfx/{filename}",
            "start_s": amb.get("start_s", 0),
            "end_s": amb.get("end_s", 60),
            "volume": amb.get("volume", 0.07),
        })

    sfx_list = []
    for i, sfx in enumerate(plan.get("spot", [])):
        filename = f"spot_{i:02d}.mp3"
        filepath = sfx_dir / filename
        if filepath.exists() and filepath.stat().st_size > 100:
            print(f"  Spot SFX {i}: exists — {filename}", flush=True)
        else:
            print(f"  Spot SFX {i}: generating — {sfx['prompt'][:60]}...", flush=True)
            try:
                client.generate_sfx(
                    sfx["prompt"],
                    filepath,
                    duration_seconds=sfx.get("duration_seconds", 3),
                    loop=False,
                )
                print(f"    Done", flush=True)
            except Exception as e:
                print(f"    ERROR: {e}", flush=True)
                continue

        sfx_list.append({
            "file": f"audio/sfx/{filename}",
            "timestamp_s": sfx.get("timestamp_s", 0),
            "volume": sfx.get("volume", 0.25),
        })

    print(f"  SFX generated: {len(ambient_beds)} ambient beds, {len(sfx_list)} spot effects", flush=True)
    return ambient_beds, sfx_list


def _fallback_naive_assembly(beats, timing, manifest_rows):
    """Fallback: divide narration evenly across clips if LLM editorial fails."""
    scenes = []
    shots_by_ts = {}
    for row in manifest_rows:
        ts = row.get("timestamp", "")
        if ts not in shots_by_ts:
            shots_by_ts[ts] = []
        shots_by_ts[ts].append(row)

    for beat in beats:
        if beat["type"] == "quiet_beat":
            scenes.append({"type": "quiet_beat", "duration_s": beat["duration_s"]})
            continue
        ts = beat["timestamp"]
        if ts not in timing:
            continue
        dur = timing[ts]["duration_s"]
        clips = shots_by_ts.get(ts, [])
        if not clips:
            continue
        clip_dur = max(2.0, dur / len(clips))
        for clip in clips:
            vf = clip.get("video_file", "")
            if not vf:
                continue
            source = f"videos/{vf.split('/')[-1]}" if "/" in vf else f"videos/{vf}"
            scenes.append({"type": "media", "source": source, "duration_s": round(clip_dur, 2)})
    scenes.append({"type": "end_screen", "duration_s": 20.0})
    return scenes


EDITORIAL_SYSTEM_PROMPT = """You are a documentary film editor. You receive a narration timeline (beats with durations) and a shot log (all available video clips with metadata). Your job is to build the final cut — deciding which clip plays over which narration beat, for how long, and in what order.

EDITORIAL RULES:
1. PACING FROM NARRATION ENERGY:
   - Action narration (heist, escape, confrontation) → fast cuts, 1.5-2.5 seconds per clip
   - Emotional narration (cost, loss, quiet realization) → long holds, 4-6 seconds per clip
   - Investigation/institutional narration → medium pacing, 2.5-3.5 seconds per clip
   - Dramatic one-line sentences ("Gone.", "Nothing happened.") → 2-3 seconds, let them breathe

2. CLIP REUSE:
   - When narration returns to a location seen earlier, REUSE establishing shots from the earlier cluster
   - When narration references a person introduced earlier, REUSE their character shots
   - Reused clips should be marked with "reuse": true so the renderer knows
   - Don't reuse the same clip twice within 60 seconds

3. SHOT SEQUENCING within a beat:
   - Wide establisher first → medium action → close reaction (standard documentary coverage)
   - NEVER put two consecutive establish_wide shots back to back
   - NEVER put two consecutive close-ups back to back
   - Vary focal length: wide → medium → close → medium → wide

4. SKIP UNUSABLE CLIPS:
   - If a clip has "usable": "0", skip it entirely
   - If a beat has no usable clips, use a clip from the same location in a different cluster

5. MINIMUM 1.5 SECONDS per clip. MAXIMUM 8 seconds per clip.

6. Total duration of clips for each beat should approximately match the narration duration for that beat.

OUTPUT FORMAT — valid JSON only, no prose:
{
  "scenes": [
    {"type": "media", "source": "videos/001_1.mp4", "duration_s": 3.2, "shot_id": "001", "beat_timestamp": "0:00", "reuse": false},
    {"type": "quiet_beat", "duration_s": 3.0},
    ...
    {"type": "end_screen", "duration_s": 20.0}
  ]
}"""


def build_scene_config(beats, timing, manifest_rows, project_dir, music_path=None, args=None):
    """Build scene_config.json — editorial LLM pass for clip assembly, or base-video mode."""
    print("  Building scene config...", flush=True)

    title = project_dir.name.replace("_project", "").replace("_", " ").upper()

    # Skip editorial LLM pass if using base video
    if args and args.base_video:
        print("  Base video mode — skipping clip assembly", flush=True)
        scenes = []
    else:
        # Build shot log for the LLM
        shot_log = _build_shot_log(manifest_rows)
        print(f"  Shot log: {len(shot_log)} usable clips", flush=True)

        # Build narration timeline
        narration_timeline = []
        for beat in beats:
            if beat["type"] == "quiet_beat":
                narration_timeline.append({
                    "type": "quiet_beat",
                    "duration_s": beat["duration_s"],
                })
            elif beat["type"] == "narration" and beat["timestamp"] in timing:
                narration_timeline.append({
                    "type": "narration",
                    "timestamp": beat["timestamp"],
                    "duration_s": timing[beat["timestamp"]]["duration_s"],
                    "text": beat["text"][:150],
                })

        # LLM editorial pass
        user_msg = (
            f"Build the final cut for this documentary.\n\n"
            f"NARRATION TIMELINE ({len(narration_timeline)} beats):\n"
            f"{json.dumps(narration_timeline, indent=2)}\n\n"
            f"SHOT LOG ({len(shot_log)} clips available):\n"
            f"{json.dumps(shot_log, indent=2)}"
        )

        print("  Calling LLM for editorial decisions...", flush=True)
        raw = _call_claude(EDITORIAL_SYSTEM_PROMPT, user_msg)

        # Parse response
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
            editorial = json.loads(text)
            scenes = editorial.get("scenes", [])
            print(f"  Editorial pass: {len(scenes)} scenes", flush=True)
        except json.JSONDecodeError:
            print(f"  ERROR: Editorial LLM returned invalid JSON — falling back to naive assembly", flush=True)
            scenes = _fallback_naive_assembly(beats, timing, manifest_rows)

        # Validate — add end_screen if LLM didn't
        if not scenes or scenes[-1].get("type") != "end_screen":
            scenes.append({"type": "end_screen", "duration_s": 20.0})

    # Extract key facts for text overlays
    overlays = extract_key_facts(project_dir, beats, timing)

    # Generate music — mood-matched instrumental tracks per act
    if not music_path and not (args and args.no_music):
        music_tracks = generate_music(project_dir, beats, timing)
    else:
        music_tracks = []

    # Generate SFX — ambient beds + spot effects
    ambient_beds, sfx_list = generate_sfx(project_dir, beats, timing)

    # Build audio config
    audio_config = {
        "voiceover": "audio/narration_full.mp3",
        "voiceover_beats": "audio/timing.json",
        "music": str(music_path) if music_path else "",
        "music_tracks": music_tracks,
        "music_volume_during_speech": MUSIC_VOLUME_SPEECH,
        "music_volume_during_gaps": MUSIC_VOLUME_GAPS,
        "duck_crossfade_s": DUCK_CROSSFADE,
        "ambient_beds": ambient_beds,
        "sfx": sfx_list,
    }

    # Check for base video
    base_video = None
    if args and args.base_video:
        bv_path = pathlib.Path(args.base_video).resolve()
        if bv_path.exists():
            # Copy or symlink to public/
            base_video = f"base_video{bv_path.suffix}"
            print(f"  Base video: {bv_path.name} (skipping clip assembly)", flush=True)
        else:
            print(f"  WARNING: Base video not found: {bv_path}", file=sys.stderr)

    config = {
        "fps": FPS,
        "width": WIDTH,
        "height": HEIGHT,
        "title": title,
        "trim_start_offset": TRIM_START_OFFSET,
        "base_video": base_video,
        "scenes": scenes if not base_video else [],
        "audio": audio_config,
        "overlays": overlays,
    }

    # Save
    config_dir = project_dir / "compilation"
    config_dir.mkdir(exist_ok=True)
    config_path = config_dir / "scene_config.json"
    config_path.write_text(json.dumps(config, indent=2, ensure_ascii=False), encoding="utf-8")

    total_duration = sum(s.get("duration_s", 0) for s in scenes)
    print(f"  Scene config saved: {config_path}", flush=True)
    print(f"  {len(scenes)} scenes, {len(overlays)} overlays, ~{total_duration/60:.1f} min total", flush=True)

    return config


# ─── Key Fact Extraction ──────────────────────────────────────────────────────

def extract_key_facts(project_dir, beats, timing):
    """LLM extracts key facts from the script for text overlays."""
    script_path = project_dir / "script.txt"
    if not script_path.exists():
        return []

    print("  Extracting key facts for text overlays...", flush=True)
    script_text = script_path.read_text(encoding="utf-8")

    # Build timing reference so LLM knows when each beat plays
    timing_ref = []
    running_time = 0.0
    for beat in beats:
        if beat["type"] == "narration" and beat["timestamp"] in timing:
            dur = timing[beat["timestamp"]]["duration_s"]
            timing_ref.append(f"[{running_time:.1f}s] {beat['text'][:80]}")
            running_time += dur
        elif beat["type"] == "quiet_beat":
            running_time += beat["duration_s"]

    system_prompt = f"""You extract key facts from a documentary script for on-screen text overlays.

RULES:
- Maximum {MAX_OVERLAYS} overlays for the entire video
- Prioritize: dollar amounts, dates, character names on first appearance, dramatic numbers
- NOT every fact deserves screen time — only the ones the audience NEEDS to see
- Each overlay has: text (short, all caps), timestamp_s (when it appears), duration_s (2-3 seconds), type

TYPES:
- "counter" — for numbers that should animate/count up (dollar amounts, tonnage, years)
- "lower_third" — for character name introductions (name + title)
- "animated_text" — for dramatic text that appears with emphasis (dates, key phrases)

Return ONLY valid JSON array — no prose:
[
  {{"text": "SHORT TEXT", "timestamp_s": 25.0, "duration_s": 2.5, "type": "counter", "value": 18900000}},
  {{"text": "CHARACTER NAME", "timestamp_s": 48.0, "duration_s": 2.0, "type": "lower_third", "title": "Their Role"}},
  ...
]"""

    user_msg = (
        f"Extract key facts for on-screen overlays (max {MAX_OVERLAYS}).\n\n"
        f"TIMING REFERENCE (when each beat plays):\n"
        + "\n".join(timing_ref[:50])
        + f"\n\nFULL SCRIPT:\n\n{script_text}"
    )

    raw = _call_claude(system_prompt, user_msg)

    # Parse JSON array
    text = raw.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[1] if "\n" in text else text[3:]
        if text.endswith("```"):
            text = text[:-3]
        text = text.strip()
    start = text.find("[")
    end = text.rfind("]")
    if start != -1 and end != -1:
        text = text[start:end + 1]

    try:
        overlays = json.loads(text)
        # Enforce limit
        overlays = overlays[:MAX_OVERLAYS]
        print(f"  Extracted {len(overlays)} key facts", flush=True)
        return overlays
    except json.JSONDecodeError:
        print(f"  WARNING: Failed to parse key facts JSON", file=sys.stderr)
        return []


# ─── Phase 3: Remotion Render ─────────────────────────────────────────────────

def _find_ffmpeg():
    """Find ffmpeg binary."""
    import shutil
    path = shutil.which("ffmpeg")
    if path:
        return path
    # Check common locations
    for p in [pathlib.Path.home() / "bin" / "ffmpeg", pathlib.Path("/opt/homebrew/bin/ffmpeg")]:
        if p.exists():
            return str(p)
    return "ffmpeg"  # fallback — will fail with clear error


def render_with_ffmpeg(project_dir, base_video_path, preview=False):
    """Mix audio (music + ambient + SFX) onto base video using ffmpeg."""
    config_path = project_dir / "compilation" / "scene_config.json"
    output_dir = project_dir / "final"
    output_dir.mkdir(exist_ok=True)

    config = json.loads(config_path.read_text(encoding="utf-8"))
    audio_dir = project_dir / "audio"
    audio_cfg = config.get("audio", {})

    title = project_dir.name.replace("_project", "")
    output_path = output_dir / f"{title}_final.mp4"

    bv = pathlib.Path(base_video_path).resolve()
    if not bv.exists():
        print(f"  ERROR: Base video not found: {bv}", file=sys.stderr)
        return None

    # Collect all audio inputs: music tracks, ambient beds, spot SFX
    music_tracks = audio_cfg.get("music_tracks", [])
    ambient_beds = audio_cfg.get("ambient_beds", [])
    sfx_list = audio_cfg.get("sfx", [])
    music_vol = audio_cfg.get("music_volume_during_speech", 0.15)

    # Resolve audio file paths
    def resolve_audio(rel_path):
        p = audio_dir.parent / rel_path  # relative to project dir (audio/music/...)
        if not p.exists():
            p = project_dir / rel_path
        return p

    # Build ffmpeg command
    # Input 0: base video
    inputs = ["-i", str(bv)]
    filter_parts = []
    mix_inputs = ["[0:a]"]  # base video audio is first mix input
    audio_idx = 1  # input index counter (0 = base video)

    # Music tracks — delayed, volume-adjusted, trimmed to duration
    for track in music_tracks:
        fpath = resolve_audio(track["file"])
        if not fpath.exists():
            print(f"  WARNING: Music file missing: {fpath}", flush=True)
            continue
        inputs.extend(["-i", str(fpath)])
        dur = track["end_s"] - track["start_s"]
        delay_ms = int(track["start_s"] * 1000)
        # Trim audio to segment duration, apply volume, delay to position
        filter_parts.append(
            f"[{audio_idx}:a]atrim=0:{dur},asetpts=PTS-STARTPTS,"
            f"volume={music_vol},adelay={delay_ms}|{delay_ms}[m{audio_idx}]"
        )
        mix_inputs.append(f"[m{audio_idx}]")
        audio_idx += 1

    # Ambient beds — delayed, volume-adjusted, looped to fill duration
    for bed in ambient_beds:
        fpath = resolve_audio(bed["file"])
        if not fpath.exists():
            print(f"  WARNING: Ambient file missing: {fpath}", flush=True)
            continue
        inputs.extend(["-i", str(fpath)])
        dur = bed["end_s"] - bed["start_s"]
        delay_ms = int(bed["start_s"] * 1000)
        vol = bed.get("volume", 0.06)
        # Loop audio to fill duration, trim, apply volume, delay
        filter_parts.append(
            f"[{audio_idx}:a]aloop=loop=-1:size=2e+09,atrim=0:{dur},asetpts=PTS-STARTPTS,"
            f"volume={vol},adelay={delay_ms}|{delay_ms}[a{audio_idx}]"
        )
        mix_inputs.append(f"[a{audio_idx}]")
        audio_idx += 1

    # Spot SFX — delayed, volume-adjusted
    for sfx in sfx_list:
        fpath = resolve_audio(sfx["file"])
        if not fpath.exists():
            print(f"  WARNING: SFX file missing: {fpath}", flush=True)
            continue
        inputs.extend(["-i", str(fpath)])
        delay_ms = int(sfx["timestamp_s"] * 1000)
        vol = sfx.get("volume", 0.2)
        filter_parts.append(
            f"[{audio_idx}:a]volume={vol},adelay={delay_ms}|{delay_ms}[s{audio_idx}]"
        )
        mix_inputs.append(f"[s{audio_idx}]")
        audio_idx += 1

    n_audio = len(mix_inputs)
    print(f"  Audio inputs: {len(music_tracks)} music + {len(ambient_beds)} ambient + {len(sfx_list)} SFX = {n_audio} total", flush=True)

    # Build amix filter — combine all audio streams
    # normalize=0 prevents amix from dividing each input by N (which crushes the base video audio)
    # weights: base video audio at full volume (1), all others already volume-adjusted above
    weights = "1 " + " ".join(["1"] * (n_audio - 1))
    filter_parts.append(
        f"{''.join(mix_inputs)}amix=inputs={n_audio}:duration=first:dropout_transition=3:normalize=0:weights={weights}[aout]"
    )

    filter_complex = ";\n".join(filter_parts)

    ffmpeg = _find_ffmpeg()
    cmd = [
        ffmpeg,
        *inputs,
        "-filter_complex", filter_complex,
        "-map", "0:v",      # video from base
        "-map", "[aout]",   # mixed audio
        "-c:v", "copy",     # no video re-encode — instant
        "-c:a", "aac", "-b:a", "192k",
        "-movflags", "+faststart",
        "-y", str(output_path),
    ]

    if preview:
        cmd.insert(cmd.index("-y"), "-t")
        cmd.insert(cmd.index("-y"), "60")

    print(f"  Mixing with ffmpeg ({n_audio} audio streams)...", flush=True)
    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=600
        )
        if result.returncode == 0:
            size_mb = output_path.stat().st_size / (1024 * 1024)
            print(f"  Final video: {output_path} ({size_mb:.1f} MB)", flush=True)
            return output_path
        else:
            print(f"  ffmpeg failed:\n{result.stderr[-1000:]}", file=sys.stderr)
            return None
    except subprocess.TimeoutExpired:
        print("  ERROR: ffmpeg timed out after 10 minutes", file=sys.stderr)
        return None


# ─── Main ─────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Post-production: voiceover + compilation + render")
    parser.add_argument("--project", required=True, help="Project directory")
    parser.add_argument("--music", default=None, help="Background music file path (single track)")
    parser.add_argument("--base-video", default=None, dest="base_video", help="Pre-edited video file — skip clip assembly, layer music/SFX/text on top")
    parser.add_argument("--voice", default=None, help="ElevenLabs voice ID")
    parser.add_argument("--voiceover-only", action="store_true", help="Generate TTS audio only")
    parser.add_argument("--config-only", action="store_true", help="Generate scene_config.json only (no render)")
    parser.add_argument("--no-overlays", action="store_true", help="Skip text overlay extraction")
    parser.add_argument("--no-music", action="store_true", help="Skip background music")
    parser.add_argument("--no-sfx", action="store_true", help="Skip SFX generation")
    parser.add_argument("--preview", action="store_true", help="Render first 60 seconds only")
    args = parser.parse_args()

    project_dir = pathlib.Path(args.project).resolve()
    script_path = project_dir / "script.txt"

    if not script_path.exists():
        print(f"ERROR: script.txt not found in {project_dir}", file=sys.stderr)
        sys.exit(1)

    script_text = script_path.read_text(encoding="utf-8")
    print(f"Project: {project_dir.name}")
    print(f"Script: {len(script_text.split())} words")

    # Phase 1: Parse script and generate voiceover
    print("\n=== Phase 1: Voiceover ===", flush=True)
    beats = parse_script_beats(script_text)
    narration_beats = [b for b in beats if b["type"] == "narration"]
    quiet_beats = [b for b in beats if b["type"] == "quiet_beat"]
    print(f"  Parsed: {len(narration_beats)} narration beats, {len(quiet_beats)} quiet beats", flush=True)

    timing_path = project_dir / "audio" / "timing.json"
    if timing_path.exists():
        timing = json.loads(timing_path.read_text(encoding="utf-8"))
        # Check if all narration beats are covered
        narration_ts = {b["timestamp"] for b in beats if b["type"] == "narration"}
        missing = narration_ts - set(timing.keys())
        if missing:
            print(f"  Timing exists but {len(missing)} beats missing — generating remaining...", flush=True)
            timing = generate_voiceover(beats, project_dir, voice_id=args.voice)
        else:
            print(f"  Loading existing timing from {timing_path.name} ({len(timing)} beats)", flush=True)
    else:
        timing = generate_voiceover(beats, project_dir, voice_id=args.voice)

    if args.voiceover_only:
        total_dur = sum(t.get("duration_s", 0) for t in timing.values())
        print(f"\n  Voiceover complete: {len(timing)} beats, {total_dur/60:.1f} min total")
        return

    # Phase 2: Build scene config
    print("\n=== Phase 2: Scene Config ===", flush=True)
    manifest_rows = load_manifest(project_dir)
    print(f"  Manifest: {len(manifest_rows)} shots", flush=True)

    # Filter to only shots with completed videos
    video_rows = [r for r in manifest_rows if r.get("video_file") and r.get("video_status") == "complete"]
    print(f"  Videos ready: {len(video_rows)}", flush=True)

    music_path = None
    if args.music and not args.no_music:
        music_path = pathlib.Path(args.music).resolve()
        if not music_path.exists():
            print(f"  WARNING: Music file not found: {music_path}", file=sys.stderr)
            music_path = None

    config = build_scene_config(beats, timing, video_rows, project_dir, music_path, args)

    if args.config_only:
        print(f"\n  Config generated. Ready for Remotion render.")
        return

    # Phase 3: Audio mix with ffmpeg
    print("\n=== Phase 3: Audio Mix (ffmpeg) ===", flush=True)
    base_video = args.base_video
    if not base_video:
        # Check if base_video is set in config
        base_video = config.get("base_video")
        if base_video:
            # Resolve relative to postproduction/public/
            bv_path = PROJECT_ROOT / "postproduction" / "public" / base_video
            if bv_path.exists():
                base_video = str(bv_path)
            else:
                base_video = None

    if not base_video:
        print("  ERROR: --base-video required for audio mixing", file=sys.stderr)
        sys.exit(1)

    result = render_with_ffmpeg(project_dir, base_video, preview=args.preview)

    if result:
        print(f"\n=== DONE ===")
        print(f"  Final video: {result}")
    else:
        config_path = project_dir / "compilation" / "scene_config.json"
        print(f"\n=== Scene config ready ===")
        print(f"  {config_path}")
        print(f"  Set up Remotion in postproduction/ to render, or use the config with another tool.")


if __name__ == "__main__":
    main()
