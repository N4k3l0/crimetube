"""
ai33.pro image generation client.
Flow: POST /v1i/task/generate-image → poll /v1/task/:id → download images.
Auth: xi-api-key header.
"""
import io
import json
import time
import requests
from PIL import Image

API_BASE = "https://api.ai33.pro"
_POLL_INTERVAL = 3  # seconds between status polls


_MAX_ASSET_BYTES = 4 * 1024 * 1024  # 4MB — well under the 5MB API limit


def _compress_image(path: str) -> bytes:
    """Load image and compress to under _MAX_ASSET_BYTES as JPEG."""
    with Image.open(path) as img:
        if img.mode not in ("RGB", "L"):
            img = img.convert("RGB")
        for quality in (85, 70, 55, 40):
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=quality, optimize=True)
            data = buf.getvalue()
            if len(data) <= _MAX_ASSET_BYTES:
                return data
        # Last resort: scale down
        w, h = img.size
        img = img.resize((w // 2, h // 2), Image.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=70, optimize=True)
        return buf.getvalue()


def _map_aspect_ratio(value: str) -> str:
    """Map manifest aspect_ratio to ai33 supported values."""
    v = str(value).lower().strip()
    if "9:16" in v or "portrait" in v:
        return "9:16"
    if "1:1" in v or "square" in v:
        return "1:1"
    if "4:3" in v:
        return "4:3"
    if "3:4" in v:
        return "3:4"
    return "16:9"


class AI33ImageClient:
    def __init__(self, api_key: str, model_id: str = "gemini-3.1-flash-image-preview"):
        if not api_key:
            raise RuntimeError("AI33_API_KEY is not set.")
        self.model_id = model_id
        self.session = requests.Session()
        self.session.headers["xi-api-key"] = api_key

    def generate_images(self, prompt: str, aspect_ratio: str,
                        n: int = 2, max_wait: float = 150.0,
                        stop_flag=None,
                        reference_image_path: str = None,
                        character_image_path: str = None) -> list[bytes]:
        """Submit task, poll until done, return list of image bytes (length = n).

        reference_image_path: cluster anchor — maintains environment/style consistency.
        character_image_path: character anchor — maintains figure/wardrobe consistency.
        Both are passed as assets with @img1/@img2 references in the prompt.
        """
        ar = _map_aspect_ratio(aspect_ratio)
        task_id = self._submit(prompt, ar, n,
                               reference_image_path=reference_image_path,
                               character_image_path=character_image_path)
        urls = self._poll(task_id, max_wait=max_wait, stop_flag=stop_flag)
        return [self._download_bytes(url) for url in urls]

    def _submit(self, prompt: str, aspect_ratio: str, n: int,
                reference_image_path: str = None,
                character_image_path: str = None) -> str:
        params = {
            "prompt": prompt,
            "model_id": self.model_id,
            "generations_count": str(n),
            "model_parameters": json.dumps({
                "aspect_ratio": aspect_ratio,
                "resolution": "2K",
            }),
        }

        # Collect reference images in order: cluster anchor first, character anchor second
        ref_paths = []
        if reference_image_path:
            ref_paths.append(reference_image_path)
        if character_image_path and character_image_path != reference_image_path:
            ref_paths.append(character_image_path)

        if ref_paths:
            # Build @img references in prompt — one per asset file
            img_refs = " ".join(f"@img{i+1}" for i in range(len(ref_paths)))
            prefix_parts = []
            if reference_image_path:
                idx = ref_paths.index(reference_image_path) + 1
                prefix_parts.append(
                    f"Maintain the exact same visual style, rendering technique, lighting, "
                    f"and environment as @img{idx}."
                )
            if character_image_path and character_image_path != reference_image_path:
                idx = ref_paths.index(character_image_path) + 1
                prefix_parts.append(
                    f"Maintain the exact same figure appearance, proportions, and wardrobe as @img{idx}."
                )
            full_prompt = " ".join(prefix_parts) + " " + params["prompt"]
            # Truncate to API limit after prefix is added
            if len(full_prompt) > 2000:
                max_body = 2000 - len(" ".join(prefix_parts)) - 1
                body = params["prompt"][:max_body]
                last_period = body.rfind(". ")
                if last_period > max_body // 2:
                    body = body[:last_period + 1]
                full_prompt = " ".join(prefix_parts) + " " + body
            params["prompt"] = full_prompt

            fields = {k: (None, v) for k, v in params.items()}
            for i, path in enumerate(ref_paths):
                fields[f"_asset_{i}"] = ("anchor.jpg", _compress_image(path), "image/jpeg")

            # Build multipart as list of tuples to allow duplicate "assets" keys
            multipart = [(k, v) for k, v in fields.items() if not k.startswith("_asset_")]
            for i in range(len(ref_paths)):
                multipart.append(("assets", fields[f"_asset_{i}"]))

            resp = self.session.post(
                f"{API_BASE}/v1i/task/generate-image",
                files=multipart,
                timeout=(60, 60),
            )
        else:
            resp = self.session.post(
                f"{API_BASE}/v1i/task/generate-image",
                data=params,
                timeout=(60, 60),
            )
        if not resp.ok:
            raise RuntimeError(f"Submit failed [{resp.status_code}]: {resp.text[:500]}")
        body = resp.json()
        if not body.get("success"):
            raise RuntimeError(f"Submit failed: {body.get('message', body)}")
        return body["task_id"]

    def _poll(self, task_id: str, max_wait: float, stop_flag=None) -> list[str]:
        """Poll until done. Returns list of imageUrl strings."""
        deadline = time.time() + max_wait
        while time.time() < deadline:
            if stop_flag and stop_flag.is_set():
                raise RuntimeError("WORKER_STOPPED")
            resp = self.session.get(
                f"{API_BASE}/v1/task/{task_id}",
                timeout=(10, 60),
            )
            resp.raise_for_status()
            body = resp.json()
            status = body.get("status")
            if status == "done":
                images = body.get("metadata", {}).get("result_images", [])
                urls = [img["imageUrl"] for img in images if img.get("imageUrl")]
                if not urls:
                    raise RuntimeError("Task done but no result_images in response")
                return urls
            if status == "error":
                msg = body.get("error_message", "unknown error")
                if any(k in msg.lower() for k in ("safety", "blocked", "policy", "harmful")):
                    raise RuntimeError(f"SAFETY_BLOCKED: {msg}")
                raise RuntimeError(f"Task failed: {msg}")
            # Sleep in short increments so stop_flag is checked promptly
            for _ in range(int(_POLL_INTERVAL / 0.5)):
                if stop_flag and stop_flag.is_set():
                    raise RuntimeError("WORKER_STOPPED")
                time.sleep(0.5)
        raise RuntimeError(f"Generation timed out after {max_wait:.0f}s")

    def _download_bytes(self, url: str) -> bytes:
        resp = self.session.get(url, timeout=(30, 300), stream=True)
        resp.raise_for_status()
        chunks = []
        for chunk in resp.iter_content(65536):
            if chunk:
                chunks.append(chunk)
        return b"".join(chunks)

    def map_image_aspect_ratio(self, value: str) -> str:
        return _map_aspect_ratio(value)
