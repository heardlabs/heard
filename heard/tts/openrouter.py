"""OpenRouter TTS backend.

Peer of ``ElevenLabsTTS`` and ``SpeechifyTTS``: same ``synth_to_file``
signature and stdlib-only ``urllib`` + ``certifi`` transport, so the
daemon's backend selector swaps providers without pulling in a heavy
HTTP client.

Calls OpenRouter's unified text-to-speech endpoint
(``POST https://openrouter.ai/api/v1/audio/speech``) with MP3 output and
defaults to ``hexgrad/kokoro-82m`` / ``bm_george``, while allowing users
to override ``openrouter_model`` and ``openrouter_voice`` to route to
any hosted TTS model on OpenRouter.

API reference: https://openrouter.ai/docs/api/api-reference/tts/create-speech
"""

from __future__ import annotations

import json
import re
import ssl
import urllib.error
import urllib.request
from pathlib import Path

try:
    import certifi  # type: ignore
except ImportError:  # pragma: no cover - dev installs without certifi
    certifi = None  # type: ignore

API_BASE = "https://openrouter.ai/api/v1"
DEFAULT_MODEL_ID = "hexgrad/kokoro-82m"
DEFAULT_VOICE_ID = "bm_george"
DEFAULT_HTTP_REFERER = "https://github.com/heardlabs/heard"
DEFAULT_APP_TITLE = "Heard"
DEFAULT_TIMEOUT_S = 10.0

# Swarm auto-assignment pool (see multi_agent.py). Matches Kokoro's
# curated 7-voice set (all valid on hexgrad/kokoro-82m, alternating
# gender and US/GB accent) and excludes DEFAULT_VOICE_ID (`bm_george`)
# so background swarm agents never collide with the focus agent's
# default voice.
AUTO_VOICE_POOL = (
    "af_sarah",     # US female
    "am_michael",   # US male
    "bf_emma",      # British female
    "bm_daniel",    # British male
    "af_nicole",    # US female
    "am_fenrir",    # US male
    "bf_isabella",  # British female
)

# ElevenLabs voice IDs are 20-char alphanumeric strings; if one slips in
# via an unguarded caller or pool mismatch on the default Kokoro model,
# map it back to DEFAULT_VOICE_ID rather than 404ing every utterance.
_ELEVENLABS_VOICE_ID_RE = re.compile(r"^[A-Za-z0-9]{20}$")

MIN_SPEED = 0.5
MAX_SPEED = 2.0


class OpenRouterError(RuntimeError):
    """Anything went wrong synthesising via OpenRouter."""


def _resolve_voice_id(voice: str) -> str:
    v = (voice or "").strip()
    if not v or _ELEVENLABS_VOICE_ID_RE.match(v):
        return DEFAULT_VOICE_ID
    return v


def _clamp_speed(speed: float) -> float:
    if speed is None:
        return 1.0
    try:
        s = float(speed)
    except (TypeError, ValueError):
        return 1.0
    return max(MIN_SPEED, min(MAX_SPEED, s))


class OpenRouterTTS:
    """Stateless OpenRouter TTS backend matching the ElevenLabs / Speechify interface."""

    AUDIO_EXT = ".mp3"
    MAX_NATIVE_SPEED = MAX_SPEED

    def __init__(
        self,
        api_key: str,
        model_id: str = DEFAULT_MODEL_ID,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        http_referer: str = DEFAULT_HTTP_REFERER,
        app_title: str = DEFAULT_APP_TITLE,
    ) -> None:
        self.api_key = (api_key or "").strip()
        self.model_id = (model_id or "").strip() or DEFAULT_MODEL_ID
        self.timeout_s = timeout_s
        self.http_referer = (http_referer or "").strip() or DEFAULT_HTTP_REFERER
        self.app_title = (app_title or "").strip() or DEFAULT_APP_TITLE
        if certifi is not None:
            self._ssl_ctx = ssl.create_default_context(cafile=certifi.where())
        else:
            self._ssl_ctx = ssl.create_default_context()

    def is_configured(self) -> bool:
        return bool(self.api_key)

    def synth_to_file(
        self,
        text: str,
        voice: str,
        speed: float,
        lang: str,
        out_path: Path,
    ) -> None:
        if not self.api_key:
            raise OpenRouterError("no OpenRouter API key configured")

        voice_id = _resolve_voice_id(voice)
        body = json.dumps(
            {
                "model": self.model_id,
                "input": text,
                "voice": voice_id,
                "response_format": "mp3",
                "speed": _clamp_speed(speed),
            }
        ).encode("utf-8")

        req = urllib.request.Request(
            f"{API_BASE}/audio/speech",
            data=body,
            method="POST",
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
                "Accept": "audio/mpeg",
                "HTTP-Referer": self.http_referer,
                "X-Title": self.app_title,
            },
        )

        try:
            with urllib.request.urlopen(
                req, timeout=self.timeout_s, context=self._ssl_ctx
            ) as resp:
                audio = resp.read()
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read().decode("utf-8", errors="replace")[:200]
            except Exception:
                pass
            raise OpenRouterError(f"OpenRouter HTTP {e.code}: {detail}") from e
        except (urllib.error.URLError, TimeoutError) as e:
            raise OpenRouterError(f"OpenRouter network error: {e}") from e

        if not audio:
            raise OpenRouterError("OpenRouter returned empty audio")

        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(audio)
