"""Safe-prompt catalog for `otto escalate-prompt` (issue #82).

The catalog is a YAML file at ``runtime/safe-prompts.yaml`` (gitignored —
operators tune it without code changes). Each entry describes a permission /
notification prompt the daemon may auto-handle, plus the keystroke ("1" or
"2") to send. Anything that does not match an entry escalates via Pushbullet
— the default is escalate, never auto-handle.

Pure-data module: load + match are deterministic, side-effect-free, trivially
unit-testable. Loader is tolerant of unknown keys so the YAML schema can
evolve without breaking older daemons.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import yaml


@dataclass(frozen=True)
class Pattern:
    """A single safe-prompt entry.

    ``match_any`` and ``require_all`` are substring lists, matched
    case-insensitively against the captured pane text. A pattern matches when
    AT LEAST ONE ``match_any`` substring is present AND ALL ``require_all``
    substrings are also present. A pattern with empty ``match_any`` is
    degenerate and never matches — we explicitly require at least one
    discriminator to avoid blanket-auto-handle bugs.

    ``safe_response`` is a literal string sent followed by Enter (the
    Notification-hook path uses this for ``"1"``/``"2"`` menu picks).
    ``safe_keystroke`` is a named key (e.g. ``"Escape"``, ``"Down"``) sent
    via the backend's raw key path — used by the daemon-tick content-block
    rule to dismiss modal overlays without typing into them
    (workspace#436). The two are mutually exclusive at apply time;
    ``safe_response`` wins if both are set.

    ``block_kind`` annotates which BlockKind this pattern belongs to,
    surfaced in the journal entry + ATTENTION reasons so operators can
    grep daemon logs for "permission-classifier" without re-parsing the
    pattern id. Free-form string; ``""`` means unclassified (legacy).
    """
    id: str
    match_any: list[str] = field(default_factory=list)
    require_all: list[str] = field(default_factory=list)
    safe_response: str = ""
    safe_keystroke: str = ""
    block_kind: str = ""
    description: str = ""
    rationale: str = ""


@dataclass(frozen=True)
class Catalog:
    version: int
    patterns: list[Pattern]

    def match(self, pane_text: str) -> Pattern | None:
        """Return the first pattern whose match rules are satisfied, or None."""
        haystack = pane_text.lower()
        for pat in self.patterns:
            if not pat.match_any:
                # Degenerate entry — refuse to auto-handle on require_all alone.
                continue
            if not any(needle.lower() in haystack for needle in pat.match_any):
                continue
            if pat.require_all and not all(
                needle.lower() in haystack for needle in pat.require_all
            ):
                continue
            return pat
        return None


def load(path: Path | str) -> Catalog:
    """Load a YAML catalog from ``path``. Missing file → empty catalog.

    Unknown keys (top-level or per-pattern) are ignored so older callers don't
    crash on newer YAMLs. Malformed YAML raises — that's a bug we want loud.
    """
    p = Path(path)
    if not p.exists():
        return Catalog(version=1, patterns=[])
    raw = yaml.safe_load(p.read_text()) or {}
    if not isinstance(raw, dict):
        return Catalog(version=1, patterns=[])
    version = int(raw.get("version", 1))
    pats_raw = raw.get("patterns") or []
    patterns: list[Pattern] = []
    for entry in pats_raw:
        if not isinstance(entry, dict) or "id" not in entry:
            continue
        patterns.append(
            Pattern(
                id=str(entry["id"]),
                match_any=[str(s) for s in (entry.get("match_any") or [])],
                require_all=[str(s) for s in (entry.get("require_all") or [])],
                safe_response=str(entry.get("safe_response", "")),
                safe_keystroke=str(entry.get("safe_keystroke", "")),
                block_kind=str(entry.get("block_kind", "")),
                description=str(entry.get("description", "")),
                rationale=str(entry.get("rationale", "")),
            )
        )
    return Catalog(version=version, patterns=patterns)
