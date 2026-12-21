"""`claude_cli_fallback: false` turns off the `claude -p` fallback (#69).

With the key off, every LLM path must behave exactly as if no `claude`
binary were installed: no `claude` subprocess is spawned, and callers
land on the same no-LLM fallback they'd get on a machine without
Claude Code. With the key at its default, the CLI path still runs.

The fake binary is surfaced through PATH lookup (`shutil.which`), not
by stubbing `_find_claude_binary`, so the gate is exercised wherever
it lives. `subprocess.run` is stubbed to record every invocation.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
import yaml

from heard import cli, config, persona, providers

FAKE_CLAUDE = "/fake/bin/claude"
# A valid resume-intent label, so the classifier accepts it too.
CLI_REPLY = "catch_up"


@pytest.fixture
def claude_calls(monkeypatch):
    """No BYOK key, no Heard plan; record every subprocess.run call."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setattr(providers, "_CLAUDE_PATH_FALLBACKS", [])
    monkeypatch.setattr(providers.shutil, "which", lambda name: None)
    calls: list[list[str]] = []

    def fake_run(argv, *a, **kw):
        calls.append(list(argv))
        return SimpleNamespace(returncode=0, stdout=CLI_REPLY, stderr="")

    monkeypatch.setattr(providers.subprocess, "run", fake_run)
    return calls


def _install_claude(monkeypatch):
    monkeypatch.setattr(
        providers.shutil, "which", lambda name: FAKE_CLAUDE if name == "claude" else None
    )


def _write_config_text(text: str) -> None:
    config.ensure_dirs()
    config.CONFIG_PATH.write_text(text, encoding="utf-8")


def _narrate():
    return persona.load("jarvis").rewrite("final", "Tests passed.", "final_short", {}, {})


def _digest():
    events = [{"tag": "tool_edit", "neutral": "Editing auth.py"}]
    return persona.summarize_project(persona.load("jarvis"), "api", events, member_count=1)


def _classify():
    # Hits neither keyword set, so it goes to the LLM ladder.
    return persona.classify_resume_intent("hmm what were we doing")


PATHS = [
    pytest.param(_narrate, id="narration"),
    pytest.param(_digest, id="digest"),
    pytest.param(_classify, id="resume_intent"),
]


@pytest.mark.parametrize("call", PATHS)
def test_fallback_off_behaves_like_no_claude_binary(call, claude_calls, monkeypatch):
    baseline = call()  # no binary on disk
    assert claude_calls == []

    _install_claude(monkeypatch)
    _write_config_text("claude_cli_fallback: false\n")

    assert call() == baseline
    assert claude_calls == []


@pytest.mark.parametrize("call", PATHS)
def test_fallback_default_still_uses_claude_cli(call, claude_calls, monkeypatch):
    _install_claude(monkeypatch)
    assert config.load().get("claude_cli_fallback", True) is True

    assert call() == CLI_REPLY
    assert len(claude_calls) == 1
    assert claude_calls[0][0] == FAKE_CLAUDE
    assert "-p" in claude_calls[0]


def test_config_set_false_string_disables_fallback(claude_calls, monkeypatch):
    """`heard config set claude_cli_fallback false` coerces the string
    the same way as the other bool keys, so the gate sees a real False."""
    monkeypatch.setattr(cli.client, "send", lambda *a, **kw: None)
    _install_claude(monkeypatch)

    cli.config_set("claude_cli_fallback", "false")

    assert yaml.safe_load(config.CONFIG_PATH.read_text(encoding="utf-8"))["claude_cli_fallback"] is False
    assert _digest() is None
    assert claude_calls == []

    cli.config_set("claude_cli_fallback", "true")
    assert _digest() == CLI_REPLY
    assert len(claude_calls) == 1


@pytest.mark.parametrize(
    "value",
    ["false", "off", "no", "0", '"false"', "'no'"],
)
def test_hand_edited_off_values_disable_fallback(value, claude_calls, monkeypatch):
    """Any spelling a user might hand-type for "off" in config.yaml must
    keep `claude -p` from running; a privacy switch shouldn't fail open
    on a quoted string."""
    _install_claude(monkeypatch)
    _write_config_text(f"claude_cli_fallback: {value}\n")

    assert _digest() is None
    assert claude_calls == []


def test_project_config_cannot_turn_global_opt_out_back_on(claude_calls, monkeypatch, tmp_path):
    """The key is global-only: a repo's `.heard.yaml` can't re-enable it."""
    _install_claude(monkeypatch)
    _write_config_text("claude_cli_fallback: false\n")
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / config.PROJECT_FILE).write_text("claude_cli_fallback: true\n", encoding="utf-8")
    monkeypatch.chdir(repo)

    assert _digest() is None
    assert claude_calls == []


def test_unreadable_config_with_opt_out_does_not_spawn_claude(claude_calls, monkeypatch):
    """If config.yaml says false but can't be decoded, the gate must not
    fail open (neighbour `_managed_rewrite_available` fails closed)."""
    _install_claude(monkeypatch)
    config.ensure_dirs()
    config.CONFIG_PATH.write_bytes(b"claude_cli_fallback: false\npersona: caf\xe9\n")

    assert providers._claude_cli_binary() is None
    assert claude_calls == []
