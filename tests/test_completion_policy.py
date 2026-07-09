from __future__ import annotations

import pytest

from otto.completion_policy import DEV_FIRST, TRUNK, make_policy


def test_make_policy_trunk():
    p = make_policy("trunk")
    assert p is TRUNK
    assert p.name == "trunk"
    assert p.merge_is_terminal is True
    assert p.requires_dev_validation is False
    assert p.runs_close_on_dev_merge_backstop is False


def test_make_policy_dev_first():
    p = make_policy("dev-first")
    assert p is DEV_FIRST
    assert p.name == "dev-first"
    assert p.merge_is_terminal is False
    assert p.requires_dev_validation is True
    assert p.runs_close_on_dev_merge_backstop is True


@pytest.mark.parametrize("bm", ["", None, "weird", "trunk-ish", "TRUNK"])
def test_make_policy_unknown_and_empty_default_to_trunk(bm):
    assert make_policy(bm) is TRUNK


def test_policy_is_frozen():
    with pytest.raises(Exception):
        TRUNK.name = "x"  # frozen dataclass — attribute assignment forbidden
