"""log.jsonl — append-only audit log of state-mutating otto operations."""
from __future__ import annotations

import json
import os
from collections import deque
from datetime import datetime, timezone
from typing import Any

from otto.config import LOG_PATH


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def append(*, cmd: str, args: dict[str, Any], result: Any, by_pane: str) -> None:
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    entry = {
        "ts": _now_iso(),
        "cmd": cmd,
        "args": args,
        "result": result,
        "by_pane": by_pane,
        "wfm_pid": os.getpid(),
    }
    with LOG_PATH.open("a") as f:
        f.write(json.dumps(entry) + "\n")


def tail(n: int = 50) -> list[dict[str, Any]]:
    if not LOG_PATH.exists():
        return []
    with LOG_PATH.open() as f:
        last = deque(f, maxlen=n)
    return [json.loads(line) for line in last if line.strip()]
