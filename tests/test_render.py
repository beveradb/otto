from __future__ import annotations

import pytest

from otto.render import (
    UnresolvedTokenError,
    assert_no_unresolved_tokens,
    render_prompt,
    strip_hint_comments,
    substitute_vars,
)


def test_substitute_vars_replaces_all_occurrences():
    out = substitute_vars("a {{X}} b {{X}} {{Y}}", {"X": "1", "Y": "2"})
    assert out == "a 1 b 1 2"


def test_substitute_vars_leaves_unknown_tokens():
    assert substitute_vars("{{X}} {{Z}}", {"X": "1"}) == "1 {{Z}}"


def test_strip_hint_comments_removes_only_the_hint_shape():
    text = (
        "Name {{PROJECT_NAME}} <!-- {{PROJECT_NAME}} set in otto.yaml / your profile -->.\n"
        "<!-- a normal comment stays -->"
    )
    out = strip_hint_comments(text)
    assert "set in otto.yaml" not in out
    assert "a normal comment stays" in out
    assert "Name {{PROJECT_NAME}} ." not in out  # no doubled space left


def test_guard_raises_on_leftover_token():
    with pytest.raises(UnresolvedTokenError) as e:
        assert_no_unresolved_tokens("hello {{APP_URL}} and {{DEV_URL}}", context="kickoff")
    msg = str(e.value)
    assert "{{APP_URL}}" in msg and "{{DEV_URL}}" in msg and "kickoff" in msg


def test_guard_passes_when_clean():
    assert_no_unresolved_tokens("all resolved here", context="kickoff")  # no raise


def test_render_prompt_full_pipeline():
    template = (
        "You are a {{PROJECT_NAME}} worker on #{{issue_num}}."
        "<!-- {{PROJECT_NAME}} set in otto.yaml / your profile -->"
        "{{pr_review_block}}"
    )
    out = render_prompt(
        template,
        runtime_subs={"{{issue_num}}": "42"},
        autonomy_blocks={"pr_review_block": " Ping #{{issue_num}} when paused."},
        project_vars={"PROJECT_NAME": "Acme"},
        context="kickoff",
    )
    assert out == "You are a Acme worker on #42. Ping #42 when paused."
    assert "{{" not in out


def test_render_prompt_fails_loud_on_missing_project_var():
    with pytest.raises(UnresolvedTokenError):
        render_prompt(
            "app at {{APP_URL}}",
            runtime_subs={},
            autonomy_blocks={},
            project_vars={},  # APP_URL missing
            context="kickoff",
        )
