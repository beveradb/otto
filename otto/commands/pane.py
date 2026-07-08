"""otto pane list / register / forget / recover / capture subcommands."""
from __future__ import annotations

import datetime
import json
import os
import sys
import time
from pathlib import Path

from otto import claude_consent, log, pane_content, state
from otto.backends.base import PaneBackend
from otto.config import WORKER_SLOTS


class PaneError(RuntimeError):
    pass


# Default number of trailing lines printed by `otto pane capture`. 80 matches
# the screencap shape the manager check-in's `otto tail ... | tail -80` was
# producing; the captured pane's bottom 80 lines comfortably hold any TUI
# overlay (permission classifier, survey, auto-update, tip) plus a few lines
# of context above it.
DEFAULT_CAPTURE_LINES = 80


def list_panes(*, json_output: bool = False) -> None:
    s = state.load()
    if json_output:
        json.dump(
            {"manager_pane": s.get("manager_pane"), "panes": s.get("panes", {})},
            sys.stdout,
            indent=2,
            sort_keys=True,
        )
        sys.stdout.write("\n")
        return

    print(f"{'SLOT':<10} {'NAME':<24} {'SESSION_ID':<40} REGISTERED_AT")
    if s.get("manager_pane"):
        info = s["manager_pane"]
        print(f"{'manager':<10} {info['name']:<24} {info['iterm_session_uuid']:<40} {info['registered_at']}")
    else:
        print(f"{'manager':<10} {'(unregistered)':<24}")
    for slot in WORKER_SLOTS:
        info = s.get("panes", {}).get(slot)
        if info:
            print(f"{slot:<10} {info['name']:<24} {info['iterm_session_uuid']:<40} {info['registered_at']}")
        else:
            print(f"{slot:<10} {'(unregistered)':<24}")


def register(*, slot: str, backend: PaneBackend, interactive: bool = False, by_pane: str = "manager") -> None:
    if slot != "manager" and slot not in WORKER_SLOTS:
        raise PaneError(f"unknown slot {slot!r}; expected manager or one of {WORKER_SLOTS}")

    if interactive:
        print(f"Click on the iTerm2 pane to register as slot '{slot}', then press Enter…", file=sys.stderr)
        input()

    session_id = backend.current_session_id()
    if not session_id:
        raise PaneError(
            "no current iTerm2 session detected. "
            "Run `otto pane register` from inside the target pane (with --interactive after focusing it)."
        )

    panes = backend.list_panes()
    info = panes.get(session_id)
    if info is None:
        raise PaneError(f"current session {session_id!r} not visible to backend")

    state.locked_update(
        lambda s: state.register_pane(s, slot, iterm_session_uuid=session_id, name=info.name)
    )

    # Apply standard name
    expected_name = f"wfm-{slot}" if slot == "manager" else f"wfm-worker-{slot}"
    if info.name != expected_name:
        try:
            backend.rename_pane(session_id, expected_name)
        except Exception:
            # not fatal; the registry still works
            pass

    log.append(
        cmd="pane register",
        args={"slot": slot, "session_id": session_id},
        result="ok",
        by_pane=by_pane,
    )
    print(f"Registered slot {slot!r} → {session_id} ({info.name})", file=sys.stderr)


def forget(*, slot: str, by_pane: str = "manager") -> None:
    """Remove a slot from the registry and clear any active worker on it.

    Cheaper than `otto setup --rebuild` for the common case of "I closed one
    pane and want to register a fresh one in its place".
    """
    if slot not in WORKER_SLOTS:
        raise PaneError(f"unknown slot {slot!r}; expected one of {WORKER_SLOTS}")

    def mutator(s):
        s["panes"].pop(slot, None)
        s["active_workers"][slot] = None

    state.locked_update(mutator)

    log.append(
        cmd="pane forget",
        args={"slot": slot},
        result="ok",
        by_pane=by_pane,
    )
    print(f"Forgot slot {slot!r} (registry + active worker cleared)", file=sys.stderr)


def recover(*, slot: str, backend: PaneBackend, by_pane: str = "manager") -> None:
    """Re-apply the kickoff for the slot's currently-claimed issue
    without releasing the slot or re-applying needs-triage (workspace#797).

    Use case: a worker pane is wedged at a TUI overlay (e.g. the Claude
    Code auto-mode opt-in dialog after the binary's auto-update restart)
    and the slot's ``active_workers[slot]`` still references valid
    in-flight work. We don't want to ``otto release --force`` because
    that would clear the issue's labels and re-queue it for fresh
    dispatch from scratch — losing both the slot's commit history and
    the GH state. Instead we kick the pane: re-spawn ``claude
    --permission-mode auto`` and re-send the existing kickoff prompt
    body. The issue's labels (``wfm:state:in-progress``,
    ``wfm:claimed-by:*``, etc.) are not touched.

    Refuses if the slot is idle (no active worker) — the right answer
    there is ``otto dispatch <issue>`` for fresh work, not a recovery.

    Pre-acks the auto-mode opt-in dialog (workspace#797 PR-2 mechanism)
    before re-spawning so the new claude process doesn't wedge on the
    same dialog this rule is trying to recover from.
    """
    if slot not in WORKER_SLOTS:
        raise PaneError(f"unknown slot {slot!r}; expected one of {WORKER_SLOTS}")

    s = state.load()
    pane_info = s.get("panes", {}).get(slot)
    if pane_info is None:
        raise PaneError(
            f"slot {slot!r} is not registered. Run `otto setup --rebuild` first."
        )

    active = (s.get("active_workers", {}) or {}).get(slot)
    if active is None:
        raise PaneError(
            f"slot {slot!r} has no active worker — nothing to recover. "
            f"Use `otto dispatch <issue>` to send fresh work."
        )

    issue_num = active["issue_num"]
    kickoff_path_str = active.get("kickoff_prompt_path")
    if not kickoff_path_str:
        raise PaneError(
            f"slot {slot!r} on #{issue_num} has no kickoff_prompt_path "
            f"recorded. Use `otto release {slot} --force` followed by "
            f"`otto dispatch {issue_num}` to recover from scratch."
        )

    kickoff_path = Path(kickoff_path_str)
    if not kickoff_path.exists():
        raise PaneError(
            f"slot {slot!r} on #{issue_num}: kickoff prompt file "
            f"{kickoff_path} not found. Use `otto release {slot} --force` + "
            f"`otto dispatch {issue_num}` to re-generate."
        )
    kickoff_body = kickoff_path.read_text()

    session_id = pane_info["iterm_session_uuid"]
    workspace_root = os.environ.get("OTTO_WORKSPACE_ROOT", os.getcwd())

    print(f"Slot {slot} is wedged on #{issue_num}. Re-applying kickoff…", file=sys.stderr)

    # Step 1: pre-ack the auto-mode dialog so the re-spawned claude
    # doesn't wedge on the same prompt we're recovering from.
    try:
        wrote = claude_consent.ensure_skip_auto_permission_prompt()
        if wrote:
            print(
                f"  ✓ ensured skipAutoPermissionPrompt: true in "
                f"{claude_consent.settings_path()}",
                file=sys.stderr,
            )
        else:
            print("  ✓ skipAutoPermissionPrompt already set", file=sys.stderr)
    except claude_consent.ClaudeConsentError as exc:
        raise PaneError(f"could not pre-ack claude auto-mode dialog: {exc}") from exc

    # Step 2: send Esc twice to dismiss any active TUI overlay, then
    # exit any running claude process, then start a fresh one. We use
    # ``send_keystroke`` for the Esc presses (one shot per call) and
    # then send the exit sequence as text. The shell-level "claude
    # --permission-mode auto" command lands in the bash that's
    # underneath the (potentially wedged) claude process. To get back
    # to bash we send ``/exit`` as a fallback if Esc didn't dismiss the
    # TUI; if claude was at its prompt (rather than in a modal) /exit
    # gracefully terminates the session.
    backend.focus_pane(session_id)
    try:
        # Two Esc presses: first dismisses any overlay, second is no-op.
        backend.send_key(session_id, "Escape")
        time.sleep(0.2)
        backend.send_key(session_id, "Escape")
        time.sleep(0.2)
    except NotImplementedError:
        # Backends without send_key fall back to the explicit text
        # path below — Esc dismissal is best-effort.
        pass

    # Send Ctrl+C twice + /exit to ensure we're out of any claude TUI
    # state. ``send_text`` followed by ``submit_return`` is the standard
    # mechanism. We then send the spawn command.
    backend.send_text(session_id, "/exit")
    backend.submit_return(session_id)
    time.sleep(1.0)
    print(f"  ✓ sent /exit to dismiss any wedged claude TUI", file=sys.stderr)

    # Step 3: re-spawn claude with auto-mode.
    spawn_cmd = f'cd "{workspace_root}" && claude --permission-mode auto'
    backend.send_text(session_id, spawn_cmd)
    backend.submit_return(session_id)
    time.sleep(2.0)
    print(f"  ✓ spawned `claude --permission-mode auto` in pane", file=sys.stderr)

    # Step 4: re-send the kickoff body. Reset the bookkeeping fields that
    # describe THIS kickoff iteration — issue_num / kickoff_prompt_path /
    # session_kind are left intact.
    backend.send_text(session_id, kickoff_body)
    backend.submit_return(session_id)
    print(
        f"  ✓ re-sent kickoff for #{issue_num} ({kickoff_path.name})",
        file=sys.stderr,
    )

    # Step 5: refresh state.json — bump started_at, clear the captured
    # claude_session_uuid (the next JSONL line from the new session
    # will populate it via the standard capture machinery, but for now
    # the old uuid is stale and `otto tail` would otherwise read the
    # frozen pre-recovery transcript).
    new_started_at = (
        datetime.datetime.now(datetime.timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )

    def refresh(s):
        a = s.get("active_workers", {}).get(slot)
        if a is None:
            return
        a["started_at"] = new_started_at
        a["claude_session_uuid"] = None

    state.locked_update(refresh)
    print(
        f"  ✓ refreshed state.json: started_at={new_started_at}, "
        f"claude_session_uuid=null (will populate from next JSONL line)",
        file=sys.stderr,
    )

    log.append(
        cmd="pane recover",
        args={"slot": slot, "issue_num": issue_num},
        result="ok",
        by_pane=by_pane,
    )
    print(f"Recovery complete for slot {slot} on #{issue_num}.", file=sys.stderr)


def capture(
    *,
    slot: str,
    backend: PaneBackend,
    lines: int = DEFAULT_CAPTURE_LINES,
    json_output: bool = False,
) -> None:
    """Capture the live multiplexer pane contents for ``slot`` and classify it.

    This is the manager check-in's "screencap" tool (workspace#553, refined
    by workspace#977). It exists because ``otto tail`` reads the Claude
    session JSONL transcript, not the live pane — so any TUI overlay
    (permission classifier, survey, auto-update modal, ``/btw`` tip) is
    invisible to ``otto tail`` for as long as the wedge lasts. ``capture``
    closes that gap by calling ``backend.read_contents`` (the same
    capture path the daemon's ``detect_content_block`` rule uses) and
    running ``pane_content.classify`` over the result.

    Output (text mode):

    1. A one-line verdict on stderr — slot, classification kind,
       whether an active status line was seen, and the fingerprint.
       This is the **primary signal** the manager check-in keys off:
       if ``active_status=false`` and ``kind=none`` on a long-elapsed
       slot, the pane is wedge-presumed (no overlay the classifier
       knows about, no spinner — either an idle prompt or an unknown
       block).
    2. The trailing ``lines`` of the captured pane on stdout — the
       human-readable screencap.

    JSON mode emits a structured single object with the same fields plus
    the full captured tail (last ``_TAIL_SCAN_BYTES`` of the pane that
    fed the classifier).

    Argument plumbed by the caller; ``detect_backend()`` lives in the CLI
    layer so tests can hand in a fake backend without touching env.
    """
    if slot not in WORKER_SLOTS:
        raise PaneError(
            f"unknown slot {slot!r}; expected one of {WORKER_SLOTS}"
        )

    s = state.load()
    pane_info = (s.get("panes") or {}).get(slot)
    if pane_info is None:
        raise PaneError(
            f"slot {slot!r} is not registered. "
            f"Run `otto setup --rebuild` or `otto pane register {slot}` first."
        )

    session_id = pane_info["iterm_session_uuid"]
    try:
        pane_text = backend.read_contents(session_id)
    except Exception as exc:
        raise PaneError(
            f"backend.read_contents failed for slot {slot!r} "
            f"(session_id={session_id!r}): {exc}"
        ) from exc

    classification = pane_content.classify(pane_text)
    active_status = pane_content.is_active_status_line(pane_text)

    tail_lines = pane_text.splitlines()[-lines:] if lines > 0 else pane_text.splitlines()
    tail_str = "\n".join(tail_lines)

    if json_output:
        json.dump(
            {
                "slot": slot,
                "session_id": session_id,
                "classification": {
                    "kind": classification.kind.value,
                    "matched_pattern_id": classification.matched_pattern_id,
                    "safe_response": classification.safe_response,
                    "safe_keystroke": classification.safe_keystroke,
                    "fingerprint": classification.fingerprint,
                    "active_status_line": active_status,
                },
                "lines": lines,
                "tail": tail_str,
            },
            sys.stdout,
            indent=2,
        )
        sys.stdout.write("\n")
        return

    # Text mode — verdict on stderr, screencap on stdout. The verdict goes
    # on stderr so a caller piping the capture into a paste or a follow-up
    # `tail`/`grep` doesn't get the verdict commingled with the screencap.
    print(
        f"[capture] slot={slot} session_id={session_id} "
        f"kind={classification.kind.value} "
        f"active_status={'yes' if active_status else 'no'} "
        f"fingerprint={classification.fingerprint}",
        file=sys.stderr,
    )
    if classification.safe_keystroke:
        print(
            f"[capture] suggested safe_keystroke: {classification.safe_keystroke}",
            file=sys.stderr,
        )
    if classification.safe_response:
        print(
            f"[capture] suggested safe_response: {classification.safe_response!r}",
            file=sys.stderr,
        )
    print(tail_str)
