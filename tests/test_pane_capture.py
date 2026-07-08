"""Tests for `otto pane capture` — live pane content + classification (workspace#977).

The manager check-in's 30-min screencap rule (workspace#553) was wired to
`otto tail <slot>`, which reads the Claude session JSONL — not the live pane.
TUI overlays (permission classifier, survey, auto-update modal, `/btw` tip)
never appear in the JSONL, so `otto tail` returns "unchanged but stable" on
a wedged pane for as long as the wedge lasts. `otto pane capture` reads the
multiplexer pane directly via the backend abstraction (`tmux capture-pane`
on the VM, iTerm2 `contents of session` on the laptop) and classifies the
result via `pane_content.classify`.
"""
import json
from unittest.mock import MagicMock

import pytest

from otto import state
from otto.commands import pane


@pytest.fixture
def fake_state(tmp_path, monkeypatch):
    """Register slot A in a tmp state.json so the capture command has a target."""
    monkeypatch.setattr(state, "STATE_PATH", tmp_path / "state.json")
    s = state.empty_state()
    state.register_pane(s, "A", iterm_session_uuid="UUID-A", name="wfm-worker-A")
    state.set_active_worker(
        s, "A",
        issue_num=977,
        issue_title="t",
        claude_session_uuid="abc-123",
    )
    state.save_atomic(s)
    return s


def _backend_with_pane_text(text: str) -> MagicMock:
    backend = MagicMock()
    backend.read_contents.return_value = text
    return backend


def test_capture_unknown_slot_errors(fake_state):
    backend = _backend_with_pane_text("")
    with pytest.raises(pane.PaneError, match="unknown slot"):
        pane.capture(slot="Z", backend=backend, lines=80, json_output=False)


def test_capture_unregistered_slot_errors(tmp_path, monkeypatch):
    """Slot B is a valid label but not registered → error."""
    monkeypatch.setattr(state, "STATE_PATH", tmp_path / "state.json")
    state.save_atomic(state.empty_state())
    backend = _backend_with_pane_text("")
    with pytest.raises(pane.PaneError, match="not registered"):
        pane.capture(slot="B", backend=backend, lines=80, json_output=False)


def test_capture_backend_read_failure_errors(fake_state):
    backend = MagicMock()
    backend.read_contents.side_effect = RuntimeError("pane not found")
    with pytest.raises(pane.PaneError, match="backend.read_contents failed"):
        pane.capture(slot="A", backend=backend, lines=80, json_output=False)


def test_capture_text_mode_prints_tail_to_stdout(fake_state, capsys):
    """Text mode prints the trailing screencap to stdout, verdict to stderr."""
    body_lines = [f"line {i}" for i in range(100)]
    backend = _backend_with_pane_text("\n".join(body_lines))
    pane.capture(slot="A", backend=backend, lines=10, json_output=False)
    out = capsys.readouterr()
    # Stdout = last 10 lines of the captured pane.
    assert "line 99" in out.out
    assert "line 90" in out.out
    assert "line 89" not in out.out
    # Stderr = verdict line with slot + classification kind.
    assert "[capture]" in out.err
    assert "slot=A" in out.err
    assert "kind=none" in out.err
    assert "active_status=no" in out.err


def test_capture_resolves_session_id_from_state(fake_state):
    """The backend is called with the session_id from state.json, not the slot."""
    backend = _backend_with_pane_text("")
    pane.capture(slot="A", backend=backend, lines=80, json_output=False)
    backend.read_contents.assert_called_once_with("UUID-A")


def test_capture_classifies_permission_classifier_overlay(fake_state, capsys):
    """A pane showing the auto-mode classifier menu is classified as
    PERMISSION_CLASSIFIER and produces no auto-resolution hint (those
    require human judgment on what the prompt is actually asking)."""
    pane_text = (
        "Some scrollback...\n"
        "╭─────────────────────────────────────────╮\n"
        "│ Bash command:                           │\n"
        "│   rm -rf /tmp/foo                        │\n"
        "│                                         │\n"
        "│ ❯ 1. Yes                                │\n"
        "│   2. Yes, and don't ask again           │\n"
        "│   3. No, and tell Claude what to do     │\n"
        "╰─────────────────────────────────────────╯\n"
    )
    backend = _backend_with_pane_text(pane_text)
    pane.capture(slot="A", backend=backend, lines=80, json_output=False)
    out = capsys.readouterr()
    assert "kind=permission-classifier" in out.err


def test_capture_classifies_survey_overlay_with_safe_response(fake_state, capsys):
    """Survey overlay → kind=survey-overlay AND a suggested safe_response="0"
    (the Dismiss option) is printed so the manager LLM knows how to dismiss it.

    Workspace#1381 — the resolution is the "0" Dismiss option, not Escape
    (Escape does not clear the session-quality survey)."""
    pane_text = (
        "╭───────────────────────────────────────╮\n"
        "│ How is Claude doing this session?     │\n"
        "│                                       │\n"
        "│  0. Dismiss                           │\n"
        "╰───────────────────────────────────────╯\n"
    )
    backend = _backend_with_pane_text(pane_text)
    pane.capture(slot="A", backend=backend, lines=80, json_output=False)
    err = capsys.readouterr().err
    assert "kind=survey-overlay" in err
    assert "safe_response: '0'" in err


def test_capture_detects_active_status_line(fake_state, capsys):
    """When the pane shows an active spinner (Claude is mid-tool), the
    verdict line carries active_status=yes. This is the ONE signal that
    "no overlay + no spinner = wedge" is safe to override — the manager
    check-in's forbidden-verdict rule keys off this directly."""
    pane_text = (
        "● Bash(make test)\n"
        "  ⎿ running...\n"
        "\n"
        "* Galloping… (running stop hook · 4m 26s)\n"
    )
    backend = _backend_with_pane_text(pane_text)
    pane.capture(slot="A", backend=backend, lines=80, json_output=False)
    err = capsys.readouterr().err
    assert "active_status=yes" in err


def test_capture_json_output_shape(fake_state, capsys):
    """JSON mode emits a single object with the classification + tail.
    The shape is intended to be parseable by any tooling layered on top
    (manager check-in script, daemon spot-check, web UI smoke)."""
    body_lines = [f"row {i}" for i in range(40)]
    backend = _backend_with_pane_text("\n".join(body_lines))
    pane.capture(slot="A", backend=backend, lines=5, json_output=True)
    data = json.loads(capsys.readouterr().out)
    assert data["slot"] == "A"
    assert data["session_id"] == "UUID-A"
    assert data["lines"] == 5
    assert "kind" in data["classification"]
    assert "active_status_line" in data["classification"]
    assert "fingerprint" in data["classification"]
    # Tail truncated to the last 5 lines.
    assert "row 39" in data["tail"]
    assert "row 34" not in data["tail"]


def test_capture_lines_zero_means_full_pane(fake_state, capsys):
    """`--lines 0` is interpreted as "no truncation" so the operator can
    inspect arbitrarily-old scrollback if needed."""
    body_lines = [f"X{i}" for i in range(50)]
    backend = _backend_with_pane_text("\n".join(body_lines))
    pane.capture(slot="A", backend=backend, lines=0, json_output=False)
    out = capsys.readouterr().out
    assert "X0" in out
    assert "X49" in out


def test_capture_does_not_mutate_state(fake_state):
    """capture is read-only — no log entries, no state writes. Confirm
    state.json is unchanged after a capture (so an autonomous tick that
    captures every slot doesn't churn the audit log)."""
    before = state.load()
    backend = _backend_with_pane_text("anything")
    pane.capture(slot="A", backend=backend, lines=80, json_output=False)
    after = state.load()
    assert before == after
