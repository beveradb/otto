"""Rule: capture each active worker's pane text, classify it, and act.

Workspace#436. The pre-existing ``detect_stuck`` rule keys off the
Claude session JSONL — it fires when the transcript file has been silent
past ``OTTO_DAEMON_STUCK_MINUTES``. That misses the failure mode the
issue is named after: the harness is paused for a TUI overlay
(permission classifier, survey, auto-update modal), the assistant's
last JSONL line says ``stop_reason=tool_use``, and to the JSONL-only
state machine the worker looks like it's running a slow tool. The
visible pane is wedged.

This rule fills the gap. Every tick (default 60s) we capture each active
worker's pane via the backend, classify it through
``otto.pane_content.classify``, and:

* If the classification carries an auto-resolution (``safe_response`` or
  ``safe_keystroke``) → emit an ``AutoResolveContentBlockAction`` **on
  the second consecutive tick** (workspace#859 activity gate; see below).
  The apply layer sends the keystroke; on the next tick the pane is
  back to ``BlockKind.NONE`` and the fingerprint drops out.
* If the classification has no auto-resolution (permission classifier,
  unknown overlay) → emit a ``ContentBlockPushbulletAction``. The first
  detection always fires; subsequent ticks dedup against the prior
  tick's detail entry. (Pushes are non-destructive so they do not need
  the activity gate.)

Workspace#553 fixes three compounding bugs in the original
implementation:

1. The JSONL-mtime liveness gate (skip workers whose transcript was
   touched in the last 60s) was unsound: Claude Code streams partial
   messages and tool-result deltas every few seconds even while the
   harness is wedged on a TUI overlay. The skip fired every tick of
   the 1h29m wedge in the workspace#553 incident. We now capture the
   pane every tick unconditionally and use the **pane-content
   fingerprint** as the liveness signal — if the captured fingerprint
   has CHANGED since the last tick, we treat that as genuine progress
   and suppress this tick's action.

2. No re-escalation when a block persisted past the first push.
   Per-fingerprint dedup suppressed every tick after the initial
   detection. We now ladder re-escalations at **30min, 1h, 2h, 4h**
   (capped — beyond 4h further pushes are noise). Each ladder rung
   emits a fresh ``ContentBlockPushbulletAction`` with
   ``re_escalation_age_s`` set; the apply layer titles it
   "Still blocked: <Nh>+" so Alice sees the persistence directly.

3. The journal entry's ``content_blocks`` field carried only opaque
   fingerprint strings, so ``otto summary --json`` couldn't surface
   block age to the manager loop. We now write a structured
   ``content_blocks_detail`` field — list of dicts with ``slot``,
   ``issue_num``, ``kind``, ``fingerprint``, ``first_seen_at``,
   ``first_seen_ts``, ``last_pushed_threshold_s``, ``pane_fingerprint``.
   The legacy ``content_blocks`` (sorted fingerprint list) is still
   written for one release for backward compat with anything reading
   the older shape.

Workspace#859 adds an **activity gate on auto-resolve actions**.
Pre-fix the rule emitted ``AutoResolveContentBlockAction`` immediately
on first detection. The workspace#744 incident showed this can fire
on a transient overlay (claude's bottom-of-pane ``Tip:`` line that
renders for ~1s during a tool call) and send Escape into a working
session, cancelling the in-flight Bash. Post-fix the auto-resolve is
deferred by one tick: the same pane-content fingerprint must persist
across two consecutive ticks (~60s of pane stability) before the
keystroke is sent. Detail dicts gain an ``auto_resolve_emitted`` bool
so the action fires at most once per fingerprint. Pushbullet emissions
remain immediate — pinging Alice is non-destructive.

Same exemption set as ``detect_stuck``:

* ghost panes (the ghost rule handles them);
* ``manual`` workers (operator-driven, daemon stays out);
* slots in ``awaiting_review_slots`` (workspace#207 carve-out for
  workers paused at an autonomy checkpoint — those are intentionally
  waiting on Alice's ``/approve`` and the pane content might match an
  "approval-needed" prompt that we must NOT dismiss).

Pure-function decide() — no side effects beyond the backend's
``read_contents`` call (which is read-only). The action emission path
goes through apply.py.
"""
from __future__ import annotations

import datetime
import time
from pathlib import Path

from otto import pane_content, safe_prompts
from otto.backends.base import PaneBackend
from otto.daemon.actions import (
    AutoResolveContentBlockAction,
    ContentBlockPushbulletAction,
)

WORKER_SLOTS = ("A", "B", "C")

# Re-escalation ladder (workspace#553). When a block fingerprint has
# been continuously held past one of these thresholds, emit a fresh
# ContentBlockPushbulletAction with ``re_escalation_age_s`` so Alice
# sees the persistence even if the first push was missed. Capped at 4h
# — beyond that further pushes assume Alice is afk and are noise.
RE_ESCALATION_LADDER_S: tuple[int, ...] = (
    30 * 60,
    60 * 60,
    2 * 60 * 60,
    4 * 60 * 60,
)


def _now_iso(ts: float) -> str:
    return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).isoformat(
        timespec="seconds",
    ).replace("+00:00", "Z")


def block_fingerprint(slot: str, issue_num: int, kind: str, content_fp: str) -> str:
    """Fingerprint format used in journal-entry dedup.

    Same colon-separated shape as ``detect_stuck``'s fingerprints so
    operators reading the journal don't have to learn a second format.
    Includes the pane-content fingerprint so an overlay that changes
    text mid-block (e.g. the spinner ticking inside a permission
    classifier prompt) registers as a fresh block — defensive: better
    to push twice than to silently lose oversight.
    """
    return f"{slot}:{issue_num}:{kind}:{content_fp[:8]}"


def _next_ladder_threshold(*, age_s: int, last_pushed_threshold_s: int) -> int | None:
    """Return the next ladder threshold the block has just crossed, or None.

    A block at age ``age_s`` re-pushes for the largest threshold T in
    ``RE_ESCALATION_LADDER_S`` such that ``age_s >= T`` and
    ``T > last_pushed_threshold_s``. If no such T exists, the caller
    should NOT emit a re-push this tick.
    """
    candidate: int | None = None
    for threshold in RE_ESCALATION_LADDER_S:
        if age_s >= threshold and threshold > last_pushed_threshold_s:
            candidate = threshold
    return candidate


def _index_prior_detail(prior: list[dict]) -> dict[tuple[str, int, str], dict]:
    """Index prior tick's detail list by (slot, issue_num, kind).

    The kind is part of the key so a slot whose block KIND changed
    mid-flight (rare: e.g. permission-classifier replaced by survey)
    starts a fresh first_seen_at — that's the conservative call given
    the new overlay genuinely is a new block.
    """
    out: dict[tuple[str, int, str], dict] = {}
    for entry in prior:
        try:
            key = (entry["slot"], int(entry["issue_num"]), entry["kind"])
        except (KeyError, ValueError, TypeError):
            continue
        out[key] = entry
    return out


def decide(
    *,
    state: dict,
    backend: PaneBackend | None,
    catalog: safe_prompts.Catalog,
    claude_dir: Path | None = None,  # unused since workspace#553; kept for callsite compat
    live_uuids: set[str],
    previously_blocked_detail: list[dict] | None = None,
    awaiting_review_slots: set[str] | None = None,
    now: float | None = None,
) -> tuple[list, list[dict]]:
    """Returns ``(new_actions, current_blocked_detail)``.

    See module docstring for semantics. ``backend=None`` (e.g. when
    ``detect_backend()`` raised ``NoSupportedBackend`` upstream) yields
    no actions and an empty detail list — the rule is read-pane-only,
    so without a backend it's a no-op.

    Each entry in the returned ``current_blocked_detail`` list:

    .. code-block:: python

        {
            "fingerprint": "C:512:permission-classifier:abc12345",
            "slot": "C",
            "issue_num": 512,
            "kind": "permission-classifier",
            "first_seen_at": "2026-04-30T01:32:14Z",
            "first_seen_ts": 1714431134.0,
            "last_pushed_threshold_s": 0,  # 0/1800/3600/7200/14400 as ladder advances
            "pane_fingerprint": "abc123def456",  # for next tick's liveness comparison
            "auto_resolve_emitted": False,  # workspace#859 — flips True after activity-gated emission
        }
    """
    previously_blocked_detail = previously_blocked_detail or []
    awaiting_review_slots = awaiting_review_slots or set()
    now = now if now is not None else time.time()

    actions: list = []
    current_detail: list[dict] = []

    if backend is None:
        return actions, current_detail

    panes = state.get("panes", {})
    active = state.get("active_workers", {}) or {}
    prior_index = _index_prior_detail(previously_blocked_detail)

    for slot in WORKER_SLOTS:
        if slot not in panes:
            continue
        iterm_uuid = panes[slot].get("iterm_session_uuid")
        if iterm_uuid not in live_uuids:
            continue  # ghost — skip, ghost rule handles it
        worker = active.get(slot)
        if worker is None:
            continue  # idle
        if worker.get("manual"):
            continue
        # workspace#207 — paused review workers are intentionally silent, so
        # we don't push for them. workspace#1381 narrows this: a
        # session-quality SURVEY_OVERLAY on a paused pr-review/plan-review
        # worker is exactly the wedge that blocks its /approve poll loop, and
        # dismissing it (send "0") is safe + non-destructive. So we still
        # classify review slots and allow ONLY the survey auto-resolve — never
        # a Pushbullet (the ladder push is suppressed for review slots below).
        review_slot = slot in awaiting_review_slots

        try:
            pane_text = backend.read_contents(iterm_uuid)
        except Exception:
            # Pane reads are best-effort — a transient backend error
            # shouldn't crash the tick. Log nothing here; the daemon's
            # tick-level error wrapper records it.
            continue
        if not isinstance(pane_text, str):
            # A misbehaving backend stub (Mock, None, bytes-on-Windows
            # subprocess) shouldn't crash the rule. The pane is by
            # definition unreadable here so we skip it without
            # classification.
            continue

        c = pane_content.classify(pane_text, catalog=catalog)
        if review_slot and c.kind != pane_content.BlockKind.SURVEY_OVERLAY:
            # workspace#207 — stay out of paused review workers for every
            # block kind EXCEPT the survey overlay (workspace#1381).
            continue
        if c.kind == pane_content.BlockKind.NONE:
            # No block. The pane is either showing a busy status line
            # (genuine progress) or normal scrollback. Drop any prior
            # detail entry for this slot — recovery is implicit by
            # absence in current_detail.
            continue

        issue_num = worker["issue_num"]
        kind_value = c.kind.value
        prior = prior_index.get((slot, int(issue_num), kind_value))

        # Pane-content-fingerprint liveness (workspace#553). If the
        # pane fingerprint has CHANGED since the prior tick while the
        # block kind stayed the same, treat that as genuine progress
        # signal — the worker is doing something. Suppress this tick's
        # action AND drop the slot from current_detail; the next tick
        # will re-detect freshly if the new pane content is still a
        # block. Without this gate we'd false-positive on overlays
        # whose text shifts mid-render (status text inside the box,
        # transient typing indicators).
        if prior is not None and prior.get("pane_fingerprint") != c.fingerprint:
            continue

        fp_str = block_fingerprint(
            slot=slot,
            issue_num=issue_num,
            kind=kind_value,
            content_fp=c.fingerprint,
        )

        if prior is None:
            # Fresh block — record only. AutoResolveContentBlockAction is
            # DEFERRED by one tick (workspace#859): a transient pane
            # overlay (e.g. claude's `Tip:` line that renders briefly
            # during a tool call) can match the classifier on a single
            # tick. Emitting Escape on first detection sent the keystroke
            # into a working session in the workspace#744 incident.
            # Defer one tick: the held-block path below verifies the
            # same pane fingerprint persists (line 245 already drops the
            # detail when the fingerprint changes), and only THEN emits
            # the auto-resolve action. Pushbullet emissions stay
            # immediate — pinging Alice is non-destructive.
            detail = {
                "fingerprint": fp_str,
                "slot": slot,
                "issue_num": issue_num,
                "kind": kind_value,
                "first_seen_at": _now_iso(now),
                "first_seen_ts": now,
                "last_pushed_threshold_s": 0,
                "pane_fingerprint": c.fingerprint,
                "auto_resolve_emitted": False,
            }
            current_detail.append(detail)

            if not (c.safe_response or c.safe_keystroke):
                actions.append(ContentBlockPushbulletAction(
                    slot=slot,
                    issue_num=issue_num,
                    kind=kind_value,
                    fingerprint=fp_str,
                    pane_tail=c.pane_tail,
                ))
            continue

        # Held block — apply the ladder. Carry forward the prior's
        # first_seen_at and last_pushed_threshold_s; recompute age and
        # check the ladder.
        first_seen_ts = float(prior.get("first_seen_ts") or now)
        first_seen_at_iso = prior.get("first_seen_at") or _now_iso(first_seen_ts)
        last_pushed = int(prior.get("last_pushed_threshold_s") or 0)
        prior_emitted = bool(prior.get("auto_resolve_emitted", False))
        age_s = max(0, int(now - first_seen_ts))
        next_threshold = _next_ladder_threshold(
            age_s=age_s, last_pushed_threshold_s=last_pushed,
        )

        # Activity gate (workspace#859): emit AutoResolveContentBlockAction
        # on the first held tick — by reaching this branch the pane
        # fingerprint has remained stable across two consecutive ticks
        # (line 245 drops the detail when the fingerprint changes), so
        # the overlay is real and not a transient render artifact. Fire
        # at most once per fingerprint; ladder pushes handle persistence.
        emit_auto_resolve = (
            (c.safe_response or c.safe_keystroke) and not prior_emitted
        )
        auto_resolve_emitted_now = prior_emitted or emit_auto_resolve

        detail = {
            "fingerprint": fp_str,
            "slot": slot,
            "issue_num": issue_num,
            "kind": kind_value,
            "first_seen_at": first_seen_at_iso,
            "first_seen_ts": first_seen_ts,
            "last_pushed_threshold_s": (
                next_threshold if next_threshold is not None else last_pushed
            ),
            "pane_fingerprint": c.fingerprint,
            "auto_resolve_emitted": auto_resolve_emitted_now,
        }
        current_detail.append(detail)

        if emit_auto_resolve:
            actions.append(AutoResolveContentBlockAction(
                slot=slot,
                issue_num=issue_num,
                kind=kind_value,
                fingerprint=fp_str,
                pattern_id=c.matched_pattern_id,
                safe_response=c.safe_response,
                safe_keystroke=c.safe_keystroke,
            ))

        if next_threshold is not None and not review_slot:
            # Ladder rung crossed — re-escalate to Alice regardless of
            # whether the block has an auto-resolve. By definition the
            # auto-resolve has been firing and failing (the same kind
            # has persisted past 30min) so escalating to a human is the
            # right call. workspace#1381 — suppressed for paused review
            # slots (workspace#207): a survey overlay there gets the silent
            # auto-resolve only, never a Pushbullet.
            actions.append(ContentBlockPushbulletAction(
                slot=slot,
                issue_num=issue_num,
                kind=kind_value,
                fingerprint=fp_str,
                pane_tail=c.pane_tail,
                re_escalation_age_s=age_s,
            ))

    return actions, current_detail
