"""pytest configuration — make the otto package importable, isolate runtime state."""
import os
import sys
from pathlib import Path

import pytest

_OTTO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_OTTO_ROOT))

# Establish a deterministic, generic project config for the whole suite
# BEFORE any test module imports ``otto.config`` (which computes its
# identifiers once, at import time, from ``load_project_config()``). A
# per-test fixture runs too late for those module-level imports, so we set
# the env var here at conftest import — pytest imports conftest.py before
# collecting/importing any test module. Individual tests may still override
# OTTO_CONFIG and ``importlib.reload(otto.config)`` for bespoke scenarios.
os.environ.setdefault(
    "OTTO_CONFIG",
    str(Path(__file__).resolve().parent / "fixtures" / "test-otto.yaml"),
)


@pytest.fixture(autouse=True)
def _isolate_runtime(tmp_path, monkeypatch):
    """Redirect runtime-disk paths to tmp so tests never touch the real runtime/."""
    from otto import state, log, web_push
    monkeypatch.setattr(state, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(log, "LOG_PATH", tmp_path / "log.jsonl")
    # Web Push (workspace#332) reads runtime/web-push-subscriptions.json. Without
    # this redirect, push-fan-out tests would see the developer's real
    # subscriptions on the laptop where pytest is run.
    monkeypatch.setattr(web_push, "RUNTIME_DIR", tmp_path)
    # Workspace#1112 — `/etc/wfm/env` on the otto VM exports
    # `OTTO_BACKEND=tmux` so the systemd-run daemon can detect ghost panes
    # without a parent shell. That env reaches the worker's pytest process,
    # and `otto.backends.base.detect_backend()` checks `OTTO_BACKEND` BEFORE
    # `ITERM_SESSION_ID`. Without these delenv calls, tests that mock
    # `_iterm2_backend_factory` fall through to the real `TmuxBackend()`,
    # which reports the live tmux pane UUIDs (e.g. `%0`) instead of the
    # fixture's `{"U-M","U-A","U-B","U-C"}`. Every registered slot is then
    # classified as a ghost on the first tick and downstream assertions
    # (dispatch, content-block, rate-limit, PR-conflict, silent-starvation)
    # all fail. Tests that deliberately exercise `OTTO_BACKEND` (e.g.
    # `test_backends_base.py`) set their own value via `monkeypatch.setenv`
    # which overrides this delenv for that test only.
    monkeypatch.delenv("OTTO_BACKEND", raising=False)
    monkeypatch.delenv("TMUX", raising=False)
    # Workspace#1358 — the otto systemd units (and /etc/wfm/env) now export
    # CLAUDE_CONFIG_DIR=/home/<engineer>/.claude so claude's `.claude.json`
    # lands in the writable carve-out under ProtectHome=read-only. That value
    # reaches the worker's pytest process. `_pretrust_workspace` resolves the
    # config-file path from CLAUDE_CONFIG_DIR when set, so without this delenv
    # the HOME-based pretrust tests would write into (and assert against) the
    # engineer's real ~/.claude. Tests that exercise CLAUDE_CONFIG_DIR set
    # their own value via monkeypatch.setenv, which overrides this delenv.
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    # OTTO_REMOTE_MANAGER, when set, puts a shell in "remote-manager" (laptop)
    # posture, so CLI subcommands like `escalate-prompt` refuse to run and exit
    # non-zero. The subprocess-spawning CLI tests inherit the parent env, so an
    # ambient value (e.g. from a developer's direnv) makes those tests fail even
    # though they pass in a clean CI shell. Isolate it like the vars above.
    monkeypatch.delenv("OTTO_REMOTE_MANAGER", raising=False)
    # OTTO_PROFILE (Phase 4) selects a config/prompt profile. An ambient value
    # (a developer's direnv, or a shell that ran an OTTO_PROFILE=… smoke test)
    # would activate profile resolution + merge for every test that reloads
    # config or calls load_project_config(), silently changing vars/templates.
    # Isolate it like the vars above; profile tests set their own via setenv.
    monkeypatch.delenv("OTTO_PROFILE", raising=False)
    # Pin the operator name to a generic value so engineer_name() is
    # deterministic across machines (otherwise it falls through to $USER,
    # the real developer's login) and always lands a valid assignee from the
    # generic test roster. Tests that exercise the OTTO_ENGINEER_NAME / USER
    # resolution order override or delete this via their own monkeypatch.
    monkeypatch.setenv("OTTO_ENGINEER_NAME", "alice")
    yield


@pytest.fixture(autouse=True)
def _stub_claude_usage_fetch(monkeypatch):
    """Workspace#849: keep the shared claude.ai usage helper out of tests.

    ``otto.usage_client.get_seven_day_usage`` builds a ``UsageFetcher`` from
    env on first call and would (in CI / on the VM) try to round-trip to
    ``claude.ai`` — slow, flaky, and hits rate limits. Stub it here to return
    ``(None, None)`` (fail-open: gate disabled). Tests that want to exercise
    the rate-limit gate explicitly can monkeypatch back the dispatch / tick
    seams (``dispatch_cmd._current_seven_day_usage`` /
    ``tick._read_seven_day_usage``) with their own values.
    """
    try:
        from otto import usage_client as usage_client_mod
    except ImportError:  # pragma: no cover — module always present
        return
    monkeypatch.setattr(
        usage_client_mod, "get_seven_day_usage", lambda: (None, None),
    )


@pytest.fixture(autouse=True)
def _block_iterm_osascript(request, monkeypatch):
    """Defense-in-depth: stub ``otto.backends.iterm2._osascript`` to a no-op.

    Any AppleScript ``tell application "iTerm2"`` (especially the explicit
    ``activate`` in ``focus_pane``) steals foreground from whichever terminal
    pytest is running in. Most tests already monkeypatch ``subprocess.run``
    per-test, but if a single code path forgets to mock — or a downstream
    helper instantiates a real backend in passing — the AppleScript fires
    and pulls iTerm to the front mid-run. This fixture is the test-suite
    analogue of ``--no-fork``: never let in-process code call out to a GUI
    app, except for tests that intentionally inspect the AppleScript text.

    The opt-out: tests in ``test_iterm2_backend.py`` exercise the AppleScript
    payload directly via per-test ``subprocess.run`` mocks, so we skip the
    global stub there.
    """
    if request.node.path.name == "test_iterm2_backend.py":
        return
    try:
        from otto.backends import iterm2
    except ImportError:  # pragma: no cover — module always present in this repo
        return
    monkeypatch.setattr(iterm2, "_osascript", lambda _script: "")
