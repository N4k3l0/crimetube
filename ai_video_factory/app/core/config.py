"""
Configuration for the AI Video Factory.
"""

import os
from pathlib import Path


def _secret(name, default=""):
    """Read a secret from the environment, falling back to an untracked
    secrets_local.py (gitignored) so keys never live in committed code."""
    val = os.environ.get(name)
    if val:
        return val
    try:
        from . import secrets_local
        return getattr(secrets_local, name, default)
    except Exception:
        return default


# GenAIPro REST API
GENAIPRO_API_KEY = _secret("GENAIPRO_API_KEY")
API_BASE_URL = "https://genaipro.vn/api/v2"

# Image generation provider: "genaipro" or "ai33pro"
IMAGE_PROVIDER = os.environ.get("IMAGE_PROVIDER", "genaipro")

# ai33.pro image generation (Nano Banana 2 — gemini-3.1-flash-image-preview)
AI33_API_KEY = _secret("AI33_API_KEY")
AI33_IMAGE_MODEL = os.environ.get("AI33_IMAGE_MODEL", "gemini-3.1-flash-image-preview")

# Factory root
FACTORY_DIR = Path(__file__).parent.parent.parent

# Active project (change this to switch between scripts)
PROJECT_DIR = FACTORY_DIR.parent / "spaggiari_project"

# Data paths
DATA_DIR = FACTORY_DIR / "data"
DB_PATH = DATA_DIR / "runtime" / "app.db"

# Project file paths (derived from PROJECT_DIR)
MANIFEST_PATH = PROJECT_DIR / "manifest_v2.csv"
CAST_PATH = PROJECT_DIR / "cast.json"
LOCATIONS_PATH = PROJECT_DIR / "locations.json"
STYLE_BIBLE_PATH = PROJECT_DIR / "style_bible.txt"

# Style lock line — appended to every image prompt
def get_style_lock_line():
    """Extract the Style Lock Line from style_bible.txt."""
    if not STYLE_BIBLE_PATH.exists():
        return ""
    text = STYLE_BIBLE_PATH.read_text()
    # Try multiple header formats
    for marker in [
        "## 11. Style Lock Line",
        "## Style Lock Line (paste at end of every image prompt)",
        "## Style Lock Line",
    ]:
        idx = text.find(marker)
        if idx != -1:
            after = text[idx + len(marker):].strip()
            # Return all non-empty lines until the next ## header or EOF
            lines = []
            for line in after.splitlines():
                if line.startswith("## "):
                    break
                if line.strip():
                    lines.append(line.strip())
            return " ".join(lines)
    return ""
ENUMS_PATH = PROJECT_DIR / "state_enums.json"
IMAGES_DIR = PROJECT_DIR / "images"
VIDEOS_DIR = PROJECT_DIR / "videos"
LOG_DIR = PROJECT_DIR / "logs"

# Worker timing (seconds)
WAIT_IMAGE_GENERATION = 360  # API can take 300-400s under load
WAIT_VIDEO_GENERATION = 360
POLL_INTERVAL = 3

# Parallel API workers
PARALLEL_IMAGE_WORKERS = 4
PARALLEL_VIDEO_WORKERS = 4

# Server
API_HOST = "127.0.0.1"
API_PORT = 8420
