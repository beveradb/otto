import os
from unittest.mock import MagicMock

import pytest

from otto.backends import base


def test_pane_info_dataclass():
    info = base.PaneInfo(session_id="X", name="wfm-worker-A", tty="/dev/ttys001")
    assert info.session_id == "X"
    assert info.name == "wfm-worker-A"
    assert info.tty == "/dev/ttys001"


def test_pane_backend_is_abstract():
    with pytest.raises(TypeError):
        base.PaneBackend()


def test_detect_backend_iterm2(monkeypatch):
    monkeypatch.setenv("ITERM_SESSION_ID", "ABC")
    monkeypatch.delenv("TMUX", raising=False)

    iterm = MagicMock()
    monkeypatch.setattr(base, "_iterm2_backend_factory", lambda: iterm)

    assert base.detect_backend() is iterm


def test_detect_backend_tmux(monkeypatch):
    """When $TMUX is set and $ITERM_SESSION_ID is not, detect_backend must
    return a TmuxBackend instance via the factory indirection."""
    monkeypatch.delenv("ITERM_SESSION_ID", raising=False)
    monkeypatch.setenv("TMUX", "/tmp/tmux-1000/default,12345,0")

    tmux_backend = MagicMock()
    monkeypatch.setattr(base, "_tmux_backend_factory", lambda: tmux_backend)

    assert base.detect_backend() is tmux_backend


def test_detect_backend_iterm2_takes_precedence_over_tmux(monkeypatch):
    """If both are set (e.g. tmux launched inside iTerm2 — common on macOS),
    prefer iTerm2: the user is at the GUI and the AppleScript backend gives
    them iTerm-native pane labels and bell sounds. tmux backend is for
    headless / VM use."""
    monkeypatch.setenv("ITERM_SESSION_ID", "ABC")
    monkeypatch.setenv("TMUX", "/tmp/tmux-1000/default,12345,0")

    iterm = MagicMock()
    tmux_backend = MagicMock()
    monkeypatch.setattr(base, "_iterm2_backend_factory", lambda: iterm)
    monkeypatch.setattr(base, "_tmux_backend_factory", lambda: tmux_backend)

    assert base.detect_backend() is iterm


def test_detect_backend_wfm_backend_env_override_tmux(monkeypatch):
    """`OTTO_BACKEND=tmux` is the systemd-daemon's escape hatch — it has neither
    ITERM_SESSION_ID nor TMUX in env (no parent shell) but needs to talk to
    the user's tmux server. Without this override, `detect_backend()` raises
    NoSupportedBackend, the daemon's `live_session_uuids()` returns empty,
    and every registered pane looks like a ghost."""
    monkeypatch.delenv("ITERM_SESSION_ID", raising=False)
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.setenv("OTTO_BACKEND", "tmux")

    tmux_backend = MagicMock()
    monkeypatch.setattr(base, "_tmux_backend_factory", lambda: tmux_backend)

    assert base.detect_backend() is tmux_backend


def test_detect_backend_wfm_backend_takes_precedence_over_env_vars(monkeypatch):
    """When both OTTO_BACKEND and a multiplexer env var are set, OTTO_BACKEND
    wins. Lets the daemon force-select tmux even if some stray ITERM_SESSION_ID
    leaks through."""
    monkeypatch.setenv("ITERM_SESSION_ID", "ABC")  # would normally pick iterm2
    monkeypatch.setenv("OTTO_BACKEND", "tmux")

    iterm = MagicMock()
    tmux_backend = MagicMock()
    monkeypatch.setattr(base, "_iterm2_backend_factory", lambda: iterm)
    monkeypatch.setattr(base, "_tmux_backend_factory", lambda: tmux_backend)

    assert base.detect_backend() is tmux_backend


def test_detect_backend_no_match_raises(monkeypatch):
    monkeypatch.delenv("ITERM_SESSION_ID", raising=False)
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.delenv("OTTO_BACKEND", raising=False)
    with pytest.raises(base.NoSupportedBackend):
        base.detect_backend()
