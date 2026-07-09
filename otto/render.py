"""Prompt-render pipeline (Otto Phase 4).

A leaf module: validates that every project ``{{TOKEN}}`` a prompt template
references has a configured substitution (config/profile ``vars`` — plus the
runtime and autonomy substitutions), fills them, and strips the
``<!-- {{X}} set in otto.yaml … -->`` scaffolding comments. Imports nothing
from the dispatch/gh/state stack so any render site can use it.

**Validation is injection-proof.** It runs after autonomy blocks are injected
(so a block's own ``{{issue_num}}`` etc. are validated too) but *before* any
runtime/var VALUE is substituted. So a substituted value that happens to
contain ``{{something}}`` — a ``TEST_COMMAND`` of ``pytest -k {{name}}``, or an
issue title with literal braces — can never falsely trip the guard, and a
referenced-but-unconfigured token of ANY shape (incl. non-identifier, e.g.
``{{SLACK-CHANNEL}}``) is still caught.
"""
from __future__ import annotations

import re
from collections.abc import Iterable, Mapping

# Any ``{{…}}`` token literal on a single line. Broad on purpose: catches
# non-identifier tokens (e.g. ``{{SLACK-CHANNEL}}``) so a missing one can't slip
# the guard. Non-greedy + no newline so adjacent ``{{a}}{{b}}`` split cleanly.
_TOKEN_SCAN_RE = re.compile(r"\{\{[^{}\n]+?\}\}")
# The scaffolding hint comment, e.g. ``<!-- {{APP_URL}} set in otto.yaml /
# your profile -->`` plus one optional leading space so stripping an inline
# hint doesn't leave a doubled space.
_HINT_RE = re.compile(r" ?<!--\s*\{\{[A-Za-z_]\w*\}\}\s+set in otto\.yaml[^>]*-->")


class UnresolvedTokenError(RuntimeError):
    """Raised when a template references a ``{{token}}`` with no substitution."""


def substitute_vars(text: str, project_vars: Mapping[str, str]) -> str:
    """Replace each ``{{TOKEN}}`` whose ``TOKEN`` is a key in ``project_vars``."""
    for token, value in project_vars.items():
        text = text.replace("{{" + token + "}}", value)
    return text


def strip_hint_comments(text: str) -> str:
    """Remove the ``<!-- {{X}} set in otto.yaml … -->`` scaffolding comments."""
    return _HINT_RE.sub("", text)


def assert_tokens_resolvable(
    text: str, *, fillable: Iterable[str], context: str
) -> None:
    """Fail loud if ``text`` still references a ``{{token}}`` literal not in
    ``fillable``.

    ``fillable`` is the set of exact ``{{…}}`` literals the render will fill
    (runtime keys and one per project var). Call this on text that has had its
    autonomy blocks injected but NOT its runtime/var values substituted yet, so
    a value containing ``{{…}}`` can never trip it. Hint comments are stripped
    before scanning so the ``{{TOKEN}}`` inside them isn't counted.
    """
    fillable = set(fillable)
    present = _TOKEN_SCAN_RE.findall(strip_hint_comments(text))
    missing = sorted({t for t in present if t not in fillable})
    if missing:
        raise UnresolvedTokenError(
            f"unresolved token(s) in {context}: {', '.join(missing)}. "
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
    """Validate then fill a prompt template.

    Steps: inject autonomy blocks → strip hint comments → **guard** (every
    residual ``{{token}}`` must be fillable by a runtime sub or project var) →
    runtime scalar subs → project vars. The guard runs before any value is
    substituted, so it is injection-proof (see module docstring).

    ``runtime_subs`` keys are the full-brace form (``"{{issue_num}}"``);
    ``project_vars`` keys are bare token names (``"APP_URL"``).
    """
    out = template
    for key, value in autonomy_blocks.items():
        out = out.replace("{{" + key + "}}", value)
    out = strip_hint_comments(out)
    fillable = set(runtime_subs) | {"{{" + k + "}}" for k in project_vars}
    assert_tokens_resolvable(out, fillable=fillable, context=context)
    for key, value in runtime_subs.items():
        out = out.replace(key, value)
    out = substitute_vars(out, project_vars)
    return out
