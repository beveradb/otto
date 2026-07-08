"""otto verify-completion — LLM-judge transition for pending-verify slots (#99).

Called either by:
  * the Stop hook (``otto worker-idle``), which fork-and-forgets this command
    in a detached subprocess after transitioning the slot from cooling to
    pending-verify, OR
  * the daemon backstop rule (when a pending-verify slot has been stuck for
    >60s without a verdict), OR
  * a human running ``otto verify-completion <slot>`` manually.

Behaviour:
  1. Validate the slot is in pending-verify.
  2. Read the worker's transcript JSONL.
  3. Run the LLM judge.
  4. Apply the decision per the matrix in
     docs/archive/2026-04-26-wfm-completion-verify.plan.md §2.4.
  5. Log to runtime/completion-verify.jsonl.
  6. Pushbullet on needs-attention / ambiguous-second-time.

Exit codes:
  0 — verdict applied (slot released to idle, escalated, or re-queued)
  1 — slot not in pending-verify (caller bug or race; logged + no-op)
"""
from __future__ import annotations

import datetime
import fcntl
import json
import sys
import time
import traceback
from pathlib import Path

from otto import config, log, state, verify
from otto.backends.base import NoSupportedBackend, detect_backend
from otto.commands import archive_and_clear as archive_mod


COMPLETION_VERIFY_LOG: Path = config.RUNTIME_DIR / "completion-verify.jsonl"
VERIFY_LOCK_DIR: Path = config.RUNTIME_DIR
RE_JUDGE_AMBIGUOUS_THRESHOLD = 1  # On 2nd ambiguous (verify_attempts == 2), escalate.


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(
        timespec="seconds",
    ).replace("+00:00", "Z")


def _append_log(entry: dict) -> None:
    COMPLETION_VERIFY_LOG.parent.mkdir(parents=True, exist_ok=True)
    with COMPLETION_VERIFY_LOG.open("a") as fh:
        fh.write(json.dumps(entry, default=str) + "\n")


def _verify_lock_path(slot: str) -> Path:
    return VERIFY_LOCK_DIR / f"verify-{slot}.lock"


class _SlotLockBusy(RuntimeError):
    """Another verify-completion is already running for this slot."""


def _acquire_slot_lock(slot: str):
    """Per-slot non-blocking flock so Stop-hook + daemon backstop don't double-judge.

    Yields the open file handle (caller closes via ``with`` semantics). If
    the lock is already held, raises ``_SlotLockBusy``.
    """
    p = _verify_lock_path(slot)
    p.parent.mkdir(parents=True, exist_ok=True)
    fh = open(p, "w")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        fh.close()
        raise _SlotLockBusy(f"another verify-completion is already running for slot {slot}")
    return fh


def _release_slot_lock(fh) -> None:
    try:
        fcntl.flock(fh, fcntl.LOCK_UN)
    finally:
        fh.close()


def _seconds_since_started(started_at: str | None) -> int:
    if not started_at:
        return 0
    try:
        ts = datetime.datetime.fromisoformat(
            started_at.replace("Z", "+00:00")
        ).timestamp()
    except (TypeError, ValueError):
        return 0
    return int(max(0, time.time() - ts))


def _build_pushbullet(*, slot: str, issue_num: int, issue_title: str,
                     verdict: verify.Verdict, decision_for_action: str,
                     suggested: str) -> tuple[str, str]:
    title = f"otto verify: pane {slot} on #{issue_num} {decision_for_action}"
    body = (
        f"Pane {slot} finished #{issue_num} ({issue_title!r}) — judge: {decision_for_action}.\n\n"
        f"Reasoning: {verdict.reasoning}\n\n"
        f"Last assistant excerpt:\n> {verdict.evidence_quote}\n\n"
        f"Suggested action:\n{suggested}"
    )
    return title, body


def _pushbullet(*, message: str, title: str, reason=None) -> None:
    """Indirection for monkeypatching.

    Workspace#166: ``reason`` is forwarded to ``push.push``. Defaults to
    ``HUMAN_INPUT_REQUIRED`` because the dedup-protected paths (needs-attention,
    ambiguous-after-threshold) are by definition asking for a human decision.
    The failmode-after-budget site passes ``RESILIENT_FAILURE_AFTER_RETRIES``
    explicitly.
    """
    from otto.commands import push as push_cmd
    push_cmd.push(
        message=message, title=title, by_pane="verify",
        reason=reason or push_cmd.PushReason.HUMAN_INPUT_REQUIRED,
    )


def _verify_fingerprint(issue_num: int, decision: str) -> str:
    """Issue #122: identity for dedup of verify-completion Pushbullets.

    Same ``(issue, decision)`` fingerprint over consecutive ticks → suppress.
    A flipped decision, a different issue, or a released slot (active_workers
    cleared) all change the fingerprint and a fresh push fires.
    """
    return f"{issue_num}:{decision}"


def _push_with_dedup(
    *, slot: str, issue_num: int, fingerprint: str,
    title: str, body: str,
) -> str:
    """Pushbullet only if fingerprint differs from the last push for this slot.

    Issue #122. Returns one of:
      * ``"deduped"`` — same fingerprint as last push, skipped.
      * ``"escalated"`` — push delivered, fingerprint recorded.
      * ``"escalated-push-failed"`` — push raised; fingerprint NOT recorded
        (so a retry can fire on the next tick).
    """
    s = state.load()
    prior = state.get_verify_pushed_fingerprint(s, slot)
    if prior == fingerprint:
        return "deduped"
    try:
        _pushbullet(message=body, title=title)
    except Exception:  # noqa: BLE001 — best-effort
        return "escalated-push-failed"
    state.locked_update(
        lambda s2: state.set_verify_pushed_fingerprint(s2, slot, fingerprint)
    )
    return "escalated"


def _resolve_transcript_path(slot_record: dict) -> Path | None:
    uuid = (slot_record or {}).get("claude_session_uuid")
    if not uuid:
        return None
    return config.CLAUDE_PROJECT_DIR / f"{uuid}.jsonl"


def _apply_clean_done(slot: str, verdict: verify.Verdict) -> str:
    """Archive → /clear → release the slot. Returns the action label.

    Issue #127 inserts the archive + /clear step between the clean-done
    verdict and the slot release. archive_and_clear NEVER raises — failures
    land in the returned dict and are surfaced via Pushbullet but don't
    block the slot release (transient GCS errors must not stall the system).

    Order matters:
      1. Record the verify decision in state (so the metadata sidecar built
         by archive_and_clear can include it).
      2. Run archive_and_clear (uploads JSONL + sidecar, sends /clear).
      3. Clear pending_verify (the actual slot release).
    """
    def record(s):
        if state.is_pending_verify(s, slot):
            state.record_verify_decision(
                s, slot,
                decision=verdict.decision,
                reasoning=verdict.reasoning,
                evidence_quote=verdict.evidence_quote,
            )
    state.locked_update(record)

    backend = None
    try:
        backend = detect_backend()
    except NoSupportedBackend:
        # No backend (e.g. detached subprocess with no $ITERM_SESSION_ID) —
        # /clear is skipped; archive still proceeds.
        backend = None
    archive_mod.archive_and_clear(
        slot=slot,
        backend=backend,
        release_path="verify-clean-done",
        by_pane="verify",
        skip_clear=backend is None,
    )

    def release(s):
        if state.is_pending_verify(s, slot):
            state.clear_pending_verify(s, slot)
    state.locked_update(release)
    return "released-to-idle"


def _apply_needs_attention(*, slot: str, issue_num: int, issue_title: str,
                          verdict: verify.Verdict) -> str:
    def mutator(s):
        if state.is_pending_verify(s, slot):
            state.record_verify_decision(
                s, slot,
                decision=verdict.decision,
                reasoning=verdict.reasoning,
                evidence_quote=verdict.evidence_quote,
            )
    state.locked_update(mutator)

    suggested = (
        f"- If you want the slot back: `otto advance-cooling {slot} --force`\n"
        f"- If you want to keep going: `otto send {slot} \"<your reply>\"`, then "
        f"`otto verify-completion {slot}` to re-judge."
    )
    title, body = _build_pushbullet(
        slot=slot, issue_num=issue_num, issue_title=issue_title,
        verdict=verdict, decision_for_action="needs attention",
        suggested=suggested,
    )
    return _push_with_dedup(
        slot=slot, issue_num=issue_num,
        fingerprint=_verify_fingerprint(issue_num, "needs-attention"),
        title=title, body=body,
    )


def _apply_ambiguous(*, slot: str, issue_num: int, issue_title: str,
                    verdict: verify.Verdict, attempts_after: int) -> str:
    def mutator(s):
        if state.is_pending_verify(s, slot):
            state.record_verify_decision(
                s, slot,
                decision=verdict.decision,
                reasoning=verdict.reasoning,
                evidence_quote=verdict.evidence_quote,
            )
    state.locked_update(mutator)

    if attempts_after <= RE_JUDGE_AMBIGUOUS_THRESHOLD:
        # Re-queue: leave pending_verify=True; daemon picks it up next tick.
        return "requeued"

    # Too many ambiguous in a row → escalate.
    suggested = (
        f"Judge returned `ambiguous` on {attempts_after} consecutive attempts.\n"
        f"- If you want the slot back: `otto advance-cooling {slot} --force`\n"
        f"- If you want to keep going: `otto send {slot} \"<your reply>\"`, then "
        f"`otto verify-completion {slot}` to re-judge."
    )
    title, body = _build_pushbullet(
        slot=slot, issue_num=issue_num, issue_title=issue_title,
        verdict=verdict, decision_for_action="ambiguous",
        suggested=suggested,
    )
    return _push_with_dedup(
        slot=slot, issue_num=issue_num,
        fingerprint=_verify_fingerprint(issue_num, "ambiguous"),
        title=title, body=body,
    )


# Errors that the system can self-heal without human input. Per the WFM
# design principle: only push to Alice when his input is the ONLY way the
# system can move forward (workspace#166). A transient that the next
# daemon-tick verify retry will fix on its own does NOT meet that bar.
#
# missing-api-key: the Stop-hook-fired verify subprocess runs in worker
# context, which sources /etc/wfm/env and so does NOT have ANTHROPIC_API_KEY
# (that lives in /etc/wfm/env.daemon, daemon-only by design — workspace#148).
# The daemon's verify_pending rule re-fires the verify subprocess from the
# daemon's own env within ~60s and succeeds. Until then, leave pending_verify
# set; do nothing and don't push. NOT counted against ``verify_attempts``
# because the daemon-takeover heal path is mechanical and certain.
TRANSIENT_VERIFY_ERRORS: frozenset[str] = frozenset({"missing-api-key"})


def _apply_failmode(*, slot: str, issue_num: int, issue_title: str,
                   verdict: verify.Verdict, failmode: str) -> str:
    """Translate Verdict(decision='error') into a real action per failmode.

    Workspace#166: non-transient errors (URLError, JSON parse, etc.) used to
    push immediately on the first failure. The principle is that any failure
    the daemon's ``verify_pending`` retry budget can self-heal (≤ 5 attempts
    with exponential backoff) is a TRANSIENT — Alice should hear about it
    only if the budget is exhausted. So:

      * ``missing-api-key`` — special-cased: requeue without incrementing
        ``verify_attempts`` (heal path is the daemon's env, certain to
        succeed on first daemon-context retry).
      * Other errors — increment ``verify_attempts`` via
        ``state.record_verify_error_attempt`` and requeue UNLESS the new
        count meets ``OTTO_VERIFY_MAX_ATTEMPTS`` (default 5), at which point
        the budget is exhausted and we apply the failmode (push for closed,
        release as clean-done for open) with
        ``PushReason.RESILIENT_FAILURE_AFTER_RETRIES``.
    """
    from otto.commands import push as push_cmd
    from otto.daemon.rules.verify_pending import max_attempts as _max_attempts

    if verdict.error in TRANSIENT_VERIFY_ERRORS:
        # Self-healing transient — daemon-tick will retry from the correct
        # env. Leave pending_verify=True; verify_attempts NOT incremented.
        return "transient-error-requeued"

    # Increment verify_attempts so the budget cap is meaningful for these
    # error types. Snapshot the post-increment value to gate the push.
    cap = _max_attempts()

    def mutator(s):
        if state.is_pending_verify(s, slot):
            state.record_verify_error_attempt(s, slot, error=verdict.error or "")
    state.locked_update(mutator)

    s_now = state.load()
    attempts_now = int(
        ((s_now.get("active_workers") or {}).get(slot) or {}).get("verify_attempts", 0)
    )
    if attempts_now < cap:
        # Budget remaining — let the daemon retry. No push.
        return "transient-error-requeued"

    # Budget exhausted — push exactly once with RESILIENT_FAILURE_AFTER_RETRIES,
    # then apply the failmode. Dedup fingerprint encodes the budget-exhausted
    # state so repeat attempts past the cap don't re-push.
    fingerprint = _verify_fingerprint(issue_num, "error-budget-exhausted")
    title = (
        f"otto verify: pane {slot} on #{issue_num} — judge error budget exhausted"
    )
    body = (
        f"Pane {slot} on #{issue_num} ({issue_title!r}): the judge has errored "
        f"on {attempts_now} consecutive attempts (cap={cap}). Last error: "
        f"{verdict.error!r}.\n\n"
        f"Failmode={failmode}. "
        + (
            "Releasing slot as clean-done."
            if failmode == "open"
            else "Slot stays in pending-verify; force-release with "
                 f"`otto advance-cooling {slot} --force` after triage."
        )
    )
    s = state.load()
    prior = state.get_verify_pushed_fingerprint(s, slot)
    pushed = False
    if prior != fingerprint:
        try:
            _pushbullet(
                message=body, title=title,
                reason=push_cmd.PushReason.RESILIENT_FAILURE_AFTER_RETRIES,
            )
            pushed = True
        except Exception:  # noqa: BLE001 — best-effort; daemon will retry
            pushed = False
        if pushed:
            state.locked_update(
                lambda s2: state.set_verify_pushed_fingerprint(s2, slot, fingerprint)
            )

    if failmode == "open":
        synthetic = verify.Verdict(
            decision="clean-done",
            reasoning=f"failmode=open after budget-exhausted error: {verdict.error}",
            evidence_quote="(no judge output — failmode=open)",
            duration_ms=verdict.duration_ms,
            error=verdict.error,
            transcript_excerpt=verdict.transcript_excerpt,
            model=verdict.model,
        )
        return "released-failopen-budget-exhausted-" + _apply_clean_done(
            slot, synthetic,
        ).split("-", 1)[0]

    return "escalated-failclosed-budget-exhausted" if pushed else (
        "escalated-failclosed-budget-exhausted-push-failed"
    )


def process(slot: str, *, dry_run: bool = False) -> int:
    """Main entry. Returns 0 on success / applied verdict, 1 on misuse."""
    started = _now_iso()
    s = state.load()
    active = (s.get("active_workers") or {}).get(slot)
    if active is None or not active.get("pending_verify", False):
        # Disable kill-switch — if OTTO_VERIFY_DISABLE=1 AND the slot is
        # cooling, treat as a no-op (Stop hook should have transitioned the
        # slot directly to idle in that case).
        _append_log({
            "ts": started,
            "slot": slot,
            "result": "not-pending-verify",
            "active": active,
        })
        return 1

    issue_num = active.get("issue_num")
    issue_title = active.get("issue_title", "")
    transcript_path = _resolve_transcript_path(active)
    seconds_since = _seconds_since_started(active.get("pending_verify_started_at"))

    if verify.verify_disabled():
        # Force-release without calling the API. Used as a kill switch.
        if not dry_run:
            def mutator(s):
                if state.is_pending_verify(s, slot):
                    state.clear_pending_verify(s, slot)
            state.locked_update(mutator)
        _append_log({
            "ts": started,
            "slot": slot,
            "issue_num": issue_num,
            "result": "released-disabled",
            "decision_attempt": int(active.get("verify_attempts", 0)) + 1,
            "action_taken": "released-disabled",
        })
        log.append(
            cmd="verify-completion",
            args={"slot": slot, "issue_num": issue_num},
            result="released-disabled",
            by_pane="verify",
        )
        return 0

    if transcript_path is None:
        verdict = verify.Verdict(
            decision="error",
            reasoning="no claude_session_uuid for slot",
            evidence_quote="",
            duration_ms=0,
            error="no-transcript-path",
        )
    else:
        verdict = verify.judge(
            transcript_path=transcript_path,
            slot=slot,
            issue_num=issue_num or 0,
            issue_title=issue_title,
            seconds_since_complete=seconds_since,
        )

    # Workspace#210: project the GCS URI the slot's transcript would land
    # at if archived now. Computed deterministically from `(dispatch_at,
    # issue, slot)` — stable across re-judges, so a needs-attention /
    # ambiguous verdict log entry can be joined to the archive that
    # eventually lands when force-release runs. ``None`` when inputs
    # missing (kept in the schema for downstream consumers).
    projected_archive_uri = archive_mod.projected_gcs_jsonl_uri(
        slot=slot, active=active,
    )

    if dry_run:
        _append_log({
            "ts": started,
            "slot": slot,
            "issue_num": issue_num,
            "model": verdict.model,
            "transcript_excerpt": verdict.transcript_excerpt,
            "verdict": {
                "decision": verdict.decision,
                "reasoning": verdict.reasoning,
                "evidence_quote": verdict.evidence_quote,
            },
            "duration_ms": verdict.duration_ms,
            "error": verdict.error,
            "decision_attempt": int(active.get("verify_attempts", 0)) + 1,
            "action_taken": "dry-run",
            "gcs_jsonl_uri": projected_archive_uri,
        })
        print(json.dumps({
            "decision": verdict.decision,
            "reasoning": verdict.reasoning,
            "evidence_quote": verdict.evidence_quote,
            "error": verdict.error,
        }, indent=2))
        return 0

    # Apply the verdict.
    attempts_after = int(active.get("verify_attempts", 0)) + 1
    if verdict.is_error:
        action = _apply_failmode(
            slot=slot, issue_num=issue_num or 0, issue_title=issue_title,
            verdict=verdict, failmode=verify.verify_failmode(),
        )
    elif verdict.decision == "clean-done":
        action = _apply_clean_done(slot, verdict)
    elif verdict.decision == "needs-attention":
        action = _apply_needs_attention(
            slot=slot, issue_num=issue_num or 0, issue_title=issue_title,
            verdict=verdict,
        )
    elif verdict.decision == "ambiguous":
        action = _apply_ambiguous(
            slot=slot, issue_num=issue_num or 0, issue_title=issue_title,
            verdict=verdict, attempts_after=attempts_after,
        )
    else:
        action = "unknown-decision"

    _append_log({
        "ts": started,
        "slot": slot,
        "issue_num": issue_num,
        "claude_session_uuid": active.get("claude_session_uuid"),
        "model": verdict.model,
        "transcript_excerpt": verdict.transcript_excerpt,
        "verdict": {
            "decision": verdict.decision,
            "reasoning": verdict.reasoning,
            "evidence_quote": verdict.evidence_quote,
        },
        "raw_response": verdict.raw_response,
        "duration_ms": verdict.duration_ms,
        "decision_attempt": attempts_after,
        "action_taken": action,
        "error": verdict.error,
        "gcs_jsonl_uri": projected_archive_uri,
    })
    # Workspace#446: suppress the journal log.append for the deterministic
    # missing-api-key transient. The Stop-hook-context verify subprocess
    # always lacks ANTHROPIC_API_KEY (workspace#148 — env.daemon is
    # daemon-only), so this exact log line fires once on every issue
    # completion and crowds the manager check-in tail. The detailed entry
    # is still in completion-verify.jsonl above for forensics; the journal
    # only loses a deterministic-by-design line.
    if (action == "transient-error-requeued"
            and verdict.error in TRANSIENT_VERIFY_ERRORS):
        # Mechanical state — daemon backstop will retry. No journal entry.
        pass
    else:
        log.append(
            cmd="verify-completion",
            args={"slot": slot, "issue_num": issue_num,
                  "decision": verdict.decision},
            result=action,
            by_pane="verify",
        )
    print(
        f"verify-completion: slot {slot} #{issue_num} → "
        f"{verdict.decision} ({action})",
        file=sys.stderr,
    )
    return 0


def cli(slot: str, *, dry_run: bool = False) -> int:
    """Argparse-facing entry. Wraps process() with per-slot lock + safety net."""
    if slot not in ("A", "B", "C"):
        print(f"slot must be A/B/C, got {slot!r}", file=sys.stderr)
        return 2
    try:
        fh = _acquire_slot_lock(slot)
    except _SlotLockBusy as e:
        _append_log({
            "ts": _now_iso(),
            "slot": slot,
            "result": "skipped-lock-busy",
            "error": str(e),
        })
        print(str(e), file=sys.stderr)
        return 0
    try:
        try:
            return process(slot, dry_run=dry_run)
        except Exception as e:  # noqa: BLE001 — last-resort safety net
            _append_log({
                "ts": _now_iso(),
                "slot": slot,
                "result": "internal-error",
                "error": f"{type(e).__name__}: {e}",
                "trace": traceback.format_exc()[:1500],
            })
            print(f"verify-completion failed: {e}", file=sys.stderr)
            return 1
    finally:
        _release_slot_lock(fh)
