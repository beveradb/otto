from __future__ import annotations

import pytest

from otto.render import (
    UnresolvedTokenError,
    assert_tokens_resolvable,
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


def test_guard_passes_when_all_tokens_fillable():
    assert_tokens_resolvable(
        "app {{APP_URL}} on #{{issue_num}}",
        fillable={"{{APP_URL}}", "{{issue_num}}"},
        context="kickoff",
    )  # no raise


def test_guard_raises_on_unfillable_token():
    with pytest.raises(UnresolvedTokenError) as e:
        assert_tokens_resolvable(
            "app {{APP_URL}} and {{DEV_URL}}",
            fillable={"{{APP_URL}}"},
            context="kickoff",
        )
    msg = str(e.value)
    assert "{{DEV_URL}}" in msg and "{{APP_URL}}" not in msg and "kickoff" in msg


def test_guard_catches_non_identifier_token():
    # A hyphenated (non-identifier) token that isn't configured must NOT slip.
    with pytest.raises(UnresolvedTokenError) as e:
        assert_tokens_resolvable(
            "ping {{SLACK-CHANNEL}}", fillable=set(), context="kickoff"
        )
    assert "{{SLACK-CHANNEL}}" in str(e.value)


def test_guard_ignores_hint_comment_tokens():
    assert_tokens_resolvable(
        "x <!-- {{APP_URL}} set in otto.yaml / your profile -->",
        fillable=set(),  # APP_URL only appears inside the stripped hint
        context="kickoff",
    )  # no raise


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


def test_render_prompt_var_value_containing_braces_does_not_false_abort():
    # A var VALUE with a {{…}} substring (e.g. a templated test command) must
    # NOT trip the guard — the token is validated before the value is filled.
    out = render_prompt(
        "run {{TEST_COMMAND}}",
        runtime_subs={},
        autonomy_blocks={},
        project_vars={"TEST_COMMAND": "pytest -k {{name}}"},
        context="kickoff",
    )
    assert out == "run pytest -k {{name}}"


def test_render_prompt_runtime_value_containing_braces_does_not_false_abort():
    out = render_prompt(
        "title: {{title}}",
        runtime_subs={"{{title}}": "fix {{foo}} bug"},
        autonomy_blocks={},
        project_vars={},
        context="kickoff",
    )
    assert out == "title: fix {{foo}} bug"


def test_render_prompt_validates_block_internal_token_happy():
    # A token that only appears inside an injected block is validated too;
    # here {{issue_num}} inside the block IS a runtime key → OK.
    out = render_prompt(
        "start{{pr_review_block}}",
        runtime_subs={"{{issue_num}}": "9"},
        autonomy_blocks={"pr_review_block": " poll #{{issue_num}}"},
        project_vars={},
        context="kickoff",
    )
    assert out == "start poll #9"


def test_render_prompt_catches_unfillable_block_internal_token():
    with pytest.raises(UnresolvedTokenError) as e:
        render_prompt(
            "start{{pr_review_block}}",
            runtime_subs={},  # {{issue_num}} NOT provided
            autonomy_blocks={"pr_review_block": " poll #{{issue_num}}"},
            project_vars={},
            context="kickoff",
        )
    assert "{{issue_num}}" in str(e.value)
