"""Rule: detect a worker polling auto-merge on a conflict-blocked PR.

Workspace#751. Catches the failure mode where a worker has shipped a PR
and entered the standard "set auto-merge, then poll" loop:

    gh pr merge <N> --auto --squash || true
    sleep 60 && gh pr view <N> --json mergeStateStatus,mergeable,state ...

If the PR's mergeable state flips to ``DIRTY`` (merge conflict) or
``BEHIND`` (out of sync with base) shortly after open, **auto-merge will
never fire** without a manual rebase. The worker's transcript IS
advancing — ``gh pr view`` runs, the JSONL grows — so:

* ``detect_stuck`` doesn't fire (transcript not silent past 30min).
* ``detect_content_block`` doesn't fire (no overlay; just gh output).
* ``auto_checkpoint`` rotates context; the new session re-enters the loop.

Reference incident: pane A polled ``backend#835`` for 30+ hours during
workspace#654; conversation log + daemon JSONL captured in workspace#744.

Detection signal: cross-cut **worker activity** (PR URL extraction from
JSONL transcript) with **cross-cutting GH state** (``gh pr view --json
mergeStateStatus,mergeable,state``).

The rule mirrors workspace#553's per-fingerprint detail / ladder
pattern:

* T+0 (first detection): record detail, no nudge yet — 1-tick warm-up
  guards against transient ``mergeable=UNKNOWN`` on freshly-opened PRs.
* T+1 tick (warm-up cleared): emit ``PrConflictNudgeAction`` (sent into
  the pane via ``send_text`` + ``submit_return``).
* T+30min/1h/2h/4h: ladder rungs emit ``PrConflictPushAction``
  (``otto push`` to Alice). Capped at 4h.

Exemptions match other Phase-1 rules:

* ghost panes (the ghost rule handles them);
* ``manual`` workers (operator-driven);
* slots in ``awaiting_review_slots`` (workspace#207 — paused at an
  autonomy checkpoint, intentionally idle).

Pure-function ``decide()`` — side effects only via the caller-supplied
``pr_view_fn`` (defaults to ``gh.pr_view``). Tests inject a stub.
"""
from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any, Callable

from otto import gh, transcript
from otto.daemon.actions import (
    PrConflictNudgeAction,
    PrConflictPushAction,
)
from otto.daemon.rules.pr_conflict_common import (
    _CONFLICT_STATUSES,
    _PR_FRESHNESS_THRESHOLD_S,
    _now_iso,
    _parse_iso_z,
    is_conflict,
)

WORKER_SLOTS = ("A", "B", "C")

# Re-escalation ladder, mirroring detect_content_block (workspace#553).
RE_ESCALATION_LADDER_S: tuple[int, ...] = (
    30 * 60,
    60 * 60,
    2 * 60 * 60,
    4 * 60 * 60,
)

# How many recent assistant turns we scan for PR URLs. 50 turns ≈ 50min
# of polling at one Bash call per turn — comfortably exceeds the 30min
# typical re-escalation rung but stays bounded so the regex pass stays
# cheap.
_MAX_TURNS_TO_SCAN = 50

# How long a worker must have been on its issue before we start scanning.
# Gives the original ``gh pr merge --auto`` window to land cleanly before
# we draw conclusions about whether the PR is stuck.
_DEFAULT_ELAPSED_THRESHOLD_S = 20 * 60

# PR URL regex. Captures owner, repo, and PR number from canonical GitHub
# URLs in either bare or markdown-link form.
_PR_URL_RE = re.compile(
    r"github\.com/(?P<owner>[\w.-]+)/(?P<repo>[\w.-]+)/pull/(?P<num>\d+)",
)

# Loose `gh pr` invocation regex. Used as a *secondary* signal — we never
# emit on this alone; a ``_PR_URL_RE`` match must also be present in the
# scanned turns. This keeps stray digits in unrelated `gh` invocations
# from manufacturing phantom PR references.
_GH_PR_CMD_RE = re.compile(
    r"\bgh\s+pr\s+(?:view|checks|merge)\b",
)


def pr_conflict_fingerprint(slot: str, issue_num: int, repo: str, pr_num: int) -> str:
    """The public fingerprint shape (workspace#751 AC).

    ``<slot>:<issue>:pr-conflict:<repo>#<N>`` — colon-separated like
    ``detect_stuck`` / ``detect_content_block`` so operators reading the
    journal don't have to learn a third format.
    """
    return f"{slot}:{issue_num}:pr-conflict:{repo}#{pr_num}"


def _next_ladder_threshold(*, age_s: int, last_pushed_threshold_s: int) -> int | None:
    """Largest ladder threshold T crossed since the last push. None if none."""
    candidate: int | None = None
    for threshold in RE_ESCALATION_LADDER_S:
        if age_s >= threshold and threshold > last_pushed_threshold_s:
            candidate = threshold
    return candidate


def _index_prior_detail(
    prior: list[dict],
) -> dict[tuple[str, int, str, int], dict]:
    """Index prior tick's detail by ``(slot, issue_num, repo, pr_num)``.

    The ``issue_num`` is part of the key (mirroring
    ``detect_content_block._index_prior_detail`` which keys by ``(slot,
    issue_num, kind)``) so that a slot transitioning from one issue to
    another doesn't accidentally inherit warm-up detail from the previous
    issue's PR-conflict tracking — an edge case if the worker on the new
    issue also happens to reference the same ``(repo, pr_num)``.
    """
    out: dict[tuple[str, int, str, int], dict] = {}
    for entry in prior:
        try:
            key = (
                entry["slot"],
                int(entry["issue_num"]),
                entry["repo"],
                int(entry["pr_num"]),
            )
        except (KeyError, ValueError, TypeError):
            continue
        out[key] = entry
    return out


def _extract_pr_refs(
    jsonl_path: Path, *, max_turns: int = _MAX_TURNS_TO_SCAN,
) -> list[tuple[str, int]]:
    """Return unique ``(repo, pr_num)`` references in the last ``max_turns``.

    Scans assistant turns' text + tool_use bash command field for
    ``github.com/owner/repo/pull/N`` URLs. We require an explicit URL
    (``_PR_URL_RE``) — a bare ``gh pr view 835`` without a URL is too
    ambiguous about which repo (the worker's `--repo` flag may have been
    elsewhere). In practice every modern worker session opens PRs with
    ``gh pr create`` which prints the canonical URL, so a polling loop
    will have it in scope.

    We additionally check that the transcript contains at least one
    ``gh pr (view|checks|merge)`` invocation — this gates the rule to
    "actively polling" workers, not workers that just *mentioned* a PR
    URL in passing. Without this, any worker that read CHANGELOG.md
    (which often contains PR links) would have its PR queried.
    """
    if not jsonl_path.exists():
        return []
    turns = transcript.last_assistant_turns(jsonl_path, n=max_turns)
    if not turns:
        return []

    # Aggregate text + tool_use summaries into one corpus; the regex
    # passes handle de-duping naturally.
    corpus_parts: list[str] = []
    for t in turns:
        if t.text:
            corpus_parts.append(t.text)
        for tu in t.tool_uses:
            corpus_parts.append(tu)
    corpus = "\n".join(corpus_parts)

    if not _GH_PR_CMD_RE.search(corpus):
        return []

    # NOTE on case sensitivity. GitHub repo references are case-INsensitive
    # at the API layer but the URL preserves whatever case the linker used.
    # We deliberately preserve the case captured in the transcript so the
    # nudge body shows the URL the worker actually saw. Within a single
    # worker session the case is invariant in practice — `gh pr create`
    # outputs the canonical URL and subsequent `gh pr view <num>` calls
    # don't echo a URL — so this is a non-issue. If a future worker
    # explicitly mixes cases (very unlikely), at worst the rule would
    # query gh twice in one tick and emit two warm-up entries; both
    # entries would resolve to the same PR and the duplicate is bounded.
    seen: set[tuple[str, int]] = set()
    refs: list[tuple[str, int]] = []
    for m in _PR_URL_RE.finditer(corpus):
        owner = m.group("owner")
        repo_part = m.group("repo")
        try:
            num = int(m.group("num"))
        except ValueError:
            continue
        full_repo = f"{owner}/{repo_part}"
        key = (full_repo, num)
        if key in seen:
            continue
        seen.add(key)
        refs.append(key)
    return refs


def decide(
    *,
    state: dict,
    claude_dir: Path,
    live_uuids: set[str],
    awaiting_review_slots: set[str] | None = None,
    previously_pr_conflict_detail: list[dict] | None = None,
    pr_view_fn: Callable[..., dict[str, Any]] | None = None,
    elapsed_threshold_s: int = _DEFAULT_ELAPSED_THRESHOLD_S,
    pr_freshness_threshold_s: int = _PR_FRESHNESS_THRESHOLD_S,
    now: float | None = None,
) -> tuple[list, list[dict]]:
    """Returns ``(new_actions, current_pr_conflict_detail)``.

    See module docstring for semantics. ``pr_view_fn`` defaults to
    ``gh.pr_view``; tests inject a stub. Failures bubble up only as
    no-op (the rule is never allowed to crash a tick).

    Each entry in the returned ``current_pr_conflict_detail`` list:

    .. code-block:: python

        {
            "fingerprint": "A:751:pr-conflict:acme/backend#835",
            "slot": "A",
            "issue_num": 751,
            "repo": "acme/backend",
            "pr_num": 835,
            "merge_state_status": "DIRTY",
            "first_seen_at": "2026-05-02T18:00:00Z",
            "first_seen_ts": 1714672800.0,
            "last_pushed_threshold_s": 0,  # 0/1800/3600/7200/14400 as ladder advances
            "nudged_at": None,             # ISO-Z once nudge fires; None pre-warm-up
        }
    """
    awaiting_review_slots = awaiting_review_slots or set()
    previously_pr_conflict_detail = previously_pr_conflict_detail or []
    pr_view_fn = pr_view_fn or gh.pr_view
    now = now if now is not None else time.time()

    actions: list = []
    current_detail: list[dict] = []

    panes = state.get("panes", {})
    active = state.get("active_workers", {}) or {}
    prior_index = _index_prior_detail(previously_pr_conflict_detail)

    for slot in WORKER_SLOTS:
        if slot not in panes:
            continue
        if panes[slot].get("iterm_session_uuid") not in live_uuids:
            continue  # ghost — skip, ghost rule handles it
        worker = active.get(slot)
        if worker is None:
            continue  # idle
        if worker.get("manual"):
            continue
        if slot in awaiting_review_slots:
            continue  # workspace#207 — paused at an autonomy checkpoint

        # ``started_at`` is the canonical dispatch timestamp on
        # active_workers entries (ISO-Z string, set by
        # ``state.set_active_worker``). Conservative: skip workers whose
        # state entry predates this field — better to under-detect than
        # to misclassify legacy state.
        started_at_ts = _parse_iso_z(worker.get("started_at") or "")
        if started_at_ts is None:
            continue
        elapsed_s = max(0, int(now - started_at_ts))
        if elapsed_s < elapsed_threshold_s:
            continue

        uuid = worker.get("claude_session_uuid")
        if not uuid:
            continue
        jsonl_path = claude_dir / f"{uuid}.jsonl"
        pr_refs = _extract_pr_refs(jsonl_path)
        if not pr_refs:
            continue

        for repo, pr_num in pr_refs:
            try:
                pr_view = pr_view_fn(pr_num, repo=repo)
            except Exception:
                # gh failures (404, network, rate limit) shouldn't crash
                # the tick. Skip this PR and try the next one.
                continue

            pr_state = pr_view.get("state")
            if pr_state != "OPEN":
                continue  # closed/merged → done, no nudge

            mss = pr_view.get("mergeStateStatus") or ""
            mergeable = pr_view.get("mergeable") or ""

            # Emit only on real conflicts — DIRTY/BEHIND or
            # mergeable=CONFLICTING. ``BLOCKED`` alone (with
            # mergeable=MERGEABLE) means "waiting on required checks",
            # which is the worker correctly waiting; do NOT nudge.
            if not is_conflict(merge_state_status=mss, mergeable=mergeable):
                continue

            created_at_ts = _parse_iso_z(pr_view.get("createdAt") or "")
            if (
                created_at_ts is not None
                and (now - created_at_ts) < pr_freshness_threshold_s
            ):
                continue  # PR <2min old — skip racy mergeable=UNKNOWN window

            issue_num = worker["issue_num"]
            fp_str = pr_conflict_fingerprint(
                slot=slot, issue_num=issue_num, repo=repo, pr_num=pr_num,
            )
            prior = prior_index.get((slot, int(issue_num), repo, pr_num))

            if prior is None:
                # First detection — warm-up tick. Record detail but no
                # action. Next tick with the same fingerprint will fire
                # the nudge.
                current_detail.append({
                    "fingerprint": fp_str,
                    "slot": slot,
                    "issue_num": issue_num,
                    "repo": repo,
                    "pr_num": pr_num,
                    "merge_state_status": mss or mergeable,
                    "first_seen_at": _now_iso(now),
                    "first_seen_ts": now,
                    "last_pushed_threshold_s": 0,
                    "nudged_at": None,
                })
                continue

            # Held block. Carry forward first_seen_at + last_pushed_threshold_s.
            first_seen_ts = float(prior.get("first_seen_ts") or now)
            first_seen_at_iso = prior.get("first_seen_at") or _now_iso(first_seen_ts)
            last_pushed = int(prior.get("last_pushed_threshold_s") or 0)
            nudged_at = prior.get("nudged_at")
            age_s = max(0, int(now - first_seen_ts))

            detail = {
                "fingerprint": fp_str,
                "slot": slot,
                "issue_num": issue_num,
                "repo": repo,
                "pr_num": pr_num,
                "merge_state_status": mss or mergeable,
                "first_seen_at": first_seen_at_iso,
                "first_seen_ts": first_seen_ts,
                "last_pushed_threshold_s": last_pushed,
                "nudged_at": nudged_at,
            }

            if nudged_at is None:
                # Warm-up done — emit the nudge.
                actions.append(PrConflictNudgeAction(
                    slot=slot,
                    issue_num=issue_num,
                    repo=repo,
                    pr_num=pr_num,
                    merge_state_status=mss or mergeable,
                    fingerprint=fp_str,
                ))
                detail["nudged_at"] = _now_iso(now)
                current_detail.append(detail)
                continue

            # Already nudged. Check whether we've crossed a re-escalation rung.
            next_threshold = _next_ladder_threshold(
                age_s=age_s, last_pushed_threshold_s=last_pushed,
            )
            if next_threshold is not None:
                actions.append(PrConflictPushAction(
                    slot=slot,
                    issue_num=issue_num,
                    repo=repo,
                    pr_num=pr_num,
                    merge_state_status=mss or mergeable,
                    fingerprint=fp_str,
                    age_s=age_s,
                ))
                detail["last_pushed_threshold_s"] = next_threshold
            current_detail.append(detail)

    return actions, current_detail
