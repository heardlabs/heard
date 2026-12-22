"""Smoke tests for the ANSI stripper and flush logic. The PTY run loop
itself is integration-tested manually — hard to assert in unit tests."""

import os
import signal
import sys

import pytest

from heard import wrapper


def test_strip_ansi_removes_color_codes():
    out = wrapper._strip_ansi("\x1b[31mhello\x1b[0m world")
    assert out == "hello world"


def test_strip_ansi_removes_cursor_codes():
    out = wrapper._strip_ansi("\x1b[2Kfoo\x1b[3A")
    assert out == "foo"


def test_strip_ansi_drops_bell_and_control_bytes():
    out = wrapper._strip_ansi("\x07hi\x01there")
    assert out == "hithere"


def test_strip_ansi_preserves_newlines_and_tabs():
    out = wrapper._strip_ansi("line1\nline2\tcol2")
    assert out == "line1\nline2\tcol2"


def test_strip_ansi_handles_osc_sequences():
    # OSC: window title set
    out = wrapper._strip_ansi("\x1b]0;window-title\x07visible text")
    assert out == "visible text"


def test_run_on_windows_waits_and_returns_child_exit_code(monkeypatch):
    """Windows has no PTY path, so `heard run` runs the command directly.
    It must *wait* and hand the exit code back: os.execvp starts a new
    process on Windows and returns the shell to the prompt immediately,
    losing the child's status."""
    monkeypatch.setattr(wrapper, "_IS_WINDOWS", True)

    code = wrapper.run([sys.executable, "-c", "raise SystemExit(3)"])

    assert code == 3


@pytest.mark.skipif(sys.platform == "win32", reason="the PTY loop is POSIX-only")
def test_run_keeps_exit_code_when_loop_reaps_child(monkeypatch):
    """The loop can reap the child with WNOHANG before the PTY hits EOF.
    On Linux the background process here holds the PTY open, which forces it."""
    master, slave = os.openpty()
    with os.fdopen(slave, "r+b", buffering=0) as tty_file:
        monkeypatch.setattr(sys, "stdin", tty_file)
        monkeypatch.setattr(sys, "stdout", tty_file)
        previous_winch = signal.getsignal(signal.SIGWINCH)
        try:
            code = wrapper.run(["sh", "-c", "trap '' HUP; sleep 1 & exit 3"])
        finally:
            signal.signal(signal.SIGWINCH, previous_winch)
            os.close(master)

    assert code == 3
