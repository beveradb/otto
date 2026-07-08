"""otto worker-idle — Claude Code Stop hook → cooling/pending-verify resolver.

Wired into worker sessions as a `Stop` hook. Fires when the worker's turn
fully ends (model returns control). For our use case, the FIRST Stop after
``otto complete`` is the deterministic signal that the worker has finished
its post-completion cleanup.

Behavior (post-#99):
  * Resolves slot from stdin payload's ``session_id`` (Claude session UUID)
    or from a positional argument (test/manual override).
  * If the slot is in 'cooling' state:
    - If OTTO_VERIFY_DISABLE=1: transitions cooling → idle directly (#91 path).
    - Otherwise: transitions cooling → idle-pending-verify and fork-and-
      forgets a detached `otto verify-completion <slot>` subprocess to run
      the LLM judge (#99). The judge applies the verdict (release / escalate /
      re-queue) on its own.
  * Logs every fire to ``runtime/idle-events.jsonl`` for observability.
  * Returns 0 unconditionally — Stop hooks must never break the worker.
"""
from __future__ import annotations

import datetime
import json
import subprocess
import sys
import traceback
from pathlib import Path

from otto import config, log, state, verify


IDLE_EVENTS_PATH: Path = config.RUNTIME_DIR / "idle-events.jsonl"

# Path to the otto CLI launcher; resolved relative to the package install so it
# works from any CWD. The Stop hook may run with an arbitrary `pwd`.
_OTTO_BIN: Path = config.OTTO_ROOT / "bin" / "otto"


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(
        timespec="seconds",
    ).replace("+00:00", "Z")


def _append_jsonl(entry: dict) -> None:
    IDLE_EVENTS_PATH.parent.mkdir(parents=True, exist_ok=True)
    with IDLE_EVENTS_PATH.open("a") as fh:
        fh.write(json.dumps(entry) + "\n")


def _spawn_verify_subprocess(slot: str) -> tuple[bool, str | None]:
    """Detached `otto verify-completion <slot>` subprocess. Returns (ok, error).

    Best-effort: failures don't prevent the Stop hook from returning. The
    daemon backstop will pick up stuck pending_verify slots on the next tick.

    Detachment: ``start_new_session=True`` so the subprocess survives this
    hook process exiting. stdin/stdout/stderr piped to /dev/null so the
    parent terminates immediately without waiting on file descriptors.
    """
    if not _OTTO_BIN.exists():
        return False, f"otto bin not found at {_OTTO_BIN}"
    try:
        subprocess.Popen(
            [str(_OTTO_BIN), "verify-completion", slot],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
    except OSError as e:
        return False, f"{type(e).__name__}: {e}"
    return True, None


def _resolve_slot(
    *,
    slot: str | None,
    stdin_payload: dict | None,
    current_state: dict,
) -> tuple[str | None, str | None]:
    """Same resolution order as ``otto escalate-prompt``: explicit slot wins,
    else stdin payload's session_id → state lookup."""
    claude_uuid = (stdin_payload or {}).get("session_id")
    if slot:
        if slot not in ("A", "B", "C"):
            return None, claude_uuid
        return slot, claude_uuid
    if not claude_uuid:
        return None, None
    return state.find_slot_by_claude_session_uuid(current_state, claude_uuid), claude_uuid


def process(
    *,
    slot: str | None,
    stdin_payload: dict | None,
    spawn_verify: bool = True,
) -> int:
    """Main entry. Returns 0 on all paths (best-effort hook).

    ``spawn_verify`` is a test seam — production callers leave it True so the
    detached `otto verify-completion` subprocess fires. Tests pass False to
    avoid touching the real CLI binary.
    """
    now = _now_iso()
    current_state = state.load()
    resolved_slot, claude_uuid = _resolve_slot(
        slot=slot, stdin_payload=stdin_payload, current_state=current_state,
    )

    base = {
        "ts": now,
        "slot": resolved_slot,
        "claude_session_uuid": claude_uuid,
        "result": None,
    }

    if resolved_slot is None:
        base["result"] = "unresolved"
        _append_jsonl(base)
        return 0

    was_cooling = state.is_cooling(current_state, resolved_slot)
    base["was_cooling"] = was_cooling
    base["issue_num"] = (
        current_state.get("active_workers", {}).get(resolved_slot) or {}
    ).get("issue_num")

    if not was_cooling:
        base["result"] = "no-op"
        _append_jsonl(base)
        return 0

    # Disable kill-switch — bypass the LLM judge entirely if the operator has
    # set OTTO_VERIFY_DISABLE=1. Restores #91's direct cooling → idle behavior.
    if verify.verify_disabled():
        def mutator(s):
            if state.is_cooling(s, resolved_slot):
                state.clear_cooling(s, resolved_slot)
        state.locked_update(mutator)
        base["result"] = "cooling-cleared-disabled"
        _append_jsonl(base)
        log.append(
            cmd="worker-idle",
            args={"slot": resolved_slot, "issue_num": base.get("issue_num")},
            result="cooling-cleared-disabled",
            by_pane="hook",
        )
        return 0

    # Transition cooling → pending-verify under flock (#99).
    def mutator(s):
        if state.is_cooling(s, resolved_slot):
            state.set_pending_verify(s, resolved_slot)
    state.locked_update(mutator)
    base["result"] = "pending-verify"

    # Fork-and-forget the verify subprocess. The slot stays in pending-verify
    # until the subprocess applies its verdict (or the daemon backstop runs).
    if spawn_verify:
        ok, err = _spawn_verify_subprocess(resolved_slot)
        base["verify_subprocess_spawned"] = ok
        if not ok:
            base["verify_subprocess_error"] = err

    _append_jsonl(base)
    log.append(
        cmd="worker-idle",
        args={"slot": resolved_slot, "issue_num": base.get("issue_num")},
        result="pending-verify",
        by_pane="hook",
    )
    return 0


def cli(*, slot: str | None) -> int:
    stdin_payload: dict | None = None
    try:
        if not sys.stdin.isatty():
            raw = sys.stdin.read()
            if raw.strip():
                stdin_payload = json.loads(raw)
                if not isinstance(stdin_payload, dict):
                    stdin_payload = None
    except (ValueError, json.JSONDecodeError):
        stdin_payload = None
    except Exception:  # noqa: BLE001
        stdin_payload = None

    try:
        return process(slot=slot, stdin_payload=stdin_payload)
    except Exception as e:  # noqa: BLE001 — last-resort safety net
        try:
            IDLE_EVENTS_PATH.parent.mkdir(parents=True, exist_ok=True)
            with IDLE_EVENTS_PATH.open("a") as fh:
                fh.write(json.dumps({
                    "ts": _now_iso(),
                    "result": "internal-error",
                    "error": f"{type(e).__name__}: {e}",
                    "trace": traceback.format_exc()[:1000],
                }) + "\n")
        except Exception:  # noqa: BLE001
            pass
        return 0
