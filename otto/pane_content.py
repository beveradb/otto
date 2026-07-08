"""Content-level pane classification (workspace#436).

The daemon's existing `pane_state.infer_pane_state` reads the Claude
session JSONL to decide if a worker is running / idle / awaiting-input.
That works for the cases JSONL covers but misses the failure mode the
issue is named after: the harness has paused for a TUI overlay (permission
classifier, survey, auto-update modal) while the JSONL still says
``stop_reason=tool_use``. To the JSONL-only state machine the worker looks
like it's running a slow tool; to the user the pane is wedged.

This module is the missing layer — it takes the *visible* pane text
(captured via the backend) and returns a `BlockKind` classification plus
an optional safe-resolution keystroke. The daemon-tick rule
(`detect_content_block`) consumes it; the Notification-hook path
(`escalate-prompt`) doesn't yet — it still uses `safe_prompts.Catalog`
directly — but they share the same YAML, so adding a pattern improves
both.

Pure-function module: only inspects the strings it's handed. No filesystem
reads, no subprocess. Trivially unit-testable with synthetic pane fixtures.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from enum import Enum

from otto import safe_prompts


class BlockKind(str, Enum):
    """Catalog of TUI block types the daemon recognises.

    String values are persisted in ``daemon.jsonl`` entries and surfaced in
    ``otto summary`` ATTENTION reasons; treat them as a stable enum.
    """

    NONE = "none"
    PERMISSION_CLASSIFIER = "permission-classifier"
    SURVEY_OVERLAY = "survey-overlay"
    AUTO_UPDATE_MODAL = "auto-update-modal"
    TIP_OVERLAY = "tip-overlay"
    UNKNOWN_OVERLAY = "unknown-overlay"
    # Workspace#615 — Claude rate-limit banner (subscription "usage limit
    # reached" message or upstream API 429). Distinct from the other kinds
    # because it has no immediate resolution — the daemon waits out the
    # reset window. detect_rate_limit consumes this kind to label the
    # tracking issue, gate the slot from re-dispatch, and suppress the
    # generic stuck-Pushbullet for the duration of the pause.
    CLAUDE_RATE_LIMIT = "claude-rate-limit"


# How many trailing chars of pane text to scan + carry in the action's
# ``pane_tail`` body. The visible TUI overlay almost always lives in the
# bottom 30-50 lines; 4 KB gives generous headroom without bloating the
# Pushbullet body when we escalate.
_TAIL_SCAN_BYTES = 4096

# How many trailing chars to feed into the dedup fingerprint. Smaller than
# the scan window so transient progress text doesn't churn the fingerprint
# while a stable overlay is held.
_FINGERPRINT_TAIL_CHARS = 600

# How many trailing chars to inspect for "is this pane actively
# progressing?" — small window keeps the busy-spinner check insensitive
# to scrollback noise.
_ACTIVE_TAIL_CHARS = 800

# Regex for Claude Code's busy-status footer line. Matches lines like:
#   * Galloping… (running stop hook · 4m 26s)
#   * Shipping + verifying… (2m 0s)
#   ✶ Investigate workspace#389 stuck patte…
#   ✻ Crunched for 4m 26s · 1 shell still running
# Signature is a leading bullet glyph (``*``, ``✶``, ``✷``, ``✻``, ``✽``)
# followed by a verb-ing or "for " form. ``●``/``⏺`` are deliberately
# EXCLUDED — those mark assistant tool invocations like ``● Bash(...)``
# which can appear on finished lines and aren't a liveness signal.
_BUSY_LINE_RE = re.compile(
    r"^\s*[\*✶✷✻✽]\s+(?:[A-Z]\w+(?:ing|ed)\b|Crunched|Cogitated|Pondered)",
    re.MULTILINE,
)

# Box-drawing characters that bracket a Claude Code modal/overlay. The
# permission classifier, survey, and auto-update modal all render a
# rounded-corner box using these glyphs. A footer status banner does NOT
# use them, so requiring at least one is a robust false-positive guard
# against the persistent "✗ Auto-update failed" footer text.
_BOX_TOP_CHARS = ("╭", "───", "╔")  # ╭, ───, ╔
_BOX_BOTTOM_CHARS = ("╰", "╚")                       # ╰, ╚
_BOX_SIDE_CHAR = "│"                                       # │

# Permission-classifier menu signatures. The classifier renders the menu
# with bullet "❯" on the highlighted item:
#   │ ❯ 1. Yes                  │
#   │   2. Yes, and don't ask…  │
#   │   3. No, and tell Claude… │
# We require BOTH "1. Yes" AND a second numbered option to discriminate
# from generic prose containing "1." or "Yes". The leading box-side char
# ``│`` is optional (we allow but don't require it) — the classifier
# renders inside a frame but the same menu text might appear without
# frame in some Claude Code versions.
_CLASSIFIER_OPTION_RE = re.compile(
    r"^\s*[│]?\s*[❯>]?\s*1\.\s+Yes\b", re.MULTILINE,
)
_CLASSIFIER_SECOND_OPTION_RE = re.compile(
    r"^\s*[│]?\s*[❯>]?\s*\d+\.\s+", re.MULTILINE,
)

# Survey-overlay signatures. Claude Code's feedback survey uses a header
# like "Help us improve Claude Code" or "How was Claude Code today?".
# Workspace#1381 — add the live "How is Claude doing this session?" header
# (and variants) observed wedging paused pr-review workers; the prior list
# missed it so the overlay classified as NONE and blocked the poll loop.
_SURVEY_PHRASES = (
    "how was claude code",
    "help us improve claude code",
    "share feedback",
    "rate your experience",
    "claude code feedback",
    "how is claude doing this session",
    "how is claude doing",
    "how are we doing",
    "rate this session",
)

# Auto-update modal signatures. Distinct from the persistent footer banner
# "✗ Auto-update failed · Try claude doctor" by virtue of being inside a
# framed box (require_all box-drawing). Matchers below work in concert.
_AUTO_UPDATE_PHRASES = (
    "auto-update failed",
    "claude code update",
    "update available",
    "new version of claude code",
)

# Tip overlay (Claude Code's "/btw" prompt hint). Doesn't strictly block
# input but obscures the visible content; safe to dismiss.
_TIP_PHRASES = (
    "tip: use /btw",
    "tip: press",
    "use /btw to ask",
)

# Workspace#615 — rate-limit phrases. Plain-text substrings (case-insensitive)
# observed in real Claude Code panes when a worker hits its subscription
# 5-hour limit or an upstream API quota error. Two flavours:
#   - Subscription banner: "Claude usage limit reached. Your usage will
#     reset at 14:00 (UTC)." — printed directly into the pane, no box.
#   - API error: "rate_limit_exceeded" / "quota exceeded" — surfaced from
#     the SDK error channel.
# Substring match is intentional — the surrounding sentence varies between
# Claude Code versions and we don't want to rebuild the regex per release.
_RATE_LIMIT_PHRASES = (
    "claude usage limit reached",
    "claude usage limit will reset",
    "usage limit reached",
    "usage limit will reset",
    "5-hour usage limit",
    "rate_limit_exceeded",
    "rate limit exceeded",
    "rate limit reached",
    "quota exceeded",
)

# A bare "429" co-occurring with any of these terms within ±40 chars is a
# strong signal of an HTTP 429 rate-limit response. Standalone "429" is
# avoided — it shows up in file paths, port numbers, and process IDs.
_RATE_LIMIT_429_NEAR_RE = re.compile(
    r"(?:error|rate|limit|quota|status|too\s+many).{0,40}429"
    r"|429.{0,40}(?:error|rate|limit|quota|status|too\s+many)",
    re.IGNORECASE | re.DOTALL,
)


@dataclass(frozen=True)
class Classification:
    """Result of classifying a pane's visible content.

    ``kind``: the BlockKind enum value.
    ``matched_pattern_id``: id of the matched ``safe_prompts.Pattern`` if
        the pane content matched a YAML entry, else ``None``.
    ``safe_response``: text-with-Enter to send (e.g. ``"1"``); ``None`` if
        the kind has no auto-resolution defined.
    ``safe_keystroke``: named key to send raw (e.g. ``"Escape"``); ``None``
        if no keystroke-level resolution defined. Mutually exclusive with
        ``safe_response`` at apply time — ``safe_response`` wins if both
        are set.
    ``pane_tail``: trailing chunk of pane text the classification was made
        on (used in Pushbullet body + dedup fingerprint).
    ``fingerprint``: short stable hash of the pane tail; survives across
        ticks while the overlay is held, changes when a different overlay
        replaces it.
    """

    kind: BlockKind
    matched_pattern_id: str | None
    safe_response: str | None
    safe_keystroke: str | None
    pane_tail: str
    fingerprint: str


def is_active_status_line(pane_text: str) -> bool:
    """True if the bottom of the pane shows Claude actively progressing.

    The classifier short-circuits on this — we never want to dismiss an
    overlay that's actually a transient status line during a live tool
    call. Inspects the last ``_ACTIVE_TAIL_CHARS`` only; older scrollback
    might mention "Galloping…" from a previous turn and is irrelevant.
    """
    tail = pane_text[-_ACTIVE_TAIL_CHARS:]
    return bool(_BUSY_LINE_RE.search(tail))


def _has_box_drawing(text: str) -> bool:
    """True if the pane tail contains rounded-corner box characters.

    Used as a structural discriminator: the permission classifier,
    survey, and auto-update modal all render inside a framed box. The
    footer banner "✗ Auto-update failed · Try claude doctor" does NOT,
    so this guard prevents the footer from triggering AUTO_UPDATE_MODAL.

    Conservative: requires at least one top-corner AND at least one
    bottom-corner OR side character. A stray ``╭`` in plain text
    (unlikely but possible) won't false-positive.
    """
    has_top = any(c in text for c in _BOX_TOP_CHARS)
    has_close = any(c in text for c in _BOX_BOTTOM_CHARS) or _BOX_SIDE_CHAR in text
    return has_top and has_close


def _fingerprint(text: str) -> str:
    seed = text[-_FINGERPRINT_TAIL_CHARS:]
    return hashlib.sha256(seed.encode("utf-8", errors="replace")).hexdigest()[:16]


def classify(
    pane_text: str,
    catalog: safe_prompts.Catalog | None = None,
) -> Classification:
    """Classify the bottom region of ``pane_text`` into a ``BlockKind``.

    Order of checks (first-match-wins):

    1. Active spinner/finalisation visible → ``NONE`` (worker alive).
    2. Catalog match → use the pattern's ``block_kind`` (or
       ``UNKNOWN_OVERLAY`` if unset) + its ``safe_response`` /
       ``safe_keystroke``.
    3. Heuristic match against built-in signatures (permission classifier
       / survey / auto-update / tip).
    4. Box-drawing chars present but no signature matched → ``UNKNOWN_OVERLAY``.
    5. Otherwise → ``NONE``.

    The catalog YAML is the operator-tunable source of truth; the built-in
    heuristics are the fallback for fresh deployments where the YAML is
    empty (workspace#81's default-empty stance is preserved). Both layers
    coexist by design — operators can override or extend by adding
    catalog entries.
    """
    tail = pane_text[-_TAIL_SCAN_BYTES:]
    fp = _fingerprint(tail)

    if is_active_status_line(pane_text):
        return Classification(
            kind=BlockKind.NONE,
            matched_pattern_id=None,
            safe_response=None,
            safe_keystroke=None,
            pane_tail=tail,
            fingerprint=fp,
        )

    # 2. Catalog (operator-tuned wins over built-ins so YAML entries can
    # narrow false positives without code changes).
    if catalog is not None:
        matched = catalog.match(tail)
        if matched is not None:
            kind_str = (matched.block_kind or "").strip()
            try:
                kind = BlockKind(kind_str) if kind_str else BlockKind.UNKNOWN_OVERLAY
            except ValueError:
                kind = BlockKind.UNKNOWN_OVERLAY
            return Classification(
                kind=kind,
                matched_pattern_id=matched.id,
                safe_response=matched.safe_response or None,
                safe_keystroke=matched.safe_keystroke or None,
                pane_tail=tail,
                fingerprint=fp,
            )

    has_box = _has_box_drawing(tail)
    lower = tail.lower()

    # Workspace#615 — Claude rate-limit banner. Detected ahead of the
    # box-drawing heuristics because the banner is plain text (no box) and
    # would otherwise fall through to NONE / UNKNOWN_OVERLAY. Permission
    # classifier and survey detection both require ``has_box`` so they
    # cannot collide: even if a classifier prompt happened to contain
    # "rate limit" in its command text, the box-drawing structural
    # discriminator below would still classify the pane correctly when
    # the banner is absent.
    if any(p in lower for p in _RATE_LIMIT_PHRASES) or _RATE_LIMIT_429_NEAR_RE.search(tail):
        return Classification(
            kind=BlockKind.CLAUDE_RATE_LIMIT,
            matched_pattern_id=None,
            safe_response=None,
            safe_keystroke=None,
            pane_tail=tail,
            fingerprint=fp,
        )

    # 3a. Permission classifier — needs the menu structure inside a box.
    if has_box and _CLASSIFIER_OPTION_RE.search(tail):
        # Need at least 2 menu options to discriminate from a stray "1. Yes" line.
        opts = _CLASSIFIER_SECOND_OPTION_RE.findall(tail)
        if len(opts) >= 2:
            return Classification(
                kind=BlockKind.PERMISSION_CLASSIFIER,
                matched_pattern_id=None,
                safe_response=None,
                safe_keystroke=None,
                pane_tail=tail,
                fingerprint=fp,
            )

    # 3b. Survey overlay — phrase + box.
    # Workspace#1381 — resolve via the "Dismiss" option (send "0" + Enter),
    # NOT Escape. Live evidence: Escape does not dismiss the session-quality
    # survey ("How is Claude doing this session?"); `otto send <slot> "0"`
    # does. safe_response wins over safe_keystroke at apply time.
    if has_box and any(p in lower for p in _SURVEY_PHRASES):
        return Classification(
            kind=BlockKind.SURVEY_OVERLAY,
            matched_pattern_id=None,
            safe_response="0",
            safe_keystroke=None,
            pane_tail=tail,
            fingerprint=fp,
        )

    # 3c. Auto-update modal — phrase inside a box (NOT just the footer text).
    if has_box and any(p in lower for p in _AUTO_UPDATE_PHRASES):
        return Classification(
            kind=BlockKind.AUTO_UPDATE_MODAL,
            matched_pattern_id=None,
            safe_response=None,
            safe_keystroke="Escape",
            pane_tail=tail,
            fingerprint=fp,
        )

    # 3d. Tip overlay — substring; tip lines come inside a Claude tool-output
    # block frame ``⎿`` so we don't require full box drawing.
    if any(p in lower for p in _TIP_PHRASES):
        return Classification(
            kind=BlockKind.TIP_OVERLAY,
            matched_pattern_id=None,
            safe_response=None,
            safe_keystroke="Escape",
            pane_tail=tail,
            fingerprint=fp,
        )

    # 4. Unrecognised framed overlay — escalate as unknown so the manager
    # knows to look. We deliberately do NOT auto-Escape unknown overlays
    # — Esc on an unknown box might cancel something we wanted (a
    # confirmation, a partially-typed prompt, etc.).
    if has_box:
        # Heuristic: only treat as overlay if the box is recent (in the
        # last ~30 lines) — older scrollback boxes from prior turns
        # don't represent a current block.
        last_lines = "\n".join(tail.splitlines()[-30:])
        if _has_box_drawing(last_lines):
            return Classification(
                kind=BlockKind.UNKNOWN_OVERLAY,
                matched_pattern_id=None,
                safe_response=None,
                safe_keystroke=None,
                pane_tail=tail,
                fingerprint=fp,
            )

    return Classification(
        kind=BlockKind.NONE,
        matched_pattern_id=None,
        safe_response=None,
        safe_keystroke=None,
        pane_tail=tail,
        fingerprint=fp,
    )
