# AI Documentary Pipeline — End-to-End Guide

## Overview

This pipeline takes a written documentary script and produces a full set of AI-generated image and video shots, ready for editing. It is built around three core ideas:

1. **The script is the source of truth** — every visual decision traces back to a line in the script.
2. **The manifest CSV is the runtime state** — every shot lives as a row in `manifest_v2.csv`, synced to a SQLite database that the dashboard reads from.
3. **Humans review, machines execute** — the LLM generates prompts, humans spot-check and correct, workers generate images and videos.

---

## Directory Structure

```
Documents/Dev/
├── pipeline/                  # Shared engine — works for any project
│   ├── extract_project_data.py    # Step 0: extract cast/locations/props from script
│   ├── automate.py                # Step 1: two-pass shot generation (shot map → content prompts)
│   ├── prompt_resolver.py         # Step 2: resolve image prompts + LLM video prompts
│   └── shot_expander.py           # Shot expansion utilities
│
├── ai_video_factory/          # Dashboard + workers
│   ├── app/
│   │   ├── api/main.py            # FastAPI server (port 8420)
│   │   ├── core/config.py         # PROJECT_DIR, API keys, worker settings
│   │   ├── workers/
│   │   │   ├── image_worker.py    # Calls ai33.pro image API
│   │   │   ├── video_worker.py    # Calls genaipro.vn video API
│   │   │   └── ai33_image_client.py  # ai33.pro API client
│   │   └── db/
│   │       └── manifest_sync.py   # CSV ↔ SQLite sync
│   └── data/runtime/app.db        # SQLite runtime database
│
└── antwerp_project/           # Project-specific data (one folder per documentary)
    ├── script.txt                 # The documentary script (timestamped blocks)
    ├── cast.json                  # Characters extracted from script
    ├── locations.json             # Locations extracted from script
    ├── props.json                 # Notable props extracted from script
    ├── style_bible.txt            # Visual identity rules (mannequin style, color grade)
    ├── state_enums.json           # Valid values for shot_role, camera_move, etc.
    ├── clusters_plan.json         # Auto-generated cluster plan (do not edit manually)
    ├── manifest_v2.csv            # The manifest — canonical shot list
    ├── images/                    # Generated image files
    ├── videos/                    # Generated video files
    └── logs/avf_server.log        # Server logs
```

---

## Step 0 — Set Up a New Project

Before running the pipeline on a new script, extract the cast, locations, and props. This populates the reference files the LLM uses to write accurate prompts.

```bash
python3 pipeline/extract_project_data.py --project my_project/
```

This calls the LLM three times (once each for locations, cast, props) and writes:
- `my_project/locations.json` — every distinct physical location in the script
- `my_project/cast.json` — every named character (includes NARRATOR_HANDS automatically)
- `my_project/props.json` — every significant object

Each entry has a `recurring: true/false` field. Only `recurring: true` entries are injected into the shot generation LLM — this keeps the system prompt lean and focused.

**Location descriptions must be permanent physical structure only** — never include narrative state (holes dug, bodies on floors, doors left open). The `extract_project_data.py` system prompt enforces this.

**For an existing project with new script content:**
```bash
python3 pipeline/extract_project_data.py --project my_project/ --update
```
The `--update` flag adds new entries without overwriting existing ones.

**Partial runs:**
```bash
python3 pipeline/extract_project_data.py --project my_project/ --locations-only
python3 pipeline/extract_project_data.py --project my_project/ --cast-only
python3 pipeline/extract_project_data.py --project my_project/ --props-only
```

**Review the output** before proceeding. Check that locations have correct tags, cast have accurate wardrobe, and `recurring` flags are set appropriately.

---

## Step 1 — Generate Shot Clusters (Two-Pass System)

```bash
python3 pipeline/automate.py --project antwerp_project/
```

This does the following:

1. **Reads the script** (`script.txt`) in full
2. **Loads or creates `clusters_plan.json`** — groups script blocks into thematic clusters targeting 12–18 shots each (45–90 seconds of narration). Created once; reused on subsequent runs.
3. **For each cluster, runs two LLM passes:**

### Pass 1 — Shot Map
A separate LLM call reads the narration sentence by sentence and commits to exact shot counts:
- Every sentence gets at least 1 shot
- Lists of distinct visual items get 1 shot per item (LLM uses judgment)
- If any sentence gets 0 shots, auto-rejects and retries
- Output: structured plan (sentence → shot count + brief descriptions)

### Pass 2 — Content Prompts
The approved shot map is injected into the generation prompt as `APPROVED SHOT MAP (MANDATORY)`. The LLM generates actual `content_prompt` fields locked to the plan — it cannot compress or skip shots because the plan has exact counts and a `TOTAL SHOTS REQUIRED` check.

### Post-check
After generation, compares actual shot count vs planned and warns if shots were dropped.

4. **Saves to `manifest_v2.csv`**
5. **Runs `prompt_resolver.py` automatically** (see Step 2)
6. **Syncs to dashboard DB, cleans bad rows, restarts image worker**

**Flags:**
```bash
--cluster C01          # Generate a single cluster only
--clusters C01,C02     # Generate specific clusters
--force                # Regenerate clusters already in the manifest
--replan               # Recreate clusters_plan.json from scratch
--no-start             # Skip starting image worker at end
```

**To regenerate a single cluster cleanly:**
1. Delete that cluster's rows from the manifest CSV (or let `--force` overwrite)
2. Run `python3 pipeline/automate.py --project antwerp_project/ --cluster C07`

---

## Step 2 — Resolve Prompts

```bash
python3 pipeline/prompt_resolver.py --project antwerp_project/ --manifest manifest_v2.csv --enrich-video
```

This runs automatically after `automate.py`, but can be run standalone.

It does two things:

### 2a. Image prompt resolution
For each shot, builds the final `resolved_image_prompt` by:
- **Mannequin preamble** (if figures present): "All humans are white faceless mannequin figures — the head is human in shape and scale, smooth matte white completely blank surface, like an unfinished sculpture. Zero facial detail of any kind."
  - Negation-aware: "no figures" / "no guard" does NOT trigger injection
- **Cast wardrobe** from `cast.json` (for non-object_insert shots with cast_tags)
- **Location anchor** — short name tag (e.g. "Setting: Diamond Center Vault.")
  - Full description no longer injected here — content_prompt already contains exact terms per environment consistency rule
- **Color grading line** from lighting_mood
- **Figure count lock** — when content_prompt uses "EXACTLY N", appends "NO OTHER FIGURES VISIBLE"
- **Style lock** from `style_bible.txt` (anamorphic stripped for aerial shots)

**Max prompt length: 2000 chars** (ai33.pro API hard limit). Style lock preserved at end during truncation.

### 2b. LLM video prompt enrichment (`--enrich-video`)
For each cluster, calls the LLM once to write full Veo 3.1 video prompts:
- `Camera:` — camera motion sentence
- `- 0s:` — compressed restatement of the source image (spatial lock)
- `- 1-3s:` — primary physical action continuing the frozen frame
- `- 4-6s:` — continuation / secondary motion
- `- 7-8s:` — visual landing / culmination

**Flags:**
```bash
--cluster C01          # Enrich video for one cluster only
--skip-video           # Resolve image prompts only, skip video enrichment
```

---

## Step 3 — Sync to Dashboard

Syncing is now automatic after `automate.py` runs. For manual syncs:

```bash
curl -s -X POST "http://127.0.0.1:8420/api/sync/import"
```

Or use the dashboard button: **War Room → Sync → Import CSV**

**Important:** `import_csv` protects runtime fields (`image_status`, `video_status`, job IDs, file paths) on existing rows — it never resets a shot that is currently generating or complete. New rows are inserted fresh with their initial status from the CSV.

**Bad trailing rows** (empty cluster/label) are auto-cleaned after every import by automate.py.

---

## Step 4 — Generate Images

Start the image worker from the dashboard or:
```bash
curl -X POST http://127.0.0.1:8420/api/workers/image/start
```

The image worker:
- Picks up all shots with `image_status='pending'`
- Calls the ai33.pro API (`gemini-3.1-flash-image-preview`) with the `resolved_image_prompt`
- Downloads the result to `antwerp_project/images/`
- Updates `image_status` to `complete` and unblocks the corresponding video shot

**Parallel workers:** 3 concurrent (set by `PARALLEL_IMAGE_TABS`). Reduce to 1–2 if hitting rate limits ("Insufficient quota" errors often mean rate limit, not out of credits).

**Prompt limit:** 2000 chars max (ai33.pro rejects `prompt_too_long` above this). The pipeline keeps prompts under this by using a short location anchor instead of the full description.

**Stop:** The stop button signals a graceful halt — the worker finishes its current in-progress shot then stops. Not instant.

---

## Step 5 — Generate Videos

The video worker starts automatically processing shots as their images complete (`video_status` flips from `blocked` → `pending` when the image finishes).

Start the video worker from the dashboard or:
```bash
curl -X POST http://127.0.0.1:8420/api/workers/video/start
```

The video worker:
- Picks up shots with `video_status='pending' AND image_status='complete'`
- For `aerial_wide` shots: text-to-video (no source image)
- For all others: image-to-video using the generated image as source
- Calls the genaipro.vn API (Veo 3.1)
- Downloads to `antwerp_project/videos/`
- Updates `video_status` to `complete`

**Color grade:** Cinematic teal-and-orange palette appended to every video prompt automatically.

**Mannequin prefix:** For text-to-video (aerial with figures), mannequin description prepended automatically.

---

## Step 6 — Review and Fix

Review each cluster in the dashboard. Common issues and fixes:

| Issue | Cause | Fix |
|-------|-------|-----|
| Real human faces / facial features | Facial feature words in prompt (even "no eyes, no mouth") trigger the model | Use only "smooth matte white completely blank surface, like an unfinished sculpture. Zero facial detail of any kind." Never name features. |
| Unclothed background figures | Background figures described without wardrobe, or not described at all | Add full wardrobe to background figures in content_prompt; or add "No figures visible" if scene should be empty |
| Different-looking environment across shots | LLM paraphrased location terms | Environment consistency rule requires exact terms from locations.json in every shot. Regenerate the cluster. |
| Different colors across shots | LLM used different lighting descriptions per shot | Lighting consistency rule requires same phrase in every content_prompt. Regenerate the cluster. |
| Clean floor when script says ransacked | LLM didn't maintain scene state | Scene state persistence rule requires every shot to show the scene's current state. Regenerate. |
| NARRATOR_HANDS on scattered objects | LLM defaulted to hands for all object shots | Scene-scattered objects rule: floor-level camera shots, no hands. Regenerate. |
| Curved/distorted aerial video | Anamorphic lens on drone shot | Fixed: anamorphic automatically stripped for aerial shots |
| Prompt truncated warning | Resolved prompt exceeds 2000 chars | Location block is now name-only. If still too long, trim content_prompt. |
| Mannequin preamble on empty scene | "no figures" triggered false positive | Fixed: negation-aware keyword check |
| Missing shots / compressed lists | LLM skipped sentences or compressed item lists | Two-pass system prevents this. Check shot map output. Regenerate if needed. |
| Video prompt doesn't match image | LLM wrote narrative action instead of continuing the frozen frame | The 0s block is code-generated; 1-3s issues mean re-enrich that cluster |
| Static still life shot | object_insert written without any action | Add a hand interacting with the object, or replace with a character reaction shot |
| genaipro.vn "Create video error" | Server-side 500 on their backend | Retry — transient. Not our issue. |
| genaipro.vn 401 Unauthorized | JWT token has stale subscription date | Contact genaipro.vn support to update account metadata, then get fresh token |

**To fix individual shots:**
1. Edit `content_prompt` and/or `resolved_image_prompt` directly in the DB or CSV
2. Reset to pending: `UPDATE shots SET image_status='pending', video_status='blocked' WHERE id='XXX'`
3. Start the image worker — only that shot will regenerate (already-complete shots are skipped)

**To regenerate a full cluster:**
1. Delete its rows from the CSV
2. Run `automate.py --cluster CXX`

---

## Server Management

The AVF server runs as a launchd service:

```bash
# Restart
launchctl unload ~/Library/LaunchAgents/com.user.aivideofactory.plist
launchctl load ~/Library/LaunchAgents/com.user.aivideofactory.plist

# Logs
tail -f antwerp_project/logs/avf_server.log
```

The server uses `/usr/local/bin/python3` (system Python 3.14). All dependencies must be globally installed — no virtualenvs.

Dashboard: http://127.0.0.1:8420

---

## Key Rules the LLM Follows (Summary)

These rules are enforced in the system prompt on every cluster generation. They exist because of real problems encountered during production:

### Two-Pass Generation
- **Shot map pass** — LLM commits to shot counts per sentence before writing any prompts. Prevents silent compression.
- **Approved shot map** — injected into generation prompt as mandatory constraint with total shot count.

### Environment Rules
- **Exact architectural terms** — LLM must copy verbatim from locations.json, no paraphrasing or synonym-swapping
- **Lighting consistency** — same lighting description phrase in every shot within a cluster
- **Scene state persistence** — if the scene is ransacked/destroyed/littered, every shot shows that state
- **Location descriptions = permanent structure only** — no narrative state (holes, open doors, bodies)

### Figure Rules
- **Mannequin prefix on every figure noun** — "white faceless 3D rendered figure" every time
- **Head description** — "smooth matte white completely blank surface, like an unfinished sculpture. Zero facial detail of any kind." Never name facial features.
- **Complete wardrobe head to toe** — top, bottom, headwear, footwear on every figure including background
- **Never use character names** — describe by height/build/wardrobe only
- **Numerical precision** — "EXACTLY [N]" + "NO OTHER FIGURES VISIBLE" blocker
- **Lens rule for backgrounds** — wide shots describe background figures; close shots write only "blurred [environment] beyond — out of focus"

### Shot Rules
- **Every sentence covered** — no skipping "unvisual" lines
- **List items get separate shots** — 1 shot per distinct visual item (LLM judgment on what constitutes distinct)
- **Anti-redundancy** — no two shots of same figure doing same action; no wide→wide→wide
- **Scene-scattered objects** — floor-level camera shots, no NARRATOR_HANDS
- **NARRATOR_HANDS** — only for examining/presenting objects to camera
- **Object shots must have action** — hands interacting or object mid-motion; no still life
- **Aerial shots** — spherical lens (no anamorphic), prompt_to_video mode, no figures

---

## Quick Reference — Common Commands

```bash
# Full pipeline for a new project
python3 pipeline/extract_project_data.py --project my_project/
python3 pipeline/automate.py --project my_project/

# Single cluster (test before full run)
python3 pipeline/automate.py --project my_project/ --cluster C01

# Regenerate with force
python3 pipeline/automate.py --project my_project/ --cluster C01 --force

# Re-enrich video prompts for one cluster
python3 pipeline/prompt_resolver.py --project my_project/ --manifest manifest_v2.csv --enrich-video --cluster C01

# Replan clusters from scratch
python3 pipeline/automate.py --project my_project/ --replan

# Sync CSV to DB manually
curl -s -X POST "http://127.0.0.1:8420/api/sync/import"

# Reset a shot to pending
python3 -c "
import sqlite3
conn = sqlite3.connect('ai_video_factory/data/runtime/app.db')
conn.execute(\"UPDATE shots SET image_status='pending', video_status='blocked', image_file=NULL WHERE id='XXX'\")
conn.commit()
"

# Reset failed shots to pending
python3 -c "
import sqlite3
conn = sqlite3.connect('ai_video_factory/data/runtime/app.db')
conn.execute(\"UPDATE shots SET image_status='pending', image_error='' WHERE image_status='failed'\")
conn.commit()
"

# Stop all workers
curl -s -X POST "http://127.0.0.1:8420/api/workers/image/stop"
curl -s -X POST "http://127.0.0.1:8420/api/workers/video/stop"

# Restart server
launchctl unload ~/Library/LaunchAgents/com.user.aivideofactory.plist
launchctl load ~/Library/LaunchAgents/com.user.aivideofactory.plist
```
