"""otto summary — one-line digest for routine manager checks (issue #71).

The manager Claude session uses this in place of running ``otto status`` /
``otto queue`` / ``otto daemon status`` separately. One call → one short
line → main-context growth stays bounded.

The line begins with ``OK`` or ``ATTENTION`` so a manager can branch
deterministically without parsing the rest. Counts (queue depth,
needs-triage depth, awaiting-input depth) come from the daemon's most
recent journal entry — no fresh GH network round-trip per call. Pane
states come from the same `pane_state.infer_pane_state` used by
`otto status`, so the two stay consistent.

See ``docs/archive/2026-04-26-wfm-manager-context-discipline.plan.md``.
"""
from __future__ import annotations

import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from otto import config, pane_state, state
from otto.config import CLAUDE_PROJECT_DIR, LOG_PATH, WORKER_SLOTS


def _elapsed_human(started_iso: str) -> str:
    started = datetime.fromisoformat(started_iso.replace("Z", "+00:00"))
    delta = datetime.now(timezone.utc) - started
    secs = int(delta.total_seconds())
    if secs < 60:
        return f"{secs}s"
    if secs < 3600:
        return f"{secs // 60}m"
    return f"{secs // 3600}h{(secs % 3600) // 60}m"


def _legacy_blocks_to_stub_detail(fingerprints: list[str]) -> list[dict]:
    """Workspace#553. Synthesize stub detail dicts from old-format fingerprints.

    Used when reading a tick journal entry that predates
    workspace#553 — those entries only carry the opaque
    ``<slot>:<issue>:<kind>:<hash>`` list, no age info. We don't try to
    invent a ``first_seen_at`` we don't have; ``age_seconds`` is
    reported as ``None`` so consumers can branch on "age unknown" vs.
    "block is fresh" instead of mistaking either for the other.
    """
    out: list[dict] = []
    for fp in fingerprints:
        parts = fp.split(":", 3)
        if len(parts) < 4:
            continue
        slot, num_s, kind, _hash = parts
        try:
            issue_num = int(num_s)
        except ValueError:
            continue
        out.append({
            "slot": slot,
            "issue_num": issue_num,
            "kind": kind,
            "fingerprint": fp,
            "first_seen_at": None,
            "age_seconds": None,
            "age_human": None,
            "last_pushed_threshold_s": 0,
        })
    return out


def _format_secs_human(secs: int) -> str:
    """Compact human duration used in content-block age fields.

    Used by both the JSON detail output (``age_human``) and the human
    one-line digest's per-block reason. Mirrors ``_elapsed_human``'s
    bucketing so a manager reading the line sees the same units they'd
    see in ``otto status`` for a worker's elapsed time.
    """
    secs = max(0, int(secs))
    if secs < 60:
        return f"{secs}s"
    if secs < 3600:
        return f"{secs // 60}m"
    return f"{secs // 3600}h{(secs % 3600) // 60}m"


def _pane_state_for_slot(*, active: dict, claude_dir: Path, log_path: Path) -> tuple[str, str]:
    """Return (state_name, elapsed_human) for an active worker.

    Pulled out as a module-level helper so tests can monkeypatch it
    without going through pane_state's full file-IO path.

    Cooling / pending_verify override (workspace#921): the pure JSONL
    inference doesn't know about the slot's lifecycle flags in
    ``state.json`` — after a Stop hook lands, the transcript looks
    ``idle`` even though the slot is gated awaiting an LLM judge or a
    Stop-hook follow-on. Apply the same override that ``otto status``
    uses (commands/status.py §90-111) so the digest's per-slot tokens
    agree with status' STATE column. Reference incident: workspace#921 —
    pane C sat in ``verify-needs-attention`` for 25h while ``otto summary``
    rendered it as ``idle#921`` because this helper bypassed the override.
    """
    uuid = active.get("claude_session_uuid")
    elapsed = _elapsed_human(active["started_at"])
    if not uuid:
        return ("unknown", elapsed)
    jsonl = claude_dir / f"{uuid}.jsonl"
    ps = pane_state.infer_pane_state(
        jsonl_path=jsonl, log_path=log_path, issue_num=active["issue_num"],
    )
    inferred = ps.name

    # Cooling overrides everything: it's a deliberate post-``otto complete``
    # transient where the JSONL may still echo activity from cleanup turns.
    if active.get("cooling"):
        return ("cooling", elapsed)

    # Pending-verify is the LLM-judge gate. When a verdict has landed and is
    # not ``clean-done`` (i.e. ``needs-attention`` or ``ambiguous``), surface
    # ``verify-{verdict}`` so the manager check-in's compose_summary path
    # can escalate to ATTENTION on it.
    if active.get("pending_verify"):
        verdict = active.get("verify_decision")
        if verdict and verdict != "clean-done":
            return (f"verify-{verdict}", elapsed)
        return ("pending-verify", elapsed)

    return (inferred, elapsed)


def _format_rate_limit_countdown(reset_iso: str | None) -> str:
    """Workspace#849: render the time-until-reset for the PAUSED banner.

    ``2026-05-05T22:00:00+00:00`` (with current time at 2026-05-04T16:00 UTC)
    → ``"1d 6h"``. Past reset → ``"now"`` (the next tick will see the new
    reset window). Missing/unparseable → ``"reset time unknown"``.

    Format mirrors the sidebar's ``resets_in_human`` (`web/claude_usage_view.py`)
    so the two surfaces show the same string for the same input.
    """
    if not reset_iso:
        return "reset time unknown"
    try:
        target = datetime.fromisoformat(reset_iso.replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return "reset time unknown"
    if target.tzinfo is None:
        target = target.replace(tzinfo=timezone.utc)
    now = datetime.now(timezone.utc)
    delta = (target - now).total_seconds()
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


def _read_last_tick(log_path: Path) -> dict | None:
    """Return the most recent daemon journal entry, or None if none exists."""
    if not log_path.exists():
        return None
    last_line: str | None = None
    with open(log_path) as fh:
        for line in fh:
            if line.strip():
                last_line = line
    if not last_line:
        return None
    try:
        return json.loads(last_line)
    except json.JSONDecodeError:
        return None


def compose_summary(
    *,
    state_dict: dict[str, Any],
    daemon_running: bool,
    daemon_paused: bool,
    last_tick: dict | None,
    pane_states: dict[str, tuple[str, str]],
) -> dict[str, Any]:
    """Pure function — assemble the digest from pre-fetched data.

    Args:
        state_dict: state.json contents (panes + active_workers).
        daemon_running: whether the daemon process is alive.
        daemon_paused: whether the daemon is in soft-pause (ticks no-op).
        last_tick: the most recent daemon.jsonl entry, or None.
        pane_states: per-slot ``(state_name, elapsed_human)``. Slots
            without an active worker are omitted (rendered as ``idle``).

    Returns:
        ``{"prefix", "line", "panes", "queue_depth", "needs_triage",
        "awaiting_input", "daemon", "dispatch_paused", "ghost_panes",
        "reasons"}``. workspace#559 added ``dispatch_paused`` so the
        manager check-in skill can branch on operator-initiated pause
        without conflating it with an ATTENTION condition.
    """
    # workspace#559 — operator-toggleable dispatch pause is distinct from
    # ``daemon_paused``. ``dispatch_paused=True`` short-circuits only
    # ``dispatch_to_idle.decide()``; the rest of the daemon keeps running.
    # Read straight off state.json so we don't need a second flock.
    dispatch_paused = bool(state_dict.get("dispatch_paused", False))
    # Loud always-on overage indicator. When the operator has disabled the
    # weekly-usage dispatch gate via the /admin toggle, surface it on every
    # line (independent of prefix/queue/usage) so it can't be forgotten.
    allow_usage_overage = bool(state_dict.get("allow_usage_overage", False))
    active = state_dict.get("active_workers", {}) or {}
    panes_summary: list[dict[str, Any]] = []
    pane_tokens: list[str] = []
    attention_reasons: list[str] = []

    for slot in WORKER_SLOTS:
        a = active.get(slot)
        if not a:
            panes_summary.append({"slot": slot, "state": "idle", "issue": None, "elapsed": None})
            pane_tokens.append(f"{slot}:idle")
            continue
        st, elapsed = pane_states.get(slot, ("unknown", "?"))
        issue_num = a.get("issue_num")
        panes_summary.append({"slot": slot, "state": st, "issue": issue_num, "elapsed": elapsed})
        pane_tokens.append(f"{slot}:{st}#{issue_num}({elapsed})")
        if st in ("awaiting-input", "errored", "unknown"):
            attention_reasons.append(f"{slot} {st} on #{issue_num}")
        elif st in ("verify-needs-attention", "verify-ambiguous"):
            # Workspace#XXX — verdict-bearing pending_verify substates are
            # gated awaiting force-release / re-judge / human reply (per
            # workspace#166 push-site principle). Surface as ATTENTION so
            # the manager check-in's one-line digest catches the slot
            # *before* the 25-hour wedge from workspace#921 can recur.
            # Plain ``pending-verify`` and ``cooling`` are intentionally
            # NOT surfaced — they're normal transient states that
            # self-resolve in seconds.
            attention_reasons.append(f"{slot} {st} on #{issue_num}")

    if last_tick is not None:
        q_depth = last_tick.get("queue_depth", 0)
        nt_depth = last_tick.get("needs_triage_depth", 0)
        ai_depth = last_tick.get("awaiting_input_depth", 0)
        # workspace#506 — daemon journal entries written before this field
        # was added lack the key; default to 0 so old ticks read as "no
        # triage-blocked" rather than crashing the manager loop.
        tb_depth = last_tick.get("triage_blocked_depth", 0)
        ghosts: list[str] = list(last_tick.get("ghost_panes", []) or [])
        # workspace#436 — fingerprint shape is "<slot>:<issue>:<kind>:<hash>"
        content_blocks_legacy: list[str] = list(
            last_tick.get("content_blocks", []) or []
        )
        # workspace#553 — structured per-block detail. List of dicts:
        # ``{slot, issue_num, kind, fingerprint, first_seen_at,
        # first_seen_ts, last_pushed_threshold_s, pane_fingerprint}``.
        # Replaces the opaque-fingerprint shape for JSON consumers; the
        # legacy list above stays around as a fallback for ticks written
        # before this field was added.
        content_blocks_detail_raw: list[dict] = list(
            last_tick.get("content_blocks_detail", []) or []
        )
        q_str = str(q_depth)
        nt_str = str(nt_depth)
        ai_str = str(ai_depth)
    else:
        q_depth = nt_depth = ai_depth = tb_depth = 0
        ghosts = []
        content_blocks_legacy = []
        content_blocks_detail_raw = []
        q_str = nt_str = ai_str = "?"

    # workspace#482 — `needs-triage` is self-healing: the daemon dispatches
    # an auto-triage worker on the next tick (~30 min idle, faster when
    # active) without any human input. So a non-zero `nt_depth` is NOT a
    # human-input-required condition (per workspace#166's push-site
    # principle) and must not flip the banner / digest to ATTENTION.
    # The count is still surfaced via ``result["needs_triage"]`` and the
    # ``NT=N`` segment of the human line — visibility for transparency,
    # without the over-claim.
    # workspace#506 — `awaiting-input` and `triage-blocked` ARE
    # human-input-required: the issue cannot move forward without
    # Alice's reply on the GH thread (per workspace#166). Surface as
    # count-only reasons so the banner agrees with the
    # `dashboard-big-number-warn` card (which paints red on the same
    # condition). The pane-state-based "<slot> awaiting-input on #N"
    # reason from the per-pane loop above is additive — when both fire
    # on the same tick, both surface (different abstraction levels).
    if ai_depth > 0:
        attention_reasons.append(f"{ai_depth} awaiting-input")
    if tb_depth > 0:
        attention_reasons.append(f"{tb_depth} triage-blocked")
    if ghosts:
        attention_reasons.append(f"ghost panes {','.join(ghosts)}")
    # workspace#436 / workspace#553 — surface content-blocked panes as
    # ATTENTION so the manager check-in doesn't keep reporting them as
    # "still on N" (the workspace#389-style 6-hour silent block). When
    # the journal carries structured detail (workspace#553) we use the
    # per-block first_seen_at to render an age in the human reason; that
    # turns "C content-blocked (permission-classifier) on #512" into
    # "C content-blocked (permission-classifier) on #512 (1h29m)" —
    # qualitatively different from a block held for 90 s.
    #
    # The detail list is preferred when present. Old ticks (pre-553)
    # fall back to the opaque ``content_blocks`` fingerprint list.
    now_ts = time.time()
    content_blocks_detail: list[dict] = []
    seen_block_keys: set[tuple[str, str, str]] = set()
    if content_blocks_detail_raw:
        for entry in content_blocks_detail_raw:
            try:
                slot = str(entry["slot"])
                num = str(entry["issue_num"])
                kind = str(entry["kind"])
            except (KeyError, TypeError):
                continue
            first_ts = entry.get("first_seen_ts")
            try:
                age_seconds = max(0, int(now_ts - float(first_ts))) if first_ts else 0
            except (TypeError, ValueError):
                age_seconds = 0
            age_human = _format_secs_human(age_seconds)
            detail_out = {
                "slot": slot,
                "issue_num": entry.get("issue_num"),
                "kind": kind,
                "fingerprint": entry.get("fingerprint"),
                "first_seen_at": entry.get("first_seen_at"),
                "age_seconds": age_seconds,
                "age_human": age_human,
                "last_pushed_threshold_s": entry.get(
                    "last_pushed_threshold_s", 0,
                ) or 0,
            }
            content_blocks_detail.append(detail_out)
            key = (slot, num, kind)
            if key in seen_block_keys:
                continue
            seen_block_keys.add(key)
            attention_reasons.append(
                f"{slot} content-blocked ({kind}) on #{num} ({age_human})"
            )
    else:
        # Legacy path — opaque fingerprint, no age info.
        for fp in content_blocks_legacy:
            parts = fp.split(":", 3)
            if len(parts) < 3:
                continue
            slot, num, kind = parts[0], parts[1], parts[2]
            key = (slot, num, kind)
            if key in seen_block_keys:
                continue
            seen_block_keys.add(key)
            attention_reasons.append(
                f"{slot} content-blocked ({kind}) on #{num}"
            )

    if not daemon_running:
        daemon_word = "stopped"
        attention_reasons.append("daemon stopped")
    elif daemon_paused:
        daemon_word = "paused"
    else:
        daemon_word = "running"

    if last_tick is None and not daemon_running:
        # Daemon never ran; counts are unknown; that's an ATTENTION on its own.
        attention_reasons.append("no daemon journal")

    # workspace#849 — pre-dispatch rate-limit admission gate. The daemon
    # writes ``rate_limit_pause`` into each tick's journal entry; we read
    # it here to decide between OK and the new PAUSED tri-state value.
    # PAUSED ONLY fires when there's actually work being held back —
    # (active + dispatchable queue depth > 0). If the gate is active but
    # nothing's queued, the system isn't blocking anything, so OK still
    # applies. ATTENTION wins over PAUSED — a wedged worker needs to
    # surface red regardless of admission state.
    rate_limit_pause = (last_tick or {}).get("rate_limit_pause") or {}
    rate_limit_active = bool(rate_limit_pause.get("active"))
    queue_pending = (q_depth + nt_depth) > 0

    paused_reason: str | None = None
    if rate_limit_active and queue_pending:
        pct = rate_limit_pause.get("all_models_pct")
        threshold = rate_limit_pause.get("threshold_pct")
        reset_iso = rate_limit_pause.get("reset_at")
        countdown = _format_rate_limit_countdown(reset_iso)
        pct_s = f"{pct:.0f}%" if isinstance(pct, (int, float)) else "?"
        threshold_s = f"{threshold:.0f}%" if isinstance(threshold, (int, float)) else "?"
        paused_reason = (
            f"Claude weekly limit at {pct_s} ≥ {threshold_s} "
            f"— all workers idle until reset ({countdown})"
        )

    if attention_reasons:
        prefix = "ATTENTION"
    elif paused_reason is not None:
        prefix = "PAUSED"
    else:
        prefix = "OK"

    panes_part = " ".join(pane_tokens)
    counts_part = f"Q={q_str} NT={nt_str} AI={ai_str}"
    daemon_part = f"daemon={daemon_word}"
    # workspace#559 — when dispatch is paused (operator-initiated), insert
    # a PAUSED-DISPATCH token between the daemon part and the OK/reason tail.
    # Deliberately NOT an attention reason — this is a deliberate operator
    # action, not a stuck condition. Manager check-in reads this token to
    # know "do not push for backlog growth, the human turned this off".
    pause_part = "PAUSED-DISPATCH | " if dispatch_paused else ""
    # Loud always-on overage token, prepended to ``pause_part`` so it shows on
    # every prefix (OK/PAUSED/ATTENTION). Empty when off → no-op for existing
    # off-state line assertions.
    overage_part = "OVERAGE-ON | " if allow_usage_overage else ""
    if prefix == "OK":
        line = f"{panes_part} | {counts_part} | {daemon_part} | {overage_part}{pause_part}OK"
    elif prefix == "PAUSED":
        # workspace#849 — distinct line shape so manager-Claude can branch
        # on the prefix word without parsing the reasons. Same structure as
        # ATTENTION (one human reason after the daemon part) so existing
        # consumers that just split on " | " keep working.
        line = (
            f"PAUSED: {panes_part} | {counts_part} | {daemon_part} | "
            f"{overage_part}{pause_part}{paused_reason}"
        )
    else:
        reason_text = "; ".join(attention_reasons)
        line = (
            f"ATTENTION: {panes_part} | {counts_part} | {daemon_part} | "
            f"{overage_part}{pause_part}{reason_text}"
        )
        # Keep the line under 200 chars even with many reasons — truncate gracefully.
        if len(line) > 200:
            head = (
                f"ATTENTION: {panes_part} | {counts_part} | {daemon_part} | "
                f"{overage_part}{pause_part}"
            )
            budget = 200 - len(head) - 1  # -1 for ellipsis
            line = head + reason_text[: max(0, budget)] + "…"

    return {
        "prefix": prefix,
        "line": line,
        "panes": panes_summary,
        "queue_depth": q_depth if last_tick else None,
        "needs_triage": nt_depth if last_tick else None,
        "awaiting_input": ai_depth if last_tick else None,
        # workspace#506 — symmetric with `awaiting_input` so dashboard
        # consumers (e.g. a future manager-card TB badge) can read the
        # count without re-querying GH.
        "triage_blocked": tb_depth if last_tick else None,
        "daemon": daemon_word,
        # workspace#559 — operator-toggleable dispatch pause. Distinct from
        # ``daemon`` (which reflects ``daemon_enabled``). Manager skill
        # branches on this to suppress backlog-growth pushes when paused.
        "dispatch_paused": dispatch_paused,
        "dispatch_paused_at": state_dict.get("dispatch_paused_at"),
        "dispatch_paused_by": state_dict.get("dispatch_paused_by"),
        # Allow-usage-overage toggle — surfaced so the web dashboard can
        # render a loud always-on banner (mirrors dispatch_paused).
        "allow_usage_overage": allow_usage_overage,
        "allow_usage_overage_at": state_dict.get("allow_usage_overage_at"),
        "allow_usage_overage_by": state_dict.get("allow_usage_overage_by"),
        "ghost_panes": ghosts,
        # workspace#553 — structured per-block detail with age info. The
        # field name stays ``content_blocks`` (the JSON shape is what
        # changed) so the manager `/wfm-check-in` JSON consumer can
        # branch on `content_blocks: []` ↔ `content_blocks: [{...}]`
        # without renaming. For ticks predating workspace#553 (no detail
        # field) we fall back to building stub entries from the legacy
        # opaque-fingerprint list so the shape stays consistent.
        "content_blocks": (
            content_blocks_detail
            if content_blocks_detail
            else _legacy_blocks_to_stub_detail(content_blocks_legacy)
        ),
        # Always surface the legacy list verbatim under its own key — a
        # belt-and-braces alias for any pre-553 dashboard reading the
        # opaque-fingerprint shape directly.
        "content_block_fingerprints": content_blocks_legacy,
        # workspace#849 — banner reasons. ATTENTION fans out the full
        # ``attention_reasons`` list (red wins). PAUSED renders the single
        # rate-limit reason so the dashboard's ``banner-reasons`` block has
        # something to render. OK has no reasons.
        "reasons": (
            attention_reasons
            if prefix == "ATTENTION"
            else ([paused_reason] if prefix == "PAUSED" and paused_reason else [])
        ),
    }


def summary(*, json_output: bool = False) -> None:
    """Print the digest to stdout. One line for human, JSON when --json."""
    s = state.load()

    # Daemon status without importing the heavy daemon module.
    pid_path = config.DAEMON_PID_PATH
    daemon_running = False
    if pid_path.exists():
        try:
            pid = int(pid_path.read_text().strip())
            try:
                import os
                os.kill(pid, 0)
                daemon_running = True
            except (ProcessLookupError, PermissionError):
                daemon_running = False
        except (ValueError, OSError):
            daemon_running = False
    daemon_paused = not s.get("daemon_enabled", True)

    last_tick = _read_last_tick(config.DAEMON_LOG_PATH)

    pane_states_by_slot: dict[str, tuple[str, str]] = {}
    active = s.get("active_workers", {}) or {}
    for slot in WORKER_SLOTS:
        a = active.get(slot)
        if not a:
            continue
        pane_states_by_slot[slot] = _pane_state_for_slot(
            active=a, claude_dir=CLAUDE_PROJECT_DIR, log_path=LOG_PATH,
        )

    result = compose_summary(
        state_dict=s,
        daemon_running=daemon_running,
        daemon_paused=daemon_paused,
        last_tick=last_tick,
        pane_states=pane_states_by_slot,
    )

    if json_output:
        json.dump(result, sys.stdout, indent=2)
        sys.stdout.write("\n")
    else:
        print(result["line"])
