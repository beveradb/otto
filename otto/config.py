"""Paths, constants, and label vocabulary for wfm."""
from __future__ import annotations

import os
from pathlib import Path

from otto.completion_policy import make_policy
from otto.project_config import active_profile_dir, load_project_config

# Load the per-project config ONCE at import. Every previously-hardcoded
# identifier below (owner/repo roster, assignees, claimers, worker slots,
# label prefix, approve-authors) is sourced from this. With no otto.yaml
# present it falls back to the generic ``DEFAULT_CONFIG``.
_PROJECT = load_project_config()
_PROFILE_DIR = active_profile_dir()

# Project ``{{TOKEN}}`` values (Phase 4) — filled into kickoff/triage prompts
# by ``otto.render``. Sourced from the otto.yaml / active-profile ``vars:`` map.
PROJECT_VARS: dict[str, str] = _PROJECT.vars_map

# otto/config.py → parents[1] is the repo root (holds templates/, examples/, …).
OTTO_ROOT: Path = Path(__file__).resolve().parents[1]

# ``OTTO_RUNTIME_DIR`` env-var override (workspace#302). Lets test subprocesses
# point a fresh ``bin/otto`` invocation at an isolated ``tmp_path`` runtime so
# the dedup window in ``escalate-prompt`` (and any other shared-state path)
# can't bleed across runs. Production callers don't set it — default unchanged.
_RUNTIME_DIR_OVERRIDE = os.environ.get("OTTO_RUNTIME_DIR")
RUNTIME_DIR: Path = (
    Path(_RUNTIME_DIR_OVERRIDE).resolve() if _RUNTIME_DIR_OVERRIDE
    else OTTO_ROOT / "runtime"
)
STATE_PATH: Path = RUNTIME_DIR / "state.json"
LOG_PATH: Path = RUNTIME_DIR / "log.jsonl"
TEMPLATES_DIR: Path = OTTO_ROOT / "templates"


def _template(name: str) -> Path:
    """A profile's ``templates/<name>`` override if present, else the package copy."""
    if _PROFILE_DIR is not None:
        override = _PROFILE_DIR / "templates" / name
        if override.is_file():
            return override
    return TEMPLATES_DIR / name


KICKOFF_TEMPLATE: Path = _template("worker-kickoff.md")
RESUME_KICKOFF_TEMPLATE: Path = _template("worker-kickoff-resume.md")
TRIAGE_KICKOFF_TEMPLATE: Path = _template("triage-kickoff.md")
TRIAGE_TEMPLATE: Path = _template("triage.md")
TRIAGE_LLM_TEMPLATE: Path = _template("triage-llm.md")

# Daemon paths (all under runtime/)
DAEMON_PID_PATH: Path = RUNTIME_DIR / "daemon.pid"
DAEMON_LOG_PATH: Path = RUNTIME_DIR / "daemon.jsonl"
DAEMON_STDERR_PATH: Path = RUNTIME_DIR / "daemon.stderr"
TRIAGE_DECISIONS_PATH: Path = RUNTIME_DIR / "triage-decisions.jsonl"

# wfm-agent (workspace#208) — unattended Layer 2. The wake FIFO is written by
# the daemon and read by the agent; agent-ticks.jsonl logs each agent tick;
# agent-usage.jsonl tracks per-call cost for the daily-budget gate. All three
# live on the persistent runtime disk so they survive VM restart.
AGENT_WAKE_FIFO: Path = RUNTIME_DIR / "agent-wake.fifo"
AGENT_TICKS_LOG: Path = RUNTIME_DIR / "agent-ticks.jsonl"
AGENT_USAGE_LOG: Path = RUNTIME_DIR / "agent-usage.jsonl"

# Agent-mode toggle vocabulary (workspace#208). Stored as `agent_mode` (string)
# in state.json; default `attended` preserves today's behaviour (daemon never
# pokes the wake pipe; the attended `/loop /wfm-check-in` is the sole Layer-2
# driver).
AGENT_MODES: tuple[str, ...] = ("attended", "unattended", "both")
DEFAULT_AGENT_MODE: str = "attended"

# Optional project docs surfaced in the triage context bundle. Defaults to the
# workspace's docs/ dir; override via OTTO_DOCS_DIR. An absent dir simply means
# no docs are bundled — nothing here is required to exist. Brand-agnostic: the
# triage consumer iterates whatever Markdown docs the operator points at rather
# than assuming a specific roadmap filename.
DOCS_DIR: Path = Path(
    os.environ.get("OTTO_DOCS_DIR", str(OTTO_ROOT.parent / "docs"))
)
DOCS_ARCHIVE_DIR: Path = DOCS_DIR / "archive"

# Where Claude Code persists session transcripts. Claude Code derives the
# project-directory name by replacing `/` with `-` in the workspace's absolute
# path, so this MUST be derived at runtime from the actual filesystem location
# (laptop encodes to `-Users-alice-Projects-workspace`, GCP VM encodes to
# `-home-alice-workspace`). See workspace#139.
CLAUDE_PROJECT_DIR: Path = (
    Path.home()
    / ".claude"
    / "projects"
    / OTTO_ROOT.parent.as_posix().replace("/", "-")
)

# GitHub — sourced from otto.yaml (ProjectConfig). "workspace repo" is the
# owner's first configured repo, matching the historical single-repo default.
_OWNER: str = _PROJECT.owner
WORKSPACE_REPO: str = (
    f"{_OWNER}/{_PROJECT.repos[0]}" if _OWNER and _PROJECT.repos else ""
)

# Label namespace — configurable so an adopting org can keep its existing
# label prefix (e.g. "wfm:") while the generic default is "otto:".
LABEL_PREFIX: str = _PROJECT.label_prefix

# Completion policy (Phase 5) — how an issue reaches "done", selected by
# `branch_model`. trunk: merge to the default branch is terminal (GitHub-native
# `Closes #N`). dev-first: merge to the integration branch → `otto validate` →
# close, with the `close_on_dev_merge` backstop; a prod release is a separate
# human step the daemon never triggers. Consumed by the close_on_dev_merge tick
# gate and `otto validate`.
COMPLETION_POLICY = make_policy(_PROJECT.branch_model)

STATES: tuple[str, ...] = (
    "needs-triage",
    "triaging",
    "triage-blocked",
    "backlog",
    "in-progress",
    "awaiting-input",
    # workspace#317 — split from ``awaiting-input``. ``awaiting-input`` is now
    # reserved for issues genuinely blocked on human decision; ``gated`` is
    # for issues blocked on another issue closing (carries a ``gating: #N``
    # body marker). Alice's queue (filtered to ``awaiting-input``) is now
    # accurate without dependency-blocked items polluting it.
    "gated",
    # workspace#955-credit-system follow-up — issues filed for tracking but
    # deliberately not dispatched until a fuzzy human-judgment thaw condition
    # is met (e.g. paid-abuse signal materializes for the AI fraud-eval
    # placeholder). Distinct from ``gated`` (which requires a concrete
    # blocking issue number) and from ``awaiting-input`` (which expects a
    # short-loop human answer). The dispatch queue is populated by positive
    # match on ``backlog``/``needs-triage`` (see ``daemon/tick.py``), so
    # icebox issues are auto-skipped without any rule change.
    "icebox",
    "done",
    "closed-as-dup",
    "closed-out-of-scope",
)
ASSIGNEES: tuple[str, ...] = _PROJECT.assignees
REPOS: tuple[str, ...] = _PROJECT.repos
PRIORITIES: tuple[str, ...] = ("p0", "p1", "p2", "p3")
SOURCES: tuple[str, ...] = ("user", "worker-escalation", "auditor", "meeting")

# Per-task autonomy gating (workspace#207). Mirrors the wfm:priority: namespace
# shape — at most one wfm:autonomy:* label per issue, default ``full`` (worker
# runs end-to-end without pause). Other levels insert a pause block into the
# kickoff template at the matching checkpoint.
AUTONOMY_LEVELS: tuple[str, ...] = (
    "full",
    "pr-review-required",
    "plan-review-required",
)
DEFAULT_AUTONOMY: str = "full"

# workspace#1044 — most-restrictive-wins precedence. Index 0 = most
# restrictive. When multiple ``wfm:autonomy:*`` labels coexist on a single
# issue (the cross-account thrash mode: Bob's daemon re-triages an issue
# already explicitly labelled ``pr-review-required`` and adds ``full`` on
# top without removing the existing label), ``issue.get_autonomy()`` returns
# the label with the lowest index here. Workers always honour the safest
# interpretation regardless of which daemon wrote which label.
AUTONOMY_PRECEDENCE: tuple[str, ...] = (
    "plan-review-required",
    "pr-review-required",
    "full",
)

# workspace#370 — claim namespace. An issue carrying any ``wfm:claimed-by:*``
# label is hidden from ``dispatch_to_idle.decide()`` regardless of state, so
# an external actor (laptop orchestrator, Alice's phone, a CI bot) can file
# an issue it intends to ship itself without racing the VM manager's tick.
# The namespace is open — new claimer names are added by provisioning a fresh
# label. ``CLAIMERS`` lists the canonical, pre-provisioned values.
CLAIMERS: tuple[str, ...] = _PROJECT.claimers

# Pane slots
WORKER_SLOTS: tuple[str, ...] = _PROJECT.worker_slots

def state_label(state: str) -> str:
    return f"{LABEL_PREFIX}state:{state}"


def assignee_label(name: str) -> str:
    return f"{LABEL_PREFIX}assignee:{name}"


def repo_label(repo: str) -> str:
    return f"{LABEL_PREFIX}repo:{repo}"


def priority_label(priority: str) -> str:
    return f"{LABEL_PREFIX}priority:{priority}"


def source_label(source: str) -> str:
    return f"{LABEL_PREFIX}source:{source}"


def autonomy_label(level: str) -> str:
    return f"{LABEL_PREFIX}autonomy:{level}"


def claimed_by_label(claimer: str) -> str:
    """Render the ``wfm:claimed-by:<claimer>`` label name (workspace#370).

    Validation against ``CLAIMERS`` happens at the CLI / call-site layer
    so callers can opt to use new claimer names ad-hoc (filing the
    matching label via ``gh label create`` first). The renderer itself
    is namespace-agnostic by design — it mirrors the other label
    helpers (``assignee_label``, ``repo_label``, etc.).
    """
    return f"{LABEL_PREFIX}claimed-by:{claimer}"


# Daemon env-var helpers — read at tick time so changes don't require restart.
def daemon_tick_seconds() -> int:
    return int(os.environ.get("OTTO_DAEMON_TICK_SECONDS", "60"))


def daemon_stuck_minutes() -> int:
    return int(os.environ.get("OTTO_DAEMON_STUCK_MINUTES", "30"))


def daemon_heartbeat_interval_seconds() -> int:
    """Workspace#863: how often the daemon emits a Web Push heartbeat
    probe (default 8h). Sparse enough to not be notification noise;
    frequent enough that Alice notices if his subscription has died
    within ~9h.
    """
    return int(os.environ.get("OTTO_HEARTBEAT_INTERVAL_HOURS", "8")) * 3600


def daemon_push_rate_limit() -> int:
    """Issue #122: tightened from 3/hr to 1/hr.

    With per-fingerprint dedup in detect_stuck and verify-completion (issue
    #122), repeated identical-state pushes are now suppressed at the source,
    so the rate limiter is a true storm-control backstop rather than the
    primary throttle. 1/hr is the floor; override via env to relax.
    """
    return int(os.environ.get("OTTO_DAEMON_PUSH_RATE_LIMIT", "1"))


def daemon_dispatch_enabled() -> bool:
    return os.environ.get("OTTO_DAEMON_DISPATCH_ENABLED", "true").lower() == "true"


def approve_authors() -> tuple[str, ...]:
    """Workspace#1229: authorized GitHub logins whose ``/approve`` comments
    resume an awaiting-input issue under ``wfm:autonomy:pr-review-required``
    or ``plan-review-required``.

    Default comes from ``ProjectConfig.approve_authors`` (otto.yaml).
    Override via ``OTTO_APPROVE_AUTHORS`` (comma-separated).

    Empty / whitespace-only env value falls back to the config default — a
    misconfigured empty value must not silently disable the gate.
    """
    raw = os.environ.get("OTTO_APPROVE_AUTHORS", "").strip()
    if raw:
        return tuple(x.strip() for x in raw.split(",") if x.strip())
    return _PROJECT.approve_authors


def daemon_ghost_rebuild_threshold() -> int:
    """Workspace#324: number of consecutive ticks a slot must remain ghost
    before the daemon emits a ``needs_rebuild`` alert in its journal entry.

    Default 5 ≈ 5 minutes at the default 60s tick. Lower if false-positive
    tolerance is acceptable; higher if VM/network blips routinely cause
    transient ghost flickers (which would have been reset by detect_ghost
    on the next live-uuids snapshot anyway).

    Reference incident (2026-04-28): VM rebooted, tmux session destroyed,
    state.json kept stale pane registrations. Daemon ran 1962 ticks
    logging ``ghost_panes: ["A","B","C"]`` without any escalation marker
    visible to the manager — system rotted silently for 3.5 hours.
    """
    return int(os.environ.get("OTTO_DAEMON_GHOST_REBUILD_THRESHOLD", "5"))


def daemon_triage_enabled() -> bool:
    return os.environ.get("OTTO_DAEMON_TRIAGE_ENABLED", "true").lower() == "true"


def daemon_dispatch_rate_limit_threshold() -> float:
    """Workspace#849: weekly Claude.ai usage % at/above which the daemon
    refuses to claim a fresh worker slot.

    Default 85. Leaves ~15% headroom for in-flight workers to land their
    tasks gracefully — dispatching a fresh worker at >=85% would compete
    with running workers for residual budget and risk forcing them into
    a 429 boundary mid-task. Tunable downward for cautious operation
    (e.g. 50 during hand-on bring-up of a new model), upward to disable
    (set to 999 — no real utilization will reach that).

    Read each tick by ``daemon/tick.py`` and threaded through to
    ``dispatch_to_idle.decide(rate_limit_threshold=...)``. The CLI
    override path (``otto dispatch --pane X``) reads the same value so
    the warning threshold matches the gate threshold byte-identically.

    Fail-soft on missing claude.ai data (cold-boot, expired session,
    network outage with no cached snapshot) — the gate is disabled, not
    triggered, when usage data is None. See ``dispatch_to_idle`` docstring
    for the full table of state × snapshot → behaviour combinations.
    """
    return float(os.environ.get("OTTO_DISPATCH_RATE_LIMIT_THRESHOLD", "85"))


def daemon_pane_wedge_minutes() -> int:
    """Workspace#797: minutes a worker pane's content must be byte-identical
    before ``detect_pane_content_wedge`` pushes a wedge alert.

    Default 60. Conservative — a real worker emits *some* terminal output
    (spinner ticks, tool output, status banners) every few seconds even
    during quiet thinking phases. A pane that's stagnated for an hour is
    genuinely abnormal. Tunable downward for noisier environments where
    operators want earlier signals; tunable upward if false positives
    appear in practice (e.g. legitimately slow tools).

    Reference incident: 2026-05-02 / 2026-05-03 — Claude Code's auto-mode
    opt-in dialog wedged worker panes for hours after the binary's
    in-process auto-update restarted the TUI; ``detect_content_block``
    didn't classify the dialog as a known overlay so the wedge silently
    absorbed worker capacity until manually unwedged.
    """
    return int(os.environ.get("OTTO_DAEMON_PANE_WEDGE_MINUTES", "60"))


def daemon_silent_starvation_threshold() -> int:
    """Workspace#704: number of consecutive ticks the silent-starvation
    predicate must hold before a Pushbullet fires.

    Default 5 ≈ 5 minutes at the default 60s tick. The predicate is
    naturally transient on the brief window where an issue has just
    been transitioned to backlog and the daemon hasn't re-fetched yet
    — the threshold debounces that without leaving a real outage
    silent for long.

    Reference incident workspace#703: 4 worker-escalations sat at
    ``queue_depth: 0`` for ~16h. With the 5-tick threshold this rule
    would have surfaced after ~5 min.
    """
    return int(os.environ.get("OTTO_DAEMON_SILENT_STARVATION_THRESHOLD", "5"))


def rate_limit_reset_minutes() -> int:
    """Workspace#615: auto-resume cooldown for rate-limited slots.

    Default 60 min — Claude subscription rate limits reset on a 5-hour
    rolling window, but a 60 min cooldown is a safe lower bound that keeps
    the slot available within the same working session. The auto-resume
    rule re-checks the pane for the rate-limit signal at the boundary; if
    the signal is still present the slot stays paused regardless of the
    elapsed time.

    Floored at 1 to prevent ``OTTO_RATE_LIMIT_RESET_MINUTES=0`` causing
    an infinite re-resume loop. Falls back to 60 on a malformed value.
    """
    raw = os.environ.get("OTTO_RATE_LIMIT_RESET_MINUTES")
    if raw is None:
        return 60
    try:
        return max(1, int(raw))
    except ValueError:
        return 60


# Workspace#615 — rate-limit-pause label (stable, repo-wide). Applied to
# the tracking issue for the duration of a Claude rate-limit pause; the
# dispatch rule treats issues carrying this label as gated until the
# auto-resume rule clears it.
RATE_LIMIT_PAUSE_LABEL = f"{LABEL_PREFIX}rate-limit-pause"


def worker_idle_recycle_seconds() -> int:
    """Workspace#518: per-slot idle threshold for the recycle rule.

    When a worker slot has been idle (no ``active_workers`` entry) for
    longer than this, the daemon kills the slot's ``claude`` process
    (and its MCP children) and respawns a fresh ``claude`` in the same
    pane. Default 600s (10 min) matches the issue spec.

    Read at tick time so operators can re-tune via env var without a
    daemon restart. Set very low (e.g. 60) for manual verification of
    the recycle path.
    """
    return int(os.environ.get("OTTO_WORKER_IDLE_RECYCLE_SECONDS", "600"))


def review_required_timeout_seconds() -> int:
    """Workspace#1381: silence window after which the daemon auto-releases a
    paused ``pr-review-required`` / ``plan-review-required`` worker slot.

    This is the daemon-side enforcement of the workspace#1120 auto-release.
    It reads the SAME env var the worker kickoff recipe historically read
    (``OTTO_REVIEW_REQUIRED_TIMEOUT_S``) so the two timers stay in lockstep:
    default 3600s (1h). Set very low (e.g. 60) for manual verification.

    Read at tick time so operators can re-tune via env var without a daemon
    restart.
    """
    return int(os.environ.get("OTTO_REVIEW_REQUIRED_TIMEOUT_S", "3600"))


def review_required_max_wait_seconds() -> int:
    """Workspace#1381: hard ceiling on how long a paused review worker can hold
    its slot, regardless of comment "engagement".

    The engagement reset (a fresh human comment restarts the 1h timer) is
    author-ambiguous: Alice, the daemon, and the worker all act under the
    same ``alice`` PAT (workspace#1351), so a paused worker that posts its
    own ``gh`` comment would otherwise reset the clock forever and never be
    released. This cap fires the auto-release once ``now - pause_started_at``
    (PR open time) crosses it, no matter what comments exist. Default 4h.
    """
    return int(os.environ.get("OTTO_REVIEW_REQUIRED_MAX_WAIT_S", str(4 * 3600)))


def recover_stale_in_progress_min_seconds() -> int:
    """Workspace#1473: minimum continuous staleness before the daemon
    auto-recovers an orphaned ``wfm:state:in-progress`` issue.

    An "orphaned" in-progress issue carries the label but has no live slot
    in ``state.json`` holding it AND no open PR referencing it — e.g. after
    ``otto release --force``, a worker process death without ``otto complete``,
    a VM reboot orphaning panes, or (the workspace#1471 trigger) a worker
    auto-release that left the label dangling. Such an issue is invisible to
    ``dispatch_to_idle`` (which only consumes ``backlog`` / ``needs-triage``),
    so it sits forever; ``detect_stale_in_progress`` only pushes once then
    dedups silent.

    The ``recover_stale_in_progress`` rule resets it to ``backlog`` so the
    normal dispatch path re-picks-it-up — but only after it has been
    continuously stale for at least this many seconds. The debounce guards
    against a single-tick blip (state.json snapshot lag / SSH disconnect)
    making a live worker momentarily look idle and triggering a spurious
    reset → double-dispatch. Default 600s (10 min): long enough to clear any
    transient, short enough that a real orphan re-dispatches within a
    tick-cycle a human would otherwise notice.

    Read at tick time so operators can re-tune via env var without a daemon
    restart. Set very low (e.g. 1) for manual verification.
    """
    return int(os.environ.get("OTTO_RECOVER_STALE_IN_PROGRESS_MIN_S", "600"))


def terminal_state_idle_release_seconds() -> int:
    """Workspace#1222: idle threshold for releasing a slot whose bound
    issue is OPEN but in a terminal state for the worker
    (``wfm:state:awaiting-input`` / ``triage-blocked`` / ``done``).

    The ``release_idle_in_terminal_state`` rule fires when the slot has
    been idle (JSONL mtime untouched) for at least this many seconds
    AND the bound issue carries one of the terminal-state labels.
    Default 300s (5 min) matches the issue's stated threshold; raise
    via env if 5 min proves too aggressive (e.g. 1200 = 20 min).

    Read at tick time so operators can re-tune via env var without a
    daemon restart. Set very low (e.g. 30) for manual verification.
    """
    return int(os.environ.get("OTTO_TERMINAL_STATE_IDLE_RELEASE_SECONDS", "300"))
