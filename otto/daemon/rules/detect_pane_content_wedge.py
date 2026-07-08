"""Rule: a worker slot's pane content has been byte-identical past threshold.

Workspace#797 — backstop for ``detect_content_block``. The classifier
in ``otto.pane_content`` recognises a fixed set of overlay kinds
(permission classifier, survey, auto-update modal, tip overlay,
unknown framed overlay, Claude rate-limit). Anything else falls through
to ``BlockKind.NONE`` and the rule emits no action — even if the pane
is genuinely wedged.

Reference incident: 2026-05-02 / 2026-05-03 — Claude Code v2.x's
"Enable auto mode?" opt-in dialog wedged worker panes after the binary's
in-process auto-update restarted the TUI. The dialog renders inside a
box but its body ("Auto mode lets Claude handle permission prompts
automatically …") doesn't match the auto-update-modal phrases or the
permission-classifier menu pattern, so ``classify`` returned
``BlockKind.UNKNOWN_OVERLAY`` at most and the wedge persisted under the
existing fingerprint-liveness gate.

This rule is **orthogonal to ``detect_content_block``** — it doesn't
classify the content; it just checks whether the pane fingerprint has
changed across ticks. If unchanged for ``OTTO_DAEMON_PANE_WEDGE_MINUTES``
(default 60), it pushes. False-positive risk is low because a real
worker emits *some* terminal output every few seconds (spinner ticks,
tool output, status banners) — a pane that's genuinely byte-identical
for an hour is the wedge case.

Same exemption set as ``detect_stuck`` / ``detect_content_block``:

* ghost panes (the ghost rule handles them);
* ``manual`` workers (operator-driven);
* slots in ``awaiting_review_slots`` (workspace#207 autonomy
  checkpoints — those are intentionally idle on a TUI overlay matching
  "approval needed", we must NOT push at the operator about them);
* slots in ``rate_limited_slots`` (workspace#615 — the rate-limit
  banner is plain text and the pane stays unchanged for the cooldown
  window; ``detect_rate_limit`` already owns the operator signal).

Re-escalation ladder: 30 / 60 / 120 / 240 minutes. Once a wedge has
been pushed at age ≥ 30 min, a re-push fires when the held-block age
crosses each subsequent threshold. Same ladder as
``detect_content_block`` so operators see consistent re-escalation
cadence regardless of which rule caught the wedge.

The 60-min default trigger is intentionally conservative — slot A on
issue #797 captured pane content during real worker activity and saw
fingerprint shifts every couple of seconds even during quiet thinking
phases. A 1h stagnation is genuinely abnormal. Tunable via
``OTTO_DAEMON_PANE_WEDGE_MINUTES``.

Pure-function ``decide()`` — no side effects beyond the backend's
``read_contents`` call (read-only). Action emission goes through
apply.py.
"""
from __future__ import annotations

import datetime
import hashlib
import time
from typing import Iterable

from otto.backends.base import PaneBackend
from otto.daemon.actions import PaneContentWedgePushAction

WORKER_SLOTS = ("A", "B", "C")

# Re-escalation ladder (minutes converted to seconds). Once the wedge
# age crosses one of these and we haven't re-pushed at that rung yet,
# emit a fresh action so the operator sees the persistence even if the
# first push was missed. Capped at 4h — beyond that further pushes
# assume the operator is afk and are noise.
RE_ESCALATION_LADDER_S: tuple[int, ...] = (
    30 * 60,
    60 * 60,
    2 * 60 * 60,
    4 * 60 * 60,
)

# How many trailing chars of pane text feed the dedup fingerprint.
# Same window ``otto.pane_content._fingerprint`` uses, so the two
# rules' fingerprints can be cross-referenced in journal entries.
_FINGERPRINT_TAIL_CHARS = 600

# How many trailing chars to carry in the action's pane_tail body —
# the operator wants enough context to see what the pane is wedged on.
_TAIL_CARRY_CHARS = 4096


def _now_iso(ts: float) -> str:
    return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).isoformat(
        timespec="seconds",
    ).replace("+00:00", "Z")


def _pane_fingerprint(text: str) -> str:
    seed = text[-_FINGERPRINT_TAIL_CHARS:]
    return hashlib.sha256(seed.encode("utf-8", errors="replace")).hexdigest()[:16]


def _next_ladder_threshold(*, age_s: int, last_pushed_threshold_s: int) -> int | None:
    """Return the largest ladder threshold ``T`` such that
    ``age_s >= T`` and ``T > last_pushed_threshold_s``, else ``None``.
    """
    candidate: int | None = None
    for threshold in RE_ESCALATION_LADDER_S:
        if age_s >= threshold and threshold > last_pushed_threshold_s:
            candidate = threshold
    return candidate


def _index_prior_detail(prior: Iterable[dict]) -> dict[tuple[str, int], dict]:
    out: dict[tuple[str, int], dict] = {}
    for entry in prior:
        try:
            key = (entry["slot"], int(entry["issue_num"]))
        except (KeyError, ValueError, TypeError):
            continue
        out[key] = entry
    return out


def decide(
    *,
    state: dict,
    backend: PaneBackend | None,
    live_uuids: set[str],
    threshold_minutes: int = 60,
    previously_wedged_detail: list[dict] | None = None,
    awaiting_review_slots: set[str] | None = None,
    rate_limited_slots: set[str] | None = None,
    now: float | None = None,
) -> tuple[list[PaneContentWedgePushAction], list[dict]]:
    """Returns ``(new_actions, current_wedged_detail)``.

    ``current_wedged_detail`` is what's wedged right now; tick.py
    persists it as ``pane_wedge_detail`` in the next journal entry,
    which becomes ``previously_wedged_detail`` on the following tick.
    Slots whose pane fingerprint has CHANGED since the previous tick
    drop out automatically (the change is the genuine progress signal).

    Each entry in ``current_wedged_detail``:

    .. code-block:: python

        {
            "slot": "A",
            "issue_num": 797,
            "pane_fingerprint": "abc123def456",
            "first_seen_at": "2026-05-03T01:00:00Z",
            "first_seen_ts": 1714707600.0,
            "last_pushed_threshold_s": 0,  # 0/1800/3600/7200/14400 as ladder advances
        }
    """
    previously_wedged_detail = previously_wedged_detail or []
    awaiting_review_slots = awaiting_review_slots or set()
    rate_limited_slots = rate_limited_slots or set()
    now = now if now is not None else time.time()
    threshold_seconds = threshold_minutes * 60

    actions: list[PaneContentWedgePushAction] = []
    current_detail: list[dict] = []

    if backend is None:
        # No backend (tmux + iTerm2 both raised NoSupportedBackend
        # upstream). The rule is read-pane-only, so without a backend
        # it's a no-op.
        return actions, current_detail

    panes = state.get("panes", {})
    active = state.get("active_workers", {}) or {}
    prior_index = _index_prior_detail(previously_wedged_detail)

    for slot in WORKER_SLOTS:
        if slot not in panes:
            continue
        iterm_uuid = panes[slot].get("iterm_session_uuid")
        if iterm_uuid not in live_uuids:
            continue  # ghost — skip
        worker = active.get(slot)
        if worker is None:
            continue  # idle
        if worker.get("manual"):
            continue
        if slot in awaiting_review_slots:
            continue  # workspace#207 — paused at autonomy checkpoint
        if slot in rate_limited_slots:
            continue  # workspace#615 — rate-limit cooldown owns the signal

        try:
            pane_text = backend.read_contents(iterm_uuid)
        except Exception:
            # Pane reads are best-effort; tick-level wrapper logs.
            continue
        if not isinstance(pane_text, str):
            continue

        fp = _pane_fingerprint(pane_text)
        issue_num = worker["issue_num"]
        prior = prior_index.get((slot, int(issue_num)))

        if prior is None:
            # First sighting of this slot/issue combo. Record the
            # fingerprint + first_seen_ts; emit no action yet (it has
            # to be stable past the threshold first).
            current_detail.append({
                "slot": slot,
                "issue_num": issue_num,
                "pane_fingerprint": fp,
                "first_seen_at": _now_iso(now),
                "first_seen_ts": now,
                "last_pushed_threshold_s": 0,
            })
            continue

        if prior.get("pane_fingerprint") != fp:
            # Pane content changed since the prior tick — genuine
            # progress. Reset: drop the old entry, start a fresh
            # window with this tick's fingerprint as the new baseline.
            current_detail.append({
                "slot": slot,
                "issue_num": issue_num,
                "pane_fingerprint": fp,
                "first_seen_at": _now_iso(now),
                "first_seen_ts": now,
                "last_pushed_threshold_s": 0,
            })
            continue

        # Pane fingerprint stable across ticks — accumulate age. Carry
        # forward the prior's first_seen_at + last_pushed_threshold_s.
        first_seen_ts = float(prior.get("first_seen_ts") or now)
        first_seen_at_iso = prior.get("first_seen_at") or _now_iso(first_seen_ts)
        last_pushed = int(prior.get("last_pushed_threshold_s") or 0)
        age_s = max(0, int(now - first_seen_ts))

        if age_s < threshold_seconds and last_pushed == 0:
            # Below threshold and we haven't pushed yet — track the
            # held fingerprint but don't escalate.
            current_detail.append({
                "slot": slot,
                "issue_num": issue_num,
                "pane_fingerprint": fp,
                "first_seen_at": first_seen_at_iso,
                "first_seen_ts": first_seen_ts,
                "last_pushed_threshold_s": last_pushed,
            })
            continue

        # Above threshold OR already pushed at least once. Apply the
        # ladder: largest crossed-but-not-pushed-at threshold, else
        # do nothing this tick.
        next_threshold = _next_ladder_threshold(
            age_s=age_s, last_pushed_threshold_s=last_pushed,
        )
        if next_threshold is None and last_pushed == 0 and age_s >= threshold_seconds:
            # Special case: first crossing of the base threshold.
            # ``_next_ladder_threshold`` would only return a ladder rung
            # the wedge has crossed — the base threshold (60 min in the
            # default config) IS the first ladder rung when it equals
            # ``RE_ESCALATION_LADDER_S[1]`` (3600s). For other
            # threshold_minutes values we still need to fire on first
            # crossing — do that here.
            next_threshold = threshold_seconds

        new_last_pushed = (
            next_threshold if next_threshold is not None else last_pushed
        )
        current_detail.append({
            "slot": slot,
            "issue_num": issue_num,
            "pane_fingerprint": fp,
            "first_seen_at": first_seen_at_iso,
            "first_seen_ts": first_seen_ts,
            "last_pushed_threshold_s": new_last_pushed,
        })

        if next_threshold is not None:
            actions.append(PaneContentWedgePushAction(
                slot=slot,
                issue_num=issue_num,
                pane_fingerprint=fp,
                age_s=age_s,
                pane_tail=pane_text[-_TAIL_CARRY_CHARS:],
                re_escalation_age_s=age_s if last_pushed > 0 else 0,
            ))

    return actions, current_detail
