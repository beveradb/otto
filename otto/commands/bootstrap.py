"""otto bootstrap — auto-recover the manager + workers after VM reboot (workspace#356).

Designed to run from systemd (`wfm-bootstrap.service`) after a clean reboot.
Tmux is in-memory; the manager/worker panes vanish on shutdown. The
long-running services (`wfm-daemon`, `wfm-web`, `cloudflared`, `xvfb`,
`x11vnc`) come back via systemd, but the manager pane and the
`/loop /wfm-check-in` cadence have to be typed interactively into a
running Claude. This command automates that choreography.

Flow:

1. **Idempotency fast-path.** If the manager pane is registered + alive
   AND the manager-pane buffer shows a recent `Self-paced loop` /
   `wfm-check-in` marker, exit 0 with no mutations.

2. **Ensure tmux session.** ``tmux has-session -t wfm`` → if absent,
   ``tmux new-session -d -s otto -c /home/alice/workspace``.

3. **Run otto setup with a seeded TMUX_PANE.** ``setup.setup()`` calls
   ``backend.current_session_id()`` which reads ``$TMUX_PANE``. The
   systemd context has none, so we set it explicitly to the wfm
   session's first pane id, then call setup directly (avoids one extra
   layer of send-keys polling). Setup splits into the 2x2 layout,
   registers all 4 panes in state.json, spawns ``claude --permission-mode
   auto`` in A/B/C.

4. **Spawn claude in the manager pane.** Setup deliberately skips the
   manager pane (interactive use already has claude there). Bootstrap
   does it via send-keys.

5. **Wait for prompt.** Poll ``tmux capture-pane`` for ``auto mode on``
   (claude TUI footer when ready). If ``Sign in to Claude`` shows
   first, bail out non-zero with an OAuth-refresh hint —
   ``~/.claude/.credentials.json`` has expired.

6. **Send activation prompt** ("act as the workflow manager"), wait
   for the prompt to return.

7. **Send /loop /wfm-check-in**, wait for the ``Self-paced loop`` /
   ``Successfully loaded skill`` marker.

8. **Log + exit 0.**
"""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from otto import _engineer, log, state
from otto.backends.tmux import TmuxBackend, TmuxError
from otto.config import LOG_PATH, WORKER_SLOTS

# Default tmux session name. Hardcoded — the runbook + install-vm.sh both
# assume "wfm" so there's no value in making it configurable.
SESSION_NAME = "otto"

# Default window size for a freshly-created otto tmux session. Chosen so the
# 2×2 split yields ~200×60 per pane — wide enough that Claude's markdown
# tables don't wrap to 4-char cells in the web viewer. The runtime resize
# control on the manager card (POST /panes/resize) lets the operator
# narrow/widen this on the fly.
DEFAULT_WINDOW_WIDTH = 400
DEFAULT_WINDOW_HEIGHT = 120

# Workspace root on the VM. Read at import time from the engineer-aware
# helper (OTTO_WORKSPACE_ROOT env → /home/{engineer}/workspace). Phase 2c
# multi-engineer (workspace#106 + workspace#575) replaced the hardcoded
# /home/alice/workspace default.
WORKSPACE_ROOT = _engineer.workspace_root()

# Pane-buffer markers used to detect Claude's lifecycle states.
#
# Why these strings:
# - ``auto mode on`` is in the Claude TUI footer whenever the session is
#   running with --permission-mode auto. Robust signal that claude has
#   launched + entered the prompt.
# - ``Sign in with Anthropic`` / ``Browser will open`` appear in the
#   first-time-login flow that Claude Code shows when no valid OAuth
#   credentials are present. We bail out instead of trying to interact.
# - ``Successfully loaded skill`` confirms the wfm-check-in skill loaded
#   after we sent /loop /wfm-check-in.
# - ``Self-paced loop`` appears in claude's response once /loop is active.
MARKER_CLAUDE_READY = "auto mode on"
MARKER_SIGNIN_OPTIONS = ("Sign in with Anthropic", "Browser will open", "Sign in to Claude")
MARKER_SKILL_LOADED = "Successfully loaded skill"
MARKER_LOOP_RUNNING = "Self-paced loop"
MARKER_OTTO_CHECK_IN_SKILL = "Skill(/wfm-check-in)"

# Polling cadence + timeouts. Cold-VM cache misses on `claude` startup can
# realistically take 30+ s; we give it 90s and fail loud after that.
POLL_INTERVAL_S = 2.0
CLAUDE_READY_TIMEOUT_S = 90
SKILL_LOAD_TIMEOUT_S = 60
LOOP_ALIVE_TIMEOUT_S = 90


class BootstrapError(RuntimeError):
    pass


@dataclass
class BootstrapPlan:
    """Render-only struct for `otto bootstrap --dry-run`."""
    create_session: bool
    seed_pane_id: str | None
    will_run_setup: bool
    spawn_manager_claude: bool
    activation_prompt: str
    loop_command: str


def _tmux(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    """Wrapper around ``subprocess.run(["tmux", ...])`` with consistent kwargs."""
    return subprocess.run(
        ["tmux", *args], capture_output=True, text=True, check=check,
    )


def _tmux_session_exists(name: str) -> bool:
    proc = _tmux("has-session", "-t", name, check=False)
    return proc.returncode == 0


def _tmux_new_session(name: str, cwd: str) -> None:
    """Create the otto tmux session at a usable default size.

    Without ``-x``/``-y``, a detached ``new-session`` defaults to 80×24, so
    after the 2×2 split each worker pane is ~40×12 — the markdown table
    cells in the web viewer wrap to 4 chars wide. 400×120 → ~200×60 per
    pane, which renders typical Claude output without aggressive wrapping.

    ``window-size manual`` is set immediately after so an SSH ``tmux
    attach`` from a smaller terminal doesn't shrink the window back to the
    attached client's dimensions.
    """
    _tmux(
        "new-session", "-d", "-s", name, "-c", cwd,
        "-x", str(DEFAULT_WINDOW_WIDTH), "-y", str(DEFAULT_WINDOW_HEIGHT),
    )
    _tmux("set-option", "-t", name, "window-size", "manual")


def _first_pane_in_session(name: str) -> str:
    """Return the pane id of the (only) pane in a freshly-created tmux session.

    For a multi-pane session we return the *first* pane in tmux's
    list-panes ordering — that's the one ``new-session`` created and is the
    natural manager seed. The setup_layout call will then split it into
    the 2x2 grid with this pane staying as the manager.
    """
    out = _tmux("list-panes", "-t", name, "-F", "#{pane_id}").stdout
    panes = [line.strip() for line in out.splitlines() if line.strip()]
    if not panes:
        raise BootstrapError(f"tmux session {name!r} has no panes")
    return panes[0]


def _capture_pane(pane_id: str, lines: int = 100) -> str:
    """Read up to ``lines`` lines of scrollback from ``pane_id``."""
    proc = _tmux(
        "capture-pane", "-t", pane_id, "-p", "-S", f"-{lines}", check=False,
    )
    return proc.stdout


def _wait_for_text(
    pane_id: str,
    *,
    needles: tuple[str, ...],
    bail_needles: tuple[str, ...] = (),
    timeout_s: float,
    poll_interval_s: float = POLL_INTERVAL_S,
) -> tuple[bool, str]:
    """Poll the pane buffer until any ``needle`` appears, or any ``bail_needle``.

    Returns ``(found_target, last_buffer)``. ``found_target`` is True iff one
    of ``needles`` appeared. If a bail-needle appears first the function
    returns False with that buffer (caller decides what to do).
    """
    deadline = time.monotonic() + timeout_s
    last_buffer = ""
    while time.monotonic() < deadline:
        last_buffer = _capture_pane(pane_id)
        for bail in bail_needles:
            if bail in last_buffer:
                return False, last_buffer
        for needle in needles:
            if needle in last_buffer:
                return True, last_buffer
        time.sleep(poll_interval_s)
    return False, last_buffer


def _is_already_healthy(backend: TmuxBackend) -> bool:
    """True when state.json shows alive panes AND the manager-pane buffer
    has a recent loop/check-in marker — i.e. bootstrap can short-circuit.

    Conservative check: if any of these conditions doesn't hold, we re-run
    bootstrap. A redundant re-run only re-creates the layout + restarts
    claude, which is cheap; a wrongly-skipped run leaves the system half-up.
    """
    s = state.load()
    manager = s.get("manager_pane")
    if manager is None:
        return False
    if not all(s.get("panes", {}).get(slot) is not None for slot in WORKER_SLOTS):
        return False
    live = backend.live_session_uuids()
    registered = {manager["iterm_session_uuid"]} | {
        s["panes"][slot]["iterm_session_uuid"] for slot in WORKER_SLOTS
    }
    if not registered.issubset(live):
        return False
    # Manager pane is alive — does its buffer show the loop running?
    buffer = _capture_pane(manager["iterm_session_uuid"], lines=200)
    return MARKER_LOOP_RUNNING in buffer or MARKER_OTTO_CHECK_IN_SKILL in buffer


def _run_setup_seeded(seed_pane_id: str) -> str:
    """Call ``setup.setup()`` with ``$TMUX_PANE`` seeded to ``seed_pane_id``.

    Returns the manager pane id from the freshly-written state.json (which
    equals ``seed_pane_id`` — setup_layout keeps the input pane as the
    manager). Returning it explicitly avoids a second state.load() in the
    caller and documents the invariant.
    """
    from otto.commands import setup as setup_mod

    # Reset state (equivalent to `otto setup --rebuild`). After a reboot the
    # registered pane ids are all dead; fresh state means setup proceeds to
    # split + register without trying to honor stale registrations.
    state.save(state.empty_state())

    os.environ["TMUX_PANE"] = seed_pane_id
    backend = TmuxBackend()
    setup_mod.setup(backend=backend, by_pane="bootstrap")

    s = state.load()
    manager = s.get("manager_pane")
    if manager is None or manager["iterm_session_uuid"] != seed_pane_id:
        raise BootstrapError(
            f"setup did not register manager pane {seed_pane_id!r} as expected; "
            f"got manager={manager!r}"
        )
    return seed_pane_id


def _claude_json_path() -> Path | None:
    """Resolve the location of Claude's per-user ``.claude.json`` config file.

    Honours ``CLAUDE_CONFIG_DIR`` (workspace#1358): when set, claude reads and
    writes ``$CLAUDE_CONFIG_DIR/.claude.json`` instead of the default
    ``$HOME/.claude.json``. The otto systemd units set
    ``CLAUDE_CONFIG_DIR=~/.claude`` so the config file lands in the writable
    carve-out under ``ProtectHome=read-only`` — so a pre-write to the legacy
    ``$HOME/.claude.json`` would both target the wrong file (claude never reads
    it) and hit ``EROFS`` (read-only $HOME root).

    Returns ``None`` if neither ``CLAUDE_CONFIG_DIR`` nor ``HOME`` is set.
    """
    config_dir = os.environ.get("CLAUDE_CONFIG_DIR")
    if config_dir:
        return Path(config_dir) / ".claude.json"
    home = os.environ.get("HOME")
    if home:
        return Path(home) / ".claude.json"
    return None


def _pretrust_workspace(workspace_root: str) -> None:
    """Pre-set Claude's ``.claude.json`` ``projects[<workspace_root>].hasTrustDialogAccepted``
    so a fresh first-boot Claude doesn't hang on the trust-folder prompt before
    reaching the auto-mode footer that ``_wait_for_text`` polls for.

    On a brand-new VM (first time the engineer launches Claude in their
    workspace dir), Claude prints:

        Do you trust the files in this folder?
        [/home/<engineer>/workspace]
        > 1. Yes, proceed
          2. No, exit

    Until the user picks 1, the auto-mode footer never renders, the 90 s
    ``CLAUDE_READY_TIMEOUT_S`` poll fires, and the ``wfm-bootstrap.service``
    unit exits non-zero — leaving the tmux session torn down half-state. This
    helper writes the JSON acknowledgement before any pane spawns Claude, so
    the trust prompt is skipped entirely.

    The config-file path honours ``CLAUDE_CONFIG_DIR`` via ``_claude_json_path``
    (workspace#1358) — writing to the file claude actually reads, which under
    the otto units is the writable ``~/.claude/.claude.json`` rather than the
    read-only ``$HOME/.claude.json``.

    Idempotent: leaves an existing ``hasTrustDialogAccepted: true`` alone, and
    refuses to overwrite a corrupt JSON (Claude itself will then surface the
    error). Fail-soft on any ``OSError`` from the write (e.g. a stray EROFS if
    the carve-out is ever misconfigured): the trust pre-write is a best-effort
    optimisation, not a correctness requirement — claude will simply show the
    trust prompt and we time out softly, which must never crash bootstrap and
    tear down the panes. workspace#575 / workspace#1358.
    """
    path = _claude_json_path()
    if path is None:
        return
    try:
        if path.exists():
            data = json.loads(path.read_text())
            if not isinstance(data, dict):
                return
        else:
            data = {}
    except json.JSONDecodeError:
        return
    except OSError:
        # Unreadable config (e.g. permissions / transient FS error) — skip
        # rather than crash. Mirrors the fail-soft write below.
        return
    projects = data.setdefault("projects", {})
    if not isinstance(projects, dict):
        return
    proj = projects.setdefault(workspace_root, {})
    if not isinstance(proj, dict):
        return
    if proj.get("hasTrustDialogAccepted"):
        return
    proj["hasTrustDialogAccepted"] = True
    # 0o644 — this file is user-private already (parent is ~), but Claude itself
    # writes it 0644 so we match.
    try:
        path.write_text(json.dumps(data, indent=2))
    except OSError as exc:
        # Best-effort: a read-only target (EROFS) or missing parent dir must
        # not wedge bootstrap. Warn and continue — claude falls back to the
        # interactive trust prompt, which the soft-timeout path tolerates.
        print(
            f"WARN: _pretrust_workspace could not write {path}: {exc} "
            "(continuing — trust prompt may appear)",
            file=sys.stderr,
        )


def _spawn_claude_in_manager(backend: TmuxBackend, pane_id: str) -> None:
    """Send `cd workspace && claude --permission-mode auto` to the manager pane.

    Mirrors what ``setup._spawn_claude_in_panes`` does for A/B/C. We don't
    just call into that helper because it loops over WORKER_SLOTS and
    expects PaneInfo records; the manager-pane bootstrap is a one-off.
    """
    cmd = f'cd "{WORKSPACE_ROOT}" && claude --permission-mode auto'
    backend.send_text(pane_id, cmd)
    backend.submit_return(pane_id)


def _send_text_and_submit(backend: TmuxBackend, pane_id: str, text: str) -> None:
    """Type ``text`` into the pane and press Enter. Used for the activation
    prompt and the /loop kickoff — neither contain embedded newlines so the
    bracketed paste in send_text + the trailing submit_return are safe."""
    backend.send_text(pane_id, text)
    # Small grace period lets claude's TUI render the typed text before we
    # submit. Without it, fast send-text + immediate Enter has occasionally
    # been observed to drop the trailing characters on slow terminals.
    time.sleep(0.3)
    backend.submit_return(pane_id)


def _bootstrap(*, dry_run: bool) -> int:
    """The actual choreography. Split out for testability."""
    backend = TmuxBackend()

    # 1. Tmux session
    session_existed = _tmux_session_exists(SESSION_NAME)
    if dry_run:
        plan = BootstrapPlan(
            create_session=not session_existed,
            seed_pane_id=None,
            will_run_setup=True,
            spawn_manager_claude=True,
            activation_prompt="act as the workflow manager",
            loop_command="/loop /wfm-check-in",
        )
        print("[dry-run] otto bootstrap plan:")
        print(f"  1. tmux session {SESSION_NAME!r}: "
              f"{'create' if plan.create_session else 'exists, reuse'}")
        print(f"  2. otto setup --rebuild (seeds TMUX_PANE to first pane)")
        print(f"  3. spawn claude --permission-mode auto in manager pane")
        print(f"  4. wait for `{MARKER_CLAUDE_READY}` (timeout {CLAUDE_READY_TIMEOUT_S}s)")
        print(f"  5. send {plan.activation_prompt!r}")
        print(f"  6. wait for `{MARKER_SKILL_LOADED}` or prompt return "
              f"(timeout {SKILL_LOAD_TIMEOUT_S}s)")
        print(f"  7. send {plan.loop_command!r}")
        print(f"  8. wait for `{MARKER_LOOP_RUNNING}` or `{MARKER_OTTO_CHECK_IN_SKILL}` "
              f"(timeout {LOOP_ALIVE_TIMEOUT_S}s)")
        return 0

    if not session_existed:
        print(f"creating tmux session {SESSION_NAME!r}", file=sys.stderr)
        _tmux_new_session(SESSION_NAME, cwd=WORKSPACE_ROOT)

    # 2. Idempotency fast-path
    if _is_already_healthy(backend):
        print(
            "otto bootstrap: state.json + tmux + loop marker all healthy — nothing to do",
            file=sys.stderr,
        )
        log.append(
            cmd="bootstrap",
            args={"dry_run": False},
            result="already-healthy",
            by_pane="bootstrap",
        )
        return 0

    # 3. Find seed pane (first/only pane of the otto session)
    seed_pane_id = _first_pane_in_session(SESSION_NAME)

    # 3b. Pre-trust the workspace folder so first-boot Claude skips the
    # "Do you trust the files in this folder?" prompt that otherwise blocks
    # the auto-mode footer from rendering and times out the unit
    # (workspace#575). Idempotent on subsequent boots.
    _pretrust_workspace(WORKSPACE_ROOT)

    # 4. Run setup with TMUX_PANE seeded
    print(f"running otto setup with TMUX_PANE={seed_pane_id}", file=sys.stderr)
    manager_pane_id = _run_setup_seeded(seed_pane_id)

    # 5. Spawn claude in the manager pane
    print(f"spawning claude in manager pane {manager_pane_id}", file=sys.stderr)
    _spawn_claude_in_manager(backend, manager_pane_id)

    # 6. Wait for claude to be ready
    found, buffer = _wait_for_text(
        manager_pane_id,
        needles=(MARKER_CLAUDE_READY,),
        bail_needles=MARKER_SIGNIN_OPTIONS,
        timeout_s=CLAUDE_READY_TIMEOUT_S,
    )
    if not found:
        if any(s in buffer for s in MARKER_SIGNIN_OPTIONS):
            # Sign-in is the one fatal case: OAuth is missing or expired,
            # only the operator can fix that. The cgroup-kill that systemd
            # does on our exit-1 is acceptable here because nothing useful
            # exists in the manager pane until login completes anyway.
            log.append(
                cmd="bootstrap", args={}, result="signin-required",
                by_pane="bootstrap",
            )
            raise BootstrapError(
                "manager pane shows the Claude sign-in screen — OAuth credentials "
                "are missing or expired. SSH in and run `claude /login` from a "
                "manager pane to refresh ~/.claude/.credentials.json, then "
                "re-run `sudo systemctl restart wfm-bootstrap.service`."
            )
        # Cold-boot claude can be slow (plugin discovery, MCP server probes,
        # network calls) and not always reach the `auto mode on` footer
        # within CLAUDE_READY_TIMEOUT_S. Treat as a soft warning rather than
        # a unit failure: the structural pieces (tmux session + 4 panes +
        # claude in each) exist and are usable, so killing the cgroup just
        # to surface the timeout would do more harm than good. The
        # `claude-ready-timeout` event in runtime/log.jsonl is the durable
        # diagnostic record. Reference: 2026-05-06 cold-reboot recovery
        # session, where the SSH-launched manual bootstrap reached
        # readiness in <90s but the systemd-launched one didn't, then
        # cgroup-killed the panes it had successfully created.
        log.append(
            cmd="bootstrap", args={}, result="claude-ready-timeout",
            by_pane="bootstrap",
        )
        print(
            f"WARN: manager-pane claude did not reach `{MARKER_CLAUDE_READY}` "
            f"within {CLAUDE_READY_TIMEOUT_S}s. Panes are up; claude may "
            f"finish warming on its own. Inspect with "
            f"`tmux capture-pane -t {manager_pane_id} -p`.",
            file=sys.stderr,
        )
        return 0
    print("manager claude ready", file=sys.stderr)

    # 7. Send the activation prompt
    print("sending activation prompt", file=sys.stderr)
    _send_text_and_submit(backend, manager_pane_id, "act as the workflow manager")
    found, _ = _wait_for_text(
        manager_pane_id,
        # Either the manager skill loads (the canonical signal) or claude
        # responds in plain text — both leave `auto mode on` in the footer.
        # Use `MARKER_SKILL_LOADED` as the strong signal; the soft fallback
        # is a longer-than-usual pane buffer with a fresh `❯` prompt.
        needles=(MARKER_SKILL_LOADED, "act as the workflow manager"),
        timeout_s=SKILL_LOAD_TIMEOUT_S,
    )
    if not found:
        # Same logic as the readiness timeout above — claude is up and the
        # operator can type `act as the workflow manager` themselves on
        # attach. Don't tear down the panes for a soft timeout.
        log.append(
            cmd="bootstrap", args={}, result="activation-timeout",
            by_pane="bootstrap",
        )
        print(
            f"WARN: activation prompt did not register within "
            f"{SKILL_LOAD_TIMEOUT_S}s. Manager pane is up; type "
            f"`act as the workflow manager` manually on attach.",
            file=sys.stderr,
        )
        return 0
    # Brief settle for claude's response to finish before the next /command.
    time.sleep(2.0)

    # 8. Send the loop kickoff
    print("sending /loop /wfm-check-in", file=sys.stderr)
    _send_text_and_submit(backend, manager_pane_id, "/loop /wfm-check-in")
    found, _ = _wait_for_text(
        manager_pane_id,
        needles=(MARKER_LOOP_RUNNING, MARKER_OTTO_CHECK_IN_SKILL),
        timeout_s=LOOP_ALIVE_TIMEOUT_S,
    )
    if not found:
        # /loop didn't surface a tick fast enough. The skill is registered
        # and will fire on its own schedule once claude finishes responding.
        # Operator can also re-send `/loop /wfm-check-in` manually.
        log.append(
            cmd="bootstrap", args={}, result="loop-not-alive",
            by_pane="bootstrap",
        )
        print(
            f"WARN: /loop /wfm-check-in did not produce a tick within "
            f"{LOOP_ALIVE_TIMEOUT_S}s. Loop may still kick in shortly; "
            f"if not, re-send the command from the manager pane.",
            file=sys.stderr,
        )
        return 0

    log.append(
        cmd="bootstrap",
        args={"dry_run": False},
        result="ok",
        by_pane="bootstrap",
    )
    print("otto bootstrap: complete", file=sys.stderr)
    return 0


def cli(*, dry_run: bool) -> int:
    """Entrypoint for `otto bootstrap [--dry-run]`."""
    try:
        return _bootstrap(dry_run=dry_run)
    except BootstrapError as e:
        print(f"otto bootstrap: {e}", file=sys.stderr)
        return 1
    except TmuxError as e:
        print(f"otto bootstrap: tmux error: {e}", file=sys.stderr)
        return 1
