"""Tests for the gating-marker helpers (workspace#290).

The gating marker lives in the canonical ``<!-- wfm-tracking -->`` block
as ``gating: #N`` (or ``gating: N``). The daemon's re_triage rule reads
it before deciding whether to fire — when the gating issue is open,
re-triage defers regardless of new comments. This file covers parse,
write, clear, and round-trip semantics.
"""
from __future__ import annotations

import pytest

from otto import issue as issue_mod


def _parsed_with_metadata(metadata: dict[str, str]) -> dict:
    return {
        "repos": [],
        "brief": "",
        "acceptance_criteria": [],
        "notes": "",
        "metadata": metadata,
    }


class TestGetGating:
    def test_parses_hash_prefixed(self):
        parsed = _parsed_with_metadata({"gating": "#196"})
        assert issue_mod.get_gating(parsed) == 196

    def test_parses_bare_number(self):
        # Manager may type `gating: 196` without the `#` — accept it.
        parsed = _parsed_with_metadata({"gating": "196"})
        assert issue_mod.get_gating(parsed) == 196

    def test_returns_none_when_field_missing(self):
        parsed = _parsed_with_metadata({"priority": "p1"})
        assert issue_mod.get_gating(parsed) is None

    def test_returns_none_when_metadata_missing(self):
        parsed = {"repos": [], "brief": ""}
        assert issue_mod.get_gating(parsed) is None

    def test_returns_none_on_empty_string(self):
        parsed = _parsed_with_metadata({"gating": ""})
        assert issue_mod.get_gating(parsed) is None

    def test_returns_none_on_malformed_value(self):
        # "not-a-number" → fall through. Conservative: `re_triage` then
        # behaves as if no gating marker existed (i.e. fires re-triage as
        # normal). The alternative of raising would risk crashing the
        # daemon tick on a single malformed body.
        parsed = _parsed_with_metadata({"gating": "not-a-number"})
        assert issue_mod.get_gating(parsed) is None

    def test_extracts_first_number_when_value_has_extra_text(self):
        # "#196 (web infra)" — strip annotations.
        parsed = _parsed_with_metadata({"gating": "#196 (web infra)"})
        assert issue_mod.get_gating(parsed) == 196


class TestSetGating:
    def test_writes_canonical_hash_form(self):
        parsed = _parsed_with_metadata({})
        issue_mod.set_gating(parsed, 196)
        assert parsed["metadata"]["gating"] == "#196"

    def test_creates_metadata_dict_if_missing(self):
        parsed = {"repos": [], "brief": ""}
        issue_mod.set_gating(parsed, 196)
        assert parsed["metadata"]["gating"] == "#196"

    def test_overwrites_existing_value(self):
        parsed = _parsed_with_metadata({"gating": "#42"})
        issue_mod.set_gating(parsed, 196)
        assert parsed["metadata"]["gating"] == "#196"


class TestClearGating:
    def test_removes_field(self):
        parsed = _parsed_with_metadata({"gating": "#196", "priority": "p1"})
        issue_mod.clear_gating(parsed)
        assert "gating" not in parsed["metadata"]
        assert parsed["metadata"]["priority"] == "p1"

    def test_no_op_when_field_missing(self):
        parsed = _parsed_with_metadata({"priority": "p1"})
        issue_mod.clear_gating(parsed)
        assert parsed["metadata"] == {"priority": "p1"}

    def test_no_op_when_metadata_missing(self):
        parsed = {"repos": [], "brief": ""}
        issue_mod.clear_gating(parsed)  # must not raise
        # Either no metadata or empty metadata is fine.
        assert issue_mod.get_gating(parsed) is None


class TestRoundtrip:
    def test_set_render_parse_roundtrips(self):
        # The marker must survive a full body render+parse cycle —
        # otherwise the daemon's ``apply_re_triage`` (which renders the
        # body to bump last_triage_seen_comment) would silently strip the
        # gating marker on every re-triage attempt.
        parsed_before = {
            "repos": [],
            "brief": "test brief",
            "acceptance_criteria": ["AC1"],
            "notes": "",
            "metadata": {"priority": "p1", "source": "user"},
        }
        issue_mod.set_gating(parsed_before, 196)
        rendered = issue_mod.render_body(parsed_before)
        parsed_after = issue_mod.parse_body(rendered)
        assert issue_mod.get_gating(parsed_after) == 196

    def test_clear_render_parse_strips_marker(self):
        parsed = _parsed_with_metadata({"gating": "#196", "priority": "p1"})
        # render also needs the other required fields
        parsed["repos"] = []
        parsed["brief"] = "test"
        parsed["acceptance_criteria"] = []
        parsed["notes"] = ""
        issue_mod.clear_gating(parsed)
        rendered = issue_mod.render_body(parsed)
        parsed_after = issue_mod.parse_body(rendered)
        assert issue_mod.get_gating(parsed_after) is None
