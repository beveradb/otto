"""Source-level wiring check: disable_premature_plan_automerge is invoked in a
tick, BEFORE dispatch_to_idle (workspace#1494).

A full tick simulation is overkill — what matters is that the rule's
``decide(...)`` is actually wired in (not dead code) and runs before
``dispatch_to_idle`` so it shares the same pre-dispatch window as its
review-pause sibling ``pr_review_auto_release``.
"""
from pathlib import Path


def test_disable_plan_automerge_wired_before_dispatch():
    tick_py = Path(__file__).resolve().parents[1] / "otto" / "daemon" / "tick.py"
    text = tick_py.read_text()
    idx_rule = text.find("disable_premature_plan_automerge.decide(")
    idx_dispatch = text.find("dispatch_to_idle.decide(")
    assert idx_rule != -1, (
        "disable_premature_plan_automerge.decide(...) call missing from tick.py"
    )
    assert idx_dispatch != -1, "dispatch_to_idle.decide(...) call missing from tick.py"
    assert idx_rule < idx_dispatch, (
        "disable_premature_plan_automerge must run before dispatch_to_idle "
        "(workspace#1494 — same pre-dispatch window as pr_review_auto_release)."
    )


def test_disable_plan_automerge_imported_in_tick():
    tick_py = Path(__file__).resolve().parents[1] / "otto" / "daemon" / "tick.py"
    assert "disable_premature_plan_automerge," in tick_py.read_text()
