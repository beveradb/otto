"""otto checkpoint — context-rotation flow.

When a worker pane's context window is above the configured threshold, ask
the worker to write a structured checkpoint file, validate it, /clear the
pane, and re-dispatch with a resume kickoff that loads the checkpoint as
ground truth.

Issue #70 — see ``docs/archive/2026-04-26-wfm-context-checkpoint-resume.plan.md``
for the full design rationale (tokenizer choice, threshold, schema, etc.).

Public surface:
    checkpoint(slot, *, backend, force=False, by_pane="manager")

Internal seams (monkeypatch-friendly for tests):
    _dispatch_resume(...)     — re-dispatches with the resume template
    _send_clear(...)          — wraps otto.commands.send.clear
    _push(...)                — wraps otto.commands.push.push
    _wait_for_clear(...)      — polls for the post-/clear JSONL marker
"""
from __future__ import annotations

import json
import logging
import os
import time
import uuid as _uuid
from dataclasses import dataclass
from pathlib import Path

from otto import context, log, render as render_mod, state
from otto.backends.base import PaneBackend
from otto.commands import dispatch as dispatch_mod
from otto.commands import push as push_cmd
from otto.commands import send as send_cmd
from otto.config import (
    CLAUDE_PROJECT_DIR,
    PROJECT_VARS,
    RESUME_KICKOFF_TEMPLATE,
    RUNTIME_DIR,
    TEMPLATES_DIR,
    WORKER_SLOTS,
    WORKSPACE_REPO,
)

logger = logging.getLogger(__name__)


class CheckpointError(RuntimeError):
    pass


# Required H2 sections in a valid checkpoint body. Order does not matter for
# validation — we just check each one is present.
REQUIRED_HEADERS = (
    "## Done",
    "## Left",
    "## Decisions + rationale",
    "## Open files / branches / PRs",
    "## Blockers / open questions",
    "## What NOT to redo",
)

CHECKPOINT_VERSION_MARKER = "<!-- wfm-checkpoint-version: 1 -->"

# File-size guards. Too small ⇒ the worker wrote a stub and stopped. Too
# large ⇒ a runaway dump that will itself bloat the resumed session.
MIN_CHECKPOINT_BYTES = 200
MAX_CHECKPOINT_BYTES = 200_000

# How often to poll for the checkpoint file to appear.
_CHECKPOINT_POLL_INTERVAL_S = 2.0

# How long to wait after /clear for the new JSONL with `SessionStart:clear`
# hook to appear. Empirically <1 s; 15 s is generous.
_CLEAR_POLL_TIMEOUT_S = 15.0
_CLEAR_POLL_INTERVAL_S = 0.3


# ---------------------------------------------------------------------------
# Schema validation
# ---------------------------------------------------------------------------


def validate_checkpoint(
    body: str,
    *,
    expected_token: str,
    expected_slot: str,
    expected_issue_num: int,
) -> list[str]:
    """Return a list of validation issues. Empty list = valid checkpoint.

    Each issue is a short human-readable string suitable for a Pushbullet.
    """
    issues: list[str] = []

    if len(body) < MIN_CHECKPOINT_BYTES:
        issues.append(f"too small ({len(body)} bytes; min {MIN_CHECKPOINT_BYTES})")
        # No point continuing — content can't possibly be valid.
        return issues
    if len(body) > MAX_CHECKPOINT_BYTES:
        issues.append(f"too large ({len(body)} bytes; max {MAX_CHECKPOINT_BYTES})")

    if CHECKPOINT_VERSION_MARKER not in body:
        issues.append(f"missing version marker '{CHECKPOINT_VERSION_MARKER}'")

    expected_token_marker = f"<!-- wfm-checkpoint-token: {expected_token} -->"
    if expected_token_marker not in body:
        issues.append(
            f"missing or wrong checkpoint token "
            f"(expected '{expected_token_marker}')"
        )

    for header in REQUIRED_HEADERS:
        if header not in body:
            issues.append(f"missing required section: '{header}'")

    return issues


# ---------------------------------------------------------------------------
# Internal seams (overridable by tests)
# ---------------------------------------------------------------------------


def _push(
    *,
    message: str,
    title: str = "Otto Input Needed",
    reason=None,
) -> None:
    """Indirection so tests can capture Pushbullet calls without HTTP.

    Workspace#166: ``reason`` is forwarded to ``push.push``. Defaults to
    ``HUMAN_INPUT_REQUIRED`` because the dominant call site (max-recursion
    cap hit) genuinely needs Alice. Per-call-site overrides (timeout,
    malformed) pass ``RESILIENT_FAILURE_AFTER_RETRIES`` since each is
    bounded by the max-recursion cap.
    """
    push_cmd.push(
        message=message, title=title,
        reason=reason or push_cmd.PushReason.HUMAN_INPUT_REQUIRED,
    )


def _send_clear(*, slot: str, backend: PaneBackend, by_pane: str = "manager") -> None:
    """Indirection to otto.commands.send.clear."""
    send_cmd.clear(slot=slot, backend=backend, by_pane=by_pane)


def _wait_for_clear(
    *,
    prev_uuid: str | None,
    after: float,
    claude_dir: Path = CLAUDE_PROJECT_DIR,
    timeout: float = _CLEAR_POLL_TIMEOUT_S,
) -> bool:
    """Poll for a NEW JSONL whose first ~8 KB contains the SessionStart:clear hook.

    Mirrors the helper #69 will add to dispatch.py. Inlined here so this PR
    doesn't depend on #69's implementation landing first; once #69 ships its
    version we can DRY (or vice versa).
    """
    deadline = time.time() + timeout
    needle = b'"hookName":"SessionStart:clear"'
    while time.time() < deadline:
        if claude_dir.exists():
            for path in claude_dir.glob("*.jsonl"):
                if prev_uuid is not None and path.stem == prev_uuid:
                    continue
                try:
                    if path.stat().st_mtime < after - 0.5:
                        continue
                    with path.open("rb") as f:
                        head = f.read(8192)
                except OSError:
                    continue
                if needle in head:
                    return True
        time.sleep(_CLEAR_POLL_INTERVAL_S)
    return False


def _real_dispatch_resume(
    *,
    num: int,
    slot: str,
    checkpoint_path: Path,
    backend: PaneBackend,
    by_pane: str = "manager",
) -> None:
    """Re-dispatch the SAME issue/slot with the resume kickoff template.

    Differs from a fresh `otto dispatch` in that it:
      - assumes the issue is already `in-progress` (does not change labels);
      - assumes the slot already owns the issue (does not re-claim);
      - uses ``worker-kickoff-resume.md`` (which prepends a "load checkpoint"
        preamble to the standard kickoff body);
      - clears `claude_session_uuid` on the active_worker so the post-/clear
        capture re-fires with the new session id.
    """
    s = state.load()
    active = s.get("active_workers", {}).get(slot)
    if not active:
        raise CheckpointError(f"slot {slot}: no active worker to resume")
    if active.get("issue_num") != num:
        raise CheckpointError(
            f"slot {slot}: active worker is on #{active.get('issue_num')!r}, "
            f"not #{num} — refusing to resume into the wrong issue"
        )
    if slot not in s.get("panes", {}):
        raise CheckpointError(f"slot {slot}: pane not registered")

    from otto import gh
    from otto import autonomy as autonomy_mod
    from otto import issue as issue_mod

    data = gh.issue_view(num, repo=WORKSPACE_REPO)
    parsed = issue_mod.parse_body(data.get("body", ""))
    title = active.get("issue_title") or data.get("title", "")
    repos_list = "\n".join(f"- {r['name']}" for r in parsed.get("repos", [])) or "_pending_"
    ac_list = "\n".join(f"- {a}" for a in parsed.get("acceptance_criteria", [])) or "_pending_"
    issue_url = f"https://github.com/{WORKSPACE_REPO}/issues/{num}"

    # workspace#1494 — keep the resume kickoff's plan-PR merge instruction
    # autonomy-aware too, so a checkpoint-resumed plan-review-required worker
    # gets the "do NOT merge the plan PR" text rather than the default
    # "set auto-merge" one. (The resume template never carried the full
    # {{plan_review_block}} STOP block — that is a separate pre-existing gap.)
    autonomy_level = issue_mod.get_autonomy(data.get("labels", []))
    plan_pr_merge_instruction = autonomy_mod.blocks_for(
        autonomy_level
    )["plan_pr_merge_instruction"]

    # RESUME_KICKOFF_TEMPLATE is profile-aware (a profile may ship its own
    # templates/worker-kickoff-resume.md override), matching fresh dispatch.
    template = RESUME_KICKOFF_TEMPLATE.read_text()

    # Phase 4 — validate every {{token}} the resume template references is
    # fillable (the runtime scalar keys below + the project vars) BEFORE
    # substituting, so a brief/title/var value that itself contains {{…}} can't
    # false-abort. Fail loud as a CheckpointError (this module's convention).
    _resume_fillable = {
        "{{slot}}", "{{issue_num}}", "{{title}}", "{{brief}}",
        "{{acceptance_criteria}}", "{{repos_list}}", "{{notes}}",
        "{{issue_url}}", "{{checkpoint_path}}", "{{plan_pr_merge_instruction}}",
    } | {"{{" + k + "}}" for k in PROJECT_VARS}
    try:
        render_mod.assert_tokens_resolvable(
            template, fillable=_resume_fillable, context=f"resume kickoff #{num}"
        )
    except render_mod.UnresolvedTokenError as e:
        raise CheckpointError(str(e)) from e

    filled = (
        template
        .replace("{{slot}}", slot)
        .replace("{{issue_num}}", str(num))
        .replace("{{title}}", title)
        .replace("{{brief}}", parsed.get("brief", "") or "_no brief_")
        .replace("{{acceptance_criteria}}", ac_list)
        .replace("{{repos_list}}", repos_list)
        .replace("{{notes}}", parsed.get("notes", "") or "_no notes_")
        .replace("{{issue_url}}", issue_url)
        .replace("{{checkpoint_path}}", str(checkpoint_path))
        .replace("{{plan_pr_merge_instruction}}", plan_pr_merge_instruction)
    )
    # Fill project vars + strip the scaffolding hint comments (strip before
    # substitute so a hint's {{TOKEN}} is removed while still in token form).
    filled = render_mod.strip_hint_comments(filled)
    filled = render_mod.substitute_vars(filled, PROJECT_VARS)

    # Per-dispatch fingerprint (issue #37 pattern) so the post-/clear capture
    # disambiguates the new session under any concurrent activity.
    dispatch_token = dispatch_mod.make_dispatch_token()
    filled = filled.rstrip() + f"\n\n{dispatch_mod.fingerprint_marker(dispatch_token)}\n"

    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    final_path = RUNTIME_DIR / f"kickoff-resume-{num}-{slot}.md"
    final_path.write_text(filled)

    def _pre_send(s_):
        w = s_["active_workers"].get(slot)
        if w is not None:
            w["claude_session_uuid"] = None
            w["kickoff_prompt_path"] = str(final_path)
    state.locked_update(_pre_send)

    session_id = s["panes"][slot]["iterm_session_uuid"]
    backend.send_text(session_id, filled)
    backend.focus_pane(session_id)
    time_before = time.time()
    backend.submit_return(session_id)

    new_uuid = dispatch_mod._capture_claude_session_uuid(
        fingerprint=dispatch_mod.fingerprint_marker(dispatch_token),
        after=time_before,
    )
    if new_uuid:
        def _set_uuid(s_):
            w = s_["active_workers"].get(slot)
            if w is not None:
                w["claude_session_uuid"] = new_uuid
        state.locked_update(_set_uuid)
    else:
        logger.warning(
            "otto checkpoint: post-resume claude_session_uuid capture timed out "
            "for slot %s on #%s (token=%s); otto tail / daemon will not work for "
            "this pane until it's re-dispatched",
            slot, num, dispatch_token,
        )

    log.append(
        cmd="dispatch_resume",
        args={
            "slot": slot, "issue_num": num,
            "checkpoint_path": str(checkpoint_path),
            "dispatch_token": dispatch_token,
        },
        result="ok" if new_uuid else "uuid_capture_failed",
        by_pane=by_pane,
    )


# Test override seam — the test fixture replaces this. Production code calls
# this name; it points at _real_dispatch_resume by default.
def _dispatch_resume(*, num, slot, checkpoint_path, backend, by_pane="manager"):
    return _real_dispatch_resume(
        num=num, slot=slot, checkpoint_path=checkpoint_path,
        backend=backend, by_pane=by_pane,
    )


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def _resolve_caller_pane() -> str:
    sid = os.environ.get("ITERM_SESSION_ID")
    if not sid:
        return "manager"
    s = state.load()
    return state.find_slot_by_session_uuid(s, sid) or "manager"


def checkpoint(
    *,
    slot: str,
    backend: PaneBackend,
    force: bool = False,
    by_pane: str | None = None,
) -> None:
    """Run the checkpoint+resume rotation for ``slot``.

    Raises CheckpointError on any failure (refused, timed out, malformed,
    recursion-capped). On success, returns None and the audit log + state.json
    record what happened.
    """
    if slot not in WORKER_SLOTS:
        raise CheckpointError(f"unknown slot {slot!r}; expected one of {WORKER_SLOTS}")

    caller = by_pane or _resolve_caller_pane()
    s = state.load()
    active = s.get("active_workers", {}).get(slot)
    if not active:
        raise CheckpointError(f"slot {slot}: no active worker to checkpoint")

    issue_num = active["issue_num"]
    prev_uuid = active.get("claude_session_uuid")

    # ---- Threshold check ----------------------------------------------------
    reading: context.ContextReading | None = None
    if prev_uuid:
        jsonl = CLAUDE_PROJECT_DIR / f"{prev_uuid}.jsonl"
        reading = context.read_context(jsonl)

    if reading is not None and not force and reading.pct < context.context_threshold_pct():
        raise CheckpointError(
            f"slot {slot}: ctx {reading.pct:.0f}% below threshold "
            f"{context.context_threshold_pct()}%; pass --force to checkpoint anyway"
        )

    # If there's no reading at all, we still proceed when forced — this is the
    # "rotate proactively, even on a fresh session" case.
    if reading is None and not force:
        raise CheckpointError(
            f"slot {slot}: no context reading available "
            f"(no JSONL or no assistant turns yet); pass --force to checkpoint anyway"
        )

    # ---- Recursion guard ----------------------------------------------------
    cnt = int(active.get("checkpoint_count") or 0)
    cap = context.checkpoint_max_recursions()
    if cnt >= cap:
        msg = (
            f"[wfm] slot {slot} on #{issue_num} hit checkpoint_max_recursions={cnt} "
            f"(cap={cap}); auto-rotation paused — investigate via `otto tail {slot}`"
        )
        # Max-recursion cap hit: task can't fit any single context window;
        # genuinely needs Alice to redesign or chunk it.
        _push(message=msg, title="Otto checkpoint loop",
              reason=push_cmd.PushReason.HUMAN_INPUT_REQUIRED)

        def _mark(s_):
            w = s_["active_workers"].get(slot)
            if w is not None:
                w["manual"] = True
        state.locked_update(_mark)

        log.append(
            cmd="checkpoint",
            args={"slot": slot, "issue_num": issue_num},
            result={"status": "aborted", "reason": "max-recursion", "count": cnt},
            by_pane=caller,
        )
        raise CheckpointError(
            f"slot {slot}: hit max recursion {cnt} (cap {cap}); marked manual + pushed"
        )

    # ---- Render + send checkpoint prompt -----------------------------------
    checkpoint_token = _uuid.uuid4().hex
    ckpt_dir = context.checkpoint_dir()
    ckpt_dir.mkdir(parents=True, exist_ok=True)
    ckpt_path = ckpt_dir / f"wfm-checkpoint-{slot}-{issue_num}.md"

    # Pre-emptively delete any stale file at this path — checkpoint_token in
    # the body is the safety net, but removing is cheaper than tolerating a
    # racing stale file.
    if ckpt_path.exists():
        try:
            ckpt_path.unlink()
        except OSError:
            pass

    template = (TEMPLATES_DIR / "checkpoint-request.md").read_text()
    # ctx_pct/ctx_used/ctx_max may be None when forced on a fresh session.
    pct_disp = f"{reading.pct:.0f}" if reading else "n/a"
    used_disp = f"{reading.used:,}" if reading else "n/a"
    max_disp = f"{reading.max:,}" if reading else "n/a"
    prompt = (
        template
        .replace("{{slot}}", slot)
        .replace("{{issue_num}}", str(issue_num))
        .replace("{{ctx_pct}}", pct_disp)
        .replace("{{ctx_used}}", used_disp)
        .replace("{{ctx_max}}", max_disp)
        .replace("{{threshold_pct}}", str(context.context_threshold_pct()))
        .replace("{{checkpoint_path}}", str(ckpt_path))
        .replace("{{checkpoint_token}}", checkpoint_token)
    )

    if slot not in s.get("panes", {}):
        raise CheckpointError(f"slot {slot}: pane not registered")
    session_id = s["panes"][slot]["iterm_session_uuid"]
    backend.send_text(session_id, prompt)
    backend.focus_pane(session_id)
    backend.submit_return(session_id)

    # Increment counter BEFORE polling — even a timed-out attempt counts.
    def _inc(s_):
        w = s_["active_workers"].get(slot)
        if w is not None:
            w["checkpoint_count"] = cnt + 1
    state.locked_update(_inc)

    # ---- Poll for the file -------------------------------------------------
    timeout_s = context.checkpoint_timeout_s()
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if ckpt_path.exists():
            break
        time.sleep(_CHECKPOINT_POLL_INTERVAL_S)
    else:
        msg = (
            f"[wfm] slot {slot} on #{issue_num}: checkpoint file not written within "
            f"{timeout_s}s — investigate via `otto tail {slot}`"
        )
        # Bounded by OTTO_CHECKPOINT_MAX_RECURSIONS (default 3): each timeout
        # consumes one of those attempts, so this is RESILIENT not TRANSIENT.
        _push(message=msg, title="Otto checkpoint timeout",
              reason=push_cmd.PushReason.RESILIENT_FAILURE_AFTER_RETRIES)
        log.append(
            cmd="checkpoint",
            args={"slot": slot, "issue_num": issue_num,
                  "checkpoint_path": str(ckpt_path)},
            result={"status": "timeout", "timeout_s": timeout_s},
            by_pane=caller,
        )
        raise CheckpointError(
            f"slot {slot}: checkpoint file {ckpt_path} did not appear within {timeout_s}s"
        )

    # ---- Validate schema ---------------------------------------------------
    body = ckpt_path.read_text()
    issues = validate_checkpoint(
        body,
        expected_token=checkpoint_token,
        expected_slot=slot,
        expected_issue_num=issue_num,
    )
    if issues:
        msg = (
            f"[wfm] slot {slot} on #{issue_num}: checkpoint schema invalid: "
            f"{issues[0]}"
        )
        # Bounded by OTTO_CHECKPOINT_MAX_RECURSIONS as above.
        _push(message=msg, title="Otto checkpoint malformed",
              reason=push_cmd.PushReason.RESILIENT_FAILURE_AFTER_RETRIES)
        log.append(
            cmd="checkpoint",
            args={"slot": slot, "issue_num": issue_num,
                  "checkpoint_path": str(ckpt_path)},
            result={"status": "malformed", "issues": issues},
            by_pane=caller,
        )
        raise CheckpointError(
            f"slot {slot}: checkpoint schema invalid: {issues}"
        )

    # ---- /clear and re-dispatch -------------------------------------------
    clear_started_at = time.time()
    _send_clear(slot=slot, backend=backend, by_pane=caller)
    cleared = _wait_for_clear(
        prev_uuid=prev_uuid, after=clear_started_at,
    )
    if not cleared:
        # Best-effort warning. The kickoff token still uniquely identifies
        # the post-/clear session if /clear processed but our probe missed it.
        logger.warning(
            "otto checkpoint: /clear readiness probe timed out for slot %s on #%s; "
            "proceeding with re-dispatch — inspect %s if the resumed session "
            "looks contaminated",
            slot, issue_num, CLAUDE_PROJECT_DIR,
        )

    _dispatch_resume(
        num=issue_num, slot=slot, checkpoint_path=ckpt_path,
        backend=backend, by_pane=caller,
    )

    log.append(
        cmd="checkpoint",
        args={
            "slot": slot, "issue_num": issue_num,
            "checkpoint_path": str(ckpt_path),
            "checkpoint_token": checkpoint_token,
            "ctx_pct": reading.pct if reading else None,
        },
        result={
            "status": "ok",
            "checkpoint_count": cnt + 1,
            "cleared": cleared,
        },
        by_pane=caller,
    )
