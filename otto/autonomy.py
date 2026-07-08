"""Per-task autonomy gating — kickoff template injection (workspace#207).

The worker kickoff template carries three placeholders,
``{{plan_review_block}}``, ``{{pr_review_block}}``, and
``{{plan_pr_merge_instruction}}``, which are filled at dispatch time based on
the issue's ``wfm:autonomy:*`` label:

- ``full`` (and missing label): the two review-block placeholders → empty
  string and ``plan_pr_merge_instruction`` → the default auto-merge text, so
  the kickoff is byte-identical to a pre-#1494 ``full`` kickoff for back-compat.
- ``pr-review-required``: ``pr_review_block`` gets the STOP-after-PR-open block;
  ``plan_review_block`` stays empty; ``plan_pr_merge_instruction`` → the default
  auto-merge text (a pr-review worker's *plan doc* is not gated — only its final
  implementation PR is, via ``pr_review_block``).
- ``plan-review-required``: ``plan_review_block`` gets the STOP-after-plan-PR
  block; ``pr_review_block`` stays empty; ``plan_pr_merge_instruction`` → a
  "**do NOT merge** the plan PR (neither ``--auto`` nor a direct merge); leave
  it open as your pause artifact" instruction. This is the dispatch-time half
  of the workspace#1494 plan-review gate hardening — it stops a compliant
  worker self-merging its plan doc before Alice reviews it (the dispatch churn
  on workspace#1473/#1475). The daemon backstop
  ``disable_premature_plan_automerge`` is the mechanical (non-prompt) half for
  the auto-merge vector on product-repo plan PRs.

Centralising the per-level text here means the daemon's stuck-detection
exemption rule and any future autonomy levels share a single source of truth
for "what does the worker do at this checkpoint."
"""
from __future__ import annotations

from otto.config import DEFAULT_AUTONOMY


# The default step-1 plan-PR merge instruction (full / pr-review-required).
# Byte-for-byte the clause that was previously hard-coded inline in
# ``worker-kickoff.md`` step 1, lifted here so it can vary by autonomy level
# (workspace#1494). Changing this text changes the dispatched kickoff for
# ``full`` workers — a test asserts the rendered ``full`` kickoff is unchanged.
_DEFAULT_PLAN_PR_MERGE = (
    " (set auto-merge so the plan doc lands on `main` as soon as CI passes — "
    "this gives the workflow manager visibility into your direction)"
)

# The plan-review-required override: the open plan PR IS the pause artifact, so
# the worker must NOT merge it (neither auto-merge nor a direct `gh pr merge`)
# until the approval signal lands. Covers BOTH self-merge vectors — the
# workspace#1475 incident was a *direct* merge under the shared `alice` PAT
# (workspace auto-merge is disallowed), not `--auto`.
_PLAN_REVIEW_PLAN_PR_MERGE = (
    " — but because autonomy is `plan-review-required`, **do NOT merge this plan "
    "PR**: do not enable auto-merge (`--auto`) and do not run a direct `gh pr "
    "merge`. Leave it **open**; the open plan PR is your pause artifact "
    "(see the STOP block below). You merge it yourself only *after* the plan is "
    "approved"
)


_PR_REVIEW_BLOCK = """
> ⚠️ **STOP HERE for human review** — autonomy = `pr-review-required`.
>
> The PR is open. **Do NOT merge. Do NOT run `pulumi up`. Do NOT run smoke
> tests. Do NOT call `otto complete`** until a human reviewer has reviewed and approved.
>
> Approval surface (whichever the human reviewer clicks first wins):
>
> 1. A comment containing `/approve` (case-insensitive, whitespace-separated
>    token) on the PR.
> 2. A comment containing `/approve` on this workspace issue thread.
>
> While waiting:
>
> - **First, stamp the pause start (run once, immediately):**
>   `otto pause-mark {{issue_num}} --slot {{slot}}`. This records the
>   authoritative pause-start time the daemon's auto-release reads
>   (workspace#1417), so the hard cap fires even if the daemon can't find your
>   PR in your transcript. It is idempotent — running it again won't reset the
>   clock — but you only need it once.
> - Call `otto push "[#{{issue_num}}] paused for PR review — autonomy=pr-review-required. PR: <pr_url>"` exactly **once**.
> - Then poll every 5 minutes via `gh pr view <pr_url> --json comments`
>   and `gh issue view {{issue_num}} --json comments` for the `/approve`
>   token. The daemon's stuck-detection treats this paused state as expected
>   and will NOT Pushbullet you.
> - Once approved, resume from step 4 (`pulumi up` if applicable, smoke tests,
>   merge, `otto complete`).
>
> **You do NOT self-release (workspace#1381).** The always-on daemon enforces
> the auto-release for you — comment + flip `wfm:state:in-progress` →
> `wfm:state:awaiting-input` + archive your slot — measured from the
> `otto pause-mark` stamp above (workspace#1417 made this stamp authoritative so
> the timer no longer depends on the daemon discovering your PR in your
> transcript — the cause of a past 22h slot wedge). The clock resets on any
> fresh human comment on the issue or PR, with an unconditional hard cap.
> Default timeout `${OTTO_REVIEW_REQUIRED_TIMEOUT_S:-3600}` seconds. This holds
> even if your poll loop wedges or your process exits, so just keep polling;
> there is no release recipe for you to run. When a human reviewer comments `/approve`
> after a daemon release, the daemon's `redispatch_on_approve` rule
> (workspace#1229) routes the awaiting-input issue back to `backlog` and a
> fresh worker is dispatched automatically.
"""

_PLAN_REVIEW_BLOCK = """
> ⚠️ **STOP HERE for human review** — autonomy = `plan-review-required`.
>
> The plan PR is open. **Do NOT start implementation. Do NOT begin step 2.
> Do NOT merge the plan PR** (neither auto-merge nor a direct `gh pr merge`)
> until a human reviewer has reviewed the plan and approved. The open plan PR IS your
> pause artifact — merging it before approval is the exact churn this gate
> exists to prevent (workspace#1494).
>
> Approval surface (whichever the human reviewer clicks first wins):
>
> 1. A comment containing `/approve` (case-insensitive, whitespace-separated
>    token) on the plan PR.
> 2. A comment containing `/approve` on this workspace issue thread.
> 3. The label `wfm:plan-approved` applied to this workspace issue.
>
> While waiting:
>
> - **First, stamp the pause start (run once, immediately):**
>   `otto pause-mark {{issue_num}} --slot {{slot}}`. This records the
>   authoritative pause-start time the daemon's auto-release reads
>   (workspace#1417), so the hard cap fires even if the daemon can't find your
>   plan PR in your transcript. It is idempotent — running it again won't reset
>   the clock — but you only need it once.
> - Call `otto push "[#{{issue_num}}] paused for plan review — autonomy=plan-review-required. Plan PR: <pr_url>"` exactly **once**.
> - Then poll every 5 minutes via `gh pr view <pr_url> --json comments`,
>   `gh issue view {{issue_num}} --json comments`, and
>   `gh issue view {{issue_num}} --json labels` for the approval signal.
>   The daemon's stuck-detection treats this paused state as expected and
>   will NOT Pushbullet you.
> - Once approved, continue with step 2 (Implement).
>
> **You do NOT self-release (workspace#1381).** The always-on daemon enforces
> the auto-release for you — comment + flip `wfm:state:in-progress` →
> `wfm:state:awaiting-input` + archive your slot — measured from the
> `otto pause-mark` stamp above (workspace#1417 made this stamp authoritative so
> the timer no longer depends on the daemon discovering your plan PR in your
> transcript — the cause of a past 22h slot wedge). The clock resets on any
> fresh human comment on the issue or PR, with an unconditional hard cap.
> Default timeout `${OTTO_REVIEW_REQUIRED_TIMEOUT_S:-3600}` seconds. This holds
> even if your poll loop wedges or your process exits, so just keep polling;
> there is no release recipe for you to run. When a human reviewer comments `/approve`
> (or applies `wfm:plan-approved`) after a daemon release, the daemon's
> `redispatch_on_approve` rule (workspace#1229) routes the awaiting-input issue
> back to `backlog` and a fresh worker is dispatched automatically.
"""


_AUTONOMY_BLOCKS: dict[str, dict[str, str]] = {
    "full": {
        "pr_review_block": "",
        "plan_review_block": "",
        "plan_pr_merge_instruction": _DEFAULT_PLAN_PR_MERGE,
    },
    "pr-review-required": {
        "pr_review_block": _PR_REVIEW_BLOCK,
        "plan_review_block": "",
        "plan_pr_merge_instruction": _DEFAULT_PLAN_PR_MERGE,
    },
    "plan-review-required": {
        "pr_review_block": "",
        "plan_review_block": _PLAN_REVIEW_BLOCK,
        "plan_pr_merge_instruction": _PLAN_REVIEW_PLAN_PR_MERGE,
    },
}


def blocks_for(level: str | None) -> dict[str, str]:
    """Return the per-placeholder substitutions for an autonomy level.

    Falls back to ``DEFAULT_AUTONOMY`` when ``level`` is ``None`` (no label
    set on the issue) or when the level is unknown — both produce the ``full``
    substitutions (empty review blocks + the default auto-merge instruction),
    so the kickoff text is byte-identical to a pre-#1494 ``full`` kickoff.
    That's the back-compat guarantee.
    """
    if level is None or level not in _AUTONOMY_BLOCKS:
        return _AUTONOMY_BLOCKS[DEFAULT_AUTONOMY]
    return _AUTONOMY_BLOCKS[level]
