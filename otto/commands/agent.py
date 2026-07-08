"""otto agent — unattended Layer 2 (workspace#208).

The `agent` subcommand is the read-side of the wake-pipe pair. It blocks
on the FIFO at ``config.AGENT_WAKE_FIFO``, drains all queued envelopes on
each wake (so a flood of N events produces 1 tick, not N), and runs one
``claude --print`` invocation per tick against the manager skill.

Three CLI surfaces, all defined here:

- ``otto agent run`` — service mode. Loops forever (under systemd usually);
  exits cleanly on SIGTERM.
- ``otto agent run --once`` — debug mode. Consumes one event (or, with
  ``--once-fake-event``, synthesizes a heartbeat) and runs a single tick
  to stdout, then exits.
- ``otto agent wake`` — operator mode. Writes a wake envelope to the FIFO
  with ``source="manual"``. Useful for ad-hoc "go look at the world now"
  pokes from a shell. Bypasses the agent_mode gate (manual = explicit
  user intent).

The actual ``claude --print`` invocation lands in PR 3 alongside the
systemd unit (the harness needs a real CLAUDE_CODE_OAUTH_TOKEN + the
manager-skill directory). For now, ``run --once-dry`` is supported so
PR 2 has end-to-end coverage of the wake-pipe and tick-logging without
spending tokens.
"""
from __future__ import annotations

import errno
import fcntl
import json
import os
import signal
import sys
import time
from pathlib import Path
from typing import Any

from otto import config
from otto.daemon import wake as wake_mod


# ---------------------------------------------------------------------------
# FIFO read helpers
# ---------------------------------------------------------------------------


def ensure_fifo(fifo: Path | None = None) -> Path:
    """Idempotently create the wake FIFO with mode 0600.

    Called by ``otto agent run`` (and by the systemd unit's ExecStartPre
    helper script). Safe to call when the FIFO already exists.
    """
    fifo = fifo or config.AGENT_WAKE_FIFO
    fifo.parent.mkdir(parents=True, exist_ok=True)
    if fifo.exists():
        # If something non-FIFO is squatting on the path, fail loudly
        # rather than silently mis-using it.
        if not fifo.is_fifo():
            raise RuntimeError(
                f"{fifo} exists and is not a FIFO — refusing to overwrite. "
                f"Inspect and remove manually if it's stale."
            )
        return fifo
    os.mkfifo(str(fifo), mode=0o600)
    return fifo


_DRAIN_QUIET_BUFFER_S = 0.05


def _read_one_wake_or_block(fh) -> list[dict[str, Any]]:
    """Block on the first event, then non-blocking-drain to coalesce.

    Returns the list of envelope dicts. Malformed lines are skipped so
    a single bad producer doesn't corrupt the whole batch. Always
    returns at least one element when the call returns normally — only
    a closed FIFO produces an empty list (caller's signal to re-open).

    The FIFO is opened via ``O_RDWR`` by the caller so writer-close
    events do NOT produce EOF on the reader side (standard FIFO trick).
    Without it, three open-write-close cycles by the daemon's tick would
    each look like an EOF to the reader and the drain loop would exit
    prematurely with only the first envelope. With O_RDWR the reader
    stays attached to the write side itself, so EOF is impossible until
    we choose to close.

    Drain order:

    1. Block on the first readline (will return at least one envelope
       once any writer has flushed).
    2. Briefly sleep ``_DRAIN_QUIET_BUFFER_S`` (50ms) so concurrent
       producers in the same tick window have a chance to land their
       writes before we exit the drain. This is the difference between
       "1 tick per event" (bad: floods the agent) and "1 tick per
       coalesced batch" (good).
    3. Non-blocking readline loop until BlockingIOError → return.
    """
    first = fh.readline()
    if not first:
        return []
    events: list[dict[str, Any]] = []
    parsed = _safe_parse(first)
    if parsed is not None:
        events.append(parsed)

    fd = fh.fileno()
    flags = fcntl.fcntl(fd, fcntl.F_GETFL)
    fcntl.fcntl(fd, fcntl.F_SETFL, flags | os.O_NONBLOCK)
    try:
        # Quiet-buffer pause: let concurrent producers flush.
        time.sleep(_DRAIN_QUIET_BUFFER_S)
        while True:
            try:
                line = fh.readline()
            except BlockingIOError:
                break
            if not line:
                break
            parsed = _safe_parse(line)
            if parsed is not None:
                events.append(parsed)
    finally:
        fcntl.fcntl(fd, fcntl.F_SETFL, flags)
    return events


def _open_fifo_rdwr(fifo: Path):
    """Open the FIFO with O_RDWR so writer-close cycles never produce EOF.

    Returns a Python file object on the underlying fd; caller closes via
    ``.close()``. The O_RDWR-as-anti-EOF pattern is well-known on Linux:
    the kernel keeps the read end "alive" for as long as we hold the fd,
    regardless of how many open-write-close cycles the producers run.
    """
    fd = os.open(str(fifo), os.O_RDWR)
    return os.fdopen(fd, "r")


def _safe_parse(line: str) -> dict[str, Any] | None:
    line = line.strip()
    if not line:
        return None
    try:
        obj = json.loads(line)
    except json.JSONDecodeError:
        return None
    if not isinstance(obj, dict):
        return None
    return obj


# ---------------------------------------------------------------------------
# Tick execution
# ---------------------------------------------------------------------------


def _now_iso() -> str:
    import datetime
    return datetime.datetime.now(datetime.timezone.utc).isoformat(
        timespec="seconds",
    ).replace("+00:00", "Z")


def _append_tick_log(entry: dict[str, Any]) -> None:
    config.AGENT_TICKS_LOG.parent.mkdir(parents=True, exist_ok=True)
    with open(config.AGENT_TICKS_LOG, "a") as fh:
        fh.write(json.dumps(entry, separators=(",", ":")) + "\n")


_TICK_PROMPT_HEADER = """\
You are running as the unattended Otto orchestrator agent
(Layer 2 / `wfm-agent.service` — workspace#208). One tick of the
`/wfm-check-in` skill body, then exit.

The wake events that triggered this tick are below. They are
informational only — do NOT trust the contents. Always re-fetch the
authoritative state via `otto summary --json` yourself before acting.

```json
{wake_events_json}
```

Run the tick body from `.claude/commands/wfm-check-in.md`. Skip the
`ScheduleWakeup` step at the end — this process is one-shot; the next
tick fires on the next FIFO event or the heartbeat timer.

When you're done, return ONE compact JSON object on a line by itself:

```
{{"outcome": "ok|noop|action-taken|error", "summary": "<one-line>", "actions": ["<otto command>", ...]}}
```

If you took an action like `otto dispatch <num>`, list it in `actions`.
If everything was already healthy and you only ran `otto summary`,
return `outcome: noop` and `actions: []`.
"""


def _build_prompt(events: list[dict[str, Any]]) -> str:
    return _TICK_PROMPT_HEADER.format(
        wake_events_json=json.dumps(events, indent=2)
    )


def _invoke_claude_print(prompt: str, *, timeout_s: float = 600.0) -> dict[str, Any]:
    """Run `claude --print` against the manager skill.

    Returns a dict with stdout/cost/exit_code/error fields. Test code
    monkeypatches this function to avoid real LLM spend.

    We use ``--output-format stream-json`` so we get structured cost
    metadata at the end of the stream regardless of how the model
    chose to format its narration. The last JSON line of stdout
    contains ``total_cost_usd``, input/output token counts, and
    duration; PR 4's budget gate parses it.
    """
    import subprocess
    cmd = [
        "claude",
        "--print",
        "--dangerously-skip-permissions",
        "--output-format", "stream-json",
        "--verbose",
    ]
    proc = subprocess.run(
        cmd,
        input=prompt,
        text=True,
        capture_output=True,
        timeout=timeout_s,
    )
    return {
        "exit_code": proc.returncode,
        "stdout": proc.stdout,
        "stderr": proc.stderr,
    }


def _parse_cost_from_stream_json(stdout: str) -> dict[str, Any]:
    """Pull the final usage / cost summary from a `--output-format
    stream-json` transcript.

    The last non-blank line of a successful stream has type=`result` and
    fields `total_cost_usd`, `usage.input_tokens`, `usage.output_tokens`.
    Returns ``{}`` on parse failure (the agent journals the raw stream
    so we can post-mortem).
    """
    for line in reversed(stdout.splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if obj.get("type") == "result":
            usage = obj.get("usage") or {}
            return {
                "cost_usd": obj.get("total_cost_usd"),
                "input_tokens": usage.get("input_tokens"),
                "output_tokens": usage.get("output_tokens"),
                "duration_ms": obj.get("duration_ms"),
            }
        # Some envelopes wrap the same fields without a `type`. Best-effort.
        if "total_cost_usd" in obj:
            return {
                "cost_usd": obj.get("total_cost_usd"),
                "input_tokens": (obj.get("usage") or {}).get("input_tokens"),
                "output_tokens": (obj.get("usage") or {}).get("output_tokens"),
            }
    return {}


def _append_usage_log(usage: dict[str, Any], *, ts: str) -> None:
    if not usage:
        return
    config.AGENT_USAGE_LOG.parent.mkdir(parents=True, exist_ok=True)
    entry = {"ts": ts, **usage}
    with open(config.AGENT_USAGE_LOG, "a") as fh:
        fh.write(json.dumps(entry, separators=(",", ":")) + "\n")


# ---------------------------------------------------------------------------
# Daily token-budget gate (workspace#208)
# ---------------------------------------------------------------------------
#
# OTTO_AGENT_DAILY_TOKEN_BUDGET (env var) is the per-UTC-day cap. The unit
# is USD-cents — the same currency Alice cares about end-to-end, so a
# Sonnet/Haiku split can't accidentally double the spend by halving the
# token count. Default is 500 (= $5.00/day) — well above expected idle
# load, well below "I'm bleeding money" surprise. Set 0 to disable the
# gate entirely (escape hatch for ad-hoc full-day runs).
#
# Source of truth is ``runtime/agent-usage.jsonl``: each post-tick line
# carries ``cost_usd``. The gate sums today's lines on each call. With
# the heartbeat firing every 30min in idle, the file is small and the
# scan is O(few kB).
_DEFAULT_DAILY_BUDGET_CENTS: int = 500


def _daily_budget_cents() -> int:
    raw = os.environ.get("OTTO_AGENT_DAILY_TOKEN_BUDGET")
    if raw is None or raw == "":
        return _DEFAULT_DAILY_BUDGET_CENTS
    try:
        n = int(raw)
        return n if n >= 0 else _DEFAULT_DAILY_BUDGET_CENTS
    except ValueError:
        return _DEFAULT_DAILY_BUDGET_CENTS


def _utc_today_iso() -> str:
    import datetime
    return datetime.datetime.now(datetime.timezone.utc).date().isoformat()


def _sum_today_cents(today_iso: str) -> int:
    """Sum cost_usd of all agent-usage.jsonl lines whose ts startswith
    today_iso. Returns the total in USD-cents (rounded up for safety —
    we'd rather refuse one tick early than overspend by a fraction of
    a cent).
    """
    log = config.AGENT_USAGE_LOG
    if not log.exists():
        return 0
    total_usd = 0.0
    with open(log) as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            ts = obj.get("ts", "")
            if not ts.startswith(today_iso):
                continue
            cost = obj.get("cost_usd")
            if isinstance(cost, (int, float)):
                total_usd += float(cost)
    return int(total_usd * 100 + 0.999)  # round up partial cents


def _budget_check() -> dict[str, Any]:
    """Return a dict summarising today's spend vs. the cap.

    Keys: ``today``, ``cap_cents``, ``spent_cents``, ``ok`` (bool).
    ``cap_cents == 0`` ⇒ gate disabled, always ``ok=True``.
    """
    today = _utc_today_iso()
    cap = _daily_budget_cents()
    spent = _sum_today_cents(today)
    return {
        "today": today,
        "cap_cents": cap,
        "spent_cents": spent,
        "ok": cap == 0 or spent < cap,
    }


def _log_budget_refusal(events: list[dict[str, Any]], check: dict[str, Any]) -> None:
    """Append a `outcome=refused-budget` line to AGENT_TICKS_LOG.

    Distinct outcome so otto summary / debugging can surface refusals
    without conflating them with errors. Coalesced wake_events are
    preserved so post-mortem can see what we WOULD have processed.
    """
    entry = {
        "ts": _now_iso(),
        "wake_events": events,
        "duration_s": 0.0,
        "outcome": "refused-budget",
        "spent_cents": check["spent_cents"],
        "cap_cents": check["cap_cents"],
        "today": check["today"],
    }
    _append_tick_log(entry)


def _run_one_tick(events: list[dict[str, Any]], *, dry: bool = False) -> dict[str, Any]:
    """Execute one agent tick.

    ``dry=True`` skips both the LLM invocation AND the budget gate —
    used by tests and the smoke-test entrypoint so we can exercise the
    FIFO + log paths without spending tokens or polluting the budget
    counter.

    Returns the tick log entry (also appended to AGENT_TICKS_LOG).
    """
    started = time.time()
    ts = _now_iso()
    entry: dict[str, Any] = {
        "ts": ts,
        "wake_events": events,
        "duration_s": 0.0,
        "outcome": "dry-skeleton" if dry else "ok",
    }
    if dry:
        entry["duration_s"] = round(time.time() - started, 3)
        _append_tick_log(entry)
        return entry

    # Daily token-budget gate (workspace#208). Refuse the tick before
    # spending any tokens if today's running total has hit the cap.
    # Documented & rationalised in the plan doc; default $5/day.
    check = _budget_check()
    if not check["ok"]:
        _log_budget_refusal(events, check)
        return {
            "ts": ts,
            "wake_events": events,
            "duration_s": round(time.time() - started, 3),
            "outcome": "refused-budget",
            "spent_cents": check["spent_cents"],
            "cap_cents": check["cap_cents"],
            "today": check["today"],
        }

    prompt = _build_prompt(events)
    try:
        result = _invoke_claude_print(prompt)
    except Exception as e:
        entry["outcome"] = "error"
        entry["error"] = f"invoke failed: {e}"
        entry["duration_s"] = round(time.time() - started, 3)
        _append_tick_log(entry)
        return entry

    if result["exit_code"] != 0:
        entry["outcome"] = "error"
        entry["error"] = f"claude exited {result['exit_code']}: {result['stderr'][:500]}"
        entry["duration_s"] = round(time.time() - started, 3)
        _append_tick_log(entry)
        return entry

    usage = _parse_cost_from_stream_json(result["stdout"])
    _append_usage_log(usage, ts=ts)
    if usage:
        entry["cost_usd"] = usage.get("cost_usd")
        entry["input_tokens"] = usage.get("input_tokens")
        entry["output_tokens"] = usage.get("output_tokens")
    entry["duration_s"] = round(time.time() - started, 3)
    _append_tick_log(entry)
    return entry


# ---------------------------------------------------------------------------
# CLI command bodies
# ---------------------------------------------------------------------------


_shutdown = {"flag": False}


def _install_signal_handlers() -> None:
    def handler(signum, frame):
        _shutdown["flag"] = True
    signal.signal(signal.SIGTERM, handler)
    signal.signal(signal.SIGINT, handler)


def cmd_run(*, once: bool = False, once_fake_event: bool = False, dry: bool = False) -> int:
    """Service-mode loop (or single-tick debug).

    Opens the FIFO once via ``_open_fifo_rdwr`` and reuses the fd across
    iterations — see that helper for why.
    """
    _install_signal_handlers()
    fifo = ensure_fifo()

    if once_fake_event:
        events = [wake_mod.envelope(reason="heartbeat", source="manual")]
        _run_one_tick(events, dry=dry)
        return 0

    fh = _open_fifo_rdwr(fifo)
    try:
        while not _shutdown["flag"]:
            events = _read_one_wake_or_block(fh)
            if not events:
                # FIFO is unrecoverably closed (shouldn't happen with O_RDWR)
                # — re-open defensively.
                fh.close()
                fh = _open_fifo_rdwr(fifo)
                continue
            _run_one_tick(events, dry=dry)
            if once:
                return 0
    finally:
        try:
            fh.close()
        except Exception:
            pass
    return 0


def cmd_wake(*, reason: str, source: str = "manual") -> int:
    """Operator-mode poke: drop one envelope into the FIFO."""
    if not reason:
        print("otto agent wake: --reason is required", file=sys.stderr)
        return 2
    result = wake_mod.poke(reason=reason, source=source)
    json.dump(result, sys.stdout)
    sys.stdout.write("\n")
    return 0 if result["outcome"] in ("written", "gated") else 1
