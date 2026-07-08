"""otto release — manually release a worker slot.

Escape hatch for cases where `state.json` is out of sync with reality (e.g. a
worker was killed mid-run, `otto complete` was somehow skipped, or a previous
`otto dispatch` left a stale entry). Removes only the `active_workers[<slot>]`
record; the pane registry (`panes.<slot>`) is untouched.

Normal flow does not need this — `otto complete` auto-releases on issue close.

Issue #127: ``--force`` now ALSO triggers archive-and-clear before clearing
the slot. No path frees a slot without archival.
"""
from __future__ import annotations

import sys

from otto import log, state
from otto.backends.base import NoSupportedBackend, detect_backend
from otto.commands import archive_and_clear as archive_mod
from otto.config import WORKER_SLOTS


class ReleaseError(RuntimeError):
    pass


def _resolve_caller_pane() -> str:
    import os
    sid = os.environ.get("ITERM_SESSION_ID")
    if not sid:
        return "unknown"
    s = state.load()
    return state.find_slot_by_session_uuid(s, sid) or "unknown"


def release(*, slot: str, force: bool = False, by_pane: str | None = None) -> None:
    if slot not in WORKER_SLOTS:
        raise ReleaseError(f"unknown slot {slot!r}; expected one of {list(WORKER_SLOTS)}")

    caller = by_pane or _resolve_caller_pane()
    s = state.load()
    active = s.get("active_workers", {}).get(slot)

    if active is None:
        log.append(
            cmd="release",
            args={"slot": slot, "force": force},
            result={"status": "noop", "reason": "already-idle"},
            by_pane=caller,
        )
        print(f"slot {slot}: already idle (no-op)", file=sys.stderr)
        return

    if not force:
        raise ReleaseError(
            f"slot {slot!r} has active worker on #{active.get('issue_num')}. "
            f"Pass --force to release anyway (only do this if you know the worker "
            f"is no longer running, e.g. you killed the pane or the issue was "
            f"completed without `otto complete`)."
        )

    issue_num = active.get("issue_num")

    # Issue #127: archive + /clear BEFORE the clear_active_worker call so
    # the metadata sidecar can read active_workers[slot] for issue / uuid /
    # timestamps. archive_and_clear never raises — failures land in its
    # returned dict and surface via Pushbullet but never block release.
    backend = None
    try:
        backend = detect_backend()
    except NoSupportedBackend:
        backend = None
    # Workspace#210: when the slot's prior verdict was needs-attention or
    # ambiguous, tag the sidecar accordingly so the retro pattern-miner
    # (#209) can filter forensic archives by verdict instead of seeing
    # every force-release as the same generic event.
    release_path = archive_mod.infer_force_release_path(
        active=active, default="force-release",
    )
    archive_result = archive_mod.archive_and_clear(
        slot=slot,
        backend=backend,
        release_path=release_path,
        by_pane=caller,
        skip_clear=backend is None,
        # Workspace#861: a /clear timeout/error during a force-release
        # is operator-relevant, not a self-healing transient. The user
        # is already in an escape-hatch flow; silent degradation here
        # leaves a half-dispatched zombie pane (workspace#744 root
        # cause #5). Escalate the inner push to HUMAN_INPUT_REQUIRED.
        escalate_on_clear_timeout=True,
    )

    # Workspace#215: clear under flock with a re-check, so concurrent writers
    # (e.g. `otto complete` setting cooling=True on a different slot, or a fresh
    # dispatch claiming this slot during the archive_and_clear wait) are not
    # clobbered by a stale-snapshot writeback. Pre-fix, `state.save(s)` here
    # wrote back the dict loaded at line 41 — clobbering any flock-protected
    # mutations made during archive_and_clear's blocking work.
    def _clear_mutator(cur_state):
        cur = cur_state.get("active_workers", {}).get(slot)
        if cur is not None and cur.get("issue_num") == issue_num:
            state.clear_active_worker(cur_state, slot)
    state.locked_update(_clear_mutator)
    log.append(
        cmd="release",
        args={"slot": slot, "force": force},
        result={
            "status": "released",
            "issue_num": issue_num,
            "archive_status": archive_result.get("archive_status"),
            "clear_status": archive_result.get("clear_status"),
            "gcs_jsonl_uri": archive_result.get("gcs_jsonl_uri"),
        },
        by_pane=caller,
    )
    suffix = ""
    if archive_result.get("archive_status") == "deferred":
        suffix = " — archive deferred, see GCS error in logs"
    print(f"slot {slot}: released (was on #{issue_num}){suffix}", file=sys.stderr)
