"""Tests for the OpenRouter TTS backend and UI/config integration."""

from __future__ import annotations

import io
import json
import urllib.error

import pytest

from heard.tts.openrouter import (
    API_BASE,
    DEFAULT_APP_TITLE,
    DEFAULT_HTTP_REFERER,
    DEFAULT_MODEL_ID,
    DEFAULT_VOICE_ID,
    MAX_SPEED,
    MIN_SPEED,
    OpenRouterError,
    OpenRouterTTS,
    _clamp_speed,
    _resolve_voice_id,
)


class _FakeResponse:
    def __init__(self, audio: bytes = b"ID3fake-mp3-bytes") -> None:
        self._audio = audio

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self) -> bytes:
        return self._audio


@pytest.fixture
def captured(monkeypatch):
    seen: dict = {}

    def _fake_urlopen(req, timeout=None, context=None):
        seen["url"] = req.full_url
        seen["method"] = req.method
        seen["headers"] = {k.lower(): v for k, v in req.headers.items()}
        seen["body"] = json.loads(req.data.decode("utf-8"))
        seen["timeout"] = timeout
        return _FakeResponse(seen.get("audio", b"ID3fake-mp3-bytes"))

    monkeypatch.setattr("urllib.request.urlopen", _fake_urlopen)
    return seen


def test_request_shape_and_attribution_headers(captured, tmp_path):
    out = tmp_path / "nested" / "speech.mp3"
    tts = OpenRouterTTS(api_key=" sk-or-v1-test ")
    tts.synth_to_file("Build finished with zero errors.", "", 1.05, "en", out)

    assert captured["url"] == f"{API_BASE}/audio/speech"
    assert captured["method"] == "POST"
    assert captured["headers"]["authorization"] == "Bearer sk-or-v1-test"
    assert captured["headers"]["content-type"] == "application/json"
    assert captured["headers"]["accept"] == "audio/mpeg"
    assert captured["headers"]["http-referer"] == DEFAULT_HTTP_REFERER
    assert captured["headers"]["x-title"] == DEFAULT_APP_TITLE
    assert captured["body"] == {
        "model": DEFAULT_MODEL_ID,
        "input": "Build finished with zero errors.",
        "voice": DEFAULT_VOICE_ID,
        "response_format": "mp3",
        "speed": 1.05,
    }
    assert out.read_bytes() == b"ID3fake-mp3-bytes"


def test_model_and_voice_overrides(captured, tmp_path):
    out = tmp_path / "out.mp3"
    tts = OpenRouterTTS(api_key="sk-or-1", model_id="openai/tts-1-hd")
    tts.synth_to_file("Hello", "nova", 1.25, "en", out)

    assert captured["body"]["model"] == "openai/tts-1-hd"
    assert captured["body"]["voice"] == "nova"
    assert captured["body"]["speed"] == 1.25


def test_empty_model_id_falls_back_to_default():
    tts = OpenRouterTTS(api_key="sk-or-1", model_id="   ")
    assert tts.model_id == DEFAULT_MODEL_ID
    assert tts.AUDIO_EXT == ".mp3"
    assert tts.MAX_NATIVE_SPEED == MAX_SPEED == 2.0


def test_is_configured_checks_stripped_key():
    assert OpenRouterTTS(api_key="sk-or-1").is_configured() is True
    assert OpenRouterTTS(api_key="  ").is_configured() is False
    assert OpenRouterTTS(api_key="").is_configured() is False


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("", DEFAULT_VOICE_ID),
        ("   ", DEFAULT_VOICE_ID),
        ("JBFqnCBsd6RMkjVDRZzb", DEFAULT_VOICE_ID),  # 20-char ElevenLabs ID filtered
        ("bm_george", "bm_george"),
        ("af_sarah", "af_sarah"),
        ("geffen_32", "geffen_32"),
    ],
)
def test_resolve_voice_id(raw, expected):
    assert _resolve_voice_id(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, 1.0),
        ("bad", 1.0),
        (0.1, MIN_SPEED),
        (0.5, 0.5),
        (1.15, 1.15),
        (2.0, 2.0),
        (4.0, MAX_SPEED),
    ],
)
def test_clamp_speed(raw, expected):
    assert _clamp_speed(raw) == expected


def test_missing_key_raises(tmp_path):
    tts = OpenRouterTTS(api_key="")
    with pytest.raises(OpenRouterError, match="no OpenRouter API key"):
        tts.synth_to_file("hi", "", 1.0, "en", tmp_path / "out.mp3")


def test_http_error_surfaces_status_and_detail(monkeypatch, tmp_path):
    def _boom(req, timeout=None, context=None):
        raise urllib.error.HTTPError(
            req.full_url,
            402,
            "Payment Required",
            {},
            io.BytesIO(b'{"error":"insufficient credits"}'),
        )

    monkeypatch.setattr("urllib.request.urlopen", _boom)
    tts = OpenRouterTTS(api_key="sk-or-1")
    with pytest.raises(OpenRouterError, match="OpenRouter HTTP 402.*insufficient credits"):
        tts.synth_to_file("hi", "", 1.0, "en", tmp_path / "out.mp3")


def test_network_error_raises_openrouter_error(monkeypatch, tmp_path):
    def _boom(req, timeout=None, context=None):
        raise urllib.error.URLError("dns failed")

    monkeypatch.setattr("urllib.request.urlopen", _boom)
    tts = OpenRouterTTS(api_key="sk-or-1")
    with pytest.raises(OpenRouterError, match="OpenRouter network error"):
        tts.synth_to_file("hi", "", 1.0, "en", tmp_path / "out.mp3")


def test_empty_audio_response_raises(captured, tmp_path):
    captured["audio"] = b""
    tts = OpenRouterTTS(api_key="sk-or-1")
    with pytest.raises(OpenRouterError, match="empty audio"):
        tts.synth_to_file("hi", "", 1.0, "en", tmp_path / "out.mp3")


def test_ui_helpers_and_home_window_openrouter_support(tmp_path, monkeypatch):
    from heard import config, home_window, persona, ui

    # _resolve_onboarded heals drifted flag when openrouter_api_key is set.
    onboarded, heal = ui._resolve_onboarded(
        {"onboarded_rev": config.ONBOARDING_REV, "onboarded": False, "openrouter_api_key": "sk-or-1"}
    )
    assert (onboarded, heal) == (True, True)

    # Active path & error labels in UI.
    assert ui._active_path_label(None, {}, {"backend": "OpenRouterTTS"}) == "Voice path: OpenRouter (BYOK)"
    assert ui._error_label(None, "openrouter_auth") == "OpenRouter key invalid"
    assert ui._error_label(None, "openrouter_rate") == "OpenRouter out of credits"
    assert ui._error_label(None, "openrouter_network") == "OpenRouter unreachable"
    assert ui._error_label(None, "openrouter_voice") == "OpenRouter model or voice not found"

    # Persona frontmatter openrouter_voice + home_window _build_tts / _voice_for.
    p_dir = tmp_path / "personas"
    p_dir.mkdir()
    (p_dir / "custom.md").write_text(
        "---\nname: Custom\nvoice: george\nopenrouter_voice: bf_emma\n---\nSpeak crisply.\n",
        encoding="utf-8",
    )
    loaded = persona.load("custom", config_dir=tmp_path)
    assert loaded.openrouter_voice == "bf_emma"

    tts = home_window._build_tts({"openrouter_api_key": "sk-or-1", "openrouter_model": "hexgrad/kokoro-82m"})
    assert isinstance(tts, OpenRouterTTS)
    assert home_window._voice_for(tts, "jarvis", {"openrouter_voice": "af_bella"}) == "af_bella"
    monkeypatch.setattr("heard.persona.load", lambda name: loaded)
    assert home_window._voice_for(tts, "custom", {"openrouter_voice": "af_bella"}) == "bf_emma"
