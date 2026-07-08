"""Tests for TmuxBackend — mirror test_iterm2_backend.py to enforce the same
correctness invariants (target-addressed Enter, split-returned pane ids, etc.)."""
from __future__ import annotations

import subprocess

import pytest

from otto.backends import tmux


def _ok(stdout: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=[], returncode=0, stdout=stdout, stderr="")


def _err(stderr: str = "boom", returncode: int = 1) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout="", stderr=stderr)


# -----------------------------------------------------------------------------
# current_session_id
# -----------------------------------------------------------------------------


def test_current_session_id_reads_tmux_pane(monkeypatch):
    """Inside a tmux pane, $TMUX_PANE is the literal pane id (`%5`).
    No parsing needed — unlike iTerm2's $ITERM_SESSION_ID."""
    monkeypatch.setenv("TMUX_PANE", "%5")
    backend = tmux.TmuxBackend()
    assert backend.current_session_id() == "%5"


def test_current_session_id_falls_back_to_display_message(monkeypatch):
    """If $TMUX_PANE is missing (e.g. invoked from `tmux run-shell`), fall back
    to `tmux display-message -p '#{pane_id}'`. iTerm2's analogue gives up; tmux
    can do better."""
    monkeypatch.delenv("TMUX_PANE", raising=False)

    def fake_run(cmd, **kwargs):
        if cmd[:2] == ["tmux", "display-message"]:
            return _ok("%7\n")
        return _ok("")

    monkeypatch.setattr(subprocess, "run", fake_run)
    backend = tmux.TmuxBackend()
    assert backend.current_session_id() == "%7"


def test_current_session_id_none_when_not_in_tmux(monkeypatch):
    """No TMUX_PANE and `tmux display-message` fails → None (caller raises)."""
    monkeypatch.delenv("TMUX_PANE", raising=False)
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kwargs: _err("not in tmux"))
    backend = tmux.TmuxBackend()
    assert backend.current_session_id() is None


def test_current_session_id_none_when_empty_env(monkeypatch):
    monkeypatch.setenv("TMUX_PANE", "")
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kwargs: _err("not in tmux"))
    backend = tmux.TmuxBackend()
    assert backend.current_session_id() is None


# -----------------------------------------------------------------------------
# send_text — multiline-safe via bracketed paste
# -----------------------------------------------------------------------------


def test_send_text_uses_load_paste_buffer(monkeypatch):
    """send_text MUST use `tmux load-buffer` + `tmux paste-buffer -p` so that
    embedded newlines in the text are NOT interpreted as Enter. This mirrors
    iTerm2's `write text ... newline NO` semantics where multi-line content
    is delivered as a single paste, not as N typed Enter presses."""
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append((list(cmd), kwargs.get("input")))
        return _ok("")

    monkeypatch.setattr(subprocess, "run", fake_run)
    backend = tmux.TmuxBackend()
    backend.send_text("%5", "line1\nline2\nline3")

    load = [c for c, _ in calls if c[:2] == ["tmux", "load-buffer"]]
    paste = [c for c, _ in calls if c[:2] == ["tmux", "paste-buffer"]]
    assert load, "send_text must invoke `tmux load-buffer`"
    assert paste, "send_text must invoke `tmux paste-buffer`"


def test_send_text_passes_text_via_stdin(monkeypatch):
    """The text is fed to load-buffer through stdin so we never have to escape
    it for argv. Critical for arbitrary content (quotes, semicolons, newlines)."""
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append((list(cmd), kwargs.get("input")))
        return _ok("")

    monkeypatch.setattr(subprocess, "run", fake_run)
    backend = tmux.TmuxBackend()
    payload = 'tricky text with "quotes"; and $vars and \\backslashes\nand newlines'
    backend.send_text("%5", payload)

    load = [(c, inp) for c, inp in calls if c[:2] == ["tmux", "load-buffer"]]
    assert load, "load-buffer call missing"
    cmd, stdin_payload = load[0]
    assert "-" in cmd, "load-buffer must read from stdin (`-`)"
    assert stdin_payload == payload, "the literal text must be passed through stdin"


def test_send_text_uses_bracketed_paste_and_targets_pane(monkeypatch):
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        return _ok("")

    monkeypatch.setattr(subprocess, "run", fake_run)
    backend = tmux.TmuxBackend()
    backend.send_text("%5", "hello")

    paste = [c for c in calls if c[:2] == ["tmux", "paste-buffer"]]
    assert paste, "paste-buffer call missing"
    cmd = paste[0]
    assert "-t" in cmd, "paste-buffer must specify the target pane via -t"
    t_idx = cmd.index("-t")
    assert cmd[t_idx + 1] == "%5"
    assert "-p" in cmd, "paste-buffer must use bracketed paste (`-p`) so the receiving TUI handles it correctly"


def test_send_text_does_not_use_raw_send_keys(monkeypatch):
    """`tmux send-keys -l` would send each newline as a literal Enter, which
    Claude Code's TUI interprets as 'submit'. Multi-line prompts would then
    submit at the first newline. Use paste-buffer instead — this test guards
    that we never regress to send-keys for literal text."""
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        return _ok("")

    monkeypatch.setattr(subprocess, "run", fake_run)
    backend = tmux.TmuxBackend()
    backend.send_text("%5", "multi\nline\ntext")

    sk_calls = [c for c in calls if c[:2] == ["tmux", "send-keys"]]
    assert not sk_calls, (
        "send_text must not use `tmux send-keys` — embedded newlines in send-keys "
        "are sent as Enter presses and would prematurely submit Claude prompts"
    )


# -----------------------------------------------------------------------------
# submit_return — must target the named pane (no global-focus footgun)
# -----------------------------------------------------------------------------


def test_submit_return_targets_specific_pane_via_send_keys(monkeypatch):
    """submit_return MUST address the named pane via -t. tmux has no analogue
    of iTerm2's System Events keystroke (which sent to whatever held global
    focus and famously misrouted Enters); send-keys is target-addressed by
    construction. This test pins that property."""
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        return _ok("")

    monkeypatch.setattr(subprocess, "run", fake_run)
    backend = tmux.TmuxBackend()
    backend.submit_return("%TARGET-7")

    sk = [c for c in calls if c[:2] == ["tmux", "send-keys"]]
    assert sk, "submit_return must invoke `tmux send-keys`"
    cmd = sk[0]
    assert "-t" in cmd, "submit_return must specify -t to target a specific pane"
    t_idx = cmd.index("-t")
    assert cmd[t_idx + 1] == "%TARGET-7", (
        "submit_return must address the target pane id, not the active pane"
    )
    assert "Enter" in cmd, "submit_return must send the Enter key"


# -----------------------------------------------------------------------------
# focus_pane / rename_pane / read_contents / list_panes / live_session_uuids
# -----------------------------------------------------------------------------


def test_focus_pane_invokes_select_pane(monkeypatch):
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        return _ok("")

    monkeypatch.setattr(subprocess, "run", fake_run)
    backend = tmux.TmuxBackend()
    backend.focus_pane("%5")
    select = [c for c in calls if c[:2] == ["tmux", "select-pane"]]
    assert select, "focus_pane must invoke `tmux select-pane`"
    assert any("-t" in c and "%5" in c for c in select)


def test_rename_pane_sets_pane_title(monkeypatch):
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        return _ok("")

    monkeypatch.setattr(subprocess, "run", fake_run)
    backend = tmux.TmuxBackend()
    backend.rename_pane("%5", "wfm-worker-A")
    select = [c for c in calls if c[:2] == ["tmux", "select-pane"]]
    assert select, "rename_pane must invoke `tmux select-pane`"
    cmd = select[0]
    assert "-T" in cmd, "rename_pane must use `-T` to set the pane title"
    t_idx = cmd.index("-T")
    assert cmd[t_idx + 1] == "wfm-worker-A"
    assert "%5" in cmd


def test_rename_pane_passes_special_chars_safely(monkeypatch):
    """argv-mode subprocess.run never invokes a shell, so titles with quotes,
    semicolons, or backslashes pass through unmodified — no escape needed."""
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        return _ok("")

    monkeypatch.setattr(subprocess, "run", fake_run)
    backend = tmux.TmuxBackend()
    nasty = 'wfm; rm -rf $HOME "and quotes"'
    backend.rename_pane("%5", nasty)
    select = [c for c in calls if c[:2] == ["tmux", "select-pane"]]
    assert any(nasty in c for c in select), "title must reach tmux verbatim"


def test_read_contents_uses_capture_pane_with_scrollback(monkeypatch):
    captured = {"cmd": None}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = list(cmd)
        return _ok("pane contents\nline two\n")

    monkeypatch.setattr(subprocess, "run", fake_run)
    backend = tmux.TmuxBackend()
    out = backend.read_contents("%5")
    assert out == "pane contents\nline two\n"
    assert captured["cmd"][:2] == ["tmux", "capture-pane"]
    assert "-t" in captured["cmd"] and "%5" in captured["cmd"]
    assert "-p" in captured["cmd"], "must print to stdout (`-p`)"
    assert "-S" in captured["cmd"], "must request scrollback (`-S <N>`)"


def test_list_panes_parses_tab_separated_output(monkeypatch):
    output = (
        "%1\twfm-manager\t/dev/pts/1\n"
        "%2\twfm-worker-A\t/dev/pts/2\n"
        "%3\twfm-worker-B\t/dev/pts/3\n"
    )

    def fake_run(cmd, **kwargs):
        if cmd[:3] == ["tmux", "list-panes", "-a"]:
            return _ok(output)
        return _ok("")

    monkeypatch.setattr(subprocess, "run", fake_run)
    backend = tmux.TmuxBackend()
    panes = backend.list_panes()
    assert "%1" in panes
    assert panes["%1"].name == "wfm-manager"
    assert panes["%2"].tty == "/dev/pts/2"
    assert panes["%3"].session_id == "%3"


def test_live_session_uuids_uses_cheaper_format(monkeypatch):
    """Default impl in base.py would call list_panes() and pull keys; tmux can
    return just pane ids in one call without parsing names/ttys."""
    captured = {"cmd": None}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = list(cmd)
        return _ok("%1\n%2\n%3\n")

    monkeypatch.setattr(subprocess, "run", fake_run)
    backend = tmux.TmuxBackend()
    uuids = backend.live_session_uuids()
    assert uuids == {"%1", "%2", "%3"}
    # Format string should be just the pane id, not the wider tab-separated triple.
    assert captured["cmd"][-1] == "#{pane_id}"


# -----------------------------------------------------------------------------
# setup_layout — pane ids must come from split-window, not list_panes diff
# -----------------------------------------------------------------------------


def _setup_layout_fake_run_factory(*, manager: str, splits: list[str], list_output: str):
    """Build a subprocess.run replacement that returns split pane ids in
    sequence and a fixed list-panes output."""
    split_iter = iter(splits)

    def fake_run(cmd, **kwargs):
        if cmd[:2] == ["tmux", "split-window"]:
            return _ok(next(split_iter) + "\n")
        if cmd[:3] == ["tmux", "list-panes", "-a"]:
            return _ok(list_output)
        return _ok("")

    return fake_run


def test_setup_layout_uses_split_returned_ids_not_list_panes_diff(monkeypatch):
    """setup_layout MUST register the panes that `tmux split-window -P -F '#{pane_id}'`
    actually printed, NOT diff `list-panes` before/after. Diffing is unsafe when
    other tmux sessions/clients are alive on the same server (they'd appear as
    'new' panes and get registered as workers — sending input to unrelated
    terminals). Mirrors the iTerm2 invariant."""
    monkeypatch.setenv("TMUX_PANE", "%MANAGER")
    list_output = (
        "%MANAGER\twfm-manager\t/dev/pts/1\n"
        "%UNRELATED-1\trandom-other\t/dev/pts/10\n"
        "%UNRELATED-2\tanother-session\t/dev/pts/11\n"
        "%NEW-A\twfm-manager\t/dev/pts/20\n"
        "%NEW-B\twfm-manager\t/dev/pts/21\n"
        "%NEW-C\twfm-manager\t/dev/pts/22\n"
    )
    monkeypatch.setattr(
        subprocess, "run",
        _setup_layout_fake_run_factory(
            manager="%MANAGER",
            splits=["%NEW-A", "%NEW-B", "%NEW-C"],
            list_output=list_output,
        ),
    )

    backend = tmux.TmuxBackend()
    result = backend.setup_layout(n_workers=3)

    assert result["manager"].session_id == "%MANAGER"
    assert result["A"].session_id == "%NEW-A"
    assert result["B"].session_id == "%NEW-B"
    assert result["C"].session_id == "%NEW-C"
    registered = {result[k].session_id for k in result}
    assert "%UNRELATED-1" not in registered
    assert "%UNRELATED-2" not in registered


def test_setup_layout_splits_with_print_format_pane_id(monkeypatch):
    """Ensure each split-window invocation includes `-P -F '#{pane_id}'` so we
    can capture the new pane id directly. Without -P, split-window produces
    no stdout."""
    monkeypatch.setenv("TMUX_PANE", "%MANAGER")
    captured_split_cmds = []
    list_output = (
        "%MANAGER\twfm-manager\t/dev/pts/1\n"
        "%NEW-A\twfm-manager\t/dev/pts/20\n"
        "%NEW-B\twfm-manager\t/dev/pts/21\n"
        "%NEW-C\twfm-manager\t/dev/pts/22\n"
    )
    splits = iter(["%NEW-A", "%NEW-B", "%NEW-C"])

    def fake_run(cmd, **kwargs):
        if cmd[:2] == ["tmux", "split-window"]:
            captured_split_cmds.append(list(cmd))
            return _ok(next(splits) + "\n")
        if cmd[:3] == ["tmux", "list-panes", "-a"]:
            return _ok(list_output)
        return _ok("")

    monkeypatch.setattr(subprocess, "run", fake_run)
    backend = tmux.TmuxBackend()
    backend.setup_layout(n_workers=3)
    for c in captured_split_cmds:
        assert "-P" in c, "split-window must use -P so the new pane id prints"
        assert "-F" in c
        f_idx = c.index("-F")
        assert c[f_idx + 1] == "#{pane_id}"


def test_setup_layout_errors_if_split_returns_empty(monkeypatch):
    monkeypatch.setenv("TMUX_PANE", "%MANAGER")
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kwargs: _ok(""))
    backend = tmux.TmuxBackend()
    with pytest.raises(tmux.TmuxError, match="empty"):
        backend.setup_layout(n_workers=3)


def test_setup_layout_errors_if_new_pane_collides_with_manager(monkeypatch):
    """Defense-in-depth: tmux returning the manager id as a "new" pane id should
    refuse to proceed — we'd otherwise register the manager as a worker and
    have otto send input to itself."""
    monkeypatch.setenv("TMUX_PANE", "%MANAGER")
    monkeypatch.setattr(
        subprocess, "run",
        _setup_layout_fake_run_factory(
            manager="%MANAGER",
            splits=["%MANAGER", "%NEW-B", "%NEW-C"],
            list_output="%MANAGER\twfm\t/dev/pts/1\n",
        ),
    )
    backend = tmux.TmuxBackend()
    with pytest.raises(tmux.TmuxError, match="collided with manager"):
        backend.setup_layout(n_workers=3)


def test_setup_layout_errors_if_returned_pane_not_in_list_panes(monkeypatch):
    """If split-window prints a pane id that doesn't show up in `tmux list-panes`
    afterwards, something is wrong — refuse to register it."""
    monkeypatch.setenv("TMUX_PANE", "%MANAGER")
    monkeypatch.setattr(
        subprocess, "run",
        _setup_layout_fake_run_factory(
            manager="%MANAGER",
            splits=["%NEW-A", "%NEW-B", "%NEW-C"],
            list_output="%MANAGER\twfm-manager\t/dev/pts/1\n",  # only manager visible
        ),
    )
    backend = tmux.TmuxBackend()
    with pytest.raises(tmux.TmuxError, match="not present"):
        backend.setup_layout(n_workers=3)


def test_setup_layout_only_supports_three_workers(monkeypatch):
    monkeypatch.setenv("TMUX_PANE", "%MANAGER")
    backend = tmux.TmuxBackend()
    with pytest.raises(tmux.TmuxError, match="only supports n_workers=3"):
        backend.setup_layout(n_workers=2)


def test_setup_layout_errors_if_no_tmux_pane(monkeypatch):
    monkeypatch.delenv("TMUX_PANE", raising=False)
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kwargs: _err("no display"))
    backend = tmux.TmuxBackend()
    with pytest.raises(tmux.TmuxError, match="must be run from inside a tmux pane"):
        backend.setup_layout(n_workers=3)


# -----------------------------------------------------------------------------
# send_key — workspace#436 raw named-key dispatch
# -----------------------------------------------------------------------------


def test_send_key_targets_specific_pane(monkeypatch):
    """send_key MUST address the named pane via -t — same correctness
    invariant as submit_return. The point of the daemon's content-block
    rule is to dismiss an overlay in a *specific* worker pane; sending to
    whichever pane has focus would drop the keystroke into the wrong
    session."""
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        return _ok("")

    monkeypatch.setattr(subprocess, "run", fake_run)
    backend = tmux.TmuxBackend()
    backend.send_key("%TARGET-9", "Escape")

    sk = [c for c in calls if c[:2] == ["tmux", "send-keys"]]
    assert sk, "send_key must invoke `tmux send-keys`"
    cmd = sk[0]
    assert cmd[2:5] == ["-t", "%TARGET-9", "Escape"], (
        f"send_key must address the target pane id and send the named key, got {cmd}"
    )


def test_send_key_supports_named_keys(monkeypatch):
    """The allowlist must cover the keys our patterns actually use."""
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        return _ok("")

    monkeypatch.setattr(subprocess, "run", fake_run)
    backend = tmux.TmuxBackend()

    for key in ("Escape", "Enter", "Tab", "Up", "Down"):
        backend.send_key("%T", key)
    sent = [c[-1] for c in calls if c[:2] == ["tmux", "send-keys"]]
    assert sent == ["Escape", "Enter", "Tab", "Up", "Down"]


def test_send_key_rejects_disallowed_input(monkeypatch):
    """Defence-in-depth: the catalog YAML is operator-tunable; if a
    pattern's safe_keystroke ever contained junk like
    ``"Escape; rm -rf /"`` we must NOT pass it through to tmux. The
    allowlist is the gate."""
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kwargs: _ok(""))
    backend = tmux.TmuxBackend()
    with pytest.raises(tmux.TmuxError, match="not in allowlist"):
        backend.send_key("%T", "Escape; rm -rf /")
    with pytest.raises(tmux.TmuxError, match="not in allowlist"):
        backend.send_key("%T", "")
    with pytest.raises(tmux.TmuxError, match="not in allowlist"):
        backend.send_key("%T", "F1")  # not in our minimal allowlist


# -----------------------------------------------------------------------------
# resize_window — runtime knob for "panes too narrow" (workspace pane-resize)
# -----------------------------------------------------------------------------


def test_resize_window_sets_manual_then_resizes(monkeypatch):
    """resize_window MUST first pin window-size=manual on the session — without
    that, an SSH client attaching with a smaller terminal would clamp the
    window back down and undo our resize as soon as the client connects.
    Then resize-window -x W -y H applies the new dimensions."""
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        return _ok("")

    monkeypatch.setattr(subprocess, "run", fake_run)
    backend = tmux.TmuxBackend()
    backend.resize_window(width=400, height=120)

    set_opt = [c for c in calls if c[:2] == ["tmux", "set-option"]]
    resize = [c for c in calls if c[:2] == ["tmux", "resize-window"]]
    assert set_opt, "must invoke `tmux set-option ... window-size manual` first"
    assert resize, "must invoke `tmux resize-window`"
    # Order matters: set-option BEFORE resize-window.
    assert calls.index(set_opt[0]) < calls.index(resize[0])

    so = set_opt[0]
    assert "window-size" in so
    assert "manual" in so

    rw = resize[0]
    assert "-x" in rw and "400" in rw
    assert "-y" in rw and "120" in rw


def test_resize_window_targets_named_session(monkeypatch):
    """Default target is the ``wfm`` session — must be addressed via -t so
    a stray tmux client attached to a different session can't be hit."""
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda c, **k: (calls.append(list(c)) or _ok("")))
    backend = tmux.TmuxBackend()
    backend.resize_window(width=200, height=60)

    for c in calls:
        if c[:2] in (["tmux", "set-option"], ["tmux", "resize-window"]):
            assert "-t" in c, f"{c[1]} must specify -t"
            t_idx = c.index("-t")
            assert c[t_idx + 1] == "otto"


def test_resize_window_rejects_out_of_range_width(monkeypatch):
    """Defence-in-depth: a future caller (or the web route) might forward
    junk; clamp at the backend so tmux never sees absurd values."""
    monkeypatch.setattr(subprocess, "run", lambda c, **k: _ok(""))
    backend = tmux.TmuxBackend()
    with pytest.raises(tmux.TmuxError, match="width"):
        backend.resize_window(width=10, height=60)
    with pytest.raises(tmux.TmuxError, match="width"):
        backend.resize_window(width=10000, height=60)


def test_resize_window_rejects_out_of_range_height(monkeypatch):
    monkeypatch.setattr(subprocess, "run", lambda c, **k: _ok(""))
    backend = tmux.TmuxBackend()
    with pytest.raises(tmux.TmuxError, match="height"):
        backend.resize_window(width=200, height=5)
    with pytest.raises(tmux.TmuxError, match="height"):
        backend.resize_window(width=200, height=10000)
