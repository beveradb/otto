"""Rule: re-Pushbullet escalated prompts that haven't been resolved (issue #82).

Catches the case where the synchronous Notification hook fired a Pushbullet
but Alice missed it (phone DND, transient API failure, etc.). One repeat
per fingerprint per daemon lifetime, gated through the existing rolling
hour push-rate limiter.

Pure-function module: no I/O beyond reading the prompts.jsonl path it's
handed; rate limiting + actually pushing happen in the apply layer.

Workspace#166: skips slots that are currently in ``cooling`` or
``pending_verify``. Concrete failure mode: right after ``otto complete``
the slot enters cooling for the verify window. The Claude prompt looks
"idle" to the prompts log because the worker has finished — but cooling
has its own exit path (daemon-tick verify_pending). Re-Pushbulleting on
that idle moment fires "otto still paused: pane X on #N" with the
worker's success message in the body — false positive.
"""
from __future__ import annotations

import datetime
import json
from pathlib import Path

from otto import log as log_mod
from otto import state as state_mod
from otto.daemon.actions import StalePromptPushbulletAction


# Default: only the last N entries are inspected per tick. The synchronous
# hook writes an entry per fire and the JSONL grows over time; we don't need
# to scan the whole file every tick.
DEFAULT_MAX_ENTRIES = 200

# Workspace#215 — mirror of escalate_prompt.RECENTLY_COMPLETED_WINDOW_SECONDS.
# Defensive backstop: a recent ``cmd: complete`` entry in runtime/log.jsonl
# proves the slot is in the post-complete-pre-fully-released window even
# when state.json's cooling/pending_verify flags have been clobbered by a
# concurrent read-modify-write race elsewhere.
RECENTLY_COMPLETED_WINDOW_SECONDS = 300.0

# Results that mean "the prompt was handled / not actionable":
# - auto-handled / auto-handled-dryrun: Claude resumed via the safe-response.
# - duplicate: a later (or earlier) fire wrote the canonical decision.
# - unresolved: not a worker prompt; ignore.
# - escalated-dryrun: dry-run; never push.
# - internal-error: hook crashed; the next real fire will re-evaluate.
_TERMINAL_RESULTS = {
    "auto-handled",
    "auto-handled-dryrun",
    "duplicate",
    "unresolved",
    "escalated-dryrun",
    "internal-error",
    "auto-handle-failed",
}


def _parse_ts(ts_str: str) -> float | None:
    if not ts_str:
        return None
    try:
        return datetime.datetime.fromisoformat(
            ts_str.replace("Z", "+00:00")
        ).timestamp()
    except (TypeError, ValueError):
        return None


def _read_tail_entries(path: Path, max_entries: int) -> list[dict]:
    """Return the last ``max_entries`` valid JSON lines of ``path``."""
    if not path.exists():
        return []
    try:
        text = path.read_text()
    except OSError:
        return []
    out: list[dict] = []
    for line in text.splitlines()[-max_entries:]:
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(entry, dict):
            out.append(entry)
    return out


def _slots_recently_completed(
    *,
    now: float,
    window_s: float = RECENTLY_COMPLETED_WINDOW_SECONDS,
    log_path: Path | None = None,
) -> dict[str, int]:
    """Return ``{slot: issue_num}`` pairs that ran ``otto complete`` within the
    last ``window_s`` seconds.

    Workspace#215. Mirrors ``escalate_prompt._recently_completed`` —
    log-based defensive backstop against state-write races that could
    clobber cooling/pending_verify flags.
    """
    path = log_path if log_path is not None else log_mod.LOG_PATH
    out: dict[str, int] = {}
    if not path.exists():
        return out
    cutoff = now - window_s
    try:
        with path.open("rb") as f:
            try:
                f.seek(-64 * 1024, 2)
            except OSError:
                f.seek(0)
            data = f.read().decode("utf-8", errors="replace")
    except OSError:
        return out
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
        ts = _parse_ts(entry.get("ts", ""))
        if ts is None or ts < cutoff:
            continue
        result = entry.get("result")
        if not isinstance(result, dict):
            continue
        slot = result.get("released_slot")
        if slot not in state_mod.WORKER_SLOTS:
            continue
        args = entry.get("args") or {}
        issue_num = args.get("num")
        if not isinstance(issue_num, int):
            continue
        out[slot] = issue_num
    return out


def _slots_with_lifecycle_idle(
    state: dict | None,
    *,
    now: float | None = None,
    log_path: Path | None = None,
) -> set[str]:
    """Return slots whose pane is intentionally idle.

    Four sub-states share the property that re-Pushbulleting a stale
    "escalated" prompts entry is a false positive — each has its own exit
    path that does not go through the stale-prompts daemon rule:

      * cooling — the Stop hook (or daemon backstop) advances cooling →
        pending-verify on the next worker turn.
      * pending_verify — the verify_pending daemon rule (or the
        synchronously-spawned ``otto verify-completion`` subprocess)
        classifies the session and either releases the slot or marks it
        for review.
      * verify-needs-attention — the judge has flagged the session for
        human review. The slot stays in ``pending_verify=True`` (the
        ``is_pending_verify`` branch below would catch it on its own),
        but it is named explicitly so a future state-model refactor that
        splits needs-attention out of pending_verify does not silently
        drop coverage. Workspace#182.
      * recently-completed — workspace#215 backstop. Even when state.json's
        cooling/pending_verify flags are clobbered by a concurrent
        read-modify-write race, a ``otto complete`` log entry within the
        last 5 minutes proves the slot is in the post-complete window.

    Workspace#166, #182, #215.
    """
    out: set[str] = set()
    if state:
        for slot in state_mod.WORKER_SLOTS:
            if state_mod.is_cooling(state, slot):
                out.add(slot)
                continue
            if state_mod.is_pending_verify(state, slot):
                # Catches both the "judge has not run yet" pending-verify
                # state AND the verify-needs-attention sub-state (where the
                # judge has run and recorded verify_decision="needs-attention"
                # but pending_verify stays True until human review resolves).
                out.add(slot)
    cur_now = now if now is not None else datetime.datetime.now(
        datetime.timezone.utc,
    ).timestamp()
    completed_map = _slots_recently_completed(now=cur_now, log_path=log_path)
    if state:
        for slot, issue_num in completed_map.items():
            active = state.get("active_workers", {}).get(slot)
            if active is None:
                continue
            if active.get("issue_num") != issue_num:
                continue
            out.add(slot)
    else:
        out.update(completed_map.keys())
    return out


def decide(
    *,
    prompts_log: Path,
    previously_pushed: set[str],
    threshold_seconds: float = 300.0,
    max_entries: int = DEFAULT_MAX_ENTRIES,
    now: float | None = None,
    current_state: dict | None = None,
) -> list[StalePromptPushbulletAction]:
    """Return one StalePromptPushbulletAction per stale, un-pushed escalation.

    Args:
        prompts_log: path to runtime/prompts.jsonl.
        previously_pushed: fingerprints we've already re-pushed (daemon journal).
        threshold_seconds: an entry must be at least this old to count as stale.
        max_entries: scan only the tail of the log.
        now: epoch seconds override for tests.
        current_state: state.json snapshot — used to skip slots whose
            lifecycle (cooling, pending_verify) accounts for the prompt
            staleness. Workspace#166. ``None`` (the legacy callsite) means
            no lifecycle-based filtering — kept for tests / compatibility.
    """
    cur_now = now if now is not None else datetime.datetime.now(
        datetime.timezone.utc
    ).timestamp()
    cutoff = cur_now - threshold_seconds

    entries = _read_tail_entries(prompts_log, max_entries)

    lifecycle_idle = _slots_with_lifecycle_idle(current_state, now=cur_now)

    # First pass: collect terminal results per fingerprint so we can suppress
    # any escalated entry that was later resolved.
    terminal_fingerprints: set[str] = set()
    for e in entries:
        if e.get("result") in _TERMINAL_RESULTS:
            fp = e.get("fingerprint")
            if fp:
                terminal_fingerprints.add(fp)

    # Second pass: emit actions for stale escalations not in the resolved set
    # and not already pushed.
    seen_fingerprints: set[str] = set()
    actions: list[StalePromptPushbulletAction] = []
    for e in entries:
        if e.get("result") != "escalated":
            continue
        fp = e.get("fingerprint")
        if not fp or fp in seen_fingerprints or fp in terminal_fingerprints:
            continue
        if fp in previously_pushed:
            continue
        slot = e.get("slot")
        if slot in lifecycle_idle:
            # The slot is in a state that explains the prompt-staleness
            # (cooling / pending_verify). Don't re-Pushbullet — the
            # verify_pending rule will resolve the slot.
            continue
        ts = _parse_ts(e.get("ts", ""))
        if ts is None or ts > cutoff:
            continue
        seen_fingerprints.add(fp)
        actions.append(
            StalePromptPushbulletAction(
                slot=slot or "?",
                issue_num=int(e.get("issue_num") or 0),
                fingerprint=fp,
                age_s=int(cur_now - ts),
                pane_tail=str(e.get("pane_tail", ""))[:600],
            )
        )
    return actions
