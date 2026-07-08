"""Tests for the safe-prompts catalog (issue #82)."""
from __future__ import annotations

import textwrap

import pytest


def _write_yaml(tmp_path, body: str):
    p = tmp_path / "safe-prompts.yaml"
    p.write_text(textwrap.dedent(body).lstrip())
    return p


def test_load_empty_catalog_returns_empty_list(tmp_path):
    from otto import safe_prompts
    p = _write_yaml(tmp_path, """
        version: 1
        patterns: []
    """)
    cat = safe_prompts.load(p)
    assert cat.patterns == []
    assert cat.version == 1


def test_load_missing_file_returns_empty_catalog(tmp_path):
    from otto import safe_prompts
    cat = safe_prompts.load(tmp_path / "does-not-exist.yaml")
    assert cat.patterns == []


def test_load_parses_pattern_fields(tmp_path):
    from otto import safe_prompts
    p = _write_yaml(tmp_path, """
        version: 1
        patterns:
          - id: edit-skill
            description: Edit ~/.claude/skills/**
            match_any:
              - "Do you want to make this edit"
            require_all:
              - ".claude/skills/"
            safe_response: "1"
            rationale: Skill files are local config
    """)
    cat = safe_prompts.load(p)
    assert len(cat.patterns) == 1
    pat = cat.patterns[0]
    assert pat.id == "edit-skill"
    assert pat.match_any == ["Do you want to make this edit"]
    assert pat.require_all == [".claude/skills/"]
    assert pat.safe_response == "1"
    assert pat.rationale == "Skill files are local config"


def test_match_returns_none_on_empty_catalog(tmp_path):
    from otto import safe_prompts
    cat = safe_prompts.Catalog(version=1, patterns=[])
    assert cat.match("anything goes here") is None


def test_match_any_with_one_match_returns_pattern(tmp_path):
    from otto import safe_prompts
    p = _write_yaml(tmp_path, """
        version: 1
        patterns:
          - id: edit-skill
            match_any:
              - "Do you want to make this edit"
            safe_response: "1"
    """)
    cat = safe_prompts.load(p)
    pane = "...some box rendered by Claude Code...\nDo you want to make this edit to ~/foo?\n  1. Yes  2. No"
    m = cat.match(pane)
    assert m is not None
    assert m.id == "edit-skill"


def test_match_any_no_match_returns_none(tmp_path):
    from otto import safe_prompts
    p = _write_yaml(tmp_path, """
        version: 1
        patterns:
          - id: edit-skill
            match_any:
              - "Do you want to make this edit"
            safe_response: "1"
    """)
    cat = safe_prompts.load(p)
    assert cat.match("Just a regular log line, nothing prompty here") is None


def test_match_any_matches_but_require_all_does_not(tmp_path):
    from otto import safe_prompts
    p = _write_yaml(tmp_path, """
        version: 1
        patterns:
          - id: edit-skill
            match_any:
              - "Do you want to make this edit"
            require_all:
              - ".claude/skills/"
            safe_response: "1"
    """)
    cat = safe_prompts.load(p)
    # match_any hits but require_all (".claude/skills/") absent → no match
    pane = "Do you want to make this edit to /etc/passwd?"
    assert cat.match(pane) is None


def test_match_is_case_insensitive(tmp_path):
    from otto import safe_prompts
    p = _write_yaml(tmp_path, """
        version: 1
        patterns:
          - id: edit-skill
            match_any:
              - "do you want to make this edit"
            safe_response: "1"
    """)
    cat = safe_prompts.load(p)
    pane = "DO YOU WANT TO MAKE THIS EDIT to ~/.claude/skills/foo.md?"
    assert cat.match(pane) is not None


def test_first_match_wins(tmp_path):
    from otto import safe_prompts
    p = _write_yaml(tmp_path, """
        version: 1
        patterns:
          - id: first
            match_any: ["edit"]
            safe_response: "1"
          - id: second
            match_any: ["edit"]
            safe_response: "2"
    """)
    cat = safe_prompts.load(p)
    m = cat.match("Please confirm the edit operation.")
    assert m is not None
    assert m.id == "first"
    assert m.safe_response == "1"


def test_pattern_with_no_match_any_never_matches(tmp_path):
    """A pattern that has no match_any entries is degenerate and must never match."""
    from otto import safe_prompts
    p = _write_yaml(tmp_path, """
        version: 1
        patterns:
          - id: degenerate
            require_all: ["foo"]
            safe_response: "1"
    """)
    cat = safe_prompts.load(p)
    assert cat.match("foo bar baz") is None


def test_unknown_yaml_keys_ignored_gracefully(tmp_path):
    """Future-proofing: extra fields in YAML must not crash the loader."""
    from otto import safe_prompts
    p = _write_yaml(tmp_path, """
        version: 1
        patterns:
          - id: edit-skill
            match_any: ["edit"]
            safe_response: "1"
            future_field: "ignore me"
            another: 42
        top_level_extra: "ignore"
    """)
    cat = safe_prompts.load(p)
    assert len(cat.patterns) == 1
    assert cat.patterns[0].id == "edit-skill"
