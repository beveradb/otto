"""state.json read/write — runtime registry of panes and active workers."""
from __future__ import annotations

import fcntl
import json
import os
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from otto import _engineer
from otto.config import STATE_PATH, WORKER_SLOTS

SCHEMA_VERSION = "1"


class StateError(Exception):
    """Raised on schema mismatch or corrupted state."""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def empty_state() -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "engineer": _engineer.engineer_name(),
        "manager_pane": None,
        "panes": {},
        "active_workers": {slot: None for slot in WORKER_SLOTS},
    }


def load() -> dict[str, Any]:
    if not STATE_PATH.exists():
        return empty_state()
    try:
        data = json.loads(STATE_PATH.read_text())
    except json.JSONDecodeError as e:
        raise StateError(f"state.json corrupted: {e}") from e
    if data.get("schema_version") != SCHEMA_VERSION:
        raise StateError(
            f"unknown schema_version {data.get('schema_version')!r}; "
            f"expected {SCHEMA_VERSION!r}. Run `otto setup --rebuild` to regenerate."
        )
    return data


def save(state: dict[str, Any]) -> None:
    """Plain (non-atomic, non-locked) write. Prefer save_atomic() / locked_update()."""
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")


def _lock_path() -> Path:
    """Sibling lockfile for advisory flock on state.json."""
    return STATE_PATH.parent / (STATE_PATH.name + ".lock")


@contextmanager
def state_lock():
    """Acquire an exclusive flock on the state.json sibling lockfile.

    Use as a context manager:
        with state_lock():
            ...read-modify-write block...
    """
    lock_path = _lock_path()
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(lock_path, "w")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fh, fcntl.LOCK_UN)
        fh.close()


def save_atomic(state_dict: dict[str, Any]) -> None:
    """Atomically write state.json via temp file + os.replace.

    POSIX rename(2) is atomic on the same filesystem, so concurrent readers
    see either the old file or the new — never a partial write.
    """
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.parent / f"{STATE_PATH.name}.tmp.{os.getpid()}"
    tmp.write_text(json.dumps(state_dict, indent=2, sort_keys=True) + "\n")
    os.replace(tmp, STATE_PATH)


def locked_update(mutator: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
    """Acquire flock, load, mutate, save_atomic, return the new state."""
    with state_lock():
        s = load()
        mutator(s)
        save_atomic(s)
        return s


def set_active_worker(
    state: dict[str, Any],
    slot: str,
    *,
    issue_num: int,
    issue_title: str,
    claude_session_uuid: str | None,
    kickoff_prompt_path: str | None = None,
    session_kind: str = "impl",
) -> None:
    """Claim ``slot`` for ``issue_num``.

    ``session_kind`` (issue #149) flags whether the dispatch is a normal
    implementation worker (``"impl"``, default) or a one-shot triage
    decision (``"triage"``). The kind is read by ``otto complete`` (which
    accepts ``--triage-outcome`` only for triage slots) and by
    ``otto verify-completion`` (which uses a triage-aware judging rubric so
    "no PR merged" isn't classified as needs-attention). Defaults preserve
    backwards-compat for callers that haven't migrated.
    """
    if slot not in WORKER_SLOTS:
        raise StateError(f"unknown slot {slot!r}; expected one of {WORKER_SLOTS}")
    if session_kind not in ("impl", "triage"):
        raise StateError(
            f"unknown session_kind {session_kind!r}; expected 'impl' or 'triage'"
        )
    state["active_workers"][slot] = {
        "issue_num": issue_num,
        "issue_title": issue_title,
        "claude_session_uuid": claude_session_uuid,
        "started_at": _now_iso(),
        "kickoff_prompt_path": kickoff_prompt_path,
        "session_kind": session_kind,
    }


def clear_active_worker(state: dict[str, Any], slot: str) -> None:
    """Release a worker slot, preserving its claude_session_uuid for diagnostics.

    The Claude session UUID is copied to ``panes[slot].last_claude_session_uuid``
    before the active record is nulled. This lets the next ``otto dispatch`` for
    the slot detect the post-``/clear`` JSONL by exclusion (issue #69) — the
    new file's stem differs from the preserved value.
    """
    if slot not in WORKER_SLOTS:
        raise StateError(f"unknown slot {slot!r}")
    active = state["active_workers"].get(slot)
    if active is not None:
        prev_uuid = active.get("claude_session_uuid")
        pane = state.get("panes", {}).get(slot)
        if pane is not None and prev_uuid is not None:
            pane["last_claude_session_uuid"] = prev_uuid
    state["active_workers"][slot] = None


def mark_review_paused(state: dict[str, Any], slot: str) -> bool:
    """Stamp ``review_paused_at`` on the slot's active worker (workspace#1417).

    Called by ``otto pause-mark`` when a ``{pr,plan}-review-required`` worker
    enters its review-pause block. This is the **authoritative pause-start**
    the daemon's ``pr_review_auto_release`` rule reads, so its hard cap fires
    independently of fragile transcript PR-discovery (the #1417 wedge:
    discovery failed → the cap never ran → a slot dangled ~22h).

    First-write-wins: returns ``True`` if newly stamped, ``False`` if the slot
    already carries a stamp or has no active worker. The idempotency matters —
    a worker that re-runs ``otto pause-mark`` on every poll must NOT restart the
    hard-cap clock (that would resurrect the very failure mode the stamp
    prevents). Raises ``StateError`` for an unknown slot.
    """
    if slot not in WORKER_SLOTS:
        raise StateError(f"unknown slot {slot!r}; expected one of {WORKER_SLOTS}")
    active = state["active_workers"].get(slot)
    if active is None:
        return False
    if active.get("review_paused_at"):
        return False
    active["review_paused_at"] = _now_iso()
    return True


def set_cooling(state: dict[str, Any], slot: str) -> None:
    """Mark a slot as cooling: the worker just completed but the pane still
    holds prior context. The daemon will issue /clear and transition to idle
    on a future tick (issue #91).

    The active_workers entry is preserved so we keep history (which issue the
    slot just finished) and so existing helpers that detect "busy" via a
    truthy active_workers entry continue to work.
    """
    if slot not in WORKER_SLOTS:
        raise StateError(f"unknown slot {slot!r}")
    active = state["active_workers"].get(slot)
    if active is None:
        raise StateError(
            f"slot {slot!r} has no active worker to mark as cooling"
        )
    active["cooling"] = True
    active["cooling_started_at"] = _now_iso()


def clear_cooling(state: dict[str, Any], slot: str) -> None:
    """Resolve cooling → idle (issue #91). Same diagnostics-preservation
    behavior as ``clear_active_worker``: prev claude_session_uuid is copied
    to ``panes[slot].last_claude_session_uuid`` so dispatch's #37 capture
    can exclude the now-frozen JSONL.
    """
    if slot not in WORKER_SLOTS:
        raise StateError(f"unknown slot {slot!r}")
    clear_active_worker(state, slot)


def is_cooling(state: dict[str, Any], slot: str) -> bool:
    """True iff the slot has an active worker entry whose ``cooling`` flag is set.

    Slots without an active_workers entry (idle) and slots whose cooling
    flag is False/missing (in-progress) both return False.
    """
    active = state.get("active_workers", {}).get(slot)
    if active is None:
        return False
    return bool(active.get("cooling", False))


def cooling_slots(state: dict[str, Any]) -> list[str]:
    return [slot for slot in WORKER_SLOTS if is_cooling(state, slot)]


# ---------------------------------------------------------------------------
# idle-pending-verify state (issue #99)
# ---------------------------------------------------------------------------


def set_pending_verify(state: dict[str, Any], slot: str) -> None:
    """Transition cooling → idle-pending-verify (issue #99).

    Called by the Stop hook when a cooling slot's worker finishes its turn.
    The slot is NOT yet idle: an LLM judge must classify the worker's last
    few turns as `clean-done` before the slot is released for dispatch.

    Preserves the active_workers entry (issue history + claude_session_uuid)
    so the judge can read the right transcript file. Clears the cooling flag
    because cooling and pending_verify are mutually exclusive lifecycle
    states.
    """
    if slot not in WORKER_SLOTS:
        raise StateError(f"unknown slot {slot!r}")
    active = state["active_workers"].get(slot)
    if active is None:
        raise StateError(
            f"slot {slot!r} has no active worker to mark as pending-verify"
        )
    if not active.get("cooling", False):
        raise StateError(
            f"slot {slot!r} is not cooling — set_pending_verify is only "
            f"valid as a cooling → pending-verify transition"
        )
    active["cooling"] = False
    active["pending_verify"] = True
    active["pending_verify_started_at"] = _now_iso()
    active["verify_attempts"] = active.get("verify_attempts", 0)


def clear_pending_verify(state: dict[str, Any], slot: str) -> None:
    """Resolve pending-verify → idle (judge said clean-done, or human
    force-released via ``otto advance-cooling --force``).

    Reuses ``clear_active_worker`` so the pane-registry diagnostic field
    (``last_claude_session_uuid``) is preserved for #69's exclusion logic.
    """
    if slot not in WORKER_SLOTS:
        raise StateError(f"unknown slot {slot!r}")
    clear_active_worker(state, slot)


def is_pending_verify(state: dict[str, Any], slot: str) -> bool:
    active = state.get("active_workers", {}).get(slot)
    if active is None:
        return False
    return bool(active.get("pending_verify", False))


def pending_verify_slots(state: dict[str, Any]) -> list[str]:
    return [slot for slot in WORKER_SLOTS if is_pending_verify(state, slot)]


def record_verify_decision(
    state: dict[str, Any],
    slot: str,
    *,
    decision: str,
    reasoning: str,
    evidence_quote: str,
) -> None:
    """Persist a judge verdict on a pending-verify slot WITHOUT releasing it.

    Used for `needs-attention` and `ambiguous` outcomes where the slot stays
    in pending-verify (so it doesn't accept new dispatches), but we want the
    decision visible in `otto status` and queryable for retry logic.

    For `clean-done`, callers should record + clear in the same locked update.
    """
    if slot not in WORKER_SLOTS:
        raise StateError(f"unknown slot {slot!r}")
    active = state["active_workers"].get(slot)
    if active is None:
        raise StateError(f"slot {slot!r} has no active worker to record on")
    active["verify_decision"] = decision
    active["verify_reasoning"] = reasoning
    active["verify_evidence_quote"] = evidence_quote
    active["verify_attempts"] = int(active.get("verify_attempts", 0)) + 1
    active["verify_last_at"] = _now_iso()


def record_verify_error_attempt(
    state: dict[str, Any],
    slot: str,
    *,
    error: str,
) -> None:
    """Increment ``verify_attempts`` + ``verify_last_at`` for a transient
    judge error that's being requeued for daemon-tick retry (workspace#166).

    Unlike ``record_verify_decision`` this does NOT set ``verify_decision`` /
    ``verify_reasoning`` / ``verify_evidence_quote`` because the judge never
    returned a decision — only an error. The counter increment lets the
    ``verify_pending`` daemon rule's ``max_attempts`` cap act as the budget
    backstop for non-transient errors (URLError, JSON parse, etc.) so the
    failmode push fires only after the budget is exhausted, not on every
    retryable error.
    """
    if slot not in WORKER_SLOTS:
        raise StateError(f"unknown slot {slot!r}")
    active = state["active_workers"].get(slot)
    if active is None:
        raise StateError(f"slot {slot!r} has no active worker to record on")
    active["verify_last_error"] = error or "unknown"
    active["verify_attempts"] = int(active.get("verify_attempts", 0)) + 1
    active["verify_last_at"] = _now_iso()


def get_verify_pushed_fingerprint(
    state: dict[str, Any], slot: str,
) -> str | None:
    """Return the fingerprint of the last verify-completion Pushbullet sent
    for ``slot``, or None if no push has been sent for the current active
    worker (issue #122).

    Lives inside ``active_workers[slot]`` so it's reset automatically when
    the slot is released (PR merged, force-released). The format is
    ``f"{issue_num}:{decision}"`` — see ``set_verify_pushed_fingerprint``.
    """
    active = state.get("active_workers", {}).get(slot)
    return (active or {}).get("verify_last_pushed_fingerprint")


def set_verify_pushed_fingerprint(
    state: dict[str, Any], slot: str, fingerprint: str,
) -> None:
    """Record the fingerprint of the verify-completion Pushbullet just sent
    for ``slot`` (issue #122). The dedup gate compares this on the next push
    attempt and suppresses if equal. Reset semantics fall out of
    ``clear_active_worker`` clearing the whole ``active_workers[slot]``.
    """
    if slot not in WORKER_SLOTS:
        raise StateError(f"unknown slot {slot!r}")
    active = state["active_workers"].get(slot)
    if active is None:
        return
    active["verify_last_pushed_fingerprint"] = fingerprint


def idle_panes(state: dict[str, Any]) -> list[str]:
    """Return slots that are fully idle: no active worker AND not cooling
    AND not pending-verify (issue #99).

    Cooling and pending-verify slots have an active_workers entry and so
    are excluded by the ``is None`` check anyway, but we make the intent
    explicit for callers.
    """
    return [
        slot for slot in WORKER_SLOTS
        if state["active_workers"].get(slot) is None
    ]


def register_pane(
    state: dict[str, Any],
    slot: str,
    *,
    iterm_session_uuid: str,
    name: str,
) -> None:
    record = {
        "iterm_session_uuid": iterm_session_uuid,
        "name": name,
        "registered_at": _now_iso(),
    }
    if slot == "manager":
        state["manager_pane"] = record
    else:
        if slot not in WORKER_SLOTS:
            raise StateError(f"unknown slot {slot!r}")
        state["panes"][slot] = record


def find_slot_by_session_uuid(state: dict[str, Any], session_uuid: str) -> str | None:
    """Resolve `$ITERM_SESSION_ID` → slot name."""
    if state.get("manager_pane") and state["manager_pane"]["iterm_session_uuid"] == session_uuid:
        return "manager"
    for slot, info in state.get("panes", {}).items():
        if info.get("iterm_session_uuid") == session_uuid:
            return slot
    return None


def find_slot_by_issue_num(state: dict[str, Any], issue_num: int) -> str | None:
    """Return the worker slot currently assigned to issue_num, or None if no slot owns it."""
    for slot in WORKER_SLOTS:
        active = state.get("active_workers", {}).get(slot)
        if active and active.get("issue_num") == issue_num:
            return slot
    return None


def find_slot_by_claude_session_uuid(
    state: dict[str, Any], claude_session_uuid: str
) -> str | None:
    """Resolve a Claude session UUID to a worker slot (issue #82).

    Used by the ``Notification`` hook → ``otto escalate-prompt`` flow: the hook
    payload contains the Claude session UUID (not the iTerm UUID), and we need
    to know which worker pane that session belongs to so we can capture pane
    text + route the prompt.

    Returns ``None`` for empty UUIDs, slots with no active worker, slots whose
    UUID is still being captured (None), and the manager pane — we never
    auto-handle manager prompts.
    """
    if not claude_session_uuid:
        return None
    for slot in WORKER_SLOTS:
        active = state.get("active_workers", {}).get(slot)
        if active and active.get("claude_session_uuid") == claude_session_uuid:
            return slot
    return None


def set_daemon_enabled(enabled: bool) -> None:
    """Toggle the daemon-enabled flag in state.json under flock."""
    locked_update(lambda s: s.update({"daemon_enabled": enabled}))


def set_dispatch_paused(paused: bool, *, by: str | None = None) -> dict[str, Any]:
    """Toggle the dispatch-paused flag in state.json under flock (workspace#559).

    Distinct from ``daemon_enabled``: ``daemon_enabled=False`` no-ops the
    entire tick (no content-block detection, no ghost detection, no push
    fan-out). ``dispatch_paused=True`` only short-circuits
    ``dispatch_to_idle.decide()`` so in-flight workers keep being
    monitored; the daemon just doesn't pick new backlog items.

    The ``by`` argument is the operator email (or service-token id)
    captured from CF Access — written into ``dispatch_paused_by`` so the
    audit trail in state.json + ``runtime/log.jsonl`` agrees on who
    flipped the flag.

    Returns the post-mutation state dict so callers can read back the
    persisted ``dispatch_paused_at`` without taking a second lock.
    """
    def _mutate(s: dict[str, Any]) -> None:
        s["dispatch_paused"] = paused
        if paused:
            s["dispatch_paused_at"] = _now_iso()
            s["dispatch_paused_by"] = by
        else:
            s["dispatch_paused_at"] = None
            s["dispatch_paused_by"] = None

    return locked_update(_mutate)


def set_allow_usage_overage(enabled: bool, *, by: str | None = None) -> dict[str, Any]:
    """Toggle the allow-usage-overage flag in state.json under flock.

    When ``True``, the daemon's weekly-usage dispatch gate
    (``daemon/tick.py``, default 85%) is disabled — workers keep being
    dispatched past the threshold. The operator's claude.ai monthly overage
    $ cap is the real backstop. Persists across daemon restarts and weekly
    resets (no auto-expiry); ``compose_summary`` surfaces a loud always-on
    banner so it can't be silently forgotten.

    ``by`` is the operator email (CF Access) written into
    ``allow_usage_overage_by`` for the audit trail. Mirrors
    ``set_dispatch_paused``.
    """
    def _mutate(s: dict[str, Any]) -> None:
        s["allow_usage_overage"] = enabled
        if enabled:
            s["allow_usage_overage_at"] = _now_iso()
            s["allow_usage_overage_by"] = by
        else:
            s["allow_usage_overage_at"] = None
            s["allow_usage_overage_by"] = None

    return locked_update(_mutate)


def get_allow_usage_overage(state_dict: dict[str, Any] | None = None) -> bool:
    """Read the allow-usage-overage flag. Default ``False``.

    Pass an in-memory state dict to read inside an existing flock window
    (the daemon tick) without taking a second lock. Default ``False``
    preserves today's behaviour for state files written before this flag
    existed.
    """
    s = state_dict if state_dict is not None else load()
    return bool(s.get("allow_usage_overage", False))


def get_agent_mode(state_dict: dict[str, Any] | None = None) -> str:
    """Return the current `otto daemon agent-mode` (workspace#208).

    Falls back to ``"attended"`` when the field is missing — preserves
    today's behaviour for any state.json written before this field existed
    and for fresh state files. Pass an in-memory state dict to read inside
    an existing flock window without taking a second lock.
    """
    from otto.config import AGENT_MODES, DEFAULT_AGENT_MODE
    s = state_dict if state_dict is not None else load()
    mode = s.get("agent_mode", DEFAULT_AGENT_MODE)
    if mode not in AGENT_MODES:
        # Defensive: never let a corrupted value drive behaviour. Fall back
        # to the default; the user can re-set it explicitly.
        return DEFAULT_AGENT_MODE
    return mode


def set_agent_mode(mode: str) -> None:
    """Persist `agent_mode` in state.json under flock (workspace#208)."""
    from otto.config import AGENT_MODES
    if mode not in AGENT_MODES:
        raise StateError(
            f"unknown agent_mode {mode!r}; expected one of {AGENT_MODES}"
        )
    locked_update(lambda s: s.update({"agent_mode": mode}))


def mark_manual(state_dict: dict[str, Any], slot: str, manual: bool) -> None:
    """Mark/unmark a slot's active worker as human-driven."""
    if slot not in WORKER_SLOTS:
        raise StateError(f"unknown slot {slot!r}")
    w = state_dict["active_workers"].get(slot)
    if w is None:
        raise StateError(f"slot {slot!r} has no active worker to mark")
    w["manual"] = manual
