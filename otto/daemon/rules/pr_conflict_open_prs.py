"""Rule: detect open worker PRs whose mergeStateStatus is DIRTY / BEHIND.

Workspace#944. Orthogonal axis to workspace#751's transcript-axis rule
(``pr_conflict_block``): catches PRs that go DIRTY *after* the worker has
stopped paying attention to them. Concrete reference incident: bot#150
/ #152 / #154 sat 1h+ with 0 CI checks on 2026-05-09 after ``main``
advanced under them. The worker had already moved off the polling loop
(or `/clear`-ed for unrelated work) so the workspace#751 rule's
JSONL-transcript gate didn't fire.

Failure mode summary:

* ``detect_stuck`` only fires on transcript silence past 30min; an
  exited worker has no transcript.
* ``pr_conflict_block`` requires the worker to actively poll
  ``gh pr (view|checks|merge)`` for that specific PR.
* This rule has neither requirement — it enumerates every open PR a
  worker has ever opened (signalled by ``Generated with Claude Code``
  in the PR body) and queries GH state directly.

Detection signal: cross-cutting GH state (``gh pr view --json
mergeable,mergeStateStatus,files,body,createdAt``) against the *set*
of open worker PRs discoverable from JSONL files modified in the
last 14 days.

The rule emits up to three actions per (PR, conflict-state) fingerprint:

* ``PrConflictCommentAction`` — one-time PR comment with the rebase
  recipe + conflicting-file list. Dedup is two-layer: in-memory
  ``previously_detail`` + a durable GH-marker
  (``<!-- wfm-pr-conflict-fingerprint:<fp> -->``) embedded in the
  comment body. The marker survives daemon restart and multi-VM races.
* ``PrConflictRedispatchAction`` — parent-issue comment with a
  ``## wfm-daemon: PR conflict`` kickoff prefix, fired when the
  original worker has already exited the slot.
* ``PrConflictNudgeAction`` (reused from #751) — when the worker is
  still active on the slot. Routes through the same pane keystroke
  path as the transcript-axis rule's nudge.
* ``PrConflictPushAction`` (reused from #751) — when the slot is
  paused awaiting review (autonomy ``pr-review-required``).

Plus ``PrConflictLogAction`` for forensic-only entries on warm-up
ticks and cascade-guard delays.

Pure-function ``decide()`` — side effects only via the caller-supplied
``pr_view_fn`` (defaults to ``gh.pr_view``).
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Callable

from otto import config, gh, transcript
from otto.daemon.actions import (
    PrConflictCommentAction,
    PrConflictLogAction,
    PrConflictNudgeAction,
    PrConflictPushAction,
    PrConflictRedispatchAction,
)
from otto.daemon.rules.pr_conflict_common import (
    _PR_FRESHNESS_THRESHOLD_S,
    _now_iso,
    _parse_iso_z,
    is_conflict,
)

WORKER_SLOTS = ("A", "B", "C")

# Default warm-up window: a DIRTY PR must hold for ≥10min after first
# observation before the rule emits surface actions. This is independent
# of the GH-side freshness guard (``_PR_FRESHNESS_THRESHOLD_S=120s``)
# which gates against the immediate post-creation UNKNOWN window.
_DEFAULT_WARMUP_WINDOW_S = 10 * 60

# Default JSONL recency window for enumeration. Sessions older than this
# are unlikely to have an open PR; the ``stat()`` filter keeps the per-tick
# scan cheap on long-lived VMs (hundreds of historical JSONLs).
_DEFAULT_RECENT_JSONL_AGE_S = 14 * 24 * 60 * 60

# Default cascade-guard window. If a peer PR was merged within this many
# seconds of THIS PR's first-DIRTY observation, defer the nudge by one
# tick to let the worker who just merged land any follow-on PRs.
_DEFAULT_CASCADE_WINDOW_S = 120

# Worker-PR identifier: any PR opened by Claude Code carries this footer
# in the body. The `/pr` slash-command flow enforces it. A hand-rolled
# PR without the footer is correctly excluded — the daemon has no
# business commenting on an operator's work.
_WORKER_PR_BODY_MARKERS = (
    "Generated with [Claude Code]",
    "Generated with Claude Code",
    "Co-Authored-By: Claude",
)

# PR URL regex — same shape as the transcript-axis rule.
_PR_URL_RE = re.compile(
    r"github\.com/(?P<owner>[\w.-]+)/(?P<repo>[\w.-]+)/pull/(?P<num>\d+)",
)

# Detection signal that a worker actually opened the PR (vs. just
# referenced it in passing). Either ``gh pr create`` output, an explicit
# ``gh pr view|checks|merge`` invocation, or the PR URL appearing in a
# Bash tool_use input (the `/pr` flow writes the PR URL to its stdout
# right after creation, which the transcript captures verbatim).
_GH_PR_CMD_RE = re.compile(
    r"\bgh\s+pr\s+(?:view|checks|merge|create)\b",
)

# Close-keyword extraction. Workspace#444 enforces bare ``#N`` (or the
# fully-qualified ``<owner>/<workspace-repo>#N`` for cross-repo PRs) —
# anything else is rejected at PR-CI time, so the regex only needs to
# handle the two valid forms. We accept ``Closes``/``Close``/``Closed``/
# ``Fixes``/``Fix``/``Fixed``/``Resolves``/``Resolve``/``Resolved`` to
# match GitHub's own auto-close keyword set. The cross-repo prefix is
# sourced from the configured workspace repo (otto.yaml).
_CLOSE_KEYWORD_RE = re.compile(
    r"(?:Close[sd]?|Fix(?:e[sd])?|Resolve[sd]?)\s+"
    r"(?:" + re.escape(config.WORKSPACE_REPO) + r")?#(?P<num>\d+)",
    re.IGNORECASE,
)


def open_pr_fingerprint(*, repo: str, pr_num: int, conflict_state: str) -> str:
    """Canonical fingerprint for a (PR, conflict-state) tuple.

    Includes ``conflict_state`` so a DIRTY → CLEAN → DIRTY flip produces
    two distinct fingerprints (and thus two PR comments). A steady
    DIRTY observation across ticks stays on the same fingerprint and
    only fires one comment.
    """
    return f"pr-conflict-open:{repo}#{pr_num}:{conflict_state}"


def _extract_pr_refs_from_jsonl(
    jsonl_path: Path, *, max_turns: int = 200,
) -> list[tuple[str, int]]:
    """Extract every (repo, pr_num) the worker actually OPENED or polled.

    A relaxed variant of ``pr_conflict_block._extract_pr_refs``: we
    accept ``gh pr (view|checks|merge|create)`` as the signal that the
    worker engaged with the PR (not just mentioned it). The corpus
    includes assistant text + tool_use commands, same as the
    transcript-axis rule.

    Returns deduped ``(owner/repo, pr_num)`` tuples preserving the case
    captured in the transcript.
    """
    if not jsonl_path.exists():
        return []
    turns = transcript.last_assistant_turns(jsonl_path, n=max_turns)
    if not turns:
        return []

    corpus_parts: list[str] = []
    for t in turns:
        if t.text:
            corpus_parts.append(t.text)
        for tu in t.tool_uses:
            corpus_parts.append(tu)
    corpus = "\n".join(corpus_parts)

    if not _GH_PR_CMD_RE.search(corpus):
        return []

    seen: set[tuple[str, int]] = set()
    refs: list[tuple[str, int]] = []
    for m in _PR_URL_RE.finditer(corpus):
        try:
            num = int(m.group("num"))
        except ValueError:
            continue
        full_repo = f"{m.group('owner')}/{m.group('repo')}"
        key = (full_repo, num)
        if key in seen:
            continue
        seen.add(key)
        refs.append(key)
    return refs


def _enumerate_candidate_prs(
    *,
    claude_dir: Path,
    now: float,
    recent_jsonl_age_s: int,
) -> dict[tuple[str, int], list[str]]:
    """Walk ``claude_dir`` for JSONLs modified in last ``recent_jsonl_age_s``.

    Returns ``{(repo, pr_num): [uuid_a, uuid_b, ...]}`` — the list of
    JSONL UUIDs (filename stems) that referenced each PR. We keep the
    UUID list so the rule can resolve "is the active worker's session
    one of these?" by intersecting with ``state.active_workers``.
    """
    if not claude_dir.exists():
        return {}
    cutoff = now - recent_jsonl_age_s
    candidates: dict[tuple[str, int], list[str]] = {}
    for jsonl_path in claude_dir.glob("*.jsonl"):
        try:
            mtime = jsonl_path.stat().st_mtime
        except OSError:
            continue
        if mtime < cutoff:
            continue
        uuid = jsonl_path.stem
        for ref in _extract_pr_refs_from_jsonl(jsonl_path):
            candidates.setdefault(ref, []).append(uuid)
    return candidates


def _is_worker_pr(pr_view: dict[str, Any]) -> bool:
    """True iff the PR body contains a Claude-Code footer marker.

    The narrow exclusion (an operator's hand-rolled PR without the
    footer) is intentional: the daemon should NEVER comment on a PR
    Alice opened by hand. The ``/pr`` slash-command flow stamps the
    footer on every worker PR, so this is a near-zero-false-negative
    filter in practice.
    """
    body = pr_view.get("body") or ""
    return any(marker in body for marker in _WORKER_PR_BODY_MARKERS)


def _extract_parent_issue_num(pr_body: str) -> int | None:
    """Return the workspace tracking-issue number from the PR body, if any.

    Matches GitHub's auto-close keyword set (Close/Closes/Fix/Fixes/
    Resolve/Resolves and their tense variants), in either same-repo
    (``Closes #N``) or cross-repo (``Closes acme/workspace#N``)
    form. Workspace#444 enforces these as the only valid forms at PR-CI
    time.
    """
    if not pr_body:
        return None
    m = _CLOSE_KEYWORD_RE.search(pr_body)
    if not m:
        return None
    try:
        return int(m.group("num"))
    except ValueError:
        return None


def _resolve_active_slot(
    *,
    repo: str,
    pr_num: int,
    candidate_uuids: list[str],
    state: dict,
    live_uuids: set[str],
) -> str | None:
    """Identify the slot whose active worker has THIS PR in its JSONL.

    A slot qualifies if all of:

    * ``state.active_workers[slot]`` is set (not None / not cooling).
    * The worker is not ``manual=True``.
    * The slot's iTerm pane is in ``live_uuids`` (not ghost).
    * The slot's ``claude_session_uuid`` appears in ``candidate_uuids``.

    Returns the slot name (``"A"``/``"B"``/``"C"``) or None when no
    active worker holds this PR.
    """
    panes = state.get("panes", {}) or {}
    active = state.get("active_workers", {}) or {}
    candidate_set = set(candidate_uuids)
    for slot in WORKER_SLOTS:
        if slot not in panes:
            continue
        if panes[slot].get("iterm_session_uuid") not in live_uuids:
            continue
        worker = active.get(slot)
        if worker is None:
            continue
        if worker.get("manual"):
            continue
        if worker.get("claude_session_uuid") in candidate_set:
            return slot
    return None


def _index_prior_detail(
    prior: list[dict],
) -> dict[str, dict]:
    """Index prior tick's detail entries by fingerprint string.

    The fingerprint includes ``conflict_state`` (so DIRTY→clean→DIRTY
    naturally lands on a fresh key). Malformed prior entries (missing
    fingerprint) are silently dropped — they represent a rolling-upgrade
    edge case that resolves itself on the next tick.
    """
    out: dict[str, dict] = {}
    for entry in prior:
        fp = entry.get("fingerprint")
        if isinstance(fp, str) and fp:
            out[fp] = entry
    return out


def _cascade_correlation(
    *,
    first_seen_ts: float,
    recent_pr_merges: list[dict],
    cascade_window_s: int,
) -> str | None:
    """Return the ``"owner/repo#N"`` of a peer PR merged within the
    cascade window, or None.

    ``recent_pr_merges`` is the list of ``{"repo": "owner/repo",
    "pr_num": int, "merged_ts": float}`` dicts the caller assembled
    from a ``runtime/log.jsonl`` scan (see ``_recent_pr_merges_from_log``
    below). Temporal-proximity is the load-bearing predicate: the plan
    notes that GH GraphQL doesn't cheaply expose conflicting-file SHAs,
    and temporal proximity carries ~95% of the signal in practice.
    """
    best: dict | None = None
    for m in recent_pr_merges:
        merged_ts = m.get("merged_ts")
        if not isinstance(merged_ts, (int, float)):
            continue
        if abs(first_seen_ts - merged_ts) > cascade_window_s:
            continue
        if best is None or float(merged_ts) > float(best["merged_ts"]):
            best = m
    if best is None:
        return None
    return f"{best['repo']}#{best['pr_num']}"


def _recent_pr_merges_from_log(
    log_path: Path,
    *,
    now: float,
    cascade_window_s: int,
) -> list[dict]:
    """Scan ``runtime/log.jsonl`` for ``otto complete`` events in the
    cascade window.

    The ``otto.complete.complete`` command writes ``cmd="complete"``
    with ``args.prs={"<repo-short>": "<pr_num>"}`` (e.g.
    ``{"workspace": "754"}``). We extract each entry as
    ``{"repo": "acme/<short>", "pr_num": int,
    "merged_ts": float}``. Best-effort: log file missing /
    JSON-corrupt lines are silently skipped — the cascade guard is a
    nice-to-have, never a hard correctness gate.

    Note: ``otto complete`` ticks the issue checkbox but only the
    final repo PR carries the close-keyword. We treat every ticked
    repo as a recently-merged candidate; the worst case is one extra
    one-tick deferral, which is fine.
    """
    if not log_path.exists():
        return []
    cutoff = now - cascade_window_s
    merges: list[dict] = []
    try:
        with log_path.open() as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    import json
                    entry = json.loads(line)
                except (json.JSONDecodeError, ValueError):
                    continue
                if entry.get("cmd") != "complete":
                    continue
                ts_raw = entry.get("ts")
                merged_ts = _parse_iso_z(ts_raw) if isinstance(ts_raw, str) else None
                if merged_ts is None or merged_ts < cutoff:
                    continue
                prs = ((entry.get("args") or {}).get("prs") or {})
                if not isinstance(prs, dict):
                    continue
                for repo_short, pr_num_raw in prs.items():
                    try:
                        pr_num = int(pr_num_raw)
                    except (TypeError, ValueError):
                        continue
                    owner = (
                        config.WORKSPACE_REPO.split("/", 1)[0]
                        if config.WORKSPACE_REPO
                        else ""
                    )
                    merges.append({
                        "repo": f"{owner}/{repo_short}",
                        "pr_num": pr_num,
                        "merged_ts": merged_ts,
                    })
    except OSError:
        return []
    return merges


def decide(
    *,
    state: dict,
    claude_dir: Path,
    live_uuids: set[str],
    awaiting_review_slots: set[str] | None = None,
    previously_detail: list[dict] | None = None,
    pr_view_fn: Callable[..., dict[str, Any]] | None = None,
    recent_pr_merges: list[dict] | None = None,
    now: float | None = None,
    recent_jsonl_age_s: int = _DEFAULT_RECENT_JSONL_AGE_S,
    freshness_threshold_s: int = _PR_FRESHNESS_THRESHOLD_S,
    warmup_window_s: int = _DEFAULT_WARMUP_WINDOW_S,
    cascade_window_s: int = _DEFAULT_CASCADE_WINDOW_S,
    autonomy_lookup_fn: Callable[[int], str | None] | None = None,
) -> tuple[list, list[dict]]:
    """Return ``(actions, current_detail)``.

    Pure function — all GH side effects are via caller-supplied
    callables. ``pr_view_fn(num, *, repo)`` returns the GH PR view
    dict (``state``, ``mergeStateStatus``, ``mergeable``, ``createdAt``,
    ``files``, ``body``, ``author``). ``recent_pr_merges`` is the
    pre-computed cascade-guard signal — pass an empty list when no
    merges happened recently. ``autonomy_lookup_fn(parent_issue_num)``
    returns the issue's autonomy level (``"full"`` /
    ``"pr-review-required"`` / etc.) or None when not labelled; defaults
    to None for all issues (treated as ``"full"``).

    Detail entry shape:

    .. code-block:: python

        {
            "fingerprint": "pr-conflict-open:<repo>#<N>:<state>",
            "repo": "acme/bot",
            "pr_num": 150,
            "conflict_state": "DIRTY",
            "first_seen_at": "2026-05-11T07:30:00Z",
            "first_seen_ts": 1714672800.0,
            "acted_at": None,    # ISO-Z once surface actions fired
            "delayed_once": False,  # cascade-guard one-tick deferral fired
            "correlated_with_pr": None,
        }
    """
    awaiting_review_slots = awaiting_review_slots or set()
    previously_detail = previously_detail or []
    pr_view_fn = pr_view_fn or gh.pr_view
    recent_pr_merges = recent_pr_merges or []
    now = now if now is not None else __import__("time").time()
    autonomy_lookup_fn = autonomy_lookup_fn or (lambda _n: None)

    actions: list = []
    current_detail: list[dict] = []
    prior_index = _index_prior_detail(previously_detail)

    # Step 1 — enumerate candidate (repo, pr_num) tuples from JSONLs.
    candidates = _enumerate_candidate_prs(
        claude_dir=claude_dir, now=now,
        recent_jsonl_age_s=recent_jsonl_age_s,
    )

    for (repo, pr_num), candidate_uuids in sorted(candidates.items()):
        # Step 2 — query GH state for this PR.
        try:
            pr_view = pr_view_fn(pr_num, repo=repo)
        except Exception:
            # Network / 404 / rate limit shouldn't crash the tick. Skip
            # this PR; we'll retry on the next tick.
            continue

        if pr_view.get("state") != "OPEN":
            continue  # MERGED / CLOSED — no action needed.

        if not _is_worker_pr(pr_view):
            continue  # Operator-authored PR; daemon stays out.

        created_ts = _parse_iso_z(pr_view.get("createdAt") or "")
        if (
            created_ts is not None
            and (now - created_ts) < freshness_threshold_s
        ):
            continue  # GH's mergeable computation hasn't settled yet.

        mss = (pr_view.get("mergeStateStatus") or "").upper()
        mergeable = (pr_view.get("mergeable") or "").upper()
        if not is_conflict(merge_state_status=mss, mergeable=mergeable):
            continue

        # ``conflict_state`` is whichever of DIRTY/BEHIND surfaced;
        # CONFLICTING comes from ``mergeable`` when ``mergeStateStatus``
        # is otherwise unhelpful (rare but possible).
        if mss in ("DIRTY", "BEHIND"):
            conflict_state = mss
        else:
            conflict_state = "CONFLICTING"

        fingerprint = open_pr_fingerprint(
            repo=repo, pr_num=pr_num, conflict_state=conflict_state,
        )
        prior = prior_index.get(fingerprint)

        # Touched files — actionable for the reader but not a strict
        # conflict-only subset (GH doesn't expose that cheaply).
        files_raw = pr_view.get("files") or []
        conflicting_files = tuple(
            f.get("path", "") for f in files_raw if isinstance(f, dict) and f.get("path")
        )

        # Step 3 — first detection or in-flight?
        if prior is None:
            first_seen_ts = now
            first_seen_at = _now_iso(now)
            detail = {
                "fingerprint": fingerprint,
                "repo": repo,
                "pr_num": pr_num,
                "conflict_state": conflict_state,
                "first_seen_at": first_seen_at,
                "first_seen_ts": first_seen_ts,
                "acted_at": None,
                "delayed_once": False,
                "correlated_with_pr": None,
            }
            actions.append(PrConflictLogAction(
                repo=repo, pr_num=pr_num, conflict_state=conflict_state,
                fingerprint=fingerprint, reason="warmup-tick",
            ))
            current_detail.append(detail)
            continue

        first_seen_ts = float(prior.get("first_seen_ts") or now)
        first_seen_at = prior.get("first_seen_at") or _now_iso(first_seen_ts)
        acted_at = prior.get("acted_at")
        delayed_once = bool(prior.get("delayed_once", False))
        correlated_with_pr = prior.get("correlated_with_pr")

        detail = {
            "fingerprint": fingerprint,
            "repo": repo,
            "pr_num": pr_num,
            "conflict_state": conflict_state,
            "first_seen_at": first_seen_at,
            "first_seen_ts": first_seen_ts,
            "acted_at": acted_at,
            "delayed_once": delayed_once,
            "correlated_with_pr": correlated_with_pr,
        }

        # Already fired surface actions on a previous tick for this
        # fingerprint — suppress, only record the carry-forward detail.
        if acted_at is not None:
            current_detail.append(detail)
            continue

        # Still in warm-up window? Emit a log-only entry so the activity
        # feed reflects the ongoing observation.
        age_s = max(0, int(now - first_seen_ts))
        if age_s < warmup_window_s:
            actions.append(PrConflictLogAction(
                repo=repo, pr_num=pr_num, conflict_state=conflict_state,
                fingerprint=fingerprint, reason="warmup-tick",
            ))
            current_detail.append(detail)
            continue

        # Warm-up satisfied. Cascade guard?
        cascade_target = _cascade_correlation(
            first_seen_ts=first_seen_ts,
            recent_pr_merges=recent_pr_merges,
            cascade_window_s=cascade_window_s,
        )
        if cascade_target is not None and not delayed_once:
            detail["delayed_once"] = True
            detail["correlated_with_pr"] = cascade_target
            actions.append(PrConflictLogAction(
                repo=repo, pr_num=pr_num, conflict_state=conflict_state,
                fingerprint=fingerprint, reason="cascade-guard-delay",
                correlated_with_pr=cascade_target,
            ))
            current_detail.append(detail)
            continue

        # Ready to act. Resolve worker state + autonomy.
        active_slot = _resolve_active_slot(
            repo=repo, pr_num=pr_num,
            candidate_uuids=candidate_uuids,
            state=state, live_uuids=live_uuids,
        )

        parent_issue_num = _extract_parent_issue_num(pr_view.get("body") or "")
        autonomy = (
            autonomy_lookup_fn(parent_issue_num) if parent_issue_num else None
        )

        # The one-time PR comment fires regardless of worker state —
        # operators reading the PR get the rebase recipe even if no
        # slot is currently dispatched on the issue.
        actions.append(PrConflictCommentAction(
            repo=repo, pr_num=pr_num, conflict_state=conflict_state,
            conflicting_files=conflicting_files, fingerprint=fingerprint,
            correlated_with_pr=correlated_with_pr,
        ))

        # Decide the redispatch surface.
        if active_slot is not None and active_slot in awaiting_review_slots:
            # Paused-for-review: push to Alice rather than typing into
            # the pane (the slot is intentionally silent).
            active = state.get("active_workers", {}).get(active_slot) or {}
            issue_num = int(active.get("issue_num") or (parent_issue_num or 0))
            actions.append(PrConflictPushAction(
                slot=active_slot, issue_num=issue_num,
                repo=repo, pr_num=pr_num,
                merge_state_status=conflict_state,
                fingerprint=fingerprint, age_s=age_s,
            ))
        elif active_slot is not None and autonomy != "pr-review-required":
            # Live worker — nudge into the pane.
            active = state.get("active_workers", {}).get(active_slot) or {}
            issue_num = int(active.get("issue_num") or (parent_issue_num or 0))
            actions.append(PrConflictNudgeAction(
                slot=active_slot, issue_num=issue_num,
                repo=repo, pr_num=pr_num,
                merge_state_status=conflict_state,
                fingerprint=fingerprint,
            ))
        elif parent_issue_num is not None:
            # Worker has exited (or autonomy=pr-review-required without an
            # active slot): file a comment on the parent issue with the
            # kickoff prefix. The next dispatch tick picks it up.
            actions.append(PrConflictRedispatchAction(
                parent_issue_num=parent_issue_num,
                repo=repo, pr_num=pr_num,
                conflict_state=conflict_state,
                conflicting_files=conflicting_files,
                fingerprint=fingerprint,
                correlated_with_pr=correlated_with_pr,
            ))
        # else: no parent issue + no live slot — the comment alone is
        # the only surface we can act on. That branch is correct silence.

        detail["acted_at"] = _now_iso(now)
        current_detail.append(detail)

    return actions, current_detail
