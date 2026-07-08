"""Rule: daemon-enforced 1h auto-release for paused review-required workers
(workspace#1381).

Historically the workspace#1120 auto-release — comment + flip
``wfm:state:in-progress`` → ``wfm:state:awaiting-input`` + ``otto release
--force`` — lived inside the *worker's own poll loop* (kickoff text in
``otto.autonomy``). That made the worker process a single point of failure: if
its ``/loop``/poll wakeup stopped firing near the 1h mark, or a session-quality
survey overlay wedged its next turn, the recipe never ran and the slot dangled
until a manager force-release (observed 3× in one session, 2026-05-27).

This rule reproduces the worker's engagement-based timer **daemon-side** so it
fires regardless of worker liveness. It is the ``in-progress`` counterpart to
``release_idle_in_terminal_state`` (workspace#1222), which only catches slots
whose issue has *already* reached ``awaiting-input``/``triage-blocked``/``done``.

Eligibility (all required):

* The slot has an active worker (not ``manual``).
* The bound issue is OPEN and carries ``wfm:state:in-progress``.
* Its autonomy is ``pr-review-required`` or ``plan-review-required``.
* **A pause-start can be established** from EITHER source below. With neither
  we can't prove the worker is paused (vs still actively building) nor when, so
  we skip rather than release a working worker blindly:

  1. **An authoritative ``review_paused_at`` stamp** (workspace#1417). The
     worker calls ``otto pause-mark`` at its review-pause block, writing
     ``review_paused_at`` into its ``active_workers`` record. This is the
     primary, deterministic source — independent of the worker's polling shape
     or transcript contents.
  2. **A PR discoverable in the worker's JSONL transcript** (the pre-#1417
     fallback, kept for workers predating the stamp). A review-required worker
     only pauses after opening its PR, then polls ``gh pr view <pr_url>`` every
     5 min (so the URL is in its recent assistant turns). We discover it from
     the transcript, NOT the issue body — ``set_pr_for_repo`` only stamps the
     body at ``otto complete`` time, which a *paused* worker hasn't reached.

  **workspace#1417 root cause:** the discovery in (2) used to be the *only* way
  to establish ``pause_started_at`` AND a hard ``continue`` gate. When discovery
  failed (issue-polling instead of PR-polling, URL scrolled out of the scan
  window, plan-review poll shape) the hard cap never ran and the slot wedged
  ~22h. The (1) stamp removes that single point of failure.

Timer (mirrors the worker recipe):

* ``pause_started_at`` = the ``review_paused_at`` stamp if present, else the
  newest discovered-PR ``createdAt``.
* ``last_engagement_at`` = newest comment ``createdAt`` on the issue OR any
  discovered PR authored by a human in ``approve_authors`` — fresh engagement
  resets the clock even without ``/approve`` (the worker is being reviewed).
* ``effective_start = max(pause_started_at, last_engagement_at)``.
* Fire when ``now - effective_start >= timeout_seconds`` **OR**
  ``now - pause_started_at >= max_wait_seconds`` (the hard cap). The cap
  defends the workspace#1351 footgun: Alice, the daemon, and the worker all
  act under the same ``alice`` PAT, so a paused worker's own ``gh`` comment
  is indistinguishable from Alice engagement and would otherwise reset the
  clock forever — the cap guarantees release within ``max_wait_seconds`` of
  PR open regardless.

Dedup is structural: the action flips the issue out of ``in-progress`` and
clears ``active_workers[slot]``, so the next tick can't re-fire (no journal
state needed).

Purity: ``issue_fetcher`` / ``pr_info_fetcher`` / ``pr_refs_extractor`` are
injected by ``tick.py`` so the rule has no ``gh`` / filesystem dependency and is
fully unit-testable. Any fetcher exception is caught and the affected slot is
skipped — a transient ``gh`` outage must never crash the tick, and the next tick
retries.
"""
from __future__ import annotations

import datetime
from pathlib import Path
from typing import Callable

from otto import github_app
from otto import issue as issue_mod
from otto.config import WORKSPACE_REPO, state_label
from otto.daemon.actions import PrReviewAutoReleaseAction
# Reuse the proven transcript-based PR discovery from pr_conflict_block: scans
# the last N assistant turns for a github.com/owner/repo/pull/N URL, gated on a
# `gh pr (view|checks|merge)` invocation (i.e. an actively-polling worker).
from otto.daemon.rules.pr_conflict_block import _extract_pr_refs

WORKER_SLOTS = ("A", "B", "C")

_REVIEW_AUTONOMIES = frozenset({"pr-review-required", "plan-review-required"})
_IN_PROGRESS_LABEL = state_label("in-progress")


def _parse_iso_to_epoch(ts: str) -> float | None:
    """Parse an ISO-8601 timestamp to POSIX epoch (``+00:00`` or ``Z``)."""
    if not ts:
        return None
    try:
        normalised = ts.replace("Z", "+00:00") if ts.endswith("Z") else ts
        return datetime.datetime.fromisoformat(normalised).timestamp()
    except (ValueError, TypeError):
        return None


def _label_names(labels: list[dict]) -> set[str]:
    return {
        lab.get("name") for lab in (labels or [])
        if isinstance(lab, dict) and lab.get("name")
    }


def _newest_human_engagement(
    comments: list[dict], authors: frozenset[str]
) -> float | None:
    """Newest comment epoch authored by a *human* login in ``authors``, or ``None``.

    Workspace#1424 — explicitly skip ``otto-bot[bot]`` (and any GitHub
    App ``…[bot]`` actor). With WFM-toolchain posts now authored by the bot, a
    daemon/`wfm`-CLI comment must NOT reset the engagement clock (that
    "self-comment masquerade" was the workspace#1351 footgun). ``authors`` is
    the human allowlist (``config.approve_authors()``) so a bot login already
    wouldn't match — this is belt-and-suspenders that also documents the intent.
    """
    best: float | None = None
    for c in comments or []:
        login = (c.get("author") or {}).get("login", "")
        if github_app.is_bot_author(login):
            continue
        if login not in authors:
            continue
        epoch = _parse_iso_to_epoch(c.get("createdAt", "") or "")
        if epoch is None:
            continue
        if best is None or epoch > best:
            best = epoch
    return best


def decide(
    *,
    state: dict,
    claude_dir: Path,
    approve_authors: tuple[str, ...],
    issue_fetcher: Callable[[int], dict],
    pr_info_fetcher: Callable[[str, int], dict | None],
    timeout_seconds: int,
    max_wait_seconds: int,
    pr_refs_extractor: Callable[[Path], list[tuple[str, int]]] | None = None,
    now: float | None = None,
) -> list[PrReviewAutoReleaseAction]:
    """Pure-function rule. One action per eligible timed-out slot.

    Args:
        state: ``otto.state.load()`` snapshot — reads ``active_workers``.
        claude_dir: dir holding ``<claude_session_uuid>.jsonl`` transcripts
            (``config.CLAUDE_PROJECT_DIR`` in production). The worker's PR is
            discovered from its transcript, not the issue body.
        approve_authors: human GitHub logins (``config.approve_authors()``).
            Used both to detect engagement and, downstream, as the "human"
            set whose silence the timer measures.
        issue_fetcher: ``(issue_num) -> {"state", "labels", "body",
            "comments"}``. ``comments`` items carry ``author.login`` +
            ``createdAt`` + ``body`` (the ``gh issue view --json comments``
            GraphQL shape). Exceptions are caught per-slot.
        pr_info_fetcher: ``(full_repo, pr_num) -> {"createdAt", "state",
            "comments"} | None`` where ``full_repo`` is ``owner/repo``. Same
            comment shape. ``None`` (or an exception) means "PR info
            unavailable" — that PR contributes no ``createdAt`` / comments.
        timeout_seconds: silence window — ``config.review_required_timeout_seconds()``.
        max_wait_seconds: hard ceiling from ``pause_started_at`` regardless of
            engagement — ``config.review_required_max_wait_seconds()``. Defends
            against the workspace#1351 footgun where a paused worker's own
            ``gh`` comment (authored under the same ``alice`` PAT as Alice)
            would otherwise reset the engagement clock forever.
        pr_refs_extractor: ``(jsonl_path) -> [(full_repo, pr_num), ...]``.
            Defaults to ``pr_conflict_block._extract_pr_refs`` (transcript scan).
            Injected for unit tests.
        now: POSIX epoch; defaults to ``time.time()``.
    """
    if now is None:
        import time as _time
        now = _time.time()
    if pr_refs_extractor is None:
        pr_refs_extractor = _extract_pr_refs

    authors = frozenset(approve_authors)
    active = state.get("active_workers") or {}
    actions: list[PrReviewAutoReleaseAction] = []

    for slot in WORKER_SLOTS:
        worker = active.get(slot)
        if not worker or worker.get("manual"):
            continue
        try:
            issue_num = int(worker.get("issue_num"))
        except (TypeError, ValueError):
            continue

        try:
            raw = issue_fetcher(issue_num)
        except Exception:
            continue  # fail-safe — next tick retries

        if (raw.get("state") or "").upper() == "CLOSED":
            continue  # release_closed_slot owns this case

        labels = raw.get("labels") or []
        if _IN_PROGRESS_LABEL not in _label_names(labels):
            # Not in-progress (e.g. already awaiting-input) — out of scope.
            # release_idle_in_terminal_state handles terminal states.
            continue

        autonomy = issue_mod.get_autonomy(labels)
        if autonomy not in _REVIEW_AUTONOMIES:
            continue

        # workspace#1417 — the authoritative pause-start. ``otto pause-mark``
        # stamps ``review_paused_at`` into the worker's state record the moment
        # the worker enters its review-pause block. This is the fix for the
        # 22h-wedge: previously ``pause_started_at`` could ONLY be derived from
        # a PR discovered in the worker's transcript, so when that discovery
        # failed (the worker polled the *issue* not the PR, the URL scrolled
        # out of the scan window, a plan-review worker whose poll shape differs,
        # …) the hard cap below never ran and the slot dangled forever. The
        # stamp establishes pause-start deterministically, independent of the
        # fragile transcript discovery.
        paused_stamp = _parse_iso_to_epoch(worker.get("review_paused_at") or "")

        # Discover the worker's PR from its JSONL transcript — best-effort now,
        # NOT the gate it used to be. Still useful for: the engagement timer
        # (PR-thread comments), the action's ``pr_ref`` label, and — for workers
        # predating the stamp — the pause-start fallback. A polling worker
        # re-runs ``gh pr view <url>`` every 5 min so the URL is in its recent
        # assistant turns (the issue *body* carries the PR-placeholder until
        # ``otto complete``, which a paused worker hasn't run).
        uuid = worker.get("claude_session_uuid")
        pr_refs: list[tuple[str, int]] = []
        if uuid:
            try:
                pr_refs = list(pr_refs_extractor(claude_dir / f"{uuid}.jsonl"))
            except Exception:
                pr_refs = []

        issue_comments = raw.get("comments") or []

        # Gather PR createdAt + comments across all discovered PRs (one fetch each).
        pr_comments_all: list[dict] = []
        newest_created = -1.0
        newest_ref: tuple[str, int] | None = None
        for (repo, pr_num) in pr_refs:
            try:
                info = pr_info_fetcher(repo, pr_num)
            except Exception:
                continue
            if not info:
                continue
            pr_comments_all.extend(info.get("comments") or [])
            created = _parse_iso_to_epoch(info.get("createdAt", "") or "")
            if created is not None and created > newest_created:
                newest_created = created
                newest_ref = (repo, pr_num)

        # Establish ``pause_started_at``: the stamp is authoritative; otherwise
        # fall back to the newest discovered-PR ``createdAt`` (workers predating
        # the stamp). With NEITHER, we can neither prove the worker is paused
        # (vs still actively building) nor when — skip rather than release a
        # working worker blindly. Next tick retries.
        if paused_stamp is not None:
            pause_started_at = paused_stamp
        elif newest_ref is not None:
            pause_started_at = newest_created
        else:
            continue

        if newest_ref is not None:
            pr_ref_label = f"{newest_ref[0]}#{newest_ref[1]}"
        else:
            # Stamped pause with no discoverable PR — reference the issue
            # (renders as a valid GitHub link in the auto-release comment).
            pr_ref_label = f"{WORKSPACE_REPO}#{issue_num}"

        last_engagement = _newest_human_engagement(
            issue_comments + pr_comments_all, authors
        )
        effective_start = pause_started_at
        if last_engagement is not None and last_engagement > effective_start:
            effective_start = last_engagement

        # Fire when EITHER the engagement-aware timer elapses OR the hard cap
        # from pause-time elapses. The hard cap (workspace#1351) ensures a
        # worker can't keep its slot forever by posting its own alice-PAT
        # comments, which are indistinguishable from Alice's engagement.
        elapsed = int(now - effective_start)
        elapsed_since_pause = int(now - pause_started_at)
        if elapsed < timeout_seconds and elapsed_since_pause < max_wait_seconds:
            continue

        actions.append(PrReviewAutoReleaseAction(
            slot=slot,
            issue_num=issue_num,
            autonomy=autonomy,
            pr_ref=pr_ref_label,
            timeout_seconds=timeout_seconds,
            # Time since the pause began — the honest "how long held" number
            # (>= the engagement-aware elapsed, and what the hard cap measures).
            elapsed_seconds=max(0, elapsed_since_pause),
        ))

    return actions
