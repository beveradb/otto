"""otto status — overview of all panes and active workers."""
from __future__ import annotations

import json
import sys
from datetime import datetime, timezone

from otto import context, pane_state, state
from otto.commands.tail import _read_last_assistant_text
from otto.config import CLAUDE_PROJECT_DIR, LOG_PATH, WORKER_SLOTS


class StatusError(RuntimeError):
    pass


def _elapsed_human(started_iso: str) -> str:
    started = datetime.fromisoformat(started_iso.replace("Z", "+00:00"))
    delta = datetime.now(timezone.utc) - started
    secs = int(delta.total_seconds())
    if secs < 60:
        return f"{secs}s"
    if secs < 3600:
        return f"{secs // 60}m"
    return f"{secs // 3600}h{(secs % 3600) // 60}m"


def _ctx_max_human(ctx_max: int) -> str:
    """Render ``1000000`` as ``1M``, ``200000`` as ``200k``, etc."""
    if ctx_max >= 1_000_000 and ctx_max % 1_000_000 == 0:
        return f"{ctx_max // 1_000_000}M"
    if ctx_max >= 1_000 and ctx_max % 1_000 == 0:
        return f"{ctx_max // 1_000}k"
    return str(ctx_max)


def _ctx_text(reading: context.ContextReading | None) -> str:
    """Render the CONTEXT column cell. ``⚠`` flags above-threshold readings."""
    if reading is None:
        return "-"
    pct_str = f"{reading.pct:.0f}%"
    suffix = " ⚠" if context.is_above_threshold(reading) else ""
    return f"{pct_str} / {_ctx_max_human(reading.max)}{suffix}"


def status(*, slot: str = "all", json_output: bool = False) -> None:
    s = state.load()
    if slot != "all" and slot not in WORKER_SLOTS:
        raise StatusError(f"unknown slot {slot!r}; use 'all' or one of {WORKER_SLOTS}")

    slots_to_show = WORKER_SLOTS if slot == "all" else (slot,)
    workers_data: dict[str, dict | None] = {}
    for sl in slots_to_show:
        active = s.get("active_workers", {}).get(sl)
        if not active:
            workers_data[sl] = None
            continue
        uuid = active.get("claude_session_uuid")
        last_text = ""
        ctx_reading: context.ContextReading | None = None
        # Issue #32: infer the pane state (running/awaiting-input/idle/
        # errored/completed) from the JSONL transcript + audit log so the
        # manager (and the Phase-2 daemon, #29) can decide what to do.
        if uuid:
            jsonl = CLAUDE_PROJECT_DIR / f"{uuid}.jsonl"
            last_text = _read_last_assistant_text(jsonl, max_chars=200)
            ps = pane_state.infer_pane_state(
                jsonl_path=jsonl,
                log_path=LOG_PATH,
                issue_num=active["issue_num"],
            )
            # Issue #70: read the API-returned usage from the JSONL so the
            # manager + daemon can rotate before the worker degrades. None when
            # the session has no assistant turn with usage yet.
            ctx_reading = context.read_context(jsonl)
        else:
            # Slot has been claimed but the session UUID never landed (#37
            # capture failure). Surface that explicitly.
            ps = pane_state.PaneState(name="unknown", reason="no claude_session_uuid recorded")
        # Issue #91: cooling overrides the inferred state. The slot is in a
        # transitional period after `otto complete` and before the Stop hook
        # advances it to idle. The inferred state may be misleading (e.g. the
        # JSONL still shows recent activity from post-completion cleanup).
        if active.get("cooling"):
            ps = pane_state.PaneState(
                name="cooling",
                reason=f"cooling since {active.get('cooling_started_at', '?')}",
                last_assistant_age_s=ps.last_assistant_age_s,
            )
        # Issue #99: pending-verify is the post-cooling state where the LLM
        # judge still needs to classify whether the worker session ended
        # cleanly. Slot is NOT yet idle.
        elif active.get("pending_verify"):
            verdict = active.get("verify_decision")
            if verdict and verdict != "clean-done":
                # Recorded judge verdict that's not clean-done (needs-attention
                # or ambiguous) — surface that explicitly so the operator sees
                # why the slot hasn't been released.
                state_name = f"verify-{verdict}"
                reason = f"{verdict}: {active.get('verify_reasoning', '?')}"
            else:
                state_name = "pending-verify"
                reason = (
                    f"pending-verify since "
                    f"{active.get('pending_verify_started_at', '?')}"
                )
            ps = pane_state.PaneState(
                name=state_name,
                reason=reason,
                last_assistant_age_s=ps.last_assistant_age_s,
            )
        workers_data[sl] = {
            "issue_num": active["issue_num"],
            "issue_title": active["issue_title"],
            "started_at": active["started_at"],
            "elapsed": _elapsed_human(active["started_at"]),
            "claude_session_uuid": uuid,
            "last_assistant_snippet": last_text.strip()[-200:],
            "state": ps.name,
            "state_reason": ps.reason,
            "last_assistant_age_s": ps.last_assistant_age_s,
            "ctx_used": ctx_reading.used if ctx_reading else None,
            "ctx_max": ctx_reading.max if ctx_reading else None,
            "ctx_pct": round(ctx_reading.pct, 1) if ctx_reading else None,
            "ctx_model": ctx_reading.model if ctx_reading else None,
            "ctx_above_threshold": context.is_above_threshold(ctx_reading),
        }

    if json_output:
        json.dump({"workers": workers_data}, sys.stdout, indent=2)
        sys.stdout.write("\n")
        return

    # Human output: SLOT STATE ISSUE ELAPSED CONTEXT TITLE LATEST
    print(
        f"{'SLOT':<6} {'STATE':<16} {'ISSUE':<8} {'ELAPSED':<10} "
        f"{'CONTEXT':<13} {'TITLE':<40} LATEST"
    )
    for sl in slots_to_show:
        w = workers_data[sl]
        if not w:
            print(f"{sl:<6} {'(idle)':<16}")
            continue
        snippet = (w["last_assistant_snippet"] or "").replace("\n", " ")[:60]
        # Reconstruct a ContextReading-shaped object for _ctx_text. We could
        # cache it above, but this keeps the rendering pure-data and means
        # tests that monkeypatch workers_data directly still work.
        if w["ctx_used"] is not None and w["ctx_max"]:
            cr = context.ContextReading(
                used=w["ctx_used"], max=w["ctx_max"], pct=w["ctx_pct"] or 0.0,
                model=w["ctx_model"], fresh_as_of=0.0,
            )
            ctx_cell = _ctx_text(cr)
        else:
            ctx_cell = _ctx_text(None)
        print(
            f"{sl:<6} {w['state']:<16} #{w['issue_num']:<7} "
            f"{w['elapsed']:<10} {ctx_cell:<13} {w['issue_title'][:40]:<40} {snippet}"
        )
