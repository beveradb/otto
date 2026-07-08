"""Schema test for ReleaseClosedSlotAction (workspace#1119)."""
import dataclasses

import pytest

from otto.daemon.actions import ReleaseClosedSlotAction


def test_release_closed_slot_action_fields_and_log_shape():
    a = ReleaseClosedSlotAction(
        slot="A",
        closed_issue_num=1060,
        closed_at="2026-05-13T22:16:52Z",
        elapsed_since_close_s=518_400,
    )
    assert a.slot == "A"
    assert a.closed_issue_num == 1060
    assert a.closed_at == "2026-05-13T22:16:52Z"
    assert a.elapsed_since_close_s == 518_400
    assert a.to_log_dict() == {
        "type": "release-closed-slot",
        "slot": "A",
        "closed_issue_num": 1060,
        "closed_at": "2026-05-13T22:16:52Z",
        "elapsed_since_close_s": 518_400,
    }


def test_release_closed_slot_action_is_frozen():
    a = ReleaseClosedSlotAction(
        slot="A", closed_issue_num=1, closed_at="2026-05-13T22:16:52Z",
        elapsed_since_close_s=10,
    )
    with pytest.raises(dataclasses.FrozenInstanceError):
        a.slot = "B"  # type: ignore[misc]
