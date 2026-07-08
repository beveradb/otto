from unittest.mock import MagicMock, call

import pytest

from otto.commands import setup
from otto.backends.base import PaneInfo


@pytest.fixture
def fake_env(monkeypatch, tmp_path):
    from otto import state, log
    monkeypatch.setattr(state, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(log, "LOG_PATH", tmp_path / "log.jsonl")
    monkeypatch.setattr(setup, "_verify_prereqs", lambda: None)
    return tmp_path


def test_setup_provisions_labels(fake_env, monkeypatch):
    from otto import gh
    created = []
    monkeypatch.setattr(gh, "label_create", lambda **kw: created.append(kw["name"]))

    backend = MagicMock()
    backend.current_session_id.return_value = "UUID-M"
    backend.list_panes.return_value = {
        "UUID-M": PaneInfo(session_id="UUID-M", name="x", tty="/dev/ttys001"),
    }
    backend.setup_layout.return_value = {
        "manager": PaneInfo(session_id="UUID-M", name="wfm-manager", tty="/dev/ttys001"),
        "A": PaneInfo(session_id="UUID-A", name="wfm-worker-A", tty="/dev/ttys002"),
        "B": PaneInfo(session_id="UUID-B", name="wfm-worker-B", tty="/dev/ttys003"),
        "C": PaneInfo(session_id="UUID-C", name="wfm-worker-C", tty="/dev/ttys004"),
    }

    setup.setup(backend=backend, skip_claude_spawn=True)

    assert "otto:state:backlog" in created
    assert "otto:state:in-progress" in created
    assert "otto:assignee:alice" in created
    assert "otto:repo:backend" in created
    assert "otto:priority:p2" in created
    assert "otto:source:user" in created

    # Issue #149 — triage-as-worker requires four new state labels.
    assert "otto:state:triaging" in created
    assert "otto:state:triage-blocked" in created
    assert "otto:state:closed-as-dup" in created
    assert "otto:state:closed-out-of-scope" in created

    # workspace#207 — per-task autonomy gating namespace.
    assert "otto:autonomy:full" in created
    assert "otto:autonomy:pr-review-required" in created
    assert "otto:autonomy:plan-review-required" in created

    # Plan A — multi-VM dispatch. ``otto:assignee:any`` is the team queue
    # the default VM picks up; ``unassigned`` is retained for one release
    # cycle so the migration script can still find legacy issues to rename.
    assert "otto:assignee:any" in created
    assert "otto:assignee:unassigned" in created


def test_setup_idempotent_when_state_already_populated(fake_env, monkeypatch):
    from otto import state, gh
    monkeypatch.setattr(gh, "label_create", lambda **kw: None)

    s = state.empty_state()
    state.register_pane(s, "manager", iterm_session_uuid="UUID-M", name="wfm-manager")
    state.register_pane(s, "A", iterm_session_uuid="UUID-A", name="wfm-worker-A")
    state.register_pane(s, "B", iterm_session_uuid="UUID-B", name="wfm-worker-B")
    state.register_pane(s, "C", iterm_session_uuid="UUID-C", name="wfm-worker-C")
    state.save(s)

    backend = MagicMock()
    backend.current_session_id.return_value = "UUID-M"
    backend.list_panes.return_value = {
        "UUID-M": PaneInfo(session_id="UUID-M", name="wfm-manager", tty="/dev/ttys001"),
        "UUID-A": PaneInfo(session_id="UUID-A", name="wfm-worker-A", tty="/dev/ttys002"),
        "UUID-B": PaneInfo(session_id="UUID-B", name="wfm-worker-B", tty="/dev/ttys003"),
        "UUID-C": PaneInfo(session_id="UUID-C", name="wfm-worker-C", tty="/dev/ttys004"),
    }

    setup.setup(backend=backend, skip_claude_spawn=True)

    backend.setup_layout.assert_not_called()


def test_spawn_claude_pre_acks_auto_mode(fake_env, monkeypatch, tmp_path):
    """workspace#797 — when claude is actually spawned (skip=False),
    ``_spawn_claude_in_panes`` must pre-ack the auto-mode dialog by
    writing ``skipAutoPermissionPrompt: true`` to the user's
    ``settings.json`` before sending any pane text.
    """
    from otto import claude_consent

    fake_home = tmp_path / "fake-home"
    fake_home.mkdir()
    monkeypatch.setattr(
        claude_consent, "settings_path",
        lambda home=None: fake_home / ".claude" / "settings.json",
    )

    backend = MagicMock()
    panes = {
        "A": PaneInfo(session_id="UUID-A", name="wfm-worker-A", tty="/dev/ttys002"),
        "B": PaneInfo(session_id="UUID-B", name="wfm-worker-B", tty="/dev/ttys003"),
        "C": PaneInfo(session_id="UUID-C", name="wfm-worker-C", tty="/dev/ttys004"),
    }

    setup._spawn_claude_in_panes(backend, panes, skip=False)

    settings_file = fake_home / ".claude" / "settings.json"
    assert settings_file.exists()
    import json
    data = json.loads(settings_file.read_text())
    assert data["skipAutoPermissionPrompt"] is True

    # Each slot received a send_text + submit_return cycle (the spawn
    # ordering — pre-ack must come BEFORE the first send_text).
    assert backend.send_text.call_count == 3
    assert backend.submit_return.call_count == 3


def test_spawn_claude_skips_pre_ack_when_skip_true(fake_env, monkeypatch, tmp_path):
    """``skip=True`` short-circuits: no pre-ack, no pane sends. Used
    by tests + the bootstrap path that delegates spawn to a different
    layer.
    """
    from otto import claude_consent

    fake_home = tmp_path / "fake-home"
    fake_home.mkdir()
    monkeypatch.setattr(
        claude_consent, "settings_path",
        lambda home=None: fake_home / ".claude" / "settings.json",
    )

    backend = MagicMock()
    panes = {
        "A": PaneInfo(session_id="UUID-A", name="wfm-worker-A", tty="/dev/ttys002"),
    }

    setup._spawn_claude_in_panes(backend, panes, skip=True)

    settings_file = fake_home / ".claude" / "settings.json"
    assert not settings_file.exists()
    backend.send_text.assert_not_called()


def test_spawn_claude_raises_on_broken_settings(fake_env, monkeypatch, tmp_path):
    """If the existing ``settings.json`` is malformed, the helper raises
    ``ClaudeConsentError`` and ``_spawn_claude_in_panes`` re-wraps it
    as ``SetupError`` — surfaced to the operator at setup time rather
    than silently absorbed by a wedged worker pane minutes later.
    """
    from otto import claude_consent

    fake_home = tmp_path / "fake-home"
    (fake_home / ".claude").mkdir(parents=True)
    (fake_home / ".claude" / "settings.json").write_text("{not valid json")

    monkeypatch.setattr(
        claude_consent, "settings_path",
        lambda home=None: fake_home / ".claude" / "settings.json",
    )
    # Patch the helper to use our fake home; the real function uses
    # os.path.expanduser("~") which points at the real home in tests.
    real_ensure = claude_consent.ensure_skip_auto_permission_prompt
    monkeypatch.setattr(
        claude_consent, "ensure_skip_auto_permission_prompt",
        lambda home=None: real_ensure(home=fake_home),
    )

    backend = MagicMock()
    panes = {
        "A": PaneInfo(session_id="UUID-A", name="wfm-worker-A", tty="/dev/ttys002"),
    }

    with pytest.raises(setup.SetupError, match="could not pre-ack"):
        setup._spawn_claude_in_panes(backend, panes, skip=False)

    # Pane never received any input — we failed loud before sending.
    backend.send_text.assert_not_called()


def test_setup_writes_state(fake_env, monkeypatch):
    from otto import state, gh
    monkeypatch.setattr(gh, "label_create", lambda **kw: None)

    backend = MagicMock()
    backend.current_session_id.return_value = "UUID-M"
    backend.list_panes.return_value = {
        "UUID-M": PaneInfo(session_id="UUID-M", name="x", tty="/dev/ttys001"),
    }
    backend.setup_layout.return_value = {
        "manager": PaneInfo(session_id="UUID-M", name="wfm-manager", tty="/dev/ttys001"),
        "A": PaneInfo(session_id="UUID-A", name="wfm-worker-A", tty="/dev/ttys002"),
        "B": PaneInfo(session_id="UUID-B", name="wfm-worker-B", tty="/dev/ttys003"),
        "C": PaneInfo(session_id="UUID-C", name="wfm-worker-C", tty="/dev/ttys004"),
    }

    setup.setup(backend=backend, skip_claude_spawn=True)

    s = state.load()
    assert s["manager_pane"]["iterm_session_uuid"] == "UUID-M"
    assert s["panes"]["A"]["iterm_session_uuid"] == "UUID-A"
    assert s["panes"]["C"]["iterm_session_uuid"] == "UUID-C"


# -----------------------------------------------------------------------------
# _verify_prereqs — gh auth, with hosts.yml fallback when $GH_TOKEN is stale
# (workspace#1358 bonus gotcha)
# -----------------------------------------------------------------------------


import subprocess as _subprocess


def _completed(rc: int, stderr: str = "") -> _subprocess.CompletedProcess:
    return _subprocess.CompletedProcess(["gh", "auth", "status"], rc, stdout="", stderr=stderr)


def test_verify_prereqs_passes_when_gh_auth_ok(monkeypatch):
    monkeypatch.setattr(setup.shutil, "which", lambda _: "/usr/bin/gh")
    calls = []

    def fake_run(args, **kwargs):
        calls.append((args, kwargs))
        return _completed(0)

    monkeypatch.setattr(setup.subprocess, "run", fake_run)
    setup._verify_prereqs()  # must not raise
    # Only one `gh auth status` call — no fallback retry on success.
    assert len(calls) == 1


def test_verify_prereqs_raises_when_gh_missing(monkeypatch):
    monkeypatch.setattr(setup.shutil, "which", lambda _: None)
    with pytest.raises(setup.SetupError, match="not on PATH"):
        setup._verify_prereqs()


def test_verify_prereqs_falls_back_to_hosts_yml_when_env_token_stale(monkeypatch):
    """workspace#1358 — a stale $GH_TOKEN makes `gh auth status` fail even when
    hosts.yml has valid auth (gh checks the env token first). Bootstrap must
    NOT abort: retry with the env token stripped, and if THAT succeeds, proceed
    with a warning rather than wedging the whole otto layer."""
    monkeypatch.setattr(setup.shutil, "which", lambda _: "/usr/bin/gh")
    monkeypatch.setenv("GH_TOKEN", "ghp_stale_invalid")
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    calls = []

    def fake_run(args, **kwargs):
        calls.append(kwargs.get("env"))
        # First call inherits env (GH_TOKEN present) → fails.
        # Second call passes env= with GH_TOKEN stripped → succeeds.
        env = kwargs.get("env")
        if env is None or "GH_TOKEN" in env:
            return _completed(1, stderr="The token in GH_TOKEN is invalid.")
        return _completed(0)

    monkeypatch.setattr(setup.subprocess, "run", fake_run)
    setup._verify_prereqs()  # must not raise

    assert len(calls) == 2, "expected a fallback retry after the first failure"
    # First call: no explicit env (inherits process env with GH_TOKEN).
    assert calls[0] is None
    # Second call: explicit env passed with GH_TOKEN removed.
    assert calls[1] is not None and "GH_TOKEN" not in calls[1]


def test_verify_prereqs_raises_when_both_env_and_hosts_fail(monkeypatch):
    """If the fallback retry ALSO fails, hosts.yml has no valid auth either —
    hard-fail as before."""
    monkeypatch.setattr(setup.shutil, "which", lambda _: "/usr/bin/gh")
    monkeypatch.setenv("GH_TOKEN", "ghp_stale_invalid")

    monkeypatch.setattr(setup.subprocess, "run", lambda *a, **k: _completed(1, stderr="no auth"))
    with pytest.raises(setup.SetupError, match="gh auth status"):
        setup._verify_prereqs()


def test_verify_prereqs_no_fallback_when_no_env_token(monkeypatch):
    """No $GH_TOKEN / $GITHUB_TOKEN set → nothing to strip → a single failing
    `gh auth status` hard-fails immediately (no pointless retry)."""
    monkeypatch.setattr(setup.shutil, "which", lambda _: "/usr/bin/gh")
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    calls = []

    def fake_run(args, **kwargs):
        calls.append(kwargs.get("env"))
        return _completed(1, stderr="not logged in")

    monkeypatch.setattr(setup.subprocess, "run", fake_run)
    with pytest.raises(setup.SetupError, match="gh auth status"):
        setup._verify_prereqs()
    assert len(calls) == 1, "no env token → no fallback retry"
