"""otto setup — bootstrap iTerm2 layout, label provisioning, state.json."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time

from otto import claude_consent, gh, log, state
from otto.backends.base import PaneBackend
from otto.config import (
    ASSIGNEES,
    LABEL_PREFIX,
    PRIORITIES,
    REPOS,
    SOURCES,
    STATES,
    WORKER_SLOTS,
    WORKSPACE_REPO,
    assignee_label,
    priority_label,
    repo_label,
    source_label,
    state_label,
)


class SetupError(RuntimeError):
    pass


LABEL_COLORS = {
    "state:needs-triage": ("d4c5f9", "Issue filed, awaiting structured fields"),
    "state:triaging": ("d4c5f9", "Worker is triaging this issue (#149)"),
    "state:triage-blocked": ("d93f0b", "Triage worker asked a human operator a question on the issue (#149)"),
    "state:backlog": ("0e8a16", "Ready for dispatch"),
    "state:in-progress": ("fbca04", "Worker currently on it"),
    "state:awaiting-input": ("d93f0b", "In-flight implementation needs human decision"),
    "state:gated": ("8d6ed1", "Blocked on another issue closing — body has gating: #N marker (#317)"),
    "state:icebox": ("c5def5", "Filed for tracking; deliberately not dispatched until manual thaw"),
    "state:done": ("ededed", "Shipped"),
    # Plan D PR-7 (workspace#722) — saturation-handoff park state. Applied
    # by the daemon when every registered peer has been tried for a
    # ``wfm:assignee:any`` issue AND local has no idle slots. Removes the
    # issue from dispatch rotation until manual state restore (or a future
    # auto-resume rule that returns to backlog when capacity opens up).
    "state:stuck-on-saturation": ("d93f0b", "All peers tried, default VM saturated; manual intervention needed (#722)"),
    "state:closed-as-dup": ("ededed", "Closed by triage as duplicate (#149)"),
    "state:closed-out-of-scope": ("ededed", "Closed by triage as out-of-scope (#149)"),
    # NOTE: ``assignee:*`` and ``repo:*`` labels are provisioned separately in
    # ``_provision_labels`` from the configured ASSIGNEES / REPOS rosters
    # (otto.yaml) rather than being restated here.
    "priority:p0": ("b60205", "Drop everything"),
    "priority:p1": ("d93f0b", "This week"),
    "priority:p2": ("fbca04", "Default sprint"),
    "priority:p3": ("c5def5", "Someday"),
    "source:user": ("ededed", ""),
    "source:worker-escalation": ("d4c5f9", ""),
    "source:auditor": ("d4c5f9", ""),
    "source:meeting": ("d4c5f9", ""),
    # workspace#1075 — an external error-monitor service files an issue here
    # when it detects a new prod-error pattern, replacing an older
    # auto-fix lane.
    "source:error-monitor": ("d4c5f9", "Filed by the backend error monitor on a new prod-error pattern (#1075)"),
    # Per-task autonomy gating (workspace#207). Default 'full' = unchanged
    # end-to-end behaviour; the other two pause the worker at a checkpoint
    # for human review.
    "autonomy:full": ("0e8a16", "Default — worker runs end-to-end without pause (#207)"),
    "autonomy:pr-review-required": ("fbca04", "Worker pauses after PR open; a human reviewer approves before merge + deploy (#207)"),
    "autonomy:plan-review-required": ("d93f0b", "Worker pauses after plan PR; a human reviewer approves before implementation (#207)"),
    # workspace#331 — wfm-self-modifying tasks (daemon code, otto-vm Pulumi,
    # /etc/wfm/, wfm-* secret rotation, etc.). workspace#359 removed the
    # daemon's host-class dispatch gate, so this label is now informational
    # metadata only — VM and laptop workers both pick up labelled issues.
    # Distinct red retained so the "this touches the otto runtime" signal
    # remains visually obvious in the issue list.
    "scope:wfm-self": ("e11d48", "Modifies otto runtime — informational only after #359"),
    # workspace#370 — claim namespace. An issue carrying any wfm:claimed-by:*
    # label is hidden from dispatch_to_idle.decide() regardless of state, so
    # an external actor (laptop orchestrator, Alice's phone, a CI bot) can
    # file an issue it intends to ship itself without racing the VM manager.
    # Add new claimer values here (and to config.CLAIMERS) as the namespace
    # grows; rerun `otto setup --rebuild` to provision them in GH.
    "claimed-by:laptop-orchestrator": ("c5def5", "Hidden from auto-dispatch — laptop actor will ship this (#370)"),
    # workspace#615 — rate-limit-pause. Applied by the daemon when a worker
    # hits a Claude rate-limit boundary (subscription banner or upstream 429).
    # Hides the issue from dispatch until auto-resume removes it after the
    # OTTO_RATE_LIMIT_RESET_MINUTES window AND the signal has cleared.
    "rate-limit-pause": ("c5def5", "Worker paused at Claude rate-limit boundary; auto-resume after window (#615)"),
    # Plan D PR-7 (workspace#722) — any-rebalance tried-* namespace. The
    # daemon stamps one of these every time it hands off an
    # ``wfm:assignee:any`` issue to a peer's queue, so we don't loop. New
    # engineers register in ``wfm_team/control.registered_engineers``;
    # add their ``tried-<name>`` entry here so ``otto setup --rebuild``
    # provisions it. The daemon won't fail on a missing label (gh's
    # ``--add-label`` no-ops if the label exists; if the label is missing,
    # gh reports an error which the apply layer catches).
    "any-rebalance:tried-alice": ("c5def5", "Alice's VM has been tried for this any-issue (#722)"),
    "any-rebalance:tried-bob": ("c5def5", "Bob's VM has been tried for this any-issue (#722)"),
}


def _provision_labels() -> int:
    n = 0
    for short, (color, desc) in LABEL_COLORS.items():
        gh.label_create(
            repo=WORKSPACE_REPO, name=f"{LABEL_PREFIX}{short}", color=color, description=desc
        )
        n += 1
    # Roster labels are sourced from the configured ASSIGNEES / REPOS
    # (otto.yaml) so the provisioned namespace tracks the project config
    # rather than a restated literal list.
    for assignee in ASSIGNEES:
        gh.label_create(
            repo=WORKSPACE_REPO,
            name=assignee_label(assignee),
            color="0052cc",
            description=f"{assignee} queue",
        )
        n += 1
    for repo in REPOS:
        gh.label_create(
            repo=WORKSPACE_REPO,
            name=repo_label(repo),
            color="c2e0c6",
            description="",
        )
        n += 1
    return n


def _verify_prereqs() -> None:
    if not shutil.which("gh"):
        raise SetupError("gh CLI not on PATH")
    proc = subprocess.run(["gh", "auth", "status"], capture_output=True, text=True)
    if proc.returncode == 0:
        return

    # `gh auth status` failed. The most common cause on the otto VM is a
    # *transiently invalid* ``$GH_TOKEN`` (rendered from the
    # ``wfm-alice-github-pat`` secret by refresh-env.sh) — and when
    # ``GH_TOKEN`` / ``GITHUB_TOKEN`` is present, gh checks the env token
    # FIRST and ignores the (still-valid) ``hosts.yml`` credential. A stale
    # env token would then abort `otto bootstrap` entirely, leaving NO session
    # (workspace#1358). Before hard-failing, retry with the env tokens stripped
    # so a valid ``hosts.yml`` login can carry bootstrap through.
    env_token_names = [n for n in ("GH_TOKEN", "GITHUB_TOKEN") if os.environ.get(n)]
    if env_token_names:
        clean_env = {k: v for k, v in os.environ.items() if k not in env_token_names}
        retry = subprocess.run(
            ["gh", "auth", "status"],
            capture_output=True,
            text=True,
            env=clean_env,
        )
        if retry.returncode == 0:
            print(
                f"WARN: `gh auth status` failed with {'/'.join(env_token_names)} set "
                f"({proc.stderr.strip()}), but succeeds via hosts.yml auth when the "
                "env token is ignored. Proceeding — the env token is likely stale; "
                "run `sudo /etc/wfm/refresh-env.sh` to refresh it. (workspace#1358)",
                file=sys.stderr,
            )
            return

    raise SetupError(f"`gh auth status` failed: {proc.stderr.strip()}")


def _spawn_claude_in_panes(backend: PaneBackend, panes: dict, skip: bool) -> None:
    if skip:
        return

    # workspace#797 — pre-ack the auto-mode opt-in dialog before spawning
    # claude in any pane. Without this the first claude --permission-mode
    # auto invocation (or any post-auto-update TUI restart) wedges on the
    # "Enable auto mode?" dialog. Idempotent: if the user already accepted
    # auto mode interactively the key is already set and this is a no-op.
    try:
        wrote = claude_consent.ensure_skip_auto_permission_prompt()
        if wrote:
            print(
                "Pre-acked auto-mode dialog: wrote skipAutoPermissionPrompt: true to "
                f"{claude_consent.settings_path()}",
                file=sys.stderr,
            )
    except claude_consent.ClaudeConsentError as exc:
        # Fail loudly — without the pre-ack workers will wedge silently
        # in production. Better to surface the broken settings.json here
        # so the operator hand-fixes than to let setup proceed and have
        # workers silently absorbed by the dialog later.
        raise SetupError(f"could not pre-ack claude auto-mode dialog: {exc}") from exc

    workspace_root = os.environ.get("OTTO_WORKSPACE_ROOT", os.getcwd())
    cmd = f'cd "{workspace_root}" && claude --permission-mode auto'
    for slot in ("A", "B", "C"):
        info = panes[slot]
        backend.send_text(info.session_id, cmd)
        backend.focus_pane(info.session_id)
        time.sleep(0.3)
        backend.submit_return(info.session_id)
        time.sleep(0.5)


def setup(*, backend: PaneBackend, skip_claude_spawn: bool = False, by_pane: str = "manager") -> None:
    _verify_prereqs()

    n_labels = _provision_labels()
    print(f"Provisioned/verified {n_labels} {LABEL_PREFIX}* labels in {WORKSPACE_REPO}", file=sys.stderr)

    s = state.load()
    panes_known = (
        s.get("manager_pane") is not None
        and all(s.get("panes", {}).get(slot) is not None for slot in WORKER_SLOTS)
    )
    if panes_known:
        live = backend.list_panes()
        registered_uuids = {s["manager_pane"]["iterm_session_uuid"]} | {
            s["panes"][slot]["iterm_session_uuid"] for slot in WORKER_SLOTS
        }
        if registered_uuids.issubset(set(live.keys())):
            print(
                "Setup: state.json already populated with live panes; nothing to do. "
                "Use `otto pane list` to inspect or `otto setup --rebuild` to recreate.",
                file=sys.stderr,
            )
            return

    current = backend.current_session_id()
    if not current:
        raise SetupError("must be run from inside an iTerm2 pane (no $ITERM_SESSION_ID)")

    panes = backend.setup_layout(n_workers=3)

    def populate(s):
        # Reset to a fresh empty state — setup is destructive by design.
        fresh = state.empty_state()
        s.clear()
        s.update(fresh)
        state.register_pane(
            s, "manager",
            iterm_session_uuid=panes["manager"].session_id, name=panes["manager"].name,
        )
        for slot in WORKER_SLOTS:
            state.register_pane(
                s, slot,
                iterm_session_uuid=panes[slot].session_id, name=panes[slot].name,
            )

    state.locked_update(populate)

    _spawn_claude_in_panes(backend, panes, skip=skip_claude_spawn)

    log.append(
        cmd="setup",
        args={"n_workers": 3},
        result="ok",
        by_pane=by_pane,
    )
    print("Setup complete. 4 panes registered (manager + A/B/C).", file=sys.stderr)
    print("Next: `otto queue` to see the backlog, `otto task add \"...\"` to add an item.", file=sys.stderr)
