"""
Typed error classes for worker failures.

Each error type maps to a specific failure mode so the dashboard
can show meaningful labels and suggest the right fix.
"""


class WorkerError(Exception):
    """Base class for all worker errors."""
    error_type = "unknown"

    def __init__(self, message, shot_id=None):
        self.shot_id = shot_id
        super().__init__(message)


class SelectorNotFound(WorkerError):
    """A required DOM element was not found on the page."""
    error_type = "selector_not_found"


class GenerationTimeout(WorkerError):
    """The generation took longer than the allowed timeout."""
    error_type = "generation_timeout"


class DownloadTimeout(WorkerError):
    """The download did not complete in time."""
    error_type = "download_timeout"


class UploadFailed(WorkerError):
    """The source image upload failed."""
    error_type = "upload_failed"


class SessionExpired(WorkerError):
    """The Google AI Studio session is no longer valid."""
    error_type = "session_expired"


class SafetyBlocked(WorkerError):
    """Content was blocked by the safety filter."""
    error_type = "safety_blocked"


class RateLimited(WorkerError):
    """Hit the API rate limit."""
    error_type = "rate_limited"


class SourceImageMissing(WorkerError):
    """The source image file doesn't exist on disk."""
    error_type = "source_image_missing"


# ─── Image Worker Stages ──────────────────────────────────────────────────────

IMAGE_STAGES = [
    "opening_ai_studio",
    "setting_image_mode",
    "filling_prompt",
    "setting_aspect_ratio",
    "submitting_generation",
    "waiting_for_result",
    "downloading_image",
    "saving_output",
]

# ─── Video Worker Stages ──────────────────────────────────────────────────────

VIDEO_STAGES = [
    "opening_ai_studio",
    "animating_image",      # primary: 3-dot → Animate on the image card
    "setting_video_mode",   # fallback: Video → Frames tab
    "uploading_image",      # fallback: file upload
    "filling_video_prompt",
    "submitting_generation",
    "waiting_for_render",
    "downloading_video",
    "saving_output",
]
