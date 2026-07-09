"""Prompt-render pipeline (Otto Phase 4).

A leaf module: fills project ``{{TOKEN}}`` values from config/profile ``vars``,
strips the ``<!-- {{X}} set in otto.yaml … -->`` scaffolding comments, and
guards that no ``{{…}}`` survives into a dispatched prompt (fail-loud). Imports
nothing from the dispatch/gh/state stack so any render site can use it.
"""
from __future__ import annotations

import re
from collections.abc import Mapping

# Matches a project/runtime token: ``{{NAME}}`` where NAME is an identifier.
_TOKEN_RE = re.compile(r"\{\{[A-Za-z_]\w*\}\}")
# Matches the scaffolding hint comment, e.g.
# ``<!-- {{APP_URL}} set in otto.yaml / your profile -->`` plus one optional
# leading space so stripping an inline hint doesn't leave a doubled space.
_HINT_RE = re.compile(r" ?<!--\s*\{\{[A-Za-z_]\w*\}\}\s+set in otto\.yaml[^>]*-->")


class UnresolvedTokenError(RuntimeError):
    """Raised when a rendered prompt still contains ``{{…}}`` tokens."""


def substitute_vars(text: str, project_vars: Mapping[str, str]) -> str:
    """Replace each ``{{TOKEN}}`` whose ``TOKEN`` is a key in ``project_vars``."""
    for token, value in project_vars.items():
        text = text.replace("{{" + token + "}}", value)
    return text


def strip_hint_comments(text: str) -> str:
    """Remove the ``<!-- {{X}} set in otto.yaml … -->`` scaffolding comments."""
    return _HINT_RE.sub("", text)


def assert_no_unresolved_tokens(text: str, *, context: str) -> None:
    """Raise ``UnresolvedTokenError`` if any ``{{TOKEN}}`` remains in ``text``."""
    leftovers = sorted(set(_TOKEN_RE.findall(text)))
    if leftovers:
        raise UnresolvedTokenError(
            f"unresolved token(s) in {context}: {', '.join(leftovers)}. "
            f"Set them under `vars:` in otto.yaml or the active profile."
        )


def render_prompt(
    template: str,
    *,
    runtime_subs: Mapping[str, str],
    autonomy_blocks: Mapping[str, str],
    project_vars: Mapping[str, str],
    context: str,
) -> str:
    """Compose the render pipeline and guard the result.

    Order: autonomy blocks → strip hint comments → runtime scalar subs →
    project vars → fail-loud guard. Autonomy blocks may themselves contain
    runtime tokens (e.g. ``{{issue_num}}``), so they are injected before the
    scalar pass. Hint comments are stripped before ``substitute_vars`` so the
    ``{{TOKEN}}`` inside them is removed while still in token form.

    ``runtime_subs`` keys are the full-brace form (``"{{issue_num}}"``);
    ``project_vars`` keys are bare token names (``"APP_URL"``).
    """
    out = template
    for key, value in autonomy_blocks.items():
        out = out.replace("{{" + key + "}}", value)
    out = strip_hint_comments(out)
    for key, value in runtime_subs.items():
        out = out.replace(key, value)
    out = substitute_vars(out, project_vars)
    assert_no_unresolved_tokens(out, context=context)
    return out
