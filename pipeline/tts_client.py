"""
tts_client.py — ai33pro TTS API client (ElevenLabs wrapper)

API:
  POST /v1/text-to-speech/{voice_id}?output_format=mp3_44100_128
  → {"task_id": "..."}
  GET /v1/task/{task_id}
  → {"status": "done", "metadata": {"audio_url": "..."}}
"""

import time
import requests
from pathlib import Path


class TTSClient:
    """ai33pro TTS client wrapping ElevenLabs."""

    BASE_URL = "https://api.ai33.pro"
    DEFAULT_MODEL = "eleven_multilingual_v2"
    DEFAULT_FORMAT = "mp3_44100_128"

    def __init__(self, api_key, voice_id, model_id=None):
        self.api_key = api_key
        self.voice_id = voice_id
        self.model_id = model_id or self.DEFAULT_MODEL
        self.session = requests.Session()
        self.session.headers.update({
            "xi-api-key": self.api_key,
            "Content-Type": "application/json",
        })

    def submit(self, text):
        """Submit text for TTS. Returns task_id."""
        url = f"{self.BASE_URL}/v1/text-to-speech/{self.voice_id}?output_format={self.DEFAULT_FORMAT}"
        payload = {
            "text": text,
            "model_id": self.model_id,
            "with_transcript": False,
        }
        r = self.session.post(url, json=payload, timeout=30)
        r.raise_for_status()
        data = r.json()
        if not data.get("success"):
            raise Exception(f"TTS submit failed: {data}")
        return data["task_id"]

    def poll(self, task_id, max_wait=300, interval=10):
        """Poll task until completion. Returns metadata dict."""
        url = f"{self.BASE_URL}/v1/task/{task_id}"
        start = time.time()
        while time.time() - start < max_wait:
            r = self.session.get(url, timeout=15)
            if r.status_code == 429:
                wait = 30
                print(f"    Rate limited, waiting {wait}s...", flush=True)
                time.sleep(wait)
                continue
            r.raise_for_status()
            data = r.json()
            status = data.get("status", "")
            if status == "done":
                return data.get("metadata", {})
            elif status in ("failed", "error"):
                raise Exception(f"TTS task failed: {data.get('error_message', 'unknown')}")
            time.sleep(interval)
        raise TimeoutError(f"TTS polling timeout after {max_wait}s for task {task_id}")

    def download(self, url, dest_path):
        """Download audio file."""
        dest_path = Path(dest_path)
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        r = self.session.get(url, stream=True, timeout=60)
        r.raise_for_status()
        with open(dest_path, "wb") as f:
            for chunk in r.iter_content(chunk_size=8192):
                f.write(chunk)
        return dest_path

    def generate(self, text, output_path):
        """Full flow: submit → poll → download. Returns output path."""
        task_id = self.submit(text)
        metadata = self.poll(task_id)
        audio_url = metadata.get("audio_url")
        if not audio_url:
            raise Exception(f"No audio_url in metadata: {metadata}")
        self.download(audio_url, output_path)
        return output_path

    def submit_sfx(self, text, duration_seconds=None, loop=False, prompt_influence=0.3):
        """Submit sound effect generation. Returns task_id."""
        url = f"{self.BASE_URL}/v1/task/sound-effect"
        payload = {
            "text": text[:450],  # max 450 chars
            "model_id": "eleven_text_to_sound_v2",
            "prompt_influence": prompt_influence,
            "loop": loop,
        }
        if duration_seconds is not None:
            payload["duration_seconds"] = max(0.5, min(30.0, duration_seconds))
        r = self.session.post(url, json=payload, timeout=30)
        r.raise_for_status()
        data = r.json()
        if not data.get("success"):
            raise Exception(f"SFX submit failed: {data}")
        return data["task_id"]

    def generate_sfx(self, text, output_path, duration_seconds=None, loop=False):
        """Full SFX flow: submit → poll → download. Returns output path."""
        task_id = self.submit_sfx(text, duration_seconds, loop)
        metadata = self.poll(task_id)
        audio_url = metadata.get("output_uri") or metadata.get("audio_url")
        if not audio_url:
            raise Exception(f"No audio URL in SFX metadata: {metadata}")
        self.download(audio_url, output_path)
        return output_path

    def submit_music(self, idea, title="Documentary Score", instrumental=True,
                     model="music-2.5+", n=1):
        """Submit music generation. Returns task_id."""
        url = f"{self.BASE_URL}/v1m/task/music-generation"
        payload = {
            "model": model,
            "generation_type": 1,
            "idea": idea[:2000],
            "title": title[:40],
            "n": n,
            "rewrite_idea_switch": False,
            "instrumental": instrumental,
        }
        if instrumental:
            payload["lyrics"] = ""
        r = self.session.post(url, json=payload, timeout=30)
        r.raise_for_status()
        data = r.json()
        if not data.get("success"):
            raise Exception(f"Music submit failed: {data}")
        return data["task_id"]

    def generate_music(self, idea, output_path, title="Documentary Score",
                       instrumental=True, model="music-2.5+"):
        """Full music flow: submit → poll → download. Returns output path."""
        task_id = self.submit_music(idea, title, instrumental, model)
        metadata = self.poll(task_id, max_wait=600)  # Music takes longer
        # Extract audio_url from nested structure
        music_result = metadata.get("music_result", {})
        tracks = music_result.get("data", [])
        if not tracks:
            raise Exception(f"No tracks in music metadata: {metadata}")
        audio_url = tracks[0].get("audio_url")
        if not audio_url:
            raise Exception(f"No audio_url in track: {tracks[0]}")
        self.download(audio_url, output_path)
        return output_path

    def get_audio_duration(self, file_path):
        """Get audio duration in seconds using ffprobe or pydub."""
        try:
            import subprocess
            result = subprocess.run(
                ["ffprobe", "-v", "quiet", "-show_entries", "format=duration",
                 "-of", "csv=p=0", str(file_path)],
                capture_output=True, text=True, timeout=10
            )
            return float(result.stdout.strip())
        except (FileNotFoundError, ValueError):
            # Fallback: pydub
            try:
                from pydub import AudioSegment
                audio = AudioSegment.from_mp3(str(file_path))
                return len(audio) / 1000.0
            except ImportError:
                # Last resort: estimate from file size (~16KB per second for 128kbps MP3)
                size = Path(file_path).stat().st_size
                return size / 16000.0
