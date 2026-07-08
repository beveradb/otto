"""Rule: scan ``runtime/archive-*.metadata.json`` for sidecars left in
``archive_status: "deferred"`` and propose ``ArchiveAndClearAction`` when
the next-attempt window has elapsed.

Issue #211 — backstop for the inline retry budget. The inline path in
``otto.commands.archive_and_clear.archive_and_clear()`` retries once with a
2s backoff and then leaves the sidecar in ``archive_status: "deferred"``.
This rule is what gets it back to ``"ok"`` (or, after three failed
backstop attempts, to terminal ``"abandoned"`` with a single Pushbullet).

Pure decision function: glob + parse + filter, no side effects. The apply
layer translates each ``ArchiveAndClearAction`` into a call to
``archive_and_clear.retry_deferred_archive(metadata_path)``, which is the
only place the upload + Pushbullet side effects live.

Files without an ``archive_status`` field at all are inline-OK successes
from the legacy path (the field is only written by the deferred branch);
those are skipped. Terminal states (``"ok"``, ``"abandoned"``) are also
skipped — the rule re-fires exactly until the file lands in a terminal
state, then stops.
"""
from __future__ import annotations

import datetime
import json
import time
from pathlib import Path

from otto.daemon.actions import ArchiveAndClearAction


def _parse_iso(ts: str | None) -> float | None:
    """Parse an ISO-8601 ``...Z`` timestamp to a UTC unix epoch.

    Returns ``None`` for missing/unparseable values so the caller skips the
    file rather than firing immediately on bad data.
    """
    if not ts:
        return None
    try:
        return datetime.datetime.fromisoformat(
            ts.replace("Z", "+00:00")
        ).timestamp()
    except (TypeError, ValueError):
        return None


def decide(
    *,
    runtime_dir: Path,
    now: float | None = None,
) -> list[ArchiveAndClearAction]:
    """One ``ArchiveAndClearAction`` per due-and-deferred sidecar.

    Args:
        runtime_dir: where the sidecars live (``config.RUNTIME_DIR`` in prod).
        now: optional injected wall-clock (test seam). Defaults to ``time.time()``.

    Returns the list of actions to dispatch this tick. Stable order (sorted
    by sidecar filename) so the daemon journal is reproducible across ticks.
    """
    now = now if now is not None else time.time()
    actions: list[ArchiveAndClearAction] = []
    if not runtime_dir.exists():
        return actions
    for path in sorted(runtime_dir.glob("archive-*.metadata.json")):
        try:
            meta = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            continue  # corrupt / unreadable — leave it for forensics, not retry
        if not isinstance(meta, dict):
            continue
        if meta.get("archive_status") != "deferred":
            # Either no archive_status field (inline OK), "ok" (recovered),
            # or "abandoned" (terminal). All skipped.
            continue
        next_at = _parse_iso(meta.get("archive_next_attempt_at"))
        if next_at is None or next_at > now:
            continue
        attempts_done = int(meta.get("archive_attempts_backstop") or 0)
        actions.append(ArchiveAndClearAction(
            metadata_path=str(path),
            issue_num=int(meta.get("issue_num") or 0),
            slot=str(meta.get("slot") or "?"),
            attempt=attempts_done + 1,
        ))
    return actions
