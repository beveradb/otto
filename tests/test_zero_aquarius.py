"""Zero-Aquarius gate: no source-of-origin branding may leak into the package.

This is the broad success-criterion gate for the Otto extraction. It walks the
whole shipped package (``otto/``) *and* the test tree (``tests/``) and asserts
that none of the source project's branding tokens appear anywhere:

    - ``aquarius``          (the org / product name; also subsumes
                             ``peopleaquarius`` and ``Aquarius-Human-AI``)
    - ``peopleaquarius``    (the internal domain)
    - ``Aquarius-Human-AI`` (the GitHub org)
    - ``aquabot``           (a sibling product's brand)

Matching is case-insensitive so ``AQUARIUS_``/``Aquarius``/``aquabot`` all count.

Scope mirrors ``tests/test_sanitization.py``: ``*.py``, ``*.md``, ``*.yaml`` and
``*.mjs`` files under ``otto/``, ``tests/`` **and** ``templates/`` are scanned;
``.venv``, ``.git`` and ``__pycache__`` are skipped. ``templates/`` (verbatim
prompt/skill copy) is now in scope — it was genericized in the Phase 3
sanitization pass, and this hardened whole-repo gate is the enforced backstop
before the repo is published public.

A small set of *meta-guard* test modules is exempted (``SKIP_FILES``): each of
them necessarily names a banned token as a **negative assertion** (``assert
"aquarius" not in ...``) that guards the shipped default against regression.
Editing them to satisfy this gate would destroy the very guard they provide, so
— exactly like this module (``SELF``) — they are skipped. They do not ship
branding; they enforce its absence.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCAN_ROOTS = (
    REPO_ROOT / "otto",
    REPO_ROOT / "tests",
    REPO_ROOT / "templates",
    REPO_ROOT / "examples",
)
SCAN_SUFFIXES = (".py", ".md", ".yaml", ".mjs")
SKIP_DIRS = {".venv", ".git", "__pycache__"}
SELF = Path(__file__).name

# Meta-guard modules that name a banned token only inside a negative assertion
# (they assert the token's ABSENCE from shipped code/config). They cannot be
# edited to remove the token without deleting the guard, so they are exempt —
# same reasoning that exempts this file via SELF.
SKIP_FILES = {
    SELF,
    "test_sanitization.py",                    # sibling branding meta-test
    "test_project_config.py",                  # asserts default config is aquarius-free
    "test_engineer_debrand.py",                # asserts _engineer resolves aquarius-free
    "test_config_sourced_from_project_config.py",  # asserts config identifiers aquarius-free
}

PATTERN = re.compile(r"aquarius|peopleaquarius|Aquarius-Human-AI|aquabot", re.I)


def _iter_lines():
    """Yield (relative_path, line_number, line_text) for every scanned line."""
    for root in SCAN_ROOTS:
        if not root.exists():
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
            for name in filenames:
                if name in SKIP_FILES:
                    continue
                if not name.endswith(SCAN_SUFFIXES):
                    continue
                path = Path(dirpath) / name
                try:
                    text = path.read_text(encoding="utf-8")
                except (UnicodeDecodeError, OSError):
                    continue
                rel = path.relative_to(REPO_ROOT)
                for lineno, line in enumerate(text.splitlines(), start=1):
                    yield rel, lineno, line


def _offenders(pattern: re.Pattern[str]):
    """Return ['file:line: text', ...] for lines matching the pattern."""
    hits = []
    for rel, lineno, line in _iter_lines():
        if pattern.search(line):
            hits.append(f"{rel}:{lineno}: {line.strip()}")
    return hits


def test_no_aquarius_traces_in_package_and_tests():
    """No Aquarius/aquabot branding anywhere in ``otto/``, ``tests/`` or ``templates/``."""
    offenders = _offenders(PATTERN)
    assert not offenders, (
        f"Aquarius/aquabot branding found in {len(offenders)} location(s):\n"
        + "\n".join(offenders)
    )
