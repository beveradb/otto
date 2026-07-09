"""otto dispatch — fill kickoff template, send to a worker pane, update state + labels.

Concurrent-safe `claude_session_uuid` capture (issue #37): all Claude Code
sessions for the same project share one transcript directory, so picking the
"newest mtime" .jsonl after `submit_return` races against any other pane that
happens to write in the capture window. Instead, dispatch generates a UUID4
token, embeds it as an HTML comment at the end of the kickoff prompt, and
the capture function looks for that exact token in candidate JSONL tails.
"""
from __future__ import annotations

import logging
import sys
import time
import uuid as _uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import IO

from otto import autonomy as autonomy_mod
from otto import config as config_mod
from otto import render as render_mod
from otto import gh, issue, log, state, usage_client
from otto.backends.base import PaneBackend
from otto.config import (
    CLAUDE_PROJECT_DIR,
    KICKOFF_TEMPLATE,
    PROJECT_VARS,
    RUNTIME_DIR,
    TRIAGE_KICKOFF_TEMPLATE,
    WORKSPACE_REPO,
    state_label,
)


# ---------------------------------------------------------------------------
# Workspace#849 — operator-override rate-limit bypass warning
# ---------------------------------------------------------------------------

# Indirected through module-level callables so tests can monkeypatch without
# building a real ``UsageFetcher`` / setting env vars.
def _current_seven_day_usage() -> tuple[float | None, datetime | None]:
    return usage_client.get_seven_day_usage()


def _dispatch_rate_limit_threshold() -> float:
    # Overage override: keep the CLI bypass warning byte-identical to the
    # daemon gate. When the operator has the allow-usage-overage toggle on,
    # the daemon disables the gate (threshold → inf), so the CLI must not
    # warn about a suppression that won't happen.
    if state.get_allow_usage_overage():
        return float("inf")
    return config_mod.daemon_dispatch_rate_limit_threshold()


def _format_rate_limit_countdown(target: datetime | None) -> str:
    """Render time-until-reset as ``"1d 6h"`` etc. None / past → graceful fallback.

    Mirrors ``otto.commands.summary._format_rate_limit_countdown`` so the CLI
    bypass message and the dashboard PAUSED reason render the same string for
    the same input. Duplicated rather than imported because importing summary
    would pull a heavier stack into every dispatch command invocation.
    """
    if target is None:
        return "reset time unknown"
    if target.tzinfo is None:
        target = target.replace(tzinfo=timezone.utc)
    delta = (target - datetime.now(timezone.utc)).total_seconds()
    if delta <= 0:
        return "now"
    if delta < 60:
        return "<1m"
    minutes_total = int(delta // 60)
    days, rem = divmod(minutes_total, 60 * 24)
    hours, minutes = divmod(rem, 60)
    if days >= 1:
        return f"{days}d {hours}h"
    if hours >= 1:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


def _maybe_print_rate_limit_bypass_warning(*, stream: IO[str] | None = None) -> None:
    """Workspace#849: print a loud stderr warning if the operator is bypassing
    the daemon's admission gate.

    Fires when the daemon WOULD have suppressed dispatch (utilization at/above
    threshold) but the operator typed the CLI override. Does not block — the
    operator already typed the command; we trust them. Silent in the normal
    case (under threshold OR data missing).

    ``stream`` defaults to ``sys.stderr`` for production; tests pass an
    ``io.StringIO`` to capture the output.
    """
    out = stream if stream is not None else sys.stderr
    util, resets_at = _current_seven_day_usage()
    if util is None:
        return
    threshold = _dispatch_rate_limit_threshold()
    if util < threshold:
        return
    countdown = _format_rate_limit_countdown(resets_at)
    print(
        f"⚠️  RATE-LIMIT BYPASS: Claude.ai 7-day usage at {util:.0f}% "
        f"(threshold {threshold:.0f}%); resets in {countdown}. "
        f"Dispatching anyway because you asked. "
        f"This will compete with in-flight workers for residual budget.",
        file=out,
    )


# Issue #149: dispatch kinds. Implementation workers run from `backlog` →
# `in-progress`; triage workers run from `needs-triage` → `triaging`. The
# kickoff template, valid starting state, and post-dispatch label flip all
# differ along this axis; everything else (slot claim, /clear, kickoff send,
# JSONL capture, log) is shared.
DISPATCH_KIND_IMPL: str = "impl"
DISPATCH_KIND_TRIAGE: str = "triage"
_DISPATCH_KINDS: tuple[str, ...] = (DISPATCH_KIND_IMPL, DISPATCH_KIND_TRIAGE)

_KIND_FROM_STATE = {
    DISPATCH_KIND_IMPL: "backlog",
    DISPATCH_KIND_TRIAGE: "needs-triage",
}
_KIND_TO_STATE = {
    DISPATCH_KIND_IMPL: "in-progress",
    DISPATCH_KIND_TRIAGE: "triaging",
}


def _template_path_for_kind(kind: str) -> "Path":
    """Resolve the kickoff template path lazily so test monkeypatches of
    ``KICKOFF_TEMPLATE`` / ``TRIAGE_KICKOFF_TEMPLATE`` on this module are
    honoured. (Caching them in a module-level dict at import time would
    freeze the original config-resolved Paths and bypass the monkeypatch.)
    """
    if kind == DISPATCH_KIND_IMPL:
        return KICKOFF_TEMPLATE
    if kind == DISPATCH_KIND_TRIAGE:
        return TRIAGE_KICKOFF_TEMPLATE
    raise DispatchError(
        f"unknown dispatch kind {kind!r}; expected one of {_DISPATCH_KINDS}"
    )

logger = logging.getLogger(__name__)


class DispatchError(RuntimeError):
    pass


# Bytes from each candidate JSONL's tail to scan for the dispatch fingerprint.
# The kickoff token always lands at the file's tail (most recent user message);
# 256 KB comfortably exceeds a kickoff (~6 KB) plus interleaved response chunks.
_TAIL_SCAN_BYTES = 256 * 1024

# Issue #69 — `/clear` readiness probe. Claude Code emits a `SessionStart:clear`
# hook attachment in the FIRST few KB of a fresh post-`/clear` JSONL. Polling for
# that byte string in any new file (not in the pre-`/clear` snapshot) is the
# unambiguous signal that the slash command has finished processing.
#
# Issue #91 — strict-blocking. The Stop hook drives cooling → idle on the worker
# side, so by the time dispatch's /clear runs the slot is truly idle. A short
# 8 s timeout is plenty for `/clear` to land on a quiet pane; if it doesn't,
# something deeper is broken and we abort the dispatch loudly rather than soft-
# fail-and-warn.
_CLEAR_MARKER = b'"hookName":"SessionStart:clear"'
_CLEAR_HEAD_BYTES = 8 * 1024
_CLEAR_TIMEOUT_SECONDS = 8.0
_CLEAR_POLL_INTERVAL = 0.3

# Issue #91 — quiet-buffer guard. If the worker pane's JSONL was modified within
# this many seconds, refuse to dispatch — gives a quiet window after the Stop
# hook fires before a new task arrives, preventing a mid-cleanup race.
_QUIET_BUFFER_SECONDS = 5.0


def make_dispatch_token() -> str:
    """Per-dispatch fingerprint — 32 hex chars from UUID4. See module docstring."""
    return _uuid.uuid4().hex


def fingerprint_marker(token: str) -> str:
    """The literal string we embed in the kickoff and look for in JSONL files."""
    return f"<!-- wfm-dispatch-token: {token} -->"


def _file_tail_contains(path: Path, needle: str) -> bool:
    """Return True iff ``needle`` appears in the last _TAIL_SCAN_BYTES of ``path``.

    Tail-read because (a) the kickoff always lands at the file's tail and
    (b) reading whole files would be unbounded I/O on long-lived sessions
    whose JSONL is many MB.
    """
    try:
        with path.open("rb") as f:
            try:
                f.seek(-_TAIL_SCAN_BYTES, 2)
            except OSError:
                # File smaller than the tail window — read from the start.
                f.seek(0)
            tail = f.read()
    except OSError:
        return False
    return needle in tail.decode("utf-8", errors="replace")


def _capture_claude_session_uuid(
    *, fingerprint: str, after: float, timeout: float = 12.0
) -> str | None:
    """Find the .jsonl whose tail contains the dispatch fingerprint.

    Concurrent-safe replacement for the prior mtime-newest heuristic (issue
    #37). Polls every 0.5 s until either a JSONL containing ``fingerprint``
    appears or the timeout expires.

    Returns:
        The file stem (= Claude session UUID) of the matching JSONL, or
        ``None`` on timeout. Callers MUST treat ``None`` as a hard failure;
        falling back to mtime-newest is the bug we are fixing.
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        if CLAUDE_PROJECT_DIR.exists():
            for path in CLAUDE_PROJECT_DIR.glob("*.jsonl"):
                try:
                    if path.stat().st_mtime < after - 0.5:
                        continue
                except OSError:
                    continue
                if _file_tail_contains(path, fingerprint):
                    return path.stem
        time.sleep(0.5)
    return None


def _snapshot_jsonl_names() -> set[str]:
    """Return the set of `*.jsonl` file names currently in CLAUDE_PROJECT_DIR."""
    if not CLAUDE_PROJECT_DIR.exists():
        return set()
    return {p.name for p in CLAUDE_PROJECT_DIR.glob("*.jsonl")}


def _wait_for_clear_marker(
    *,
    snapshot: set[str],
    after: float,
    prev_session_uuid: str | None,
    timeout: float = _CLEAR_TIMEOUT_SECONDS,
    poll_interval: float = _CLEAR_POLL_INTERVAL,
) -> bool:
    """Poll for a fresh post-`/clear` JSONL.

    A confirming file must satisfy ALL of:
      - file name not in ``snapshot`` (so it's brand-new since pre-/clear),
      - stem ≠ ``prev_session_uuid`` (defensive — the previous session's frozen
        JSONL is already excluded by the snapshot, but if the caller didn't
        snapshot in time we still skip it),
      - mtime ≥ ``after - 0.5`` (drops stragglers from before the send),
      - first ``_CLEAR_HEAD_BYTES`` contain ``_CLEAR_MARKER``.
    Returns True on first match, False on timeout.
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        if CLAUDE_PROJECT_DIR.exists():
            for path in CLAUDE_PROJECT_DIR.glob("*.jsonl"):
                if path.name in snapshot:
                    continue
                if prev_session_uuid is not None and path.stem == prev_session_uuid:
                    continue
                try:
                    if path.stat().st_mtime < after - 0.5:
                        continue
                except OSError:
                    continue
                try:
                    with path.open("rb") as f:
                        head = f.read(_CLEAR_HEAD_BYTES)
                except OSError:
                    continue
                if _CLEAR_MARKER in head:
                    return True
        time.sleep(poll_interval)
    return False


def _clear_pane_and_wait(
    *,
    backend: PaneBackend,
    session_id: str,
    prev_session_uuid: str | None = None,
    timeout: float = _CLEAR_TIMEOUT_SECONDS,
    poll_interval: float = _CLEAR_POLL_INTERVAL,
) -> bool:
    """Send `/clear` to a worker pane and wait for the slash command to land.

    Issue #69. The `/clear` flushes the worker's accumulated Claude context
    BEFORE the next kickoff is sent — without this, every dispatch after #30
    (auto-release on complete) inherits the previous task's transcript.

    Returns True if a fresh post-`/clear` JSONL was detected within ``timeout``
    seconds, False otherwise. Callers should log a warning on False and proceed:
    the kickoff token's existing capture machinery (#37) still resolves to the
    correct JSONL even when this readiness probe misses, so a false negative
    here only loses diagnostics, not safety. A false positive (picking up
    another pane's concurrent `/clear`) is bounded by the same FIFO guarantee
    that protects all serialised dispatches: terminal input we send is queued
    and processed in order, so the kickoff cannot land before our `/clear` has
    been read by Claude Code.
    """
    before = time.time()
    snapshot = _snapshot_jsonl_names()

    backend.focus_pane(session_id)
    backend.send_text(session_id, "/clear")
    backend.submit_return(session_id)

    return _wait_for_clear_marker(
        snapshot=snapshot,
        after=before,
        prev_session_uuid=prev_session_uuid,
        timeout=timeout,
        poll_interval=poll_interval,
    )


def _quiet_buffer_check(slot: str, current_state: dict) -> None:
    """Issue #91: refuse dispatch if the worker pane's JSONL was written to
    within ``_QUIET_BUFFER_SECONDS``.

    Stop hook resolves cooling → idle, but a worker can start a new turn
    immediately after stopping. The quiet buffer protects against dispatching
    a kickoff into a slot that's about to wake up on its own. False refusals
    are recoverable (next daemon tick retries); a successful mis-dispatch
    corrupts the worker mid-turn.
    """
    pane = current_state.get("panes", {}).get(slot, {})
    last_uuid = pane.get("last_claude_session_uuid")
    # Resolve the most recent JSONL stem for this slot. last_claude_session_uuid
    # is the freshest signal we have post-cooling.
    if not last_uuid:
        return  # No prior session to check; brand-new slot is fine.
    jsonl = CLAUDE_PROJECT_DIR / f"{last_uuid}.jsonl"
    try:
        mtime = jsonl.stat().st_mtime
    except OSError:
        return  # No file → nothing to wait on.
    age_s = time.time() - mtime
    if age_s < _QUIET_BUFFER_SECONDS:
        raise DispatchError(
            f"slot {slot!r} active very recently ({age_s:.1f}s ago) — "
            f"quiet-buffer guard refusing dispatch (#91). Wait for the next "
            f"daemon tick or run `otto send {slot} \"\"` to confirm the worker "
            f"is truly idle."
        )


def _atomically_claim_slot(
    *,
    requested_slot: str | None,
    num: int,
    title: str,
    prompt_path: str,
    session_kind: str = DISPATCH_KIND_IMPL,
) -> tuple[str, str, str | None]:
    """Atomically pick (or validate) an idle slot and claim it under flock.

    Returns (chosen_slot, iterm_session_uuid, prev_claude_session_uuid).
    The third value is the slot's last known Claude session UUID — preserved
    by ``state.clear_active_worker`` on the previous release — used by the
    ``/clear`` readiness probe (#69) to ignore the now-frozen old JSONL.
    Raises DispatchError if no slot is available, requested slot is busy, or
    requested slot is in the 'cooling' state (#91 — must wait for the Stop
    hook to advance to idle first).

    ``session_kind`` (issue #149) is recorded on ``active_workers[slot]`` so
    ``otto complete --triage-outcome`` and the verify-completion judge can
    distinguish implementation vs triage dispatches.
    """
    chosen: dict[str, str | None] = {}

    def mutator(s):
        if requested_slot is None:
            idle = state.idle_panes(s)
            if not idle:
                raise DispatchError("no idle worker panes (A/B/C all have active workers)")
            picked = idle[0]
        else:
            if requested_slot not in ("A", "B", "C"):
                raise DispatchError(f"slot must be A/B/C, got {requested_slot!r}")
            if state.is_cooling(s, requested_slot):
                prior_issue = s["active_workers"][requested_slot].get("issue_num")
                raise DispatchError(
                    f"slot {requested_slot!r} is cooling on prior #{prior_issue} — "
                    f"the worker's Stop hook hasn't fired yet (post-completion "
                    f"cleanup still in flight). Wait, or run "
                    f"`otto advance-cooling {requested_slot} --force` if you're "
                    f"sure the worker is idle (#91)."
                )
            if s["active_workers"].get(requested_slot) is not None:
                raise DispatchError(
                    f"slot {requested_slot!r} already has active worker on "
                    f"#{s['active_workers'][requested_slot]['issue_num']}"
                )
            picked = requested_slot
        if picked not in s["panes"]:
            raise DispatchError(f"slot {picked!r} is not registered (run otto pane register {picked})")
        # workspace#208 — issue-level claim guard. Closes the TOCTOU between
        # GH state-label read and slot claim that two concurrent dispatchers
        # (e.g. attended /loop + unattended wfm-agent in agent-mode=both)
        # could otherwise drive into a double-dispatch: A reads state=backlog,
        # B reads state=backlog, A flips label, B flips label idempotently, both
        # send kickoffs to different slots. The flock around this mutator
        # serializes the two attempts; the find_slot_by_issue_num check then
        # makes the second one a no-op with a clear error.
        existing = state.find_slot_by_issue_num(s, num)
        if existing is not None:
            raise DispatchError(
                f"#{num} is already active on slot {existing!r} — refusing to "
                f"double-dispatch (slot {picked!r} would have been the second "
                f"claim). This is the agent-mode=both race guard (#208)."
            )
        chosen["prev_session_uuid"] = s["panes"][picked].get("last_claude_session_uuid")
        state.set_active_worker(
            s,
            picked,
            issue_num=num,
            issue_title=title,
            claude_session_uuid=None,
            kickoff_prompt_path=prompt_path,
            session_kind=session_kind,
        )
        chosen["slot"] = picked
        chosen["session_id"] = s["panes"][picked]["iterm_session_uuid"]

    state.locked_update(mutator)
    return chosen["slot"], chosen["session_id"], chosen.get("prev_session_uuid")


def _revert_claim(slot: str) -> None:
    """Issue #91: undo a claim if /clear strict-probe fails. Sets
    ``active_workers[slot] = None``. The cooling-refusal in
    ``_atomically_claim_slot`` guarantees claims only happen on
    truly-idle slots, so reverting to None is correct.
    """
    def mutator(s):
        s["active_workers"][slot] = None
    state.locked_update(mutator)


def _render_kickoff(
    template: str,
    *,
    substitutions: dict[str, str],
    autonomy_blocks: dict[str, str],
    project_vars: dict[str, str] | None = None,
) -> str:
    """Fill a worker-kickoff template via the shared render pipeline.

    Delegates to ``render.render_prompt`` (Phase 4). The autonomy review blocks
    are injected FIRST, then hint comments are stripped, then the scalar
    substitutions run — so any ``{{issue_num}}`` / ``{{slot}}`` placeholders
    *inside* an injected block are resolved too (workspace#1417) — then the
    project ``vars`` fill (``{{APP_URL}}`` etc.), and finally the fail-loud
    guard rejects any surviving ``{{…}}``.

    For ``full`` autonomy (empty review blocks) and no project vars the result
    is byte-identical to a plain scalar fill (the #207 back-compat guarantee).
    """
    return render_mod.render_prompt(
        template,
        runtime_subs=substitutions,
        autonomy_blocks=autonomy_blocks,
        project_vars=project_vars or {},
        context="kickoff",
    )


def dispatch(
    *,
    num: int,
    slot: str | None,
    backend: PaneBackend,
    by_pane: str = "manager",
    manual: bool = False,
    kind: str = DISPATCH_KIND_IMPL,
) -> None:
    """Send a kickoff to an idle worker pane.

    ``kind`` (issue #149) selects the dispatch flavour:

    - ``"impl"`` (default) — implementation worker. Requires
      ``wfm:state:backlog``; flips to ``in-progress``; uses
      ``worker-kickoff.md``.
    - ``"triage"`` — one-shot triage worker. Requires
      ``wfm:state:needs-triage``; flips to ``triaging``; uses
      ``triage-kickoff.md``. Worker decides among
      ``commit | dedup | needs-input | out-of-scope`` then calls
      ``otto complete <num> --triage-outcome=...`` to release the slot.
    """
    if kind not in _DISPATCH_KINDS:
        raise DispatchError(
            f"unknown dispatch kind {kind!r}; expected one of {_DISPATCH_KINDS}"
        )
    expected_from_state = _KIND_FROM_STATE[kind]
    new_state = _KIND_TO_STATE[kind]
    template_path = _template_path_for_kind(kind)

    # Workspace#849 — operator escape hatch warning. If the admission gate
    # would otherwise suppress this dispatch, print a loud stderr warning so
    # the operator knows they're competing with in-flight workers. Does not
    # block (they already typed the command). Daemon-initiated dispatches
    # (``by_pane="daemon"``) skip the warning — the daemon honors the gate
    # via ``dispatch_to_idle.decide()`` and never reaches this code path
    # while suppressed; the check is purely a guard for human operators.
    if by_pane != "daemon":
        _maybe_print_rate_limit_bypass_warning()

    data = gh.issue_view(num, repo=WORKSPACE_REPO)
    labels = data.get("labels", [])
    current_state = issue.get_state(labels)
    if current_state != expected_from_state:
        raise DispatchError(
            f"#{num} is in state {current_state!r}; "
            f"can only dispatch (kind={kind!r}) from {expected_from_state!r}."
        )
    title = data.get("title", "")
    parsed = issue.parse_body(data.get("body", ""))

    template = template_path.read_text()
    repos_list = "\n".join(f"- {r['name']}" for r in parsed.get("repos", [])) or "_pending_"
    ac_list = "\n".join(f"- {a}" for a in parsed.get("acceptance_criteria", [])) or "_pending_"
    issue_url = f"https://github.com/{WORKSPACE_REPO}/issues/{num}"

    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    # Use a placeholder for {{slot}} until we've claimed one — we re-fill after.
    # That keeps the prompt-write outside the lock, but {{slot}} substitution
    # depends on the chosen slot, so we do the substitution after claiming.
    prompt_path = RUNTIME_DIR / f"kickoff-{num}-pending.md"

    # Issue #91 — quiet-buffer guard. The Stop hook may have just resolved
    # cooling, but the worker can immediately start another turn. Refuse if
    # the JSONL was written within the buffer window.
    pre_claim_state = state.load()
    target_slot = slot if slot is not None else (state.idle_panes(pre_claim_state)[0]
                                                 if state.idle_panes(pre_claim_state) else None)
    if target_slot is not None:
        _quiet_buffer_check(target_slot, pre_claim_state)

    chosen_slot, session_id, prev_session_uuid = _atomically_claim_slot(
        requested_slot=slot, num=num, title=title, prompt_path=str(prompt_path),
        session_kind=kind,
    )

    # workspace#443 — refresh the pane title so it reflects the newly-dispatched
    # issue rather than whatever OSC title the worker's TUI emitted during a
    # previous kickoff. Best-effort: a transient backend failure must not abort
    # the dispatch (kickoff + state mutation are the load-bearing work; the
    # title is decorative). Claude Code's TUI may re-emit its own OSC title
    # once it starts processing the kickoff — that's fine; the goal here is
    # that the moment-of-dispatch snapshot is correct.
    try:
        backend.rename_pane(session_id, f"wfm-worker-{chosen_slot} #{num}")
    except Exception:
        logger.warning(
            "otto dispatch: rename_pane failed for slot %s on #%s — continuing "
            "without title refresh (decorative only).",
            chosen_slot, num, exc_info=True,
        )

    # If marked manual, the daemon must not auto-act on this slot.
    if manual:
        def mark(s):
            active = s["active_workers"].get(chosen_slot)
            if active is not None:
                active["manual"] = True
        state.locked_update(mark)

    # Issue #69 — flush the worker's prior Claude context BEFORE the kickoff so
    # accumulated tool results / system prompts / scratch reasoning from the
    # previous task don't bleed into the new one.
    #
    # Issue #91 — strict-blocking. By the time we get here the slot is truly
    # idle (Stop hook has resolved cooling). 8s is generous for `/clear` to
    # land on a quiet pane; if the probe times out, something deeper is broken
    # and we abort rather than send a kickoff into a possibly-corrupted context.
    cleared = _clear_pane_and_wait(
        backend=backend,
        session_id=session_id,
        prev_session_uuid=prev_session_uuid,
    )
    if not cleared:
        _revert_claim(chosen_slot)
        log.append(
            cmd="dispatch",
            args={"issue_num": num, "slot": chosen_slot},
            result="clear_failed_aborted",
            by_pane=by_pane,
        )
        raise DispatchError(
            f"/clear could not be confirmed for slot {chosen_slot} on #{num} "
            f"within {_CLEAR_TIMEOUT_SECONDS:.0f}s. Kickoff NOT sent; slot "
            f"reverted to idle. Inspect via `otto tail {chosen_slot}` and "
            f"check {CLAUDE_PROJECT_DIR} for fresh JSONL writes (#91)."
        )

    # workspace#207 — per-task autonomy gating. Only meaningful for impl
    # dispatches (the triage kickoff has no autonomy placeholders), and the
    # default `full` (or missing label) substitutes empty strings — kickoff
    # text stays byte-identical to a pre-#207 kickoff for back-compat.
    if kind == DISPATCH_KIND_IMPL:
        autonomy_level = issue.get_autonomy(labels)
    else:
        autonomy_level = None
    autonomy_blocks = autonomy_mod.blocks_for(autonomy_level)

    # Now we have the slot — fill the template with the real slot and write the kickoff.
    final_prompt_path = RUNTIME_DIR / f"kickoff-{num}-{chosen_slot}.md"
    try:
        filled = _render_kickoff(
            template,
            substitutions={
                "{{slot}}": chosen_slot,
                "{{issue_num}}": str(num),
                "{{title}}": title,
                "{{brief}}": parsed.get("brief", "") or "_no brief_",
                "{{acceptance_criteria}}": ac_list,
                "{{repos_list}}": repos_list,
                "{{notes}}": parsed.get("notes", "") or "_no notes_",
                "{{issue_url}}": issue_url,
            },
            autonomy_blocks=autonomy_blocks,
            project_vars=PROJECT_VARS,
        )
    except render_mod.UnresolvedTokenError as e:
        # Phase 4 fail-loud: a project token (e.g. {{APP_URL}}) has no value in
        # otto.yaml / the active profile. The slot is already claimed + /clear'd
        # at this point, so revert the claim before propagating so a mis-config
        # can't wedge a worker slot.
        _revert_claim(chosen_slot)
        log.append(
            cmd="dispatch",
            args={"issue_num": num, "slot": chosen_slot},
            result="unresolved_tokens_aborted",
            by_pane=by_pane,
        )
        raise DispatchError(
            f"dispatch of #{num} aborted — {e} Slot {chosen_slot} "
            f"reverted to idle; kickoff NOT sent."
        ) from e
    # Issue #37 — append a per-dispatch UUID4 token as a hidden HTML comment so
    # the capture step can identify which JSONL belongs to this dispatch under
    # concurrent activity (mtime alone is racy; see module docstring).
    dispatch_token = make_dispatch_token()
    filled = filled.rstrip() + f"\n\n{fingerprint_marker(dispatch_token)}\n"
    final_prompt_path.write_text(filled)
    # Update the kickoff_prompt_path in state to the final filename.
    def fix_prompt_path(s):
        active = s["active_workers"].get(chosen_slot)
        if active is not None:
            active["kickoff_prompt_path"] = str(final_prompt_path)
    state.locked_update(fix_prompt_path)

    backend.send_text(session_id, filled)
    backend.focus_pane(session_id)
    time_before = time.time()
    backend.submit_return(session_id)

    uuid = _capture_claude_session_uuid(
        fingerprint=fingerprint_marker(dispatch_token),
        after=time_before,
    )
    if uuid:
        def set_uuid(s):
            active = s["active_workers"].get(chosen_slot)
            if active is not None:
                active["claude_session_uuid"] = uuid
        state.locked_update(set_uuid)
    else:
        # Issue #37 AC4 — surface a clear warning instead of silently leaving
        # the slot's UUID unset. The dispatch itself succeeded (kickoff was
        # sent), so we don't raise; we just make the failure mode visible.
        logger.warning(
            "otto dispatch: claude_session_uuid capture timed out for slot %s on #%s "
            "(token=%s). `otto tail %s` and the Phase-2 daemon will not work for "
            "this pane until you re-dispatch or refresh the session.",
            chosen_slot, num, dispatch_token, chosen_slot,
        )
        print(
            f"⚠️  Dispatched #{num} → pane {chosen_slot} but claude_session_uuid "
            f"NOT captured within timeout. `otto tail {chosen_slot}` and the "
            f"Phase-2 daemon will not work for this pane until it is re-dispatched.",
            file=sys.stderr,
        )

    gh.issue_edit(
        num,
        repo=WORKSPACE_REPO,
        add_labels=[state_label(new_state)],
        remove_labels=[state_label(expected_from_state)],
    )

    log.append(
        cmd="dispatch",
        args={
            "issue_num": num,
            "slot": chosen_slot,
            "claude_session_uuid": uuid,
            "dispatch_token": dispatch_token,
            "kind": kind,
        },
        result="ok" if uuid else "uuid_capture_failed",
        by_pane=by_pane,
    )
    print(
        f"Dispatched #{num} → pane {chosen_slot} (kind={kind}). "
        f"UUID: {uuid or '(not captured)'}.",
        file=sys.stderr,
    )
