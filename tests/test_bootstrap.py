"""Unit tests for `otto bootstrap` (workspace#356).

Mocks the tmux subprocess + the polling helpers; we never spawn real
panes or claude processes here. The end-to-end VM verification is in
the session-summary doc.
"""
from __future__ import annotations

import subprocess
from unittest.mock import MagicMock

import pytest

from otto import state
from otto.commands import bootstrap


@pytest.fixture
def fake_tmux(monkeypatch):
    """Replace `subprocess.run` for tmux invocations with a controllable fake.

    Returns a mock the test can configure. Calls are recorded in
    ``mock.call_args_list``; default return is a CompletedProcess with
    rc=0 and empty stdout — tests override per-call behaviour by setting
    ``mock.side_effect`` to a list / function.
    """
    calls: list[list[str]] = []

    def fake_run(args, **kwargs):
        calls.append(list(args))
        rc = 0
        stdout = ""
        if args and args[0] == "tmux":
            sub = args[1] if len(args) > 1 else ""
            if sub == "has-session":
                rc = fake_run.has_session_rc
            elif sub == "list-panes":
                stdout = fake_run.list_panes_stdout
            elif sub == "capture-pane":
                stdout = fake_run.capture_pane_stdout
        return subprocess.CompletedProcess(args, rc, stdout=stdout, stderr="")

    fake_run.calls = calls
    fake_run.has_session_rc = 0
    fake_run.list_panes_stdout = "%0\n"
    fake_run.capture_pane_stdout = ""
    monkeypatch.setattr(bootstrap.subprocess, "run", fake_run)
    return fake_run


@pytest.fixture
def fake_setup(monkeypatch):
    """Stub out `setup.setup()` so tests don't make real GH API calls."""
    called = MagicMock()

    def fake(*, backend, by_pane="manager"):
        called(backend=backend, by_pane=by_pane)
        # setup() is responsible for registering panes — emulate that here.
        s = state.empty_state()
        # Use the seeded TMUX_PANE as the manager pane id (matches real
        # tmux semantics — setup_layout splits the seed pane and keeps it
        # as the manager).
        import os
        seed = os.environ.get("TMUX_PANE", "%0")
        state.register_pane(s, "manager", iterm_session_uuid=seed, name="wfm-manager")
        state.register_pane(s, "A", iterm_session_uuid="%1", name="wfm-worker-A")
        state.register_pane(s, "B", iterm_session_uuid="%2", name="wfm-worker-B")
        state.register_pane(s, "C", iterm_session_uuid="%3", name="wfm-worker-C")
        state.save(s)

    from otto.commands import setup as setup_mod
    monkeypatch.setattr(setup_mod, "setup", fake)
    return called


@pytest.fixture
def fake_backend(monkeypatch):
    """Stub TmuxBackend so send_text / submit_return don't shell out."""
    backend = MagicMock()
    backend.live_session_uuids.return_value = {"%0", "%1", "%2", "%3"}

    def fake_init(self):
        # __init__ just stores nothing; methods are MagicMock'd via the
        # class-level patch below.
        pass

    monkeypatch.setattr(bootstrap.TmuxBackend, "__init__", fake_init)
    monkeypatch.setattr(bootstrap.TmuxBackend, "live_session_uuids",
                        lambda self: backend.live_session_uuids())
    monkeypatch.setattr(bootstrap.TmuxBackend, "send_text",
                        lambda self, sid, text: backend.send_text(sid, text))
    monkeypatch.setattr(bootstrap.TmuxBackend, "submit_return",
                        lambda self, sid: backend.submit_return(sid))
    return backend


@pytest.fixture
def fast_polling(monkeypatch):
    """Make the polling loop tick instantly so tests don't wait."""
    monkeypatch.setattr(bootstrap.time, "sleep", lambda _: None)
    monkeypatch.setattr(bootstrap, "POLL_INTERVAL_S", 0)


# -----------------------------------------------------------------------------
# Happy-path tests
# -----------------------------------------------------------------------------


def test_dry_run_prints_plan_and_makes_no_mutations(fake_tmux, capsys):
    rc = bootstrap.cli(dry_run=True)
    assert rc == 0
    out = capsys.readouterr().out
    assert "[dry-run] otto bootstrap plan:" in out
    assert "create" in out or "exists, reuse" in out
    assert "otto setup --rebuild" in out
    assert "/loop /wfm-check-in" in out
    # Only `tmux has-session` should have been called (to render `create vs reuse`).
    sub_calls = [c for c in fake_tmux.calls if c and c[0] == "tmux"]
    assert all(c[1] == "has-session" for c in sub_calls), sub_calls


def test_creates_session_when_missing(fake_tmux, fake_setup, fake_backend, fast_polling, monkeypatch):
    fake_tmux.has_session_rc = 1  # session does not exist
    fake_tmux.list_panes_stdout = "%0\n"
    # Make polling immediately succeed at every step.
    monkeypatch.setattr(bootstrap, "_wait_for_text",
                        lambda *_a, **_kw: (True, "auto mode on"))
    rc = bootstrap.cli(dry_run=False)
    assert rc == 0
    new_session_calls = [
        c for c in fake_tmux.calls
        if len(c) >= 4 and c[0] == "tmux" and c[1] == "new-session"
    ]
    assert len(new_session_calls) == 1, fake_tmux.calls
    assert new_session_calls[0][:5] == ["tmux", "new-session", "-d", "-s", "otto"]


def test_creates_session_with_explicit_size_and_pinned(
    fake_tmux, fake_setup, fake_backend, fast_polling, monkeypatch,
):
    """Without ``-x``/``-y`` on ``new-session``, a detached tmux session
    defaults to 80×24 — and after the 2×2 split each worker pane is ~40×12.
    That's why markdown tables wrap to 4-char cells in the web viewer.

    The bootstrap MUST request a usable size (400×120) explicitly, AND
    set ``window-size manual`` so an operator's later ``tmux attach``
    from a smaller terminal doesn't shrink the window back down.
    """
    fake_tmux.has_session_rc = 1  # session does not exist
    fake_tmux.list_panes_stdout = "%0\n"
    monkeypatch.setattr(bootstrap, "_wait_for_text",
                        lambda *_a, **_kw: (True, "auto mode on"))
    rc = bootstrap.cli(dry_run=False)
    assert rc == 0

    new_session = [
        c for c in fake_tmux.calls
        if len(c) >= 2 and c[0] == "tmux" and c[1] == "new-session"
    ]
    assert len(new_session) == 1
    cmd = new_session[0]
    # Width + height passed via -x / -y (default 400×120).
    assert "-x" in cmd, f"new-session must pass -x for window width, got {cmd}"
    assert cmd[cmd.index("-x") + 1] == str(bootstrap.DEFAULT_WINDOW_WIDTH)
    assert "-y" in cmd, f"new-session must pass -y for window height, got {cmd}"
    assert cmd[cmd.index("-y") + 1] == str(bootstrap.DEFAULT_WINDOW_HEIGHT)

    # window-size manual is set immediately afterwards on the same session.
    set_options = [
        c for c in fake_tmux.calls
        if len(c) >= 2 and c[0] == "tmux" and c[1] == "set-option"
    ]
    pin = [
        c for c in set_options
        if "window-size" in c and "manual" in c and "otto" in c
    ]
    assert pin, (
        f"bootstrap must pin window-size=manual on the otto session, got "
        f"set-option calls: {set_options}"
    )


def test_seeds_tmux_pane_for_setup(fake_tmux, fake_backend, fast_polling, monkeypatch):
    """Asserting the core invariant: TMUX_PANE is set to the seed pane id
    *before* setup.setup() is called, so backend.current_session_id() returns
    the right value from inside the systemd context."""
    fake_tmux.has_session_rc = 0  # session exists
    fake_tmux.list_panes_stdout = "%seed\n"
    seen_tmux_pane: list[str] = []

    def fake_setup(*, backend, by_pane="manager"):
        import os
        seen_tmux_pane.append(os.environ.get("TMUX_PANE", ""))
        s = state.empty_state()
        state.register_pane(s, "manager", iterm_session_uuid="%seed", name="m")
        state.register_pane(s, "A", iterm_session_uuid="%1", name="a")
        state.register_pane(s, "B", iterm_session_uuid="%2", name="b")
        state.register_pane(s, "C", iterm_session_uuid="%3", name="c")
        state.save(s)

    from otto.commands import setup as setup_mod
    monkeypatch.setattr(setup_mod, "setup", fake_setup)
    monkeypatch.setattr(bootstrap, "_wait_for_text",
                        lambda *_a, **_kw: (True, "auto mode on"))

    rc = bootstrap.cli(dry_run=False)
    assert rc == 0
    assert seen_tmux_pane == ["%seed"], seen_tmux_pane


def test_idempotent_when_already_healthy(fake_tmux, fake_backend, monkeypatch):
    """state.json shows live panes + recent loop marker → no setup, no spawn."""
    fake_tmux.has_session_rc = 0  # session exists

    s = state.empty_state()
    state.register_pane(s, "manager", iterm_session_uuid="%0", name="m")
    state.register_pane(s, "A", iterm_session_uuid="%1", name="a")
    state.register_pane(s, "B", iterm_session_uuid="%2", name="b")
    state.register_pane(s, "C", iterm_session_uuid="%3", name="c")
    state.save(s)

    # Capture-pane must show the loop marker for the fast-path to fire.
    fake_tmux.capture_pane_stdout = "...\nSelf-paced loop running.\n...\n"

    setup_called = MagicMock()
    from otto.commands import setup as setup_mod
    monkeypatch.setattr(setup_mod, "setup", setup_called)

    rc = bootstrap.cli(dry_run=False)
    assert rc == 0
    setup_called.assert_not_called()


def test_spawns_claude_in_manager_pane(fake_tmux, fake_setup, fake_backend, fast_polling, monkeypatch):
    fake_tmux.has_session_rc = 0
    fake_tmux.list_panes_stdout = "%seed\n"
    monkeypatch.setattr(bootstrap, "_wait_for_text",
                        lambda *_a, **_kw: (True, "auto mode on"))

    rc = bootstrap.cli(dry_run=False)
    assert rc == 0

    # The manager-pane spawn should be the first send_text call (right after setup).
    send_calls = fake_backend.send_text.call_args_list
    assert len(send_calls) >= 3  # spawn + activation + /loop
    assert send_calls[0].args[0] == "%seed"
    assert "claude --permission-mode auto" in send_calls[0].args[1]
    # Activation prompt
    assert send_calls[1].args[1] == "act as the workflow manager"
    # Loop kickoff
    assert send_calls[2].args[1] == "/loop /wfm-check-in"


# -----------------------------------------------------------------------------
# Error-path tests
# -----------------------------------------------------------------------------


def test_signin_screen_bails_out(fake_tmux, fake_setup, fake_backend, fast_polling, monkeypatch):
    fake_tmux.has_session_rc = 0
    fake_tmux.list_panes_stdout = "%seed\n"
    fake_tmux.capture_pane_stdout = "Sign in with Anthropic Account\n"

    rc = bootstrap.cli(dry_run=False)
    assert rc == 1


def test_claude_ready_timeout_returns_zero_with_warn(
    fake_tmux, fake_setup, fake_backend, fast_polling, monkeypatch, capsys,
):
    """Cold-boot claude that never reaches `auto mode on` should exit 0 with
    a WARN, not raise. Returning 1 here triggers systemd's cgroup-kill on
    the wfm-bootstrap.service unit, which tears down the tmux session +
    panes that the earlier setup steps successfully created — even though
    those panes are operationally usable. Reference incident: 2026-05-06
    cold-reboot recovery, where systemd-launched bootstrap timed out at
    90s but SSH-launched bootstrap reached readiness immediately on the
    same VM (no cgroup, no kill).
    """
    fake_tmux.has_session_rc = 0
    fake_tmux.list_panes_stdout = "%seed\n"
    # Buffer never contains the ready marker
    fake_tmux.capture_pane_stdout = "(loading...)\n"
    monkeypatch.setattr(bootstrap, "CLAUDE_READY_TIMEOUT_S", 0.01)

    rc = bootstrap.cli(dry_run=False)
    assert rc == 0
    err = capsys.readouterr().err
    assert "WARN" in err
    assert "auto mode on" in err


def test_activation_timeout_returns_zero_with_warn(
    fake_tmux, fake_setup, fake_backend, fast_polling, monkeypatch, capsys,
):
    """Same soft-timeout semantics for the activation prompt step. The
    operator can type `act as the workflow manager` themselves; we
    shouldn't tear down the panes."""
    fake_tmux.has_session_rc = 0
    fake_tmux.list_panes_stdout = "%seed\n"
    sequence = [
        "claude is up\nauto mode on\n",        # claude ready ✓
        "auto mode on\n(no skill yet)\n",      # activation never registers
    ]
    iterator = iter(sequence)
    last = ["(initial)"]

    def fake_capture(pane_id, lines=100):
        try:
            last[0] = next(iterator)
        except StopIteration:
            pass
        return last[0]

    monkeypatch.setattr(bootstrap, "_capture_pane", fake_capture)
    monkeypatch.setattr(bootstrap, "SKILL_LOAD_TIMEOUT_S", 0.01)

    rc = bootstrap.cli(dry_run=False)
    assert rc == 0
    err = capsys.readouterr().err
    assert "WARN" in err
    assert "activation prompt" in err


def test_loop_timeout_returns_zero_with_warn(
    fake_tmux, fake_setup, fake_backend, fast_polling, monkeypatch, capsys,
):
    """Claude reaches ready prompt and activation registers, but /loop
    never produces a tick. Soft timeout — operator can re-send
    `/loop /wfm-check-in` from the manager pane after attach."""
    fake_tmux.has_session_rc = 0
    fake_tmux.list_panes_stdout = "%seed\n"

    sequence = [
        "claude is up\nauto mode on\n",                  # claude ready ✓
        "auto mode on\nSuccessfully loaded skill\n",     # activation ✓
        "still nothing about a loop\n",                  # /loop never produces a marker
    ]
    iterator = iter(sequence)
    last = ["(initial)"]

    def fake_capture(pane_id, lines=100):
        try:
            last[0] = next(iterator)
        except StopIteration:
            pass
        return last[0]

    monkeypatch.setattr(bootstrap, "_capture_pane", fake_capture)
    monkeypatch.setattr(bootstrap, "LOOP_ALIVE_TIMEOUT_S", 0.01)

    rc = bootstrap.cli(dry_run=False)
    assert rc == 0
    err = capsys.readouterr().err
    assert "WARN" in err
    assert "/loop" in err


# -----------------------------------------------------------------------------
# CLI wiring + arg parsing
# -----------------------------------------------------------------------------


def test_cli_parser_exposes_bootstrap_subcommand():
    from otto.cli import build_parser
    parser = build_parser()
    args = parser.parse_args(["bootstrap", "--dry-run"])
    assert args.cmd == "bootstrap"
    assert args.dry_run is True


def test_cli_parser_bootstrap_default_no_dry_run():
    from otto.cli import build_parser
    parser = build_parser()
    args = parser.parse_args(["bootstrap"])
    assert args.cmd == "bootstrap"
    assert args.dry_run is False


# -----------------------------------------------------------------------------
# _pretrust_workspace — first-boot trust-folder ack pre-write (workspace#575)
# -----------------------------------------------------------------------------


def test_pretrust_creates_claude_json_when_missing(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    bootstrap._pretrust_workspace("/home/x/workspace")
    import json
    data = json.loads((tmp_path / ".claude.json").read_text())
    assert data["projects"]["/home/x/workspace"]["hasTrustDialogAccepted"] is True


def test_pretrust_idempotent_when_already_set(monkeypatch, tmp_path):
    """Already-trusted entries are left alone — no rewrite, no change."""
    monkeypatch.setenv("HOME", str(tmp_path))
    import json
    initial = {
        "projects": {
            "/home/x/workspace": {
                "hasTrustDialogAccepted": True,
                "lastTotalWebSearchRequests": 42,  # untouched
            },
            "/some/other": {"hasTrustDialogAccepted": False},
        },
        "extra_top_level_key": "preserved",
    }
    (tmp_path / ".claude.json").write_text(json.dumps(initial))
    bootstrap._pretrust_workspace("/home/x/workspace")
    after = json.loads((tmp_path / ".claude.json").read_text())
    assert after["projects"]["/home/x/workspace"]["hasTrustDialogAccepted"] is True
    assert after["projects"]["/home/x/workspace"]["lastTotalWebSearchRequests"] == 42
    assert after["extra_top_level_key"] == "preserved"
    # Untouched other workspace's setting also preserved
    assert after["projects"]["/some/other"]["hasTrustDialogAccepted"] is False


def test_pretrust_adds_workspace_to_existing_config(monkeypatch, tmp_path):
    """Adds the workspace key without clobbering existing projects."""
    monkeypatch.setenv("HOME", str(tmp_path))
    import json
    (tmp_path / ".claude.json").write_text(json.dumps({
        "projects": {"/some/other": {"hasTrustDialogAccepted": True}},
    }))
    bootstrap._pretrust_workspace("/home/x/workspace")
    after = json.loads((tmp_path / ".claude.json").read_text())
    assert after["projects"]["/home/x/workspace"]["hasTrustDialogAccepted"] is True
    assert after["projects"]["/some/other"]["hasTrustDialogAccepted"] is True


def test_pretrust_refuses_to_clobber_corrupt_json(monkeypatch, tmp_path):
    """A malformed JSON is NOT overwritten — let claude itself surface the
    error rather than silently masking it."""
    monkeypatch.setenv("HOME", str(tmp_path))
    corrupt = "{not valid json"
    (tmp_path / ".claude.json").write_text(corrupt)
    bootstrap._pretrust_workspace("/home/x/workspace")
    assert (tmp_path / ".claude.json").read_text() == corrupt


def test_pretrust_uses_claude_config_dir_when_set(monkeypatch, tmp_path):
    """workspace#1358 — when ``CLAUDE_CONFIG_DIR`` is set, the trust pre-write
    must target ``$CLAUDE_CONFIG_DIR/.claude.json`` (the file claude actually
    reads under the otto units), NOT the legacy ``$HOME/.claude.json``.

    Writing to ``$HOME/.claude.json`` under the otto units would be both
    ineffective (claude reads the config-dir file) and an EROFS crash (read-only
    $HOME root) — exactly the wedge this issue fixes.
    """
    import json
    home = tmp_path / "home"
    config_dir = tmp_path / "config"
    home.mkdir()
    config_dir.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config_dir))

    bootstrap._pretrust_workspace("/home/x/workspace")

    # Trust ack landed in the config dir, not $HOME root.
    written = config_dir / ".claude.json"
    assert written.exists()
    data = json.loads(written.read_text())
    assert data["projects"]["/home/x/workspace"]["hasTrustDialogAccepted"] is True
    assert not (home / ".claude.json").exists(), (
        "must NOT write the legacy $HOME/.claude.json when CLAUDE_CONFIG_DIR is set"
    )


def test_pretrust_failsoft_on_readonly_target(monkeypatch, tmp_path, capsys):
    """workspace#1358 — a write that raises ``OSError`` (e.g. EROFS, or a
    missing parent dir) must NOT crash bootstrap. The trust pre-write is a
    best-effort optimisation; on failure we warn and continue so claude falls
    back to the interactive trust prompt (which the soft-timeout path tolerates)
    rather than the unit exiting non-zero and tearing down the panes."""
    # CLAUDE_CONFIG_DIR points at a non-existent dir → write_text raises
    # FileNotFoundError (an OSError subclass).
    missing = tmp_path / "does-not-exist"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(missing))
    monkeypatch.setenv("HOME", str(tmp_path))

    # Must not raise.
    bootstrap._pretrust_workspace("/home/x/workspace")

    err = capsys.readouterr().err
    assert "WARN" in err
    assert "_pretrust_workspace" in err
    assert not (missing / ".claude.json").exists()


def test_pretrust_noop_when_home_and_config_dir_unset(monkeypatch, tmp_path):
    """No HOME and no CLAUDE_CONFIG_DIR → can't locate the config file → safe
    no-op rather than crash."""
    monkeypatch.delenv("HOME", raising=False)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    bootstrap._pretrust_workspace("/home/x/workspace")
    # Nothing under tmp_path was written
    assert not list(tmp_path.iterdir())


