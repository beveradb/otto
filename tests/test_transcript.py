"""Tests for otto.transcript (#99)."""
from __future__ import annotations

import json

import pytest

from otto import transcript


def _write_jsonl(path, entries):
    path.write_text("\n".join(json.dumps(e) for e in entries) + "\n")


def _assistant(text: str, *, stop_reason: str = "end_turn", tool_uses=None, ts: str = "2026-04-26T12:00:00Z"):
    content = []
    for tu in tool_uses or []:
        content.append({"type": "tool_use", **tu})
    if text:
        content.append({"type": "text", "text": text})
    return {
        "type": "assistant",
        "timestamp": ts,
        "message": {"content": content, "stop_reason": stop_reason},
    }


def _user_tool_result(text: str = "ok"):
    return {
        "type": "user",
        "message": {"content": [{"type": "tool_result", "content": text}]},
    }


# ---------------------------------------------------------------------------
# last_assistant_turns
# ---------------------------------------------------------------------------


def test_returns_empty_for_missing_file(tmp_path):
    assert transcript.last_assistant_turns(tmp_path / "nope.jsonl", n=3) == []


def test_returns_empty_for_n_zero(tmp_path):
    p = tmp_path / "t.jsonl"
    _write_jsonl(p, [_assistant("hi")])
    assert transcript.last_assistant_turns(p, n=0) == []


def test_extracts_text_blocks(tmp_path):
    p = tmp_path / "t.jsonl"
    _write_jsonl(p, [_assistant("hello world")])
    [t] = transcript.last_assistant_turns(p, n=1)
    assert t.text == "hello world"
    assert t.stop_reason == "end_turn"
    assert t.tool_uses == ()


def test_skips_thinking_blocks(tmp_path):
    p = tmp_path / "t.jsonl"
    entry = {
        "type": "assistant",
        "message": {
            "content": [
                {"type": "thinking", "thinking": "private reasoning"},
                {"type": "text", "text": "actual reply"},
            ],
            "stop_reason": "end_turn",
        },
    }
    _write_jsonl(p, [entry])
    [t] = transcript.last_assistant_turns(p, n=1)
    assert "private reasoning" not in t.text
    assert t.text == "actual reply"


def test_summarizes_tool_use_bash(tmp_path):
    p = tmp_path / "t.jsonl"
    _write_jsonl(p, [
        _assistant(
            "running tests",
            stop_reason="tool_use",
            tool_uses=[{"name": "Bash", "input": {"command": "pytest tests/"}}],
        ),
    ])
    [t] = transcript.last_assistant_turns(p, n=1)
    assert "[ran Bash: pytest tests/]" in t.tool_uses


def test_returns_last_n_oldest_first(tmp_path):
    p = tmp_path / "t.jsonl"
    entries = [
        _assistant("first"),
        _user_tool_result("noise"),
        _assistant("second"),
        _user_tool_result("noise"),
        _assistant("third"),
        _user_tool_result("noise"),
        _assistant("fourth"),
    ]
    _write_jsonl(p, entries)
    turns = transcript.last_assistant_turns(p, n=3)
    assert [t.text for t in turns] == ["second", "third", "fourth"]


def test_returns_all_when_n_exceeds_count(tmp_path):
    p = tmp_path / "t.jsonl"
    _write_jsonl(p, [_assistant("only")])
    turns = transcript.last_assistant_turns(p, n=10)
    assert len(turns) == 1


def test_truncates_long_text_per_turn(tmp_path):
    p = tmp_path / "t.jsonl"
    huge = "x" * 5000
    _write_jsonl(p, [_assistant(huge)])
    [t] = transcript.last_assistant_turns(p, n=1)
    assert len(t.text) <= 1501  # cap + ellipsis


def test_skips_corrupt_lines(tmp_path):
    p = tmp_path / "t.jsonl"
    p.write_text(
        '{"type":"assistant","message":{"content":[{"type":"text","text":"good"}],"stop_reason":"end_turn"}}\n'
        "this is not json\n"
        '{"type":"assistant","message":{"content":[{"type":"text","text":"after-corruption"}],"stop_reason":"end_turn"}}\n'
    )
    turns = transcript.last_assistant_turns(p, n=10)
    assert [t.text for t in turns] == ["good", "after-corruption"]


# ---------------------------------------------------------------------------
# format_excerpt
# ---------------------------------------------------------------------------


def test_format_excerpt_empty(tmp_path):
    out = transcript.format_excerpt([], max_chars=1000)
    assert "empty" in out


def test_format_excerpt_renders_oldest_first(tmp_path):
    p = tmp_path / "t.jsonl"
    _write_jsonl(p, [
        _assistant("first"),
        _user_tool_result(),
        _assistant("last"),
    ])
    turns = transcript.last_assistant_turns(p, n=2)
    out = transcript.format_excerpt(turns, max_chars=2000)
    assert out.index("first") < out.index("last")
    assert "stop_reason=end_turn" in out


def test_format_excerpt_drops_oldest_when_over_budget(tmp_path):
    p = tmp_path / "t.jsonl"
    _write_jsonl(p, [
        _assistant("a" * 800),
        _user_tool_result(),
        _assistant("LATEST"),
    ])
    turns = transcript.last_assistant_turns(p, n=2)
    out = transcript.format_excerpt(turns, max_chars=400)
    # Oldest turn dropped, latest preserved.
    assert "LATEST" in out
    assert "a" * 800 not in out


def test_format_excerpt_includes_tool_use_summaries(tmp_path):
    p = tmp_path / "t.jsonl"
    _write_jsonl(p, [
        _assistant(
            "checking the build",
            stop_reason="tool_use",
            tool_uses=[{"name": "Bash", "input": {"command": "make test"}}],
        ),
    ])
    turns = transcript.last_assistant_turns(p, n=1)
    out = transcript.format_excerpt(turns, max_chars=2000)
    assert "[ran Bash: make test]" in out
    assert "checking the build" in out
