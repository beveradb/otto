"""Completion policies (Otto Phase 5).

``branch_model`` selects how work reaches "done":

- ``trunk``: merging a PR to the default branch **is** the terminal state —
  GitHub's native ``Closes #N`` auto-closes the issue. No dev-validation and no
  close-on-dev-merge backstop.
- ``dev-first``: work merges to a staging/integration branch first, and that
  merge is **not** terminal. ``otto validate`` marks the change dev-validated,
  then the issue closes; a prod release is a separate, human-gated step the
  daemon never triggers.

A leaf module (imports nothing from ``otto``) so config and the daemon can
consume it freely.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class CompletionPolicy:
    """How an issue reaches its terminal (done) state for a deployment.

    ``merge_is_terminal`` is the single semantic axis: whether merging a PR is
    itself the end state (trunk) or an intermediate one (dev-first). The two
    lifecycle gates derive from it.
    """

    name: str
    merge_is_terminal: bool

    @property
    def requires_dev_validation(self) -> bool:
        """dev-first requires an ``otto validate`` marker before an issue is
        treated as done; under trunk the marker is meaningless (merge = done)."""
        return not self.merge_is_terminal

    @property
    def runs_close_on_dev_merge_backstop(self) -> bool:
        """The ``close_on_dev_merge`` daemon rule exists only because a merge to
        a non-default branch doesn't fire GitHub's native ``Closes #N``. Under
        trunk it does, so the backstop is off."""
        return not self.merge_is_terminal


TRUNK = CompletionPolicy(name="trunk", merge_is_terminal=True)
DEV_FIRST = CompletionPolicy(name="dev-first", merge_is_terminal=False)


def make_policy(branch_model: str | None) -> CompletionPolicy:
    """Select the completion policy from ``branch_model``.

    Anything other than ``dev-first`` (including ``trunk``, empty, or an unknown
    value) resolves to the safe ``trunk`` default — merging to the default
    branch is terminal.
    """
    if branch_model == "dev-first":
        return DEV_FIRST
    return TRUNK
