"""
Diagnostic script for /veo/frames-to-video endpoint.
Prints raw response headers + first bytes to diagnose empty response issue.
"""
import sys
import time
import requests
from pathlib import Path
from requests.adapters import HTTPAdapter

sys.path.insert(0, str(Path(__file__).parent))
from app.core.config import GENAIPRO_API_KEY, IMAGES_DIR, PROJECT_DIR

API_BASE = "https://genaipro.vn/api/v1"

# Find any existing source image
images_dir = IMAGES_DIR
image_files = list(images_dir.glob("*.jpg")) + list(images_dir.glob("*.png"))
if not image_files:
    print(f"No images found in {images_dir}")
    sys.exit(1)

source_image = image_files[0]
print(f"Using source image: {source_image.name} ({source_image.stat().st_size:,} bytes)")

def make_session():
    session = requests.Session()
    session.headers["Authorization"] = f"Bearer {GENAIPRO_API_KEY}"
    adapter = HTTPAdapter(pool_connections=1, pool_maxsize=1, max_retries=0)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session

def test_me_endpoint(session):
    print("\n=== GET /veo/me ===")
    try:
        r = session.get(f"{API_BASE}/veo/me", timeout=15)
        print(f"Status: {r.status_code}")
        print(f"Headers: {dict(r.headers)}")
        print(f"Body: {r.text[:1000]}")
    except Exception as e:
        print(f"Error: {e}")

def test_video_multipart(session, image_path, aspect_ratio="VIDEO_ASPECT_RATIO_LANDSCAPE"):
    """Current approach: multipart form data with raw file."""
    print("\n=== POST /veo/frames-to-video (multipart) ===")
    image_bytes = image_path.read_bytes()
    suffix = image_path.suffix.lower().lstrip(".")
    mime = "image/jpeg" if suffix in ("jpg", "jpeg") else f"image/{suffix or 'png'}"

    files = {"start_image": (image_path.name, image_bytes, mime)}
    data = {
        "prompt": "Cinematic landscape, slow pan",
        "aspect_ratio": aspect_ratio,
        "number_of_videos": 1,
    }

    print(f"Sending multipart: fields={list(data.keys())}, file={image_path.name} ({mime})")
    t0 = time.time()
    try:
        resp = session.post(
            f"{API_BASE}/veo/frames-to-video",
            data=data,
            files=files,
            stream=True,
            timeout=(30, 60),  # Short timeout to see what happens quickly
        )
        elapsed = time.time() - t0
        print(f"Response received in {elapsed:.1f}s")
        print(f"Status: {resp.status_code}")
        print(f"Headers:")
        for k, v in resp.headers.items():
            print(f"  {k}: {v}")

        print("\nReading first 2000 bytes of body:")
        body_bytes = b""
        for chunk in resp.iter_content(chunk_size=256):
            body_bytes += chunk
            print(f"  chunk ({len(chunk)} bytes): {chunk[:200]!r}")
            if len(body_bytes) > 2000:
                print("  [truncated at 2000 bytes]")
                break
        if not body_bytes:
            print("  [EMPTY BODY — zero bytes received]")
        else:
            print(f"\nTotal body so far: {len(body_bytes)} bytes")
            try:
                print(f"As text: {body_bytes.decode('utf-8', errors='replace')[:500]}")
            except Exception:
                pass
    except requests.exceptions.Timeout:
        elapsed = time.time() - t0
        print(f"[TIMEOUT after {elapsed:.1f}s]")
    except Exception as e:
        elapsed = time.time() - t0
        print(f"[ERROR after {elapsed:.1f}s]: {type(e).__name__}: {e}")

def test_video_json(session, image_path):
    """Alternative: try JSON body with base64 image."""
    import base64
    print("\n=== POST /veo/frames-to-video (JSON + base64) ===")
    image_b64 = base64.b64encode(image_path.read_bytes()).decode()
    payload = {
        "prompt": "Cinematic landscape, slow pan",
        "aspect_ratio": "VIDEO_ASPECT_RATIO_LANDSCAPE",
        "number_of_videos": 1,
        "start_image": image_b64,
    }
    print(f"Sending JSON with base64 image ({len(image_b64)} chars)")
    t0 = time.time()
    try:
        resp = session.post(
            f"{API_BASE}/veo/frames-to-video",
            json=payload,
            stream=True,
            timeout=(30, 30),
        )
        elapsed = time.time() - t0
        print(f"Status: {resp.status_code} in {elapsed:.1f}s")
        print(f"Headers: {dict(resp.headers)}")
        body = b""
        for chunk in resp.iter_content(256):
            body += chunk
            if len(body) > 1000:
                break
        print(f"Body ({len(body)} bytes): {body[:500]!r}")
    except Exception as e:
        elapsed = time.time() - t0
        print(f"[ERROR after {elapsed:.1f}s]: {type(e).__name__}: {e}")

def test_video_portrait(session, image_path):
    """Try portrait aspect ratio."""
    print("\n=== POST /veo/frames-to-video (portrait aspect) ===")
    test_video_multipart(session, image_path, "VIDEO_ASPECT_RATIO_PORTRAIT")

if __name__ == "__main__":
    session = make_session()
    test_me_endpoint(session)
    test_video_multipart(session, source_image)

    print("\n\nWould you like to test JSON format? (y/n)")
    ans = input().strip().lower()
    if ans == "y":
        test_video_json(session, source_image)
