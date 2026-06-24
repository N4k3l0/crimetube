# Crimetube

An automated factory that turns a true-crime topic into a finished narrated documentary video, end to end. Discovery → script → shot-by-shot visual plan → AI images → AI videos → mixed final cut.

## Pipeline stages

| Stage | Code | Output |
|---|---|---|
| **Discovery** | `scriptwriter/discover.py` | graded story queue (`stories.db`) |
| **Scriptwriting** | `scriptwriter/create_project.py` | `script.txt` (22–28 min narration) |
| **Extraction** | `pipeline/extract_project_data.py` | `cast.json`, `locations.json`, `props.json`, `style_bible.txt` |
| **Direction** | `pipeline/direct.py` | `directors_notes.json` |
| **Shot generation** | `pipeline/automate.py` | `manifest_v2.csv` (image + video prompts) |
| **Rendering** | `ai_video_factory/` (FastAPI, port 8420) | images + videos via worker threads |
| **Post-production** | `pipeline/compile.py` | `final/{project}_final.mp4` |

The `pipeline/` engine is project-agnostic and shared across all scripts; per-project data lives in each `*_project/` directory.

See **CLAUDE.md** and **PIPELINE_GUIDE.md** for the full architecture and rule set.

## Setup

API keys are read from environment variables, falling back to a gitignored
`secrets_local.py` in each module directory. Copy `.env.example` and fill in:

- `GENAIPRO_API_KEY` — genaipro.vn (Veo video + Nano Banana image)
- `AI33_API_KEY` — ai33.pro (image + TTS)
- `SERPER_API_KEY` — serper.dev (web search)
- `ANTHROPIC_API_KEY` — Claude (all LLM steps)

Generated media (images, videos, audio) and databases are gitignored — code and project config only.
