"""Meta-tests: lock in the branding/sensitive-token sanitization sweep.

These scan the ``otto/`` package, ``tests/`` and ``templates/`` trees for banned
identifiers that must never reappear. Each banned token gets its own test so a
regression names exactly which token leaked and where.

Whole-repo scope: ``*.py``, ``*.md``, ``*.yaml`` and ``*.mjs`` files under
``otto/``, ``tests/`` **and** ``templates/`` are scanned; ``.venv``, ``.git``
and ``__pycache__`` are skipped. ``templates/`` was genericized in the Phase 3
sanitization pass and is now in scope — this hardened gate is the enforced
backstop before the repo is published public. This test module itself is
skipped, since it necessarily names the banned tokens.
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
# Sibling meta-test ``test_zero_aquarius.py`` necessarily names the banned
# tokens (in its docstring/pattern) as part of guarding against them, so it is
# exempt here — mirroring how that module exempts this one.
SKIP_FILES = {SELF, "test_zero_aquarius.py"}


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


def _offenders(*tokens: str):
    """Return ['file:line: text', ...] for lines containing any token."""
    hits = []
    for rel, lineno, line in _iter_lines():
        if any(tok in line for tok in tokens):
            hits.append(f"{rel}:{lineno}: {line.strip()}")
    return hits


def _assert_clean(*tokens: str):
    offenders = _offenders(*tokens)
    label = " / ".join(tokens)
    assert not offenders, (
        f"Banned token(s) {label!r} found in {len(offenders)} location(s):\n"
        + "\n".join(offenders)
    )


def test_no_wfm_env_prefix():
    """Group A: WFM_* env vars renamed to OTTO_*."""
    _assert_clean("WFM_")


def test_no_aquarius_env_prefix():
    """Group B: AQUARIUS_* env vars renamed to OTTO_*."""
    _assert_clean("AQUARIUS_")


def test_no_github_handles():
    """Group C: personal GitHub handles genericized (beveradb->alice, dbalshaw->bob)."""
    _assert_clean("beveradb", "dbalshaw")


def test_no_internal_domain():
    """Group D: internal domain peopleaquarius(.com) genericized to example(.com)."""
    _assert_clean("peopleaquarius")


# --- Command-reference sweep (Task 6) -------------------------------------
# The CLI binary is ``otto``; telling a user or an autonomous worker to run
# ``wfm <subcommand>`` (or attach the old tmux session / ssh the retired VM
# host) is stale and must read ``otto`` / ``otto-vm``. Hyphen/slash/colon
# forms (``wfm:`` labels, ``/etc/wfm/`` paths, ``wfm-daemon`` unit names,
# ``test_wfm_*`` filenames, ``workspace#NNN`` issue refs) are intentionally
# retained and are deliberately NOT matched by these patterns. This module is
# skipped by the walker (SELF), so these literal patterns are not self-matched.
# ``pause`` (rather than ``pause-mark``) is deliberate: ``wfm pause\b`` matches
# both the bare ``pause`` command and the ``pause`` in ``pause-mark`` (the
# hyphen is a word boundary), so the broader family is covered in one alt.
_WFM_SUBCOMMANDS = (
    "complete", "setup", "task", "queue", "push", "pause", "dispatch",
    "status", "history", "pane", "validate", "release", "escalate", "daemon",
    "checkpoint", "verify", "summary", "hygiene", "agent", "vm",
)
_COMMAND_REF_RE = re.compile(
    r"wfm (?:" + "|".join(_WFM_SUBCOMMANDS) + r")\b"
    r"|attach -t wfm"
    r"|wfm-vm"
)


def _regex_offenders(pattern: re.Pattern[str]):
    """Return ['file:line: text', ...] for lines matching the pattern."""
    hits = []
    for rel, lineno, line in _iter_lines():
        if pattern.search(line):
            hits.append(f"{rel}:{lineno}: {line.strip()}")
    return hits


def test_no_wfm_command_references():
    """Task 6 sweep: no ``wfm <subcommand>`` / ``attach -t wfm`` / ``wfm-vm`` refs."""
    offenders = _regex_offenders(_COMMAND_REF_RE)
    assert not offenders, (
        f"Stale `wfm` command references found in {len(offenders)} location(s):\n"
        + "\n".join(offenders)
    )


# --- Whole-repo credential / identifier sweep (Task 4) --------------------
# The hardened gate now covers ``templates/`` too, and adds bans for tokens
# that would leak sensitive material if the repo were published public:
#   * canonical UUIDs (source-project doc / session / resource ids),
#   * frontend debug-login credential markers, and
#   * the source project's GitHub App id.
# This module is skipped by the walker (SELF in SKIP_FILES), so the literal
# UUID/marker/id patterns written below are not self-matched.
_UUID_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
)


def test_no_uuids():
    """No canonical UUIDs (source-project doc/session/resource ids) anywhere."""
    offenders = _regex_offenders(_UUID_RE)
    assert not offenders, (
        f"UUID-shaped identifier(s) found in {len(offenders)} location(s):\n"
        + "\n".join(offenders)
    )


def test_no_credential_markers():
    """No frontend debug-login credential markers (VITE_DEBUG / pwdlogin / ...)."""
    _assert_clean("VITE_DEBUG", "pwdlogin", "-debug-password", "-debug-email")


def test_no_source_app_id():
    """No source-project GitHub App id literal."""
    _assert_clean("3933830")


# --- Personal-name sweep (Task 4c) ----------------------------------------
# Genericize personal-name references (Andrew->Alice, David->Bob) across the
# whole shipped scope before the public v0.1 push. This gate asserts ZERO
# case-insensitive whole-word matches of the two personal names under
# ``otto/``, ``tests/``, ``templates/`` AND ``examples/`` — the same roots the
# branding sweeps above now scan (``examples/`` was added to ``SCAN_ROOTS`` in
# the Phase-4 vars pass). This module is skipped by the walker (SELF in
# SKIP_FILES), so the literal names written in the patterns and docstrings
# below are not self-matched; the sibling gate module is skipped likewise.
_NAME_SCAN_ROOTS = SCAN_ROOTS
_ANDREW_RE = re.compile(r"\bandrew\b", re.I)
_DAVID_RE = re.compile(r"\bdavid\b", re.I)


def _name_iter_lines():
    """Yield (rel_path, lineno, line) for every scanned line, incl. ``examples/``."""
    for root in _NAME_SCAN_ROOTS:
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


def _name_offenders(pattern: re.Pattern[str]):
    """Return ['file:line: text', ...] for lines matching the name pattern."""
    return [
        f"{rel}:{lineno}: {line.strip()}"
        for rel, lineno, line in _name_iter_lines()
        if pattern.search(line)
    ]


def test_no_andrew_name_references():
    """Task 4c: no personal name 'andrew' (case-insensitive, whole word) in scope."""
    offenders = _name_offenders(_ANDREW_RE)
    assert not offenders, (
        f"Personal name 'andrew' found in {len(offenders)} location(s):\n"
        + "\n".join(offenders)
    )


def test_no_david_name_references():
    """Task 4c: no personal name 'david' (case-insensitive, whole word) in scope."""
    offenders = _name_offenders(_DAVID_RE)
    assert not offenders, (
        f"Personal name 'david' found in {len(offenders)} location(s):\n"
        + "\n".join(offenders)
    )
