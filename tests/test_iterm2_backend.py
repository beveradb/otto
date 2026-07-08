import os
import subprocess
from unittest.mock import MagicMock

import pytest

from otto.backends import iterm2


def fake_osascript(stdout: str = "", returncode: int = 0):
    def runner(cmd, **kwargs):
        # iterm2 backend always invokes osascript
        assert cmd[0] == "osascript"
        return subprocess.CompletedProcess(args=cmd, returncode=returncode, stdout=stdout, stderr="")
    return runner


def test_current_session_id_strips_window_tab_pane_prefix(monkeypatch):
    """ITERM_SESSION_ID is `wXtYpZ:UUID`; we must strip the prefix so the value
    matches `unique id of session` from AppleScript (which returns just the UUID).
    Without this, `list_panes()[current]` always KeyErrors during setup."""
    monkeypatch.setenv("ITERM_SESSION_ID", "w0t1p2:7C9F77BA-F14A-4D6B-9231-8687A303DBA6")
    backend = iterm2.ITerm2Backend()
    assert backend.current_session_id() == "7C9F77BA-F14A-4D6B-9231-8687A303DBA6"


def test_current_session_id_returns_value_unchanged_when_no_prefix(monkeypatch):
    monkeypatch.setenv("ITERM_SESSION_ID", "UUID-ABC")
    backend = iterm2.ITerm2Backend()
    assert backend.current_session_id() == "UUID-ABC"


def test_current_session_id_none_when_unset(monkeypatch):
    monkeypatch.delenv("ITERM_SESSION_ID", raising=False)
    backend = iterm2.ITerm2Backend()
    assert backend.current_session_id() is None


def test_current_session_id_none_when_empty(monkeypatch):
    monkeypatch.setenv("ITERM_SESSION_ID", "")
    backend = iterm2.ITerm2Backend()
    assert backend.current_session_id() is None


def test_send_text_invokes_osascript(monkeypatch):
    captured = {}
    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["input"] = kwargs.get("input")
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")
    monkeypatch.setattr(subprocess, "run", fake_run)

    backend = iterm2.ITerm2Backend()
    backend.send_text("w0t0p1:UUID-ABC", "hello world")
    assert captured["cmd"][0] == "osascript"
    assert "UUID-ABC" in captured["input"] or "UUID-ABC" in " ".join(captured["cmd"])


def test_focus_pane_then_submit_return(monkeypatch):
    calls = []
    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs.get("input", "")))
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")
    monkeypatch.setattr(subprocess, "run", fake_run)

    backend = iterm2.ITerm2Backend()
    backend.focus_pane("UUID-ABC")
    backend.submit_return("UUID-ABC")
    # focus_pane and submit_return should each invoke osascript
    assert len(calls) >= 2
    assert all(c[0][0] == "osascript" for c in calls)


def test_submit_return_addresses_specific_session_not_global_focus(monkeypatch):
    """submit_return must target the named session by unique id and must NOT use
    System Events keystroke (which sends Enter to whatever has global keyboard
    focus — known to misroute when focus drifts between panes/windows)."""
    captured = {"input": ""}
    def fake_run(cmd, **kwargs):
        captured["input"] = kwargs.get("input", "")
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")
    monkeypatch.setattr(subprocess, "run", fake_run)

    backend = iterm2.ITerm2Backend()
    backend.submit_return("TARGET-UUID-123")

    script = captured["input"]
    assert "TARGET-UUID-123" in script, "submit_return script must reference the target UUID"
    assert "System Events" not in script, (
        "submit_return must not use System Events keystroke — it sends to whatever "
        "has global keyboard focus and can misroute Enter to unrelated panes"
    )
    assert "keystroke return" not in script, "submit_return must not rely on a global keystroke"
    # Must write a newline directly to the addressed session.
    assert "newline YES" in script


def test_list_panes_parses_output(monkeypatch):
    # AppleScript output is a flat list of session_id/name/tty triples we'll define
    output = (
        "UUID-1\twfm-manager\t/dev/ttys001\n"
        "UUID-2\twfm-worker-A\t/dev/ttys002\n"
        "UUID-3\twfm-worker-B\t/dev/ttys003\n"
    )
    monkeypatch.setattr(subprocess, "run", fake_osascript(stdout=output))

    backend = iterm2.ITerm2Backend()
    panes = backend.list_panes()
    assert "UUID-1" in panes
    assert panes["UUID-1"].name == "wfm-manager"
    assert panes["UUID-2"].tty == "/dev/ttys002"


def test_rename_pane_invokes_osascript(monkeypatch):
    calls = []
    def fake_run(cmd, **kwargs):
        calls.append(kwargs.get("input", ""))
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")
    monkeypatch.setattr(subprocess, "run", fake_run)

    backend = iterm2.ITerm2Backend()
    backend.rename_pane("UUID-X", "wfm-worker-A")
    assert any("UUID-X" in s and "wfm-worker-A" in s for s in calls)


def test_setup_layout_uses_uuids_returned_by_split_not_global_pane_diff(monkeypatch):
    """setup_layout must register the panes the AppleScript split actually created,
    NOT some heuristic over `list_panes()` (which returns sessions across all iTerm
    windows and tabs and would happily target unrelated terminals)."""
    monkeypatch.setenv("ITERM_SESSION_ID", "w0t1p2:UUID-MANAGER")

    # Simulate iTerm having many unrelated sessions in other tabs/windows. If
    # setup_layout ever picks from this set, the test fails.
    unrelated_panes_output = (
        "UUID-MANAGER\twfm-manager-tab\t/dev/ttys001\n"
        "UUID-UNRELATED-1\trandom-other-session\t/dev/ttys010\n"
        "UUID-UNRELATED-2\tanother-session\t/dev/ttys011\n"
        "UUID-UNRELATED-3\tyet-another\t/dev/ttys012\n"
        "UUID-NEW-A\twfm-manager-tab\t/dev/ttys020\n"
        "UUID-NEW-B\twfm-manager-tab\t/dev/ttys021\n"
        "UUID-NEW-C\twfm-manager-tab\t/dev/ttys022\n"
    )
    split_return = "UUID-NEW-A\tUUID-NEW-B\tUUID-NEW-C"

    call_count = {"n": 0}
    def fake_run(cmd, **kwargs):
        call_count["n"] += 1
        script = kwargs.get("input", "")
        # First osascript call is the split — return new pane UUIDs.
        if "split vertically" in script:
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=split_return, stderr="")
        # All other calls (list_panes, rename_pane) get the global session list.
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=unrelated_panes_output, stderr="")
    monkeypatch.setattr(subprocess, "run", fake_run)

    backend = iterm2.ITerm2Backend()
    result = backend.setup_layout(n_workers=3)

    assert result["manager"].session_id == "UUID-MANAGER"
    assert result["A"].session_id == "UUID-NEW-A"
    assert result["B"].session_id == "UUID-NEW-B"
    assert result["C"].session_id == "UUID-NEW-C"
    # Critically, none of the unrelated sessions get picked up.
    registered_ids = {result[k].session_id for k in result}
    assert "UUID-UNRELATED-1" not in registered_ids
    assert "UUID-UNRELATED-2" not in registered_ids
    assert "UUID-UNRELATED-3" not in registered_ids


def test_setup_layout_errors_if_split_returns_nothing(monkeypatch):
    monkeypatch.setenv("ITERM_SESSION_ID", "w0t1p2:UUID-MANAGER")
    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")
    monkeypatch.setattr(subprocess, "run", fake_run)

    backend = iterm2.ITerm2Backend()
    with pytest.raises(iterm2.ITerm2Error, match="unexpected output"):
        backend.setup_layout(n_workers=3)


def test_setup_layout_errors_if_new_pane_uuid_collides_with_manager(monkeypatch):
    """Defense-in-depth: if AppleScript ever returns the manager UUID as one of the
    new pane UUIDs, refuse to register it — registering the manager as a worker
    would lead to otto sending input to itself."""
    monkeypatch.setenv("ITERM_SESSION_ID", "w0t1p2:UUID-MANAGER")
    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(
            args=cmd, returncode=0,
            stdout="UUID-MANAGER\tUUID-NEW-B\tUUID-NEW-C", stderr="",
        )
    monkeypatch.setattr(subprocess, "run", fake_run)

    backend = iterm2.ITerm2Backend()
    with pytest.raises(iterm2.ITerm2Error, match="collided with manager"):
        backend.setup_layout(n_workers=3)


def test_setup_layout_errors_if_returned_pane_not_in_session_list(monkeypatch):
    """If the AppleScript-returned pane UUID isn't visible in `list_panes()`,
    something is wrong (split failed silently? UUID malformed?). Refuse to
    proceed rather than risk targeting an unrelated session downstream."""
    monkeypatch.setenv("ITERM_SESSION_ID", "w0t1p2:UUID-MANAGER")
    # list_panes returns the manager but not the new panes.
    only_manager_output = "UUID-MANAGER\tmanager-pane\t/dev/ttys001\n"
    def fake_run(cmd, **kwargs):
        script = kwargs.get("input", "")
        if "split vertically" in script:
            return subprocess.CompletedProcess(
                args=cmd, returncode=0,
                stdout="UUID-NEW-A\tUUID-NEW-B\tUUID-NEW-C", stderr="",
            )
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=only_manager_output, stderr="")
    monkeypatch.setattr(subprocess, "run", fake_run)

    backend = iterm2.ITerm2Backend()
    with pytest.raises(iterm2.ITerm2Error, match="not present in iTerm session list"):
        backend.setup_layout(n_workers=3)


def test_rename_pane_escapes_name_with_quotes(monkeypatch):
    """Names containing AppleScript-significant chars must be escaped, not injected."""
    captured = {"input": ""}
    def fake_run(cmd, **kwargs):
        captured["input"] = kwargs.get("input", "")
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")
    monkeypatch.setattr(subprocess, "run", fake_run)

    backend = iterm2.ITerm2Backend()
    backend.rename_pane("UUID-X", 'wfm-worker-A"; error "injected')
    # The literal injected substring should be escaped (backslash before "), not bare.
    assert '\\"' in captured["input"]
    # And the bare ;error pattern should not appear as a separate AppleScript statement.
    # (Crude check: the escaped quote pattern is present, meaning escaping ran.)
