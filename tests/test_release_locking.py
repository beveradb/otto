"""Regression test for the release.py read-modify-write race (workspace#215).

The pre-fix release flow:

    s = state.load()                                # T0 snapshot
    archive_result = archive_mod.archive_and_clear(...)   # blocks ~8s on /clear
    state.clear_active_worker(s, slot)              # mutates T0 snapshot
    state.save(s)                                   # writes T0 snapshot back

During the blocking ``archive_and_clear`` window, other writers can mutate
``state.json`` under flock — and their changes are then clobbered by the
final ``state.save(s)`` because ``s`` is the T0 snapshot.

This test simulates concurrent ``set_cooling`` during the release's
blocking work and asserts the cooling flag is preserved after release
completes.
"""
from __future__ import annotations

from otto import state
from otto.commands import release


def _seed_two_busy_slots() -> None:
    s = state.empty_state()
    state.register_pane(s, "A", iterm_session_uuid="UA", name="wfm-worker-A")
    state.register_pane(s, "B", iterm_session_uuid="UB", name="wfm-worker-B")
    state.set_active_worker(
        s, "A", issue_num=196, issue_title="under-cooling",
        claude_session_uuid="A-uuid",
    )
    state.set_active_worker(
        s, "B", issue_num=197, issue_title="release-target",
        claude_session_uuid="B-uuid",
    )
    state.save(s)


def test_release_does_not_clobber_concurrent_set_cooling(monkeypatch):
    """Reproduce the 2026-04-28 race.

    The fake ``archive_and_clear`` simulates the manager pane (or another
    flock-protected writer) calling ``state.set_cooling(s, "A")`` while
    release(B) is mid-flight. After release completes, slot A's
    cooling flag MUST still be set; the bug pre-fix is that release's
    final ``state.save(s)`` writes back its T0 snapshot and clobbers
    the cooling flag set under flock during the wait.
    """
    _seed_two_busy_slots()

    def fake_archive(**kwargs):
        # Concurrent flock-protected mutation on a DIFFERENT slot.
        state.locked_update(lambda s: state.set_cooling(s, "A"))
        return {
            "archive_status": "ok", "archive_error": None,
            "archive_attempts": 1,
            "gcs_jsonl_uri": "gs://x/y.jsonl",
            "gcs_metadata_uri": "gs://x/y.metadata.json",
            "clear_status": "ok", "clear_error": None,
            "release_path": kwargs.get("release_path"),
            "slot": kwargs.get("slot"), "issue_num": 197,
        }

    monkeypatch.setattr(release.archive_mod, "archive_and_clear", fake_archive)
    monkeypatch.setattr(
        release, "detect_backend",
        lambda: (_ for _ in ()).throw(release.NoSupportedBackend("test")),
    )

    release.release(slot="B", force=True)

    s = state.load()
    assert s["active_workers"]["B"] is None, "release(B) should have cleared slot B"
    assert s["active_workers"]["A"] is not None, (
        "concurrent set_cooling(A) under flock must not be clobbered"
    )
    assert s["active_workers"]["A"].get("cooling") is True, (
        "cooling flag set by concurrent locked_update must survive release writeback"
    )
    assert s["active_workers"]["A"]["issue_num"] == 196


def test_release_re_checks_under_lock_against_redispatch(monkeypatch):
    """If a concurrent dispatch claims the slot during archive_and_clear,
    release must NOT clobber the new dispatch.

    Pre-fix behaviour clobbers the new active_workers entry because
    release.save() writes the T0 snapshot. Post-fix re-checks under
    flock and only clears if issue_num matches the one we observed.
    """
    _seed_two_busy_slots()

    def fake_archive(**kwargs):
        # Concurrent dispatch claims slot B for a NEW issue.
        def redispatch(s):
            state.clear_active_worker(s, "B")
            state.set_active_worker(
                s, "B", issue_num=999, issue_title="redispatched",
                claude_session_uuid="B-new-uuid",
            )
        state.locked_update(redispatch)
        return {
            "archive_status": "ok", "archive_error": None,
            "archive_attempts": 1,
            "gcs_jsonl_uri": "gs://x/y.jsonl",
            "gcs_metadata_uri": "gs://x/y.metadata.json",
            "clear_status": "ok", "clear_error": None,
            "release_path": kwargs.get("release_path"),
            "slot": kwargs.get("slot"), "issue_num": 197,
        }

    monkeypatch.setattr(release.archive_mod, "archive_and_clear", fake_archive)
    monkeypatch.setattr(
        release, "detect_backend",
        lambda: (_ for _ in ()).throw(release.NoSupportedBackend("test")),
    )

    release.release(slot="B", force=True)

    s = state.load()
    assert s["active_workers"]["B"] is not None, (
        "concurrent re-dispatch of slot B must not be clobbered by stale release writeback"
    )
    assert s["active_workers"]["B"]["issue_num"] == 999
    assert s["active_workers"]["B"]["claude_session_uuid"] == "B-new-uuid"
