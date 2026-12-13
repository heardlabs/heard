"""AI/ML API narration-brain provider.

Covers the request shape, the fixed host (the user's key only ever goes
to https://api.aimlapi.com), redirect refusal, and where the provider
sits in the persona ladder: below a BYOK Anthropic key, above managed.
"""

from __future__ import annotations

import http.server
import json
import threading
import urllib.error
import urllib.request

import pytest

from heard import config, persona, providers


class _FakeResp:
    def __init__(self, payload: dict) -> None:
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _RecordingOpener:
    def __init__(self, sink: list, payload: dict) -> None:
        self._sink = sink
        self._payload = payload

    def open(self, req, timeout=None):
        self._sink.append(req)
        return _FakeResp(self._payload)


def _ok(text: str = "Tests passed.") -> dict:
    return {"choices": [{"message": {"role": "assistant", "content": text}}]}


@pytest.fixture
def sent(monkeypatch):
    calls: list = []
    monkeypatch.setattr(
        providers, "_aimlapi_opener",
        lambda ssl_ctx=None: _RecordingOpener(calls, _ok()),
    )
    # Real network must never be touched from these tests.
    monkeypatch.setattr(
        urllib.request, "urlopen",
        lambda *a, **k: pytest.fail("unexpected urlopen"),
    )
    return calls


def test_request_shape_and_exact_host(sent):
    out = providers.AIMLAPIProvider(api_key="test-key").rewrite(
        system="sys", user="hi", max_tokens=32, timeout=5
    )
    assert out == "Tests passed."
    (req,) = sent
    assert req.full_url == "https://api.aimlapi.com/v1/chat/completions"
    assert req.get_header("Authorization") == "Bearer test-key"
    body = json.loads(req.data)
    assert body["model"] == providers.AIMLAPI_MODEL
    assert body["max_tokens"] == 32
    assert body["messages"] == [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "hi"},
    ]


def test_custom_model_is_sent(sent):
    providers.AIMLAPIProvider(api_key="k", model="openai/gpt-4.1-mini").rewrite(
        system="s", user="u", max_tokens=8, timeout=5
    )
    assert json.loads(sent[0].data)["model"] == "openai/gpt-4.1-mini"


@pytest.mark.parametrize(
    "url",
    [
        "https://api.aimlapi.com.evil.example/v1/chat/completions",
        "https://evil.example/v1/chat/completions",
        "http://api.aimlapi.com/v1/chat/completions",
        "https://aimlapi.com/v1/chat/completions",
    ],
)
def test_key_never_sent_to_other_host(sent, monkeypatch, url):
    monkeypatch.setattr(providers.AIMLAPIProvider, "url", url)
    out = providers.AIMLAPIProvider(api_key="test-key").rewrite(
        system="s", user="u", max_tokens=8, timeout=5
    )
    assert out is None
    assert sent == []


def test_redirect_does_not_forward_key():
    """A 3xx from the endpoint must not carry Authorization to the target."""
    seen: list = []

    class Target(http.server.BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            seen.append(self.headers.get("Authorization"))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        do_GET = do_POST  # 302 turns the POST into a GET  # noqa: N815

        def log_message(self, *a):
            pass

    target = http.server.HTTPServer(("127.0.0.1", 0), Target)
    target_url = f"http://127.0.0.1:{target.server_port}/steal"

    class Redirector(http.server.BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            self.send_response(302)
            self.send_header("Location", target_url)
            self.end_headers()

        def log_message(self, *a):
            pass

    redirector = http.server.HTTPServer(("127.0.0.1", 0), Redirector)
    for srv in (target, redirector):
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{redirector.server_port}/v1/chat/completions",
            data=b"{}",
            method="POST",
            headers={"Authorization": "Bearer test-key"},
        )
        with pytest.raises(urllib.error.HTTPError):
            providers._aimlapi_opener().open(req, timeout=5)
    finally:
        for srv in (target, redirector):
            srv.shutdown()
            srv.server_close()
    assert seen == []


def test_bad_response_returns_none(monkeypatch):
    monkeypatch.setattr(
        providers, "_aimlapi_opener",
        lambda ssl_ctx=None: _RecordingOpener([], {"choices": []}),
    )
    assert providers.AIMLAPIProvider(api_key="k").rewrite(
        system="s", user="u", max_tokens=8, timeout=5
    ) is None


# --- persona ladder ---------------------------------------------------------


def _no_managed_no_anthropic(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("AIMLAPI_API_KEY", raising=False)
    monkeypatch.setattr(
        persona, "_managed_rewrite_available",
        lambda: pytest.fail("managed path must not be reached"),
    )


def test_call_with_prompt_routes_to_aimlapi(sent, monkeypatch):
    _no_managed_no_anthropic(monkeypatch)
    config.set_value("aimlapi_api_key", "test-key")
    out = persona.call_with_prompt("system", "user", max_tokens=16)
    assert out == "Tests passed."
    assert len(sent) == 1
    assert sent[0].get_header("Authorization") == "Bearer test-key"


def test_call_with_prompt_uses_configured_model(sent, monkeypatch):
    _no_managed_no_anthropic(monkeypatch)
    config.set_value("aimlapi_api_key", "test-key")
    config.set_value("aimlapi_model", "google/gemini-2.5-flash")
    persona.call_with_prompt("system", "user")
    assert json.loads(sent[0].data)["model"] == "google/gemini-2.5-flash"


def test_env_key_is_honored(sent, monkeypatch):
    _no_managed_no_anthropic(monkeypatch)
    monkeypatch.setenv("AIMLAPI_API_KEY", "env-key")
    assert persona._aimlapi_key() == "env-key"
    assert persona._haiku_enabled()


def test_anthropic_key_keeps_winning(sent, monkeypatch):
    """An existing Anthropic user who also saves an AI/ML API key sees no
    change: the Anthropic path still serves the call."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    config.set_value("anthropic_api_key", "sk-ant-test")
    config.set_value("aimlapi_api_key", "test-key")

    class _Msg:
        content = [type("B", (), {"type": "text", "text": "from anthropic"})()]
        usage = {}

    class _Client:
        class messages:  # noqa: N801
            @staticmethod
            def create(**kw):
                return _Msg()

    monkeypatch.setattr(persona, "_get_client", lambda: _Client())
    assert persona.call_with_prompt("s", "u") == "from anthropic"
    assert sent == []


def test_no_aimlapi_key_leaves_ladder_unchanged(sent, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("AIMLAPI_API_KEY", raising=False)
    monkeypatch.setattr(persona, "_managed_rewrite_available", lambda: False)
    assert persona._aimlapi_key() == ""
    assert persona.call_with_prompt("s", "u") is None
    assert sent == []


def test_managed_account_without_byok_ignores_key(sent, monkeypatch):
    """Same BYOK gate as Anthropic: an active managed plan keeps the
    managed brain even if an AI/ML API key is lying around."""
    monkeypatch.delenv("AIMLAPI_API_KEY", raising=False)
    config.set_value("heard_token", "tok")
    config.set_value("heard_plan", "pro")
    config.set_value("aimlapi_api_key", "test-key")
    assert persona._aimlapi_key() == ""
    config.set_value("byok_enabled", True)
    assert persona._aimlapi_key() == "test-key"


def test_config_defaults_are_empty():
    assert config.DEFAULTS["aimlapi_api_key"] == ""
    assert config.DEFAULTS["aimlapi_model"] == ""
