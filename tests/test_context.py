"""Tests for wfm/context.py — per-pane context-window measurement.

Issue #70: read the API-returned `message.usage` from the worker's JSONL
and compute ctx_used / ctx_max / ctx_pct. The JSONL records the EXACT
token counts the API itself counted, so this is strictly more accurate
than any local re-tokenization.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from otto import context


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _assistant_entry(*, model="claude-opus-4-7", input_tokens=0, cache_creation=0,
                     cache_read=0, output_tokens=0, stop_reason="end_turn"):
    """Build a single assistant JSONL entry mirroring the live shape."""
    return {
        "type": "assistant",
        "message": {
            "model": model,
            "stop_reason": stop_reason,
            "usage": {
                "input_tokens": input_tokens,
                "cache_creation_input_tokens": cache_creation,
                "cache_read_input_tokens": cache_read,
                "output_tokens": output_tokens,
            },
            "content": [{"type": "text", "text": "ok"}],
        },
    }


def _write_jsonl(path: Path, *entries):
    path.write_text("\n".join(json.dumps(e) for e in entries) + "\n")


# ---------------------------------------------------------------------------
# read_context()
# ---------------------------------------------------------------------------


def test_read_context_extracts_last_assistant_usage(tmp_path):
    p = tmp_path / "session.jsonl"
    _write_jsonl(
        p,
        _assistant_entry(input_tokens=10, cache_creation=100, cache_read=1000, output_tokens=50),
    )
    r = context.read_context(p, ctx_max=1_000_000)
    assert r is not None
    # used = input + cache_creation + cache_read + output (forward-looking)
    assert r.used == 10 + 100 + 1000 + 50
    assert r.max == 1_000_000
    assert r.pct == pytest.approx(0.116, abs=0.001)
    assert r.model == "claude-opus-4-7"


def test_read_context_uses_LAST_assistant_entry(tmp_path):
    """If the JSONL has multiple assistant entries (e.g., post-compaction),
    we want the most recent one — not a sum, not the first."""
    p = tmp_path / "session.jsonl"
    _write_jsonl(
        p,
        _assistant_entry(input_tokens=999, cache_creation=999, cache_read=999, output_tokens=999),
        {"type": "user", "message": {}},
        _assistant_entry(input_tokens=1, cache_creation=2, cache_read=3, output_tokens=4),
    )
    r = context.read_context(p, ctx_max=1_000_000)
    assert r.used == 1 + 2 + 3 + 4


def test_read_context_returns_None_for_missing_file(tmp_path):
    r = context.read_context(tmp_path / "does-not-exist.jsonl", ctx_max=1_000_000)
    assert r is None


def test_read_context_returns_None_for_empty_file(tmp_path):
    p = tmp_path / "empty.jsonl"
    p.write_text("")
    r = context.read_context(p, ctx_max=1_000_000)
    assert r is None


def test_read_context_returns_None_when_no_assistant_with_usage(tmp_path):
    """Session has user messages but no assistant has fired yet."""
    p = tmp_path / "session.jsonl"
    _write_jsonl(p, {"type": "user", "message": {"content": "hi"}})
    r = context.read_context(p, ctx_max=1_000_000)
    assert r is None


def test_read_context_skips_assistant_without_usage(tmp_path):
    """Some assistant entries (e.g. interrupted) may lack usage; fall back."""
    p = tmp_path / "session.jsonl"
    entries = [
        _assistant_entry(input_tokens=10, cache_creation=20, cache_read=30, output_tokens=40),
        # malformed assistant: no usage field at all
        {"type": "assistant", "message": {"model": "claude-opus-4-7", "content": []}},
    ]
    _write_jsonl(p, *entries)
    r = context.read_context(p, ctx_max=1_000_000)
    # Should fall back to the most recent assistant that DID have usage.
    assert r is not None
    assert r.used == 10 + 20 + 30 + 40


def test_read_context_tolerates_malformed_jsonl_lines(tmp_path):
    """A bad line shouldn't blow up the read — skip it and continue."""
    p = tmp_path / "session.jsonl"
    p.write_text(
        json.dumps(_assistant_entry(input_tokens=5, cache_read=10)) + "\n"
        "{this is not valid json\n"
        + json.dumps(_assistant_entry(input_tokens=1, cache_read=2)) + "\n"
    )
    r = context.read_context(p, ctx_max=1_000_000)
    # Last well-formed entry wins.
    assert r is not None
    assert r.used == 1 + 2


def test_read_context_respects_ctx_max_override(tmp_path):
    p = tmp_path / "session.jsonl"
    _write_jsonl(p, _assistant_entry(input_tokens=100_000))
    r = context.read_context(p, ctx_max=200_000)
    assert r.max == 200_000
    assert r.pct == 50.0


def test_read_context_default_ctx_max_from_env(tmp_path, monkeypatch):
    """When ctx_max is None, falls back to context_max_tokens() (env-driven)."""
    monkeypatch.setenv("OTTO_CONTEXT_MAX_TOKENS", "500000")
    p = tmp_path / "session.jsonl"
    _write_jsonl(p, _assistant_entry(input_tokens=50_000))
    r = context.read_context(p)
    assert r.max == 500_000
    assert r.pct == 10.0


def test_read_context_handles_missing_usage_subfields(tmp_path):
    """Older transcripts may be missing cache_creation_input_tokens etc."""
    p = tmp_path / "session.jsonl"
    p.write_text(json.dumps({
        "type": "assistant",
        "message": {
            "model": "claude-opus-4-7",
            "usage": {"input_tokens": 100, "output_tokens": 50},
        },
    }) + "\n")
    r = context.read_context(p, ctx_max=1_000_000)
    assert r is not None
    assert r.used == 150  # absent subfields treated as 0


def test_read_context_freshness_from_mtime(tmp_path):
    p = tmp_path / "session.jsonl"
    _write_jsonl(p, _assistant_entry(input_tokens=1))
    before = time.time()
    r = context.read_context(p, ctx_max=1_000_000)
    after = time.time()
    assert before - 1 <= r.fresh_as_of <= after + 1


# ---------------------------------------------------------------------------
# Env-var helpers
# ---------------------------------------------------------------------------


def test_context_max_tokens_default(monkeypatch):
    monkeypatch.delenv("OTTO_CONTEXT_MAX_TOKENS", raising=False)
    assert context.context_max_tokens() == 1_000_000


def test_context_max_tokens_override(monkeypatch):
    monkeypatch.setenv("OTTO_CONTEXT_MAX_TOKENS", "200000")
    assert context.context_max_tokens() == 200_000


def test_context_threshold_pct_default(monkeypatch):
    monkeypatch.delenv("OTTO_CONTEXT_THRESHOLD_PCT", raising=False)
    assert context.context_threshold_pct() == 70


def test_context_threshold_pct_override(monkeypatch):
    monkeypatch.setenv("OTTO_CONTEXT_THRESHOLD_PCT", "85")
    assert context.context_threshold_pct() == 85


def test_context_threshold_pct_clamped_to_valid_range(monkeypatch):
    """Garbage env values should fall back to the default rather than 0%/100%
    (which would either thrash or silently disable the rotation)."""
    monkeypatch.setenv("OTTO_CONTEXT_THRESHOLD_PCT", "not-a-number")
    assert context.context_threshold_pct() == 70

    monkeypatch.setenv("OTTO_CONTEXT_THRESHOLD_PCT", "-5")
    assert context.context_threshold_pct() == 70

    monkeypatch.setenv("OTTO_CONTEXT_THRESHOLD_PCT", "150")
    assert context.context_threshold_pct() == 70


def test_checkpoint_dir_default_and_override(monkeypatch, tmp_path):
    monkeypatch.delenv("OTTO_CHECKPOINT_DIR", raising=False)
    assert context.checkpoint_dir() == Path("/tmp")

    monkeypatch.setenv("OTTO_CHECKPOINT_DIR", str(tmp_path))
    assert context.checkpoint_dir() == tmp_path


# ---------------------------------------------------------------------------
# is_above_threshold()
# ---------------------------------------------------------------------------


def test_is_above_threshold_true_when_pct_exceeds(monkeypatch):
    monkeypatch.setenv("OTTO_CONTEXT_THRESHOLD_PCT", "70")
    r = context.ContextReading(used=750_000, max=1_000_000, pct=75.0,
                                model="claude-opus-4-7", fresh_as_of=time.time())
    assert context.is_above_threshold(r) is True


def test_is_above_threshold_false_when_below(monkeypatch):
    monkeypatch.setenv("OTTO_CONTEXT_THRESHOLD_PCT", "70")
    r = context.ContextReading(used=600_000, max=1_000_000, pct=60.0,
                                model="claude-opus-4-7", fresh_as_of=time.time())
    assert context.is_above_threshold(r) is False


def test_is_above_threshold_false_at_exact_threshold(monkeypatch):
    """Strictly greater-than. Exactly at threshold ⇒ not yet over."""
    monkeypatch.setenv("OTTO_CONTEXT_THRESHOLD_PCT", "70")
    r = context.ContextReading(used=700_000, max=1_000_000, pct=70.0,
                                model="claude-opus-4-7", fresh_as_of=time.time())
    assert context.is_above_threshold(r) is False


def test_is_above_threshold_handles_None(monkeypatch):
    """None reading (no JSONL yet) ⇒ not above threshold."""
    monkeypatch.setenv("OTTO_CONTEXT_THRESHOLD_PCT", "70")
    assert context.is_above_threshold(None) is False
