"""otto validate — post a dev-validation marker on a tracking issue (workspace#1417).

A worker (or the monitor) calls this AFTER verifying its change in `dev` (dev
health endpoints, a targeted dev smoke / Playwright / ``llm_calls`` check) and
BEFORE the issue is treated as terminal. It posts a machine-parseable
``✅ dev-validated:`` comment carrying a one-line evidence summary.

The marker is the signal that distinguishes "merged to `dev`" from "validated in
`dev`": the ``close_on_dev_merge`` auto-close backstop keys its close on it, and
``/wfm-review`` reads it to flag any item that merged but was never validated (a
terminal-state violation). Per-change-type validation bars are documented in
``docs/wfm-operations.md``.
"""
from __future__ import annotations

from otto import config, gh, log
from otto.config import LABEL_PREFIX, WORKSPACE_REPO

# Hidden, stable token so consumers (close_on_dev_merge, /wfm-review) can grep
# for the marker without false-matching prose that happens to say "validated".
DEV_VALIDATED_MARKER = f"<!-- {LABEL_PREFIX}dev-validated -->"


class ValidateError(RuntimeError):
    """Raised when the validation request is malformed (e.g. empty evidence)."""


def validate(*, num: int, evidence: str, by_pane: str | None = None) -> dict:
    """Post a ``✅ dev-validated:`` marker comment to workspace issue ``num``.

    ``evidence`` must be a non-empty one-liner describing the dev verification
    (refusing a hollow marker is the point — the marker means "actually checked
    in dev," not "merged and assumed green"). Returns the gh comment response
    ``{"html_url", "created_at"}``, or ``{"status": "skipped-trunk", ...}`` when
    the completion policy is trunk (dev-validation is a no-op there).
    """
    # Phase 5 — dev-validation only exists under a dev-first policy. Under trunk,
    # merging to the default branch IS terminal (GitHub-native `Closes #N`), so
    # there is no "merged-but-not-validated" middle state and no marker to post.
    # No-op with a clear message rather than posting a meaningless marker.
    if not config.COMPLETION_POLICY.requires_dev_validation:
        msg = (
            f"otto validate: branch_model={config.COMPLETION_POLICY.name} — merging "
            "to the default branch is terminal, so dev-validation is a no-op "
            "(no marker posted)."
        )
        log.append(
            cmd="validate",
            args={"issue_num": num},
            result={"status": "skipped-trunk", "reason": msg},
            by_pane=by_pane or "worker",
        )
        return {"status": "skipped-trunk", "message": msg}

    evidence = (evidence or "").strip()
    if not evidence:
        raise ValidateError(
            "otto validate: --evidence is required — a one-line summary of the "
            "dev verification (health checks, smoke/E2E, llm_calls, browser). "
            "Refusing to post a hollow validation marker."
        )
    body = f"✅ dev-validated: {evidence}\n\n{DEV_VALIDATED_MARKER}"
    resp = gh.issue_comment(num, repo=WORKSPACE_REPO, body=body)
    log.append(
        cmd="validate",
        args={"issue_num": num, "evidence": evidence},
        result={"status": "ok", "comment_url": resp.get("html_url")},
        by_pane=by_pane or "worker",
    )
    return resp
