"""Narration LLM providers.

Four implementations of the same ``rewrite(system, user, max_tokens,
timeout) -> str | None`` shape:

- ``AnthropicAPIProvider`` — direct Anthropic HTTPS via the SDK.
- ``AIMLAPIProvider`` — AI/ML API's OpenAI-compatible Chat Completions
  (api.aimlapi.com) with the user's own key.
- ``ManagedAPIProvider`` — proxied through ``api.heard.dev`` with a
  Heard bearer; the user never sees our key.
- ``ClaudeCLIProvider`` — shells out to ``claude -p``, OAuth from the
  user's keychain.

The persona layer (`heard.persona`) decides which one to use per call
based on what's configured. ``None`` from any of them means "this
provider couldn't handle it"; the persona layer falls through to
templates.
"""

from __future__ import annotations

import json
import os
import shutil
import ssl
import subprocess
import tempfile
import urllib.error
import urllib.parse
import urllib.request

HAIKU_MODEL = "claude-haiku-4-5-20251001"

# Heard.app launches with a sanitized PATH; cover the npm-global and
# Homebrew prefixes where `claude` usually lives.
_CLAUDE_PATH_FALLBACKS = (
    os.path.expanduser("~/.npm-global/bin/claude"),
    "/opt/homebrew/bin/claude",
    "/usr/local/bin/claude",
    os.path.expanduser("~/.volta/bin/claude"),
    os.path.expanduser("~/.local/bin/claude"),
)


class AnthropicAPIProvider:
    name = "anthropic-api"

    def __init__(self, api_key: str) -> None:
        self._api_key = api_key
        self._client = None

    def _get_client(self):
        if self._client is None:
            try:
                from anthropic import Anthropic

                self._client = Anthropic(api_key=self._api_key)
            except Exception:
                self._client = False
        return self._client or None

    def rewrite(
        self, system: str, user: str, max_tokens: int, timeout: float
    ) -> str | None:
        client = self._get_client()
        if client is None:
            return None
        try:
            msg = client.messages.create(
                model=HAIKU_MODEL,
                max_tokens=max_tokens,
                system=system,
                messages=[{"role": "user", "content": user}],
                timeout=timeout,
            )
            parts = [b.text for b in msg.content if getattr(b, "type", "") == "text"]
            out = " ".join(p.strip() for p in parts if p).strip()
            return out or None
        except Exception:
            return None


AIMLAPI_BASE_URL = "https://api.aimlapi.com/v1"
AIMLAPI_HOST = "api.aimlapi.com"
# Same Haiku checkpoint the Anthropic path narrates with, served over AI/ML
# API's OpenAI-compatible Chat Completions endpoint — so personas sound the
# same whichever key the user brought. Override with `aimlapi_model`.
AIMLAPI_MODEL = "anthropic/claude-haiku-4.5"


class _RefuseRedirect(urllib.request.HTTPRedirectHandler):
    """urllib re-sends every header (Authorization included) to whatever
    host a 3xx points at. The AI/ML API key must only ever reach
    api.aimlapi.com, so a redirect is treated as a failed call."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(
            req.full_url, code, f"refusing redirect to {newurl}", headers, fp
        )


def _aimlapi_opener(ssl_ctx: ssl.SSLContext | None = None):
    handlers = [_RefuseRedirect()]
    if ssl_ctx is not None:
        handlers.append(urllib.request.HTTPSHandler(context=ssl_ctx))
    return urllib.request.build_opener(*handlers)


class AIMLAPIProvider:
    """AI/ML API (aimlapi.com) — OpenAI-compatible Chat Completions with
    the user's own key. The endpoint is fixed: the key is sent only to
    https://api.aimlapi.com and never follows a redirect elsewhere."""

    name = "aimlapi"
    url = f"{AIMLAPI_BASE_URL}/chat/completions"

    def __init__(self, api_key: str, model: str = "") -> None:
        self._api_key = api_key
        self._model = (model or "").strip() or AIMLAPI_MODEL

    def rewrite(
        self, system: str, user: str, max_tokens: int, timeout: float
    ) -> str | None:
        parsed = urllib.parse.urlsplit(self.url)
        if parsed.scheme != "https" or parsed.hostname != AIMLAPI_HOST:
            return None
        body = {
            "model": self._model,
            "max_tokens": max_tokens,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        }
        try:
            try:
                import certifi  # type: ignore

                ssl_ctx = ssl.create_default_context(cafile=certifi.where())
            except ImportError:
                ssl_ctx = ssl.create_default_context()
            req = urllib.request.Request(
                self.url,
                data=json.dumps(body).encode("utf-8"),
                method="POST",
                headers={
                    "Authorization": f"Bearer {self._api_key}",
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                    "User-Agent": "Heard-daemon/1.0",
                },
            )
            with _aimlapi_opener(ssl_ctx).open(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8") or "{}")
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError, ValueError):
            return None
        # {"choices": [{"message": {"content": "..."}}], ...}
        choices = (data.get("choices") or []) if isinstance(data, dict) else []
        if not choices:
            return None
        content = ((choices[0] or {}).get("message") or {}).get("content") or ""
        if not isinstance(content, str):
            return None
        out = content.strip()
        return out or None


class ManagedAPIProvider:
    """Heard cloud LLM proxy. The browser-side bearer authenticates the
    call; our Worker swaps in the server-side Anthropic key, runs the
    same prompt-caching + char-metering as the per-event rewrite path,
    and returns the standard Messages response shape."""

    name = "managed-api"

    def __init__(
        self, token: str, base_url: str = "https://api.heard.dev"
    ) -> None:
        self._token = token
        self._base_url = base_url.rstrip("/")

    def rewrite(
        self, system: str, user: str, max_tokens: int, timeout: float
    ) -> str | None:
        body = {
            "system": system,
            "messages": [{"role": "user", "content": user}],
            "model": HAIKU_MODEL,
            "max_tokens": max_tokens,
        }
        try:
            try:
                import certifi  # type: ignore

                ssl_ctx = ssl.create_default_context(cafile=certifi.where())
            except ImportError:
                ssl_ctx = ssl.create_default_context()
            req = urllib.request.Request(
                f"{self._base_url}/v1/persona-rewrite",
                data=json.dumps(body).encode("utf-8"),
                method="POST",
                headers={
                    "Authorization": f"Bearer {self._token}",
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                    # Cloudflare bot-fight rejects the default urllib UA
                    # with 403; identify as Heard explicitly.
                    "User-Agent": "Heard-daemon/1.0",
                },
            )
            with urllib.request.urlopen(req, timeout=timeout, context=ssl_ctx) as resp:
                data = json.loads(resp.read().decode("utf-8") or "{}")
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError, ValueError):
            return None
        parts = [
            b.get("text", "")
            for b in data.get("content", [])
            if b.get("type") == "text"
        ]
        out = " ".join(p.strip() for p in parts if p).strip()
        return out or None


class ClaudeCLIProvider:
    name = "claude-cli"
    # Node startup + auth verification overruns the 2.5s HTTPS budget.
    MIN_TIMEOUT_S = 8.0

    def __init__(self, binary: str) -> None:
        self._binary = binary

    def _build_argv(self, system: str, user: str) -> list[str]:
        return [
            self._binary,
            "-p",
            "--model", HAIKU_MODEL,
            # No tool calls → no Pre/PostToolUse hooks → no recursion.
            "--tools", "",
            "--disable-slash-commands",
            "--no-session-persistence",
            # Skip ~/.claude/settings.json (where Heard's Stop hook is).
            "--setting-sources", "project",
            "--output-format", "text",
            "--system-prompt", system,
            user,
        ]

    def _build_env(self) -> dict[str, str]:
        env = dict(os.environ)
        # Latch in case Stop hook still fires; heard.hook.main checks this.
        env["HEARD_HOOK_DISABLED"] = "1"
        # Blank-string key makes claude pick the wrong auth path.
        if not env.get("ANTHROPIC_API_KEY", "").strip():
            env.pop("ANTHROPIC_API_KEY", None)
        return env

    def rewrite(
        self, system: str, user: str, max_tokens: int, timeout: float
    ) -> str | None:
        del max_tokens  # claude -p doesn't expose it; system prompt caps length.
        try:
            res = subprocess.run(
                self._build_argv(system, user),
                env=self._build_env(),
                # Run from tempdir so claude can't pick up CLAUDE.md or
                # project-local .claude/ from whatever cwd the daemon is in.
                cwd=tempfile.gettempdir(),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=max(timeout, self.MIN_TIMEOUT_S),
            )
        except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
            return None
        if res.returncode != 0:
            return None
        return (res.stdout or "").strip() or None


def _find_claude_binary() -> str | None:
    p = shutil.which("claude")
    if p:
        return p
    for cand in _CLAUDE_PATH_FALLBACKS:
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None
