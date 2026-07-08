"""otto escalate-prompt — Claude Code Notification → manager bridge (issue #82).

Wired in as a project-level Notification hook in ``.claude/settings.json``.
Every time a worker pauses (permission prompt, idle awaiting-input, MCP
elicitation, auth success), Claude Code invokes this command. We:

1. Resolve the slot (A/B/C) from either the positional arg or the stdin
   payload's ``session_id`` (the Claude session UUID).
2. Capture the pane's visible text via the iTerm2 backend.
3. Compute a fingerprint and dedup against recent fires (cooldown).
4. Match against the safe-prompt catalog at ``runtime/safe-prompts.yaml``.
5. Auto-handle (send the safe response in-pane) or escalate (Pushbullet
   Alice with prompt summary + slot + active issue context).
6. Append the outcome to ``runtime/prompts.jsonl`` for observability.

Hard requirement: this command is best-effort. Any internal failure must
result in exit 0 with a logged error — never break the worker.
"""
from __future__ import annotations

import datetime
import hashlib
import json
import sys
import traceback
from pathlib import Path

from otto import config, log, safe_prompts, state
from otto.backends.base import PaneBackend


PROMPTS_LOG_PATH: Path = config.RUNTIME_DIR / "prompts.jsonl"

# Workspace#446: dedup windows for the noisy log.append entries. The detailed
# entry in prompts.jsonl is unconditional — these only suppress the
# manager-tail journal line.
#
# - ``unresolved`` is keyed on ``claude_session_uuid``: a long-running orphan
#   Claude session re-fires its Notification hook every ~30 min for hours.
#   One log entry per hour per UUID is plenty to surface the orphan; tighter
#   spacing crowds out signal.
# - ``lifecycle-idle-skipped`` is keyed on ``(slot, lifecycle_state)``: the
#   Stop hook can fire dozens of times during a single pending-verify state.
#   5 min mirrors the workspace#215 ``RECENTLY_COMPLETED_WINDOW_SECONDS``.
UNRESOLVED_DEDUP_WINDOW_SECONDS = 3600.0
LIFECYCLE_IDLE_DEDUP_WINDOW_SECONDS = 300.0

# Workspace#215 defensive backstop. ``runtime/log.jsonl`` is append-only and
# untouched by any state-write path, so a recent ``cmd: complete`` entry is
# definitive evidence the slot is in the post-complete-pre-fully-released
# window — even if the cooling/pending_verify flags in state.json have been
# clobbered by a read-modify-write race elsewhere. Window matches the #215
# AC: "no `otto pause` Pushbullet fires for any slot that ran `otto complete`
# in the previous 5 minutes."
RECENTLY_COMPLETED_WINDOW_SECONDS = 300.0

# The runtime catalog is gitignored (operators tune locally). The template
# catalog is the committed default — empty at v1 because workspace#81 already
# removed the noisy 90% of permission prompts. We resolve in this order so
# the hook works out of the box on a fresh clone with zero setup steps.
SAFE_PROMPTS_RUNTIME_PATH: Path = config.RUNTIME_DIR / "safe-prompts.yaml"
SAFE_PROMPTS_TEMPLATE_PATH: Path = config.TEMPLATES_DIR / "safe-prompts.yaml"


def _resolve_catalog_path() -> Path:
    if SAFE_PROMPTS_RUNTIME_PATH.exists():
        return SAFE_PROMPTS_RUNTIME_PATH
    return SAFE_PROMPTS_TEMPLATE_PATH

# How recent (seconds) a same-fingerprint entry must be to count as a duplicate.
COOLDOWN_SECONDS = 60.0

# How much of the captured pane text to keep in the JSONL entry. The visible
# permission box is small; 2000 chars is generous and bounds disk growth.
PANE_TAIL_BYTES = 2000

# Fingerprint = sha256(slot + ":" + last 500 chars of pane text). 16 hex chars
# is plenty for cooldown collision avoidance over a 60s window with O(10)
# fires per minute worst-case.
FINGERPRINT_TAIL_CHARS = 500
FINGERPRINT_HEX_LEN = 16


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(
        timespec="seconds",
    ).replace("+00:00", "Z")


def _fingerprint(slot: str | None, pane_text: str) -> str:
    seed = f"{slot or 'null'}:{pane_text[-FINGERPRINT_TAIL_CHARS:]}"
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:FINGERPRINT_HEX_LEN]


def _read_recent_fingerprints(now_iso: str, window_s: float) -> set[str]:
    """Scan the tail of prompts.jsonl for fingerprints within ``window_s``."""
    if not PROMPTS_LOG_PATH.exists():
        return set()
    try:
        cutoff_dt = datetime.datetime.fromisoformat(now_iso.replace("Z", "+00:00"))
    except ValueError:
        return set()
    cutoff = cutoff_dt.timestamp() - window_s
    recent: set[str] = set()
    # Tail-read: 64 KB is more than enough for the last minute of fires.
    try:
        with PROMPTS_LOG_PATH.open("rb") as f:
            try:
                f.seek(-64 * 1024, 2)
            except OSError:
                f.seek(0)
            data = f.read().decode("utf-8", errors="replace")
    except OSError:
        return set()
    for line in data.splitlines()[-200:]:
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        ts_str = entry.get("ts", "")
        try:
            ts = datetime.datetime.fromisoformat(ts_str.replace("Z", "+00:00")).timestamp()
        except (TypeError, ValueError):
            continue
        if ts < cutoff:
            continue
        fp = entry.get("fingerprint")
        if fp and entry.get("result") in (
            "auto-handled",
            "escalated",
            "auto-handled-dryrun",
            "escalated-dryrun",
        ):
            recent.add(fp)
    return recent


def _append_jsonl(entry: dict) -> None:
    PROMPTS_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with PROMPTS_LOG_PATH.open("a") as fh:
        fh.write(json.dumps(entry) + "\n")


def _journal_has_recent_match(
    *, cmd: str, result: str, args_match: dict, window_s: float,
    now_iso: str,
) -> bool:
    """Workspace#446. Tail-scan ``runtime/log.jsonl`` for a recent matching
    entry and return True iff one is found within ``window_s`` seconds.

    A match means: same ``cmd``, same ``result``, and every key in
    ``args_match`` is present in the entry's ``args`` with the same value.
    Used to dedup the journal-side log.append for ``escalate-prompt``
    no-op patterns (``unresolved``, ``lifecycle-idle-skipped``); the
    forensic ``prompts.jsonl`` entry remains unconditional.

    Tail-reads the last 64 KB / 200 lines, same envelope as
    ``_recently_completed`` and ``_read_recent_fingerprints`` so the I/O
    bound is constant regardless of journal size.
    """
    if not log.LOG_PATH.exists():
        return False
    try:
        cutoff_dt = datetime.datetime.fromisoformat(
            now_iso.replace("Z", "+00:00"),
        )
    except ValueError:
        return False
    cutoff = cutoff_dt.timestamp() - window_s
    try:
        with log.LOG_PATH.open("rb") as f:
            try:
                f.seek(-64 * 1024, 2)
            except OSError:
                f.seek(0)
            data = f.read().decode("utf-8", errors="replace")
    except OSError:
        return False
    for line in data.splitlines()[-200:]:
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if entry.get("cmd") != cmd or entry.get("result") != result:
            continue
        ts_str = entry.get("ts", "")
        try:
            ts = datetime.datetime.fromisoformat(
                ts_str.replace("Z", "+00:00"),
            ).timestamp()
        except (TypeError, ValueError):
            continue
        if ts < cutoff:
            continue
        entry_args = entry.get("args") or {}
        if all(entry_args.get(k) == v for k, v in args_match.items()):
            return True
    return False


def _pushbullet(*, message: str, title: str) -> None:
    """Indirection so tests can monkeypatch without crossing the urllib boundary.

    Notification-hook escalations land here only when the prompt did NOT
    match the safe-prompts catalog — by definition the worker has paused
    waiting for a decision a human has to make (workspace#166).
    """
    from otto.commands import push as push_cmd
    push_cmd.push(
        message=message, title=title, by_pane="hook",
        reason=push_cmd.PushReason.HUMAN_INPUT_REQUIRED,
    )


def _resolve_slot(
    *,
    slot: str | None,
    stdin_payload: dict | None,
    current_state: dict,
) -> tuple[str | None, str | None]:
    """Return (resolved_slot, claude_session_uuid).

    Slot resolution order:
      1. Explicit positional ``slot`` arg (used by tests + manual triggers).
      2. Stdin payload's ``session_id`` field → state.json lookup.
      3. None — log + no-op.
    """
    claude_uuid = (stdin_payload or {}).get("session_id")
    if slot:
        if slot not in ("A", "B", "C"):
            return None, claude_uuid
        return slot, claude_uuid
    if not claude_uuid:
        return None, None
    return state.find_slot_by_claude_session_uuid(current_state, claude_uuid), claude_uuid


def _resolve_iterm_session(slot: str, current_state: dict) -> str | None:
    pane = current_state.get("panes", {}).get(slot)
    if not pane:
        return None
    return pane.get("iterm_session_uuid")


def _active_issue_num(slot: str | None, current_state: dict) -> int | None:
    if not slot:
        return None
    active = current_state.get("active_workers", {}).get(slot)
    if not active:
        return None
    return active.get("issue_num")


def _recently_completed(
    *, slot: str, issue_num: int,
    window_s: float = RECENTLY_COMPLETED_WINDOW_SECONDS,
    now: float | None = None,
) -> bool:
    """True iff ``runtime/log.jsonl`` shows a ``otto complete`` entry for the
    same (slot, issue_num) within the last ``window_s`` seconds.

    Workspace#215. Even with locked_update everywhere on the state-write
    side, this log-based check serves as a defensive backstop: the runtime
    log is append-only and untouched by any state-write path, so concurrent
    state.json mutations cannot make us miss the evidence that complete ran.

    Tail-reads the last 64 KB / 200 lines of the log — generous overhead for
    O(seconds-of-traffic) and bounded I/O regardless of total log size.
    """
    if not log.LOG_PATH.exists():
        return False
    cur_now = now if now is not None else datetime.datetime.now(
        datetime.timezone.utc,
    ).timestamp()
    cutoff = cur_now - window_s
    try:
        with log.LOG_PATH.open("rb") as f:
            try:
                f.seek(-64 * 1024, 2)
            except OSError:
                f.seek(0)
            data = f.read().decode("utf-8", errors="replace")
    except OSError:
        return False
    for line in data.splitlines()[-200:]:
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if entry.get("cmd") != "complete":
            continue
        ts_str = entry.get("ts", "")
        try:
            ts = datetime.datetime.fromisoformat(
                ts_str.replace("Z", "+00:00"),
            ).timestamp()
        except (TypeError, ValueError):
            continue
        if ts < cutoff:
            continue
        result = entry.get("result")
        if not isinstance(result, dict):
            continue
        if result.get("released_slot") != slot:
            continue
        args = entry.get("args") or {}
        if args.get("num") != issue_num:
            continue
        return True
    return False


def _lifecycle_idle_state(slot: str, current_state: dict) -> str | None:
    """Return ``"cooling"`` / ``"pending_verify"`` / ``"recently-completed"``
    if the slot is in an intentionally-idle lifecycle state, else ``None``.

    Mirrors ``stale_prompts._slots_with_lifecycle_idle`` (workspace#176, #182,
    #215). The synchronous Notification hook MUST short-circuit on the same
    set of states the daemon stale-prompts rule already excludes, otherwise
    the worker's success message gets wrapped in a "otto pause" Pushbullet
    during the post-``otto complete`` cooling/pending-verify window —
    workspace#185.

    ``pending_verify`` covers the verify-needs-attention sub-state too:
    ``record_verify_decision`` keeps ``pending_verify=True`` until human
    review releases the slot.

    ``recently-completed`` is the workspace#215 backstop: a ``otto complete``
    log entry within the last 5 minutes whose ``released_slot`` matches our
    slot AND whose ``args.num`` matches our active issue_num is definitive
    evidence the slot is in the post-complete window — even if a
    read-modify-write race elsewhere clobbered the state.json cooling /
    pending_verify flags. Falls through to ``None`` for any other state.
    """
    if state.is_cooling(current_state, slot):
        return "cooling"
    if state.is_pending_verify(current_state, slot):
        return "pending_verify"
    issue_num = _active_issue_num(slot, current_state)
    if issue_num is not None and _recently_completed(slot=slot, issue_num=issue_num):
        return "recently-completed"
    return None


def _build_pushbullet_message(
    *,
    slot: str | None,
    issue_num: int | None,
    pane_text: str,
    notification_type: str | None,
) -> tuple[str, str]:
    """Return (title, body) for the Pushbullet escalation."""
    slot_str = slot or "unknown"
    issue_str = f"#{issue_num}" if issue_num else "(no active issue)"
    nt = f" [{notification_type}]" if notification_type else ""
    title = f"otto pause: pane {slot_str} on {issue_str}{nt}"

    # Compress the pane text to a useful summary: last ~600 chars stripped.
    summary = pane_text.strip()[-600:]
    body = (
        f"Pane {slot_str} paused on {issue_str}.\n"
        f"--\n{summary}\n--\n"
        f"Reply via the worker pane or `otto send {slot_str} \"<response>\"`."
    )
    return title, body


def process(
    *,
    slot: str | None,
    stdin_payload: dict | None,
    text: str | None,
    catalog_path: Path | None = None,
    backend: PaneBackend | None = None,
    notification_type: str | None = None,
    dry_run: bool = False,
) -> int:
    """Main entry. See module docstring. Returns 0 on all paths."""
    now = _now_iso()
    current_state = state.load()

    resolved_slot, claude_uuid = _resolve_slot(
        slot=slot, stdin_payload=stdin_payload, current_state=current_state,
    )

    pane_read_error: str | None = None
    if text is not None:
        pane_text = text
    elif resolved_slot is None:
        # Nothing to read; we'll log unresolved + bail.
        pane_text = ""
    else:
        iterm_uuid = _resolve_iterm_session(resolved_slot, current_state)
        if iterm_uuid is None or backend is None:
            pane_text = ""
            pane_read_error = "no iterm session or backend"
        else:
            try:
                pane_text = backend.read_contents(iterm_uuid)
            except Exception as e:  # noqa: BLE001 — best-effort hook
                pane_text = ""
                pane_read_error = f"{type(e).__name__}: {e}"

    pane_text = (pane_text or "")[-PANE_TAIL_BYTES:]
    fingerprint = _fingerprint(resolved_slot, pane_text)
    issue_num = _active_issue_num(resolved_slot, current_state)

    base_entry = {
        "ts": now,
        "slot": resolved_slot,
        "claude_session_uuid": claude_uuid,
        "issue_num": issue_num,
        "notification_type": notification_type,
        "fingerprint": fingerprint,
        "pane_tail": pane_text,
        "pane_read_error": pane_read_error,
        "matched_id": None,
        "result": None,
    }

    # Unresolvable slot → log + no-op. This is the manager-pane / unknown-uuid path.
    if resolved_slot is None:
        base_entry["result"] = "unresolved"
        _append_jsonl(base_entry)
        # Workspace#446: dedup the journal entry per claude_session_uuid.
        # An orphan/long-running session can re-fire Notification every ~30
        # min for hours; the journal only needs one entry per UUID per hour
        # to keep the orphan visible without crowding the manager tail.
        # The detailed forensic entry above (prompts.jsonl) is unconditional.
        if not _journal_has_recent_match(
            cmd="escalate-prompt", result="unresolved",
            args_match={"claude_session_uuid": claude_uuid},
            window_s=UNRESOLVED_DEDUP_WINDOW_SECONDS,
            now_iso=now,
        ):
            log.append(
                cmd="escalate-prompt",
                args={"claude_session_uuid": claude_uuid},
                result="unresolved",
                by_pane="hook",
            )
        return 0

    # Lifecycle-idle short-circuit (workspace#185). When the slot is in
    # cooling or pending-verify, the worker is intentionally idle — the
    # verify_pending daemon rule (or the synchronously-spawned
    # ``otto verify-completion`` subprocess) is the exit path, not Alice.
    # Pushing here would wrap the worker's success message in a
    # "otto pause" Pushbullet — the false positive that motivated this fix.
    # Mirrors ``stale_prompts._slots_with_lifecycle_idle`` on the daemon side.
    lifecycle_state = _lifecycle_idle_state(resolved_slot, current_state)
    if lifecycle_state is not None:
        base_entry["result"] = "lifecycle-idle-skipped"
        base_entry["lifecycle_state"] = lifecycle_state
        _append_jsonl(base_entry)
        # Workspace#446: dedup the journal entry per (slot, lifecycle_state).
        # The Stop hook can fire dozens of times during a single
        # pending-verify or cooling state — one entry per 5 min is enough
        # for visibility. prompts.jsonl gets every entry above.
        if not _journal_has_recent_match(
            cmd="escalate-prompt", result="lifecycle-idle-skipped",
            args_match={"slot": resolved_slot, "lifecycle_state": lifecycle_state},
            window_s=LIFECYCLE_IDLE_DEDUP_WINDOW_SECONDS,
            now_iso=now,
        ):
            log.append(
                cmd="escalate-prompt",
                args={"slot": resolved_slot, "lifecycle_state": lifecycle_state},
                result="lifecycle-idle-skipped",
                by_pane="hook",
            )
        return 0

    # Cooldown — duplicate within the window: log + no-op.
    if fingerprint in _read_recent_fingerprints(now, COOLDOWN_SECONDS):
        base_entry["result"] = "duplicate"
        _append_jsonl(base_entry)
        return 0

    # Match catalog.
    catalog = safe_prompts.load(catalog_path or _resolve_catalog_path())
    matched = catalog.match(pane_text)

    if matched:
        base_entry["matched_id"] = matched.id
        if dry_run:
            base_entry["result"] = "auto-handled-dryrun"
            _append_jsonl(base_entry)
            return 0
        # Send the safe response in the worker pane.
        try:
            iterm_uuid = _resolve_iterm_session(resolved_slot, current_state)
            if iterm_uuid and backend is not None:
                backend.send_text(iterm_uuid, matched.safe_response)
                backend.submit_return(iterm_uuid)
                base_entry["result"] = "auto-handled"
            else:
                base_entry["result"] = "auto-handle-failed"
                base_entry["send_error"] = "no iterm session"
        except Exception as e:  # noqa: BLE001 — best-effort hook
            base_entry["result"] = "auto-handle-failed"
            base_entry["send_error"] = f"{type(e).__name__}: {e}"
        _append_jsonl(base_entry)
        log.append(
            cmd="escalate-prompt",
            args={"slot": resolved_slot, "matched_id": matched.id},
            result=base_entry["result"],
            by_pane="hook",
        )
        return 0

    # No match → escalate via Pushbullet.
    title, body = _build_pushbullet_message(
        slot=resolved_slot,
        issue_num=issue_num,
        pane_text=pane_text,
        notification_type=notification_type,
    )
    if dry_run:
        base_entry["result"] = "escalated-dryrun"
        _append_jsonl(base_entry)
        return 0
    try:
        _pushbullet(message=body, title=title)
        base_entry["result"] = "escalated"
    except Exception as e:  # noqa: BLE001 — best-effort hook
        base_entry["result"] = "escalated"  # we still tried; mark as escalated for retry
        base_entry["push_error"] = f"{type(e).__name__}: {e}"
    _append_jsonl(base_entry)
    log.append(
        cmd="escalate-prompt",
        args={"slot": resolved_slot, "issue_num": issue_num},
        result=base_entry["result"],
        by_pane="hook",
    )
    return 0


def cli(
    *,
    slot: str | None,
    text: str | None,
    notification_type: str | None,
    dry_run: bool,
) -> int:
    """Entry point invoked by ``otto escalate-prompt`` argparse handler.

    Reads + parses stdin if it's not a TTY; tolerates malformed JSON.
    """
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
        # stdin read failures are non-fatal — proceed without payload.
        stdin_payload = None

    backend = None
    if text is None:
        # We need a backend to read pane text. If detection fails (no iTerm /
        # tmux), we proceed without pane text — the entry is still logged.
        try:
            from otto.backends.base import detect_backend, NoSupportedBackend
            backend = detect_backend()
        except Exception:  # noqa: BLE001
            backend = None

    try:
        return process(
            slot=slot,
            stdin_payload=stdin_payload,
            text=text,
            catalog_path=None,
            backend=backend,
            notification_type=notification_type,
            dry_run=dry_run,
        )
    except Exception as e:  # noqa: BLE001 — last-resort safety net
        # Hooks must never break the worker. Log + return 0.
        try:
            PROMPTS_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
            with PROMPTS_LOG_PATH.open("a") as fh:
                fh.write(json.dumps({
                    "ts": _now_iso(),
                    "result": "internal-error",
                    "error": f"{type(e).__name__}: {e}",
                    "trace": traceback.format_exc()[:1000],
                }) + "\n")
        except Exception:  # noqa: BLE001
            pass
        return 0
