"""
GenAIPro API client — V2 (async JSON polling).

V2 differences from V1:
  - Response: 202 JSON (returns immediately) instead of SSE stream
  - Progress: Poll GET /v2/veo/tasks/:id instead of consuming SSE events
  - Rate limit: 30 req/min per endpoint type
  - Credits: GET /v2/veo/credits instead of /v1/veo/me

Auth: Bearer JWT token.  Set the environment variable:
    export GENAIPRO_API_KEY=your_token_here

Each worker thread should create its own GenAIProClient instance.
"""
import json
import time
import random
import sys

import requests
from requests.adapters import HTTPAdapter
from pathlib import Path


API_BASE = "https://genaipro.vn/api/v2"

# Retry config for SSL / connection errors
_SSL_RETRIES = 3
_SSL_BACKOFF = (3, 6, 12)  # seconds between attempts

# Polling config
_POLL_INTERVAL = 20  # seconds between task status checks (rate limit: 30 req/min across all workers)
_POLL_MAX_WAIT = 600  # max seconds to wait for task completion


def _image_aspect_ratio(value: str) -> str:
    v = str(value).lower()
    if "9:16" in v or "portrait" in v:
        return "IMAGE_ASPECT_RATIO_PORTRAIT"
    if "1:1" in v or "square" in v:
        return "IMAGE_ASPECT_RATIO_SQUARE"
    return "IMAGE_ASPECT_RATIO_LANDSCAPE"


def _video_aspect_ratio(value: str) -> str:
    v = str(value).lower()
    if "9:16" in v or "portrait" in v:
        return "VIDEO_ASPECT_RATIO_PORTRAIT"
    return "VIDEO_ASPECT_RATIO_LANDSCAPE"


class GenAIProClient:
    """
    Thin HTTP wrapper around genaipro.vn/api/v2.

    V2 flow:
      1. POST /veo/create-image (or video) → 202 JSON with task ID
      2. Poll GET /veo/tasks/{id} until status = "completed" or "failed"
      3. Download from file_urls
    """

    def __init__(self, api_key: str):
        if not api_key:
            raise RuntimeError(
                "GENAIPRO_API_KEY is not set.\n"
                "Run: export GENAIPRO_API_KEY=your_token_here"
            )
        self.api_key = api_key
        self.session = self._make_session()

    def _make_session(self) -> requests.Session:
        """Fresh session per request to prevent TLS reuse corruption."""
        session = requests.Session()
        session.headers["Authorization"] = f"Bearer {self.api_key}"
        adapter = HTTPAdapter(
            pool_connections=1,
            pool_maxsize=1,
            max_retries=0,
        )
        session.mount("https://", adapter)
        session.mount("http://", adapter)
        return session

    # ── Internal helpers ──────────────────────────────────────────────────────

    def _post_json(self, path: str, data: dict = None,
                   files: dict = None, json_body: dict = None,
                   timeout=(30, 60)) -> dict:
        """POST and return the 202 JSON response. Handles 429 rate limiting."""
        resp = self.session.post(
            f"{API_BASE}{path}",
            data=data,
            files=files,
            json=json_body,
            timeout=timeout,
        )
        if resp.status_code == 429:
            # Parse wait time from response body
            try:
                body = resp.json()
                msg = body.get("message", "") or body.get("error", "")
                import re as _re
                wait_match = _re.search(r'(\d+)s', msg)
                wait = int(wait_match.group(1)) if wait_match else 30
            except Exception:
                wait = int(resp.headers.get("X-RateLimit-Reset", 30))
            print(f"[API] rate limited on POST — waiting {wait}s", file=sys.stderr, flush=True)
            time.sleep(wait)
            # Retry once after waiting
            resp = self.session.post(
                f"{API_BASE}{path}", data=data, files=files, json=json_body, timeout=timeout,
            )
            if resp.status_code == 429:
                raise requests.HTTPError("Rate limited twice", response=resp)
            resp.raise_for_status()
            return resp.json()
        resp.raise_for_status()
        return resp.json()

    def _post_with_retry(self, path: str, data: dict = None,
                         files: dict = None, json_body: dict = None,
                         timeout=(30, 60)) -> dict:
        """_post_json with automatic retry on SSL/connection errors."""
        last_exc = None
        for attempt in range(_SSL_RETRIES):
            try:
                return self._post_json(path, data=data, files=files,
                                       json_body=json_body, timeout=timeout)
            except (requests.exceptions.SSLError, requests.exceptions.ConnectionError) as e:
                last_exc = e
                if attempt < _SSL_RETRIES - 1:
                    wait = _SSL_BACKOFF[attempt] + random.uniform(0, 2)
                    print(
                        f"[SSL-RETRY] Attempt {attempt + 1}/{_SSL_RETRIES} — {e}. "
                        f"Fresh session in {wait:.1f}s...",
                        file=sys.stderr, flush=True,
                    )
                    self.session = self._make_session()
                    time.sleep(wait)
        raise last_exc

    def _extract_task_id(self, response: dict) -> str:
        """Extract task ID from V2 creation response.

        Image response: {"id": "...", "status": "processing", ...}
        Video response: {"histories": [{"id": "...", "status": "processing", ...}]}
        """
        # Image format — direct id
        if "id" in response and isinstance(response.get("id"), str):
            return response["id"]
        # Video format — histories array
        histories = response.get("histories", [])
        if histories and isinstance(histories, list):
            return histories[0].get("id", "")
        raise ValueError(f"Cannot extract task ID from response: {response}")

    # ── Public API ────────────────────────────────────────────────────────────

    @staticmethod
    def map_image_aspect_ratio(value: str) -> str:
        return _image_aspect_ratio(value)

    @staticmethod
    def map_video_aspect_ratio(value: str) -> str:
        return _video_aspect_ratio(value)

    def get_quota(self) -> list:
        """GET /veo/credits — returns list of credit packages."""
        r = self.session.get(f"{API_BASE}/veo/credits", timeout=10)
        r.raise_for_status()
        return r.json()

    def get_histories(self, page: int = 1, page_size: int = 20) -> dict:
        """GET /veo/histories — returns paginated generation history."""
        r = self.session.get(
            f"{API_BASE}/veo/histories",
            params={"page": page, "page_size": page_size},
            timeout=10,
        )
        r.raise_for_status()
        return r.json()

    def poll_task(self, task_id: str, max_wait: float = _POLL_MAX_WAIT,
                  poll_interval: float = _POLL_INTERVAL,
                  stop_flag=None) -> dict:
        """Poll GET /veo/tasks/{id} until completed or failed.

        Returns dict with:
          - status: "completed" or "failed"
          - file_urls: list of URLs (on completion)
          - file_url: first URL (convenience)
          - error: error message (on failure)
        """
        deadline = time.time() + max_wait
        while time.time() < deadline:
            if stop_flag and stop_flag.is_set():
                return {"status": "failed", "error": "WORKER_STOPPED"}
            try:
                r = self.session.get(
                    f"{API_BASE}/veo/tasks/{task_id}",
                    timeout=(10, 60),
                )
                print(f"[POLL] task={task_id[:8]}... status_code={r.status_code}", file=sys.stderr, flush=True)
                if r.status_code == 429:
                    # Rate limited — extract wait time from body or headers
                    try:
                        body = r.json()
                        msg = body.get("message", "") or body.get("error", "")
                        # Parse "Try again in 45s" → 45
                        import re as _re
                        wait_match = _re.search(r'(\d+)s', msg)
                        wait = int(wait_match.group(1)) if wait_match else 30
                    except Exception:
                        wait = int(r.headers.get("X-RateLimit-Reset", 30))
                    print(f"[POLL] rate limited — waiting {wait}s", file=sys.stderr, flush=True)
                    time.sleep(wait)
                    continue
                if r.status_code == 404:
                    return {"status": "failed", "error": f"Task {task_id} not found (404)"}
                r.raise_for_status()
                data = r.json()
                status = data.get("status", "")

                if status == "completed":
                    file_urls = data.get("file_urls", [])
                    return {
                        "status": "completed",
                        "file_urls": file_urls,
                        "file_url": file_urls[0] if file_urls else "",
                        "id": data.get("id", task_id),
                        "prompt": data.get("prompt", ""),
                    }
                elif status == "failed":
                    return {
                        "status": "failed",
                        "error": data.get("error", "Task failed"),
                        "id": data.get("id", task_id),
                    }
                # Still processing — wait and poll again
                time.sleep(poll_interval)
            except requests.exceptions.ReadTimeout:
                # Polling timeout — retry
                time.sleep(poll_interval)
            except (requests.exceptions.SSLError, requests.exceptions.ConnectionError) as e:
                # Connection issue — refresh session and retry
                self.session = self._make_session()
                time.sleep(poll_interval)

        return {"status": "failed", "error": f"Polling timeout after {max_wait:.0f}s"}

    def start_create_image(self, prompt: str, aspect_ratio: str,
                           number_of_images: int = 1,
                           reference_image_paths: list = None,
                           timeout=(30, 60)) -> dict:
        """POST /veo/create-image — returns 202 JSON with task ID.

        Returns: {"task_id": "...", "raw_response": {...}}
        """
        data = {
            "prompt": prompt,
            "aspect_ratio": aspect_ratio,
            "number_of_images": str(number_of_images),
            "model": "nano_banana_2",
        }
        files = None
        if reference_image_paths:
            files = []
            for p in reference_image_paths:
                path = Path(p)
                suffix = path.suffix.lower().lstrip(".")
                mime = "image/jpeg" if suffix in ("jpg", "jpeg") else f"image/{suffix or 'png'}"
                files.append(("reference_images", (path.name, path.read_bytes(), mime)))
        response = self._post_with_retry(
            "/veo/create-image",
            data=data,
            files=files if files else None,
            timeout=timeout,
        )
        task_id = self._extract_task_id(response)
        return {"task_id": task_id, "raw_response": response}

    def get_remote_size(self, url: str) -> int:
        """HEAD request to get Content-Length without downloading."""
        try:
            r = self.session.head(url, timeout=10)
            return int(r.headers.get("Content-Length", 0))
        except Exception:
            return 0

    def start_create_video(self, prompt: str, aspect_ratio: str,
                           number_of_videos: int = 1,
                           timeout=(30, 60)) -> dict:
        """POST /veo/text-to-video — returns 202 JSON with task ID."""
        response = self._post_with_retry(
            "/veo/text-to-video",
            json_body={
                "prompt": prompt,
                "aspect_ratio": aspect_ratio,
                "number_of_videos": number_of_videos,
            },
            timeout=timeout,
        )
        task_id = self._extract_task_id(response)
        return {"task_id": task_id, "raw_response": response}

    def start_frames_to_video(self, image_path: Path, prompt: str,
                               aspect_ratio: str,
                               number_of_videos: int = 1,
                               timeout=(30, 60)) -> dict:
        """POST /veo/frames-to-video — returns 202 JSON with task ID."""
        image_bytes = image_path.read_bytes()
        suffix = image_path.suffix.lower().lstrip(".")
        mime = "image/jpeg" if suffix in ("jpg", "jpeg") else f"image/{suffix or 'png'}"
        files = {"start_image": (image_path.name, image_bytes, mime)}
        data = {
            "prompt": prompt,
            "aspect_ratio": aspect_ratio,
            "number_of_videos": str(number_of_videos),
        }
        response = self._post_with_retry(
            "/veo/frames-to-video", data=data, files=files, timeout=timeout,
        )
        task_id = self._extract_task_id(response)
        return {"task_id": task_id, "raw_response": response}

    def start_ingredients_to_video(self, reference_image_paths: list, prompt: str,
                                    number_of_videos: int = 1,
                                    timeout=(30, 60)) -> dict:
        """POST /veo/ingredients-to-video — returns 202 JSON with task ID."""
        files = []
        for p in reference_image_paths:
            path = Path(p)
            suffix = path.suffix.lower().lstrip(".")
            mime = "image/jpeg" if suffix in ("jpg", "jpeg") else f"image/{suffix or 'png'}"
            files.append(("reference_images", (path.name, path.read_bytes(), mime)))
        data = {
            "prompt": prompt,
            "number_of_videos": str(number_of_videos),
        }
        response = self._post_with_retry(
            "/veo/ingredients-to-video", data=data, files=files, timeout=timeout,
        )
        task_id = self._extract_task_id(response)
        return {"task_id": task_id, "raw_response": response}

    def read_result(self, task_id: str, max_wait: float = _POLL_MAX_WAIT,
                    stop_flag=None) -> dict:
        """Poll task until completion. V2 replacement for V1's SSE read_result.

        Accepts task_id (string) instead of response object.
        Returns normalized dict: {"status": "completed", "file_url": "...", "file_urls": [...]}
        """
        return self.poll_task(task_id, max_wait=max_wait, stop_flag=stop_flag)

    def download_file(self, url: str, dest_path: Path):
        """Stream-download a completed media file to dest_path."""
        last_exc = None
        for attempt in range(_SSL_RETRIES):
            try:
                self.session = self._make_session()
                r = self.session.get(url, stream=True, timeout=(60, 300))
                r.raise_for_status()
                dest_path.parent.mkdir(parents=True, exist_ok=True)
                with open(dest_path, "wb") as f:
                    for chunk in r.iter_content(65536):
                        f.write(chunk)
                return
            except (requests.exceptions.SSLError, requests.exceptions.ConnectionError) as e:
                last_exc = e
                if attempt < _SSL_RETRIES - 1:
                    wait = _SSL_BACKOFF[attempt] + random.uniform(0, 2)
                    print(
                        f"[SSL-RETRY] Download attempt {attempt + 1}/{_SSL_RETRIES} — {e}. "
                        f"Fresh session in {wait:.1f}s...",
                        file=sys.stderr, flush=True,
                    )
                    time.sleep(wait)
        raise last_exc
