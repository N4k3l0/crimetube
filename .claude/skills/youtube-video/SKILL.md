---
name: youtube-video
description: Produce a complete YouTube true-crime documentary video from a topic using the Crimetube pipeline. Use when the user wants to make/create/produce a new video, "run the pipeline" end to end, turn a topic or queued story into a finished video, or take a project from script through to the final MP4 + thumbnail. Orchestrates scriptwriting → extraction → review → planning → server setup → image/video generation → post-production → thumbnail, pausing at the manual gates.
---

# Crimetube — Topic → YouTube Video

This skill drives the full Crimetube pipeline from a topic to a finished, YouTube-ready
`final/{project}_final.mp4` plus a thumbnail. It is an **operational runbook**: run each
phase, stop at the human gates, monitor the long-running generation, and report status.

Read `CLAUDE.md` (project root) for the authoritative rule set and `PIPELINE_GUIDE.md` for
deeper detail. This skill is the orchestration layer — it does not duplicate every rule.

## Working assumptions
- Run all commands from the project root: `/Users/nakel/Documents/Dev/Crimetube`.
- Use `python3` with the existing interpreter (the `ai_video_factory` venv has the deps:
  `ddgs`, `beautifulsoup4`, `wikipedia-api`, etc.).
- API keys load from env vars, falling back to gitignored `secrets_local.py` files. If a
  step fails with an auth error, the key may have been rotated — check those files.
- The FastAPI render server runs on **port 8420** under launchd
  (`~/Library/LaunchAgents/com.crimetube.avf.plist`). Dashboard: http://127.0.0.1:8420

## Inputs — establish these first
1. **Topic** — a one-to-three sentence description (year, place, what happened).
2. **Project slug** — short kebab/lower name; creates `{slug}_project/`.
3. **Shot budget** — number of shots (default 350; scales with script length).

If the user didn't give a topic, offer to pull the highest-scored queued story:
`python3 scriptwriter/discover.py --next --no-pipeline` (or `--list --status queued` to choose).
Confirm topic + slug + budget with the user before starting — this is a long, paid run.

---

## Phase A — Script (automated)
```
python3 scriptwriter/create_project.py --topic "<TOPIC>" --name <slug> --no-pipeline
```
Runs research → drafts → hook → critique → rewrite → compliance → `script.txt` (with `[M:SS]`
markers). Resumable: each step skips if its output already exists (>100 bytes). To resume a
partial run: `--from-step N`. Use `--dry-run` to preview without spending tokens.

**→ GATE 1 (read the script).** Surface `{slug}_project/script.txt` to the user. Does it hit
the story's center of gravity? Is it told well? Do not proceed until the user approves the
script — a weak script wastes the entire expensive generation run.

## Phase B — Extraction (automated)
```
python3 pipeline/extract_project_data.py --project <slug>_project/
```
Produces `cast.json`, `locations.json` (with `color_lock`), `props.json`, `style_bible.txt`,
`state_enums.json`. NARRATOR_HANDS is auto-added to cast.json — **remove it manually** (no
disembodied hands rule).

**→ GATE 2 (review the world — MANUAL, the pipeline pauses here).** Walk the user through:
- `script.txt` — final approval
- `cast.json` — period-accurate wardrobe; every named character has 1–2 **saturated signature
  colors** (not all-neutral) and a `silhouette_anchor`
- `locations.json` — **physical architecture only** (no lighting/mood language in descriptions)
- `locations.json` `color_lock` — `light_response` keys must match `state_enums.lighting_mood.values`
  EXACTLY, and non-cold interiors need a TWO-SOURCE response (ambient + warm practical)
- `state_enums.json` — project state fields + lighting moods
- `style_bible.txt` — Style Lock Line matches desired rendering quality

Do not advance until the user signs off. Fixes here are cheap; fixes after generation are not.

## Phase D — Planning (automated)
```
python3 pipeline/automate.py --project <slug>_project/ --dry-run   # creates clusters_plan.json
python3 pipeline/direct.py   --project <slug>_project/             # creates directors_notes.json
```
`--dry-run` runs **Gate 1 (cluster coverage)**: every `[M:SS]` block lands in exactly one cluster.
`direct.py` produces per-cluster mood, camera philosophy, **ambient population** (mandatory for
populated rooms), key shots, and figure coverage. Optionally let the user review
`directors_notes.json` for ambient population and key shots before generating.

## Phase E — Server setup (MANUAL — one-time per project switch)
The render server is pinned to one project via `config.py`. Switching projects needs all four:
1. Edit `ai_video_factory/app/core/config.py` → set `PROJECT_DIR = FACTORY_DIR.parent / "<slug>_project"` (line ~37).
2. Clear the DB: `DELETE FROM shots;` in `ai_video_factory/data/runtime/app.db`.
3. Restart launchd:
   `launchctl unload ~/Library/LaunchAgents/com.crimetube.avf.plist && launchctl load ~/Library/LaunchAgents/com.crimetube.avf.plist`
4. Verify: `curl -s http://127.0.0.1:8420/api/stats`

The server caches config at startup — skipping the restart leaves it on the old project.

## Phase F — Shot generation (automated, interactive budget)
```
python3 pipeline/automate.py --project <slug>_project/
```
Two-phase: Phase 1 plans every shot → **budget trim** → Phase 2 writes content prompts → lint →
audit → video enrichment → `manifest_v2.csv` → DB sync → image worker started.

**→ GATE 3 (budget trim is INTERACTIVE — do not walk away).** The trim prints script duration,
word count, the sentence floor, and the Phase 1 planned total, then prompts for a budget number
(default 350). Enter the agreed budget. Judgment-call cuts then prompt Y/N each. Run **all
clusters in one command** — batching defeats the global budget trim.

Useful flags: `--clusters C01,C02` (partial), `--force` (regenerate Phase 2 only; shot maps stay
cached), `--no-trim` (skip trim on incremental single-cluster runs), `--no-start` (don't auto-start
the image worker), `--enrich-video` (repair empty video prompts).

## Phase G — Image & video generation (automated, monitor)
Workers run inside the server. They claim shots cluster by cluster (C01 fully, then C02…); the
anchor shot generates first per cluster, then the rest. Start/monitor from the dashboard
(http://127.0.0.1:8420) or `curl -s http://127.0.0.1:8420/api/stats`.

To watch progress without blocking, poll stats periodically and report counts (pending /
generating / done, image vs video). This phase is long — hundreds of images then hundreds of
videos. Surface failures: genaipro "Create video error" = their server-side 500 (retries
handle it); 429 = rate limit (workers self-throttle). Do not busy-wait tightly — check back on
a sensible interval and tell the user the running totals.

## Phase H — Post-production (automated)
Once images + videos are done and the user has an edited base cut (or to assemble from clips):
```
python3 pipeline/compile.py --project <slug>_project/ --base-video /path/to/edited.mp4
```
Generates voiceover (TTS per beat) + music + SFX, then ffmpeg-mixes them onto the base video
(`-c:v copy`, no re-encode) → `final/{slug}_final.mp4`. Flags: `--voiceover-only`, `--config-only`,
`--no-music`, `--no-sfx`, `--preview` (first 60s). Without `--base-video` it assembles from clips.

## Phase I — Thumbnail (semi-automated)
```
python3 scriptwriter/create_thumbnail.py --project <slug>_project/
```
LLM writes a thumbnail brief → image model renders a base image. Text labels are added manually
in Canva. `--brief-only` to just get the brief; `--regenerate` to redo the base image.

## Phase J — Publish to YouTube (MANUAL)
**There is no automated uploader in the pipeline.** The deliverables for the user to upload are:
- Video: `{slug}_project/final/{slug}_final.mp4`
- Thumbnail: from Phase I (finish text in Canva)
- Title / description / tags: offer to draft these from `script.txt` (hook line → title options,
  a 2–3 paragraph description, 10–15 tags, chapter timestamps from the `[M:SS]` markers).

If the user wants automated upload, say so explicitly — it would mean adding a YouTube Data API
v3 OAuth uploader (new code, new credentials), which is out of scope for the current pipeline.

---

## Orchestration notes
- **Stop at every GATE.** Phases A→C and E require human approval; F's budget prompt is
  interactive. Never silently push past them.
- **Report, don't guess.** After each phase, state what was produced and where. If a step fails,
  show the actual error — don't claim success.
- **Long phases:** F and G run for a long time. Use background execution + periodic status polling
  rather than blocking, and keep the user updated with real counts.
- **Cost awareness:** every generation phase spends real API credits. Confirm before kicking off
  Phase F. Check quota on the dashboard (`/api/quota/breakdown`).
- **Gotchas:** see the "Common Pitfalls" section of `CLAUDE.md` before debugging anything — most
  failure modes (wrong lighting mood, missing ambient population, aerial+exterior, fixture
  overuse, lint loops) are already documented with their root-cause fix.
