"""Wake-pipe writer for the unattended `wfm-agent` (workspace#208).

The agent reads a one-line JSON envelope per wake event from a FIFO at
``config.AGENT_WAKE_FIFO``. The daemon (and, eventually, ``wfm-web``)
write envelopes here when something happens that the manager-judgment
tier should react to.

Three rules from the design doc:

1. Writes are **non-blocking**. We open the FIFO with ``O_NONBLOCK``;
   if no reader is attached the write fails with ``BlockingIOError`` /
   ``BrokenPipeError`` and we drop the envelope on the floor (logging
   to the tick journal). The agent's heartbeat timer (PR 3) will pick
   the world back up. We never want a missing reader to block the
   daemon's tick.

2. Writes are **gated by `agent_mode`**. ``poke()`` reads
   ``state.get_agent_mode()`` and silently no-ops when mode is
   ``"attended"`` (today's default). Mode ``"unattended"`` and
   ``"both"`` enable the writer.

3. Envelopes are **bounded** in size. ``PIPE_BUF`` on Linux is 4096 B;
   anything larger risks a torn write under concurrent producers
   (wfm-web + daemon). Our envelopes are tiny by design — a few small
   string fields — and we cap them at 1024 B to leave headroom.

There are no system tests in this module that *require* a live FIFO; tests
monkeypatch ``_write_envelope`` so envelopes can be inspected as a list
without a real reader.
"""
from __future__ import annotations

import datetime
import errno
import json
import os
from pathlib import Path
from typing import Any

from otto import config, state


_MAX_ENVELOPE_BYTES = 1024
_BYPASS_MODE_GATE_SOURCES = frozenset({"wfm-web", "webhook", "manual"})


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(
        timespec="seconds",
    ).replace("+00:00", "Z")


def envelope(
    *,
    reason: str,
    source: str,
    issue_num: int | None = None,
    slot: str | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a wake envelope dict. Pure; no I/O."""
    out: dict[str, Any] = {
        "ts": _now_iso(),
        "reason": reason,
        "source": source,
    }
    if issue_num is not None:
        out["issue_num"] = issue_num
    if slot is not None:
        out["slot"] = slot
    if extra:
        out.update(extra)
    return out


def _write_envelope(env: dict[str, Any], *, fifo: Path) -> str:
    """Write one NDJSON line to the FIFO. Returns the outcome category for
    journal logging:

    - ``"written"`` — payload landed in the pipe
    - ``"no-reader"`` — FIFO exists but nothing is reading; envelope dropped
    - ``"missing-fifo"`` — FIFO doesn't exist; envelope dropped
    - ``"oversize"`` — envelope exceeded 1024 B; envelope dropped
    """
    payload = (json.dumps(env, separators=(",", ":")) + "\n").encode("utf-8")
    if len(payload) > _MAX_ENVELOPE_BYTES:
        return "oversize"
    if not fifo.exists():
        return "missing-fifo"
    try:
        # O_WRONLY|O_NONBLOCK on a FIFO with no reader returns ENXIO
        # immediately rather than blocking forever. That's the behaviour
        # we want — agent down ⇒ skip ⇒ heartbeat (PR 3) catches up later.
        fd = os.open(str(fifo), os.O_WRONLY | os.O_NONBLOCK)
    except OSError as e:
        if e.errno == errno.ENXIO:
            return "no-reader"
        # ENOENT (race with rm) → treat as missing.
        if e.errno == errno.ENOENT:
            return "missing-fifo"
        raise
    try:
        os.write(fd, payload)
    except BrokenPipeError:
        return "no-reader"
    except BlockingIOError:
        # PIPE_BUF would not fit — at our envelope size this should never
        # happen, but if a future producer flooded the pipe we'd rather
        # drop than block the daemon tick.
        return "no-reader"
    finally:
        os.close(fd)
    return "written"


def poke(
    *,
    reason: str,
    source: str,
    issue_num: int | None = None,
    slot: str | None = None,
    extra: dict[str, Any] | None = None,
    state_dict: dict[str, Any] | None = None,
    fifo: Path | None = None,
) -> dict[str, Any]:
    """Write a wake envelope to the FIFO if `agent_mode` allows.

    Returns a dict suitable for inclusion in the daemon tick journal:
    ``{"reason": ..., "source": ..., "outcome": ...}`` where outcome is
    one of ``written | no-reader | missing-fifo | oversize | gated``
    (``gated`` = agent_mode == "attended", produced no write).

    The mode-gate is bypassed when ``source`` is in
    ``_BYPASS_MODE_GATE_SOURCES`` (today: ``"wfm-web"``, ``"webhook"``,
    ``"manual"``). Rationale: an explicit user action ("hit the wake-agent
    button on the web UI") should override the global mode setting; the
    agent will refuse the tick on its own if the budget gate trips, which
    is the right failure point for cost control.
    """
    fifo = fifo or config.AGENT_WAKE_FIFO

    # Mode gate (with bypass for explicit user actions).
    if source not in _BYPASS_MODE_GATE_SOURCES:
        mode = state.get_agent_mode(state_dict)
        if mode == "attended":
            return {
                "reason": reason,
                "source": source,
                "outcome": "gated",
                "mode": mode,
            }

    env = envelope(
        reason=reason, source=source,
        issue_num=issue_num, slot=slot, extra=extra,
    )
    outcome = _write_envelope(env, fifo=fifo)
    return {
        "reason": reason,
        "source": source,
        "outcome": outcome,
    }


# ---------------------------------------------------------------------------
# Helpers used by the daemon tick to decide WHAT to poke about.
# ---------------------------------------------------------------------------


def detect_new_queue_items(
    *,
    queue: list[dict[str, Any]],
    previously_seen: set[int],
) -> tuple[list[int], set[int]]:
    """Return (newly-arrived issue numbers, current-tick set).

    Wake reason ``"new-queue-item"`` fires once per issue per appearance:
    if an issue is on the queue at tick T and not at T-1, we wake. Issues
    that linger across many ticks (queue depth > capacity) don't re-fire.

    `queue` is the union of backlog + needs-triage that
    ``dispatch_to_idle.decide`` already builds — we treat the union, not
    the two queues separately, because the agent's tick handles both.
    """
    current = {it["number"] for it in queue if "number" in it}
    new_ones = sorted(current - previously_seen)
    return new_ones, current


def detect_pane_idle_transitions(
    *,
    state_now: dict[str, Any],
    previously_idle: set[str],
) -> tuple[list[str], set[str]]:
    """Return (slots that just transitioned to idle, current-tick set).

    A "transition" = slot is idle now AND was NOT idle on the prior tick.
    We use ``state.idle_panes`` for the canonical "fully idle" definition
    (no active worker, not cooling, not pending-verify) — this is the
    same set the dispatcher considers when picking a target.
    """
    current = set(state.idle_panes(state_now))
    new_idles = sorted(current - previously_idle)
    return new_idles, current
