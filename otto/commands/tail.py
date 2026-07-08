"""otto tail — read a worker's Claude .jsonl transcript."""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

from otto import state
from otto.config import CLAUDE_PROJECT_DIR


class TailError(RuntimeError):
    pass


def _get_active_uuid(slot: str) -> str:
    s = state.load()
    if slot != "manager" and slot not in s.get("panes", {}):
        raise TailError(f"slot {slot!r} not registered")
    if slot == "manager":
        # The manager session UUID isn't tracked the same way; tail the latest claude jsonl.
        # Heuristic fallback handled below.
        return ""
    active = s.get("active_workers", {}).get(slot)
    if not active or not active.get("claude_session_uuid"):
        raise TailError(f"no active worker recorded for slot {slot!r}")
    return active["claude_session_uuid"]


def _read_last_assistant_text(jsonl_path: Path, max_chars: int = 1500) -> str:
    if not jsonl_path.exists():
        return ""
    out_chunks: list[str] = []
    with jsonl_path.open() as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if entry.get("type") != "assistant":
                continue
            content = entry.get("message", {}).get("content", [])
            if isinstance(content, list):
                for block in content:
                    if block.get("type") == "text":
                        out_chunks.append(block.get("text", ""))
    full = "\n".join(out_chunks)
    return full[-max_chars:]


def tail(*, slot: str, lines: int | None, follow: bool, json_output: bool) -> None:
    uuid = _get_active_uuid(slot)
    if not uuid:
        raise TailError(f"slot {slot!r} has no active claude session UUID — dispatch a task first")
    jsonl = CLAUDE_PROJECT_DIR / f"{uuid}.jsonl"

    if follow:
        last_size = 0
        while True:
            text = _read_last_assistant_text(jsonl)
            if jsonl.exists() and jsonl.stat().st_size != last_size:
                last_size = jsonl.stat().st_size
                print("\n" + "─" * 60)
                print(text)
            time.sleep(2)

    text = _read_last_assistant_text(jsonl)
    if json_output:
        json.dump(
            {
                "slot": slot,
                "claude_session_uuid": uuid,
                "jsonl_path": str(jsonl),
                "last_assistant_text": text,
            },
            sys.stdout,
            indent=2,
        )
        sys.stdout.write("\n")
    else:
        print(text)
