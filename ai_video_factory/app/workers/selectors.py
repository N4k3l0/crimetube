"""
veo.genaipro.vn DOM Selectors — AI Video Factory

Selectors for the Vietnamese GenAIPro Veo platform (flow-based UI).

IMPORTANT:
- Prompt input is a contenteditable div (Slate editor), not textarea
- Uses a flow/canvas-based interface
- File uploads via input[type="file"]

Last verified: 2026-03-08
"""

# ─── Shared ──────────────────────────────────────────────────────────────────

# Main prompt input — tries textbox, contenteditable div, and plain textarea
PROMPT_TEXTAREA = 'div[role="textbox"], div[contenteditable="true"], textarea[placeholder], textarea'

# Alternative prompt selector
PROMPT_INPUT_DIV = 'div[contenteditable="true"]'

# Generate/Submit button — use keyboard.press('Enter') instead (no stable selector)
GENERATE_BUTTON = None  # Use keyboard.press('Enter') instead

# Plus button (add media/options)
ADD_BUTTON = 'button:has-text("add")'

# ─── Image Generation (Nano Banana 2) ────────────────────────────────────────

# Model selector (shows "Nano Banana 2")
IMAGE_MODEL_SELECTOR = 'button:has-text("Nano Banana")'

# Canvas/drop zone for media
CANVAS_AREA = ':text("Start creating or drop media")'

# Generated image result (appears in canvas/flow)
IMAGE_RESULT = 'img, canvas'

# Download button (appears after generation)
IMAGE_DOWNLOAD = 'button:has-text("Download"), button:has-text("download"), button[aria-label*="Download"]'

# Loading indicator
IMAGE_LOADING = '[role="progressbar"]'

# ─── Video Generation ─────────────────────────────────────────────────────────

# Top-level tab to switch to video mode
TAB_VIDEO = 'button:has-text("Video")'

# Sub-tab: Frames (image-to-video using a source frame)
TAB_FRAMES = 'button:has-text("Frames")'

# "Start" frame button in the Frames bar (opens the asset picker)
FRAME_START_BTN = 'button:has-text("Start")'

# Asset picker: upload icon button (top-right of the "Search for Assets" bar)
ASSET_UPLOAD_BTN = 'input[placeholder*="Search for Assets"] ~ button, button[aria-label*="pload"]'

# File upload input for source image (image-to-video)
VIDEO_FILE_INPUT = 'input[type="file"]'

# Upload zone (drag and drop area)
VIDEO_UPLOAD_ZONE = ':text("Start creating or drop media")'

# Generated video element
VIDEO_RESULT = 'video'

# Download button for video
VIDEO_DOWNLOAD = 'button:has-text("Download"), button:has-text("download")'

# Video loading indicator
VIDEO_LOADING = '[role="progressbar"]'

# ─── Error States ────────────────────────────────────────────────────────────

# Safety/content policy block
SAFETY_BLOCK = ':text("content policy"), :text("blocked")'

# Rate limit message
RATE_LIMIT = ':text("rate limit"), :text("too many requests")'

# Generic error banner
ERROR_BANNER = '[role="alert"]'
