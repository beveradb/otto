"""Source-level sanity check: redispatch_on_approve is called BEFORE re_triage.

A full tick simulation is overkill for this assertion — what matters is
the lexical order of the two ``decide(...)`` calls in tick.py, so a
future refactor doesn't accidentally re-order them and put the LLM
fallback back in front of the deterministic detector.

Workspace#1229 design note: the new rule must fire FIRST so an
``/approve`` comment doesn't trigger an LLM re-triage that would
re-emit ``needs-input`` and lock the issue in stale state.
"""
from pathlib import Path


def test_redispatch_on_approve_called_before_re_triage():
    tick_py = Path(__file__).resolve().parents[1] / "otto" / "daemon" / "tick.py"
    text = tick_py.read_text()
    idx_redispatch = text.find("redispatch_on_approve.decide(")
    idx_re_triage = text.find("re_triage.decide(")
    assert idx_redispatch != -1, "redispatch_on_approve.decide(...) call missing from tick.py"
    assert idx_re_triage != -1, "re_triage.decide(...) call missing from tick.py"
    assert idx_redispatch < idx_re_triage, (
        "redispatch_on_approve must be called BEFORE re_triage in tick.py "
        "(see workspace#1229 — the deterministic /approve detector must "
        "pre-empt the LLM-based fallback)."
    )
