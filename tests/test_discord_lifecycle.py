"""Tests for the error-monitor Discord lifecycle PATCH module (workspace#1221)."""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from otto import discord_lifecycle


# Magic-comment shape pinned by contract with backend
# services/error_monitor/wfm_dispatch.py::append_alert_marker. The two repos
# must move in lockstep — this test docs the canonical writer output.
_SAMPLE_BODY_WITH_MARKER = """## Repos affected
- [ ] backend — _PR will go here once opened_

## Brief
boom

<!-- error-monitor-alert
discord_message_id=1506729856870781018
posted_at=2026-05-20T18:46:31.565Z
-->
"""

_SAMPLE_BODY_WITHOUT_MARKER = """## Repos affected
- [ ] backend — _PR will go here once opened_

## Brief
this is a user-filed issue, not an error-monitor alert
"""


class TestParseAlertMarker:
    """Lifting the marker out of the workspace issue body."""

    def test_extracts_message_id_and_posted_at(self):
        result = discord_lifecycle.parse_alert_marker(_SAMPLE_BODY_WITH_MARKER)
        assert result == {
            "message_id": "1506729856870781018",
            "posted_at": "2026-05-20T18:46:31.565Z",
        }

    def test_returns_none_when_no_marker(self):
        assert discord_lifecycle.parse_alert_marker(_SAMPLE_BODY_WITHOUT_MARKER) is None

    def test_returns_none_on_empty_body(self):
        assert discord_lifecycle.parse_alert_marker("") is None
        assert discord_lifecycle.parse_alert_marker(None) is None  # type: ignore[arg-type]

    def test_tolerates_whitespace_in_marker(self):
        """Issue-body editors may normalise whitespace; marker regex must survive."""
        body = (
            "<!-- error-monitor-alert\n"
            "discord_message_id=abc123\n"
            "posted_at=2026-05-20T00:00:00Z\n"
            "-->"
        )
        result = discord_lifecycle.parse_alert_marker(body)
        assert result is not None
        assert result["message_id"] == "abc123"


class TestRenderStateLine:
    """Each lifecycle state has a fixed bottom-of-message format."""

    def test_in_progress_includes_branch(self):
        line = discord_lifecycle.render_state_line(
            "in_progress", branch="feat/sess-abc-foo"
        )
        assert "In progress" in line
        assert "feat/sess-abc-foo" in line
        # The emoji is the visual anchor.
        assert "\U0001f7e1" in line  # 🟡

    def test_in_progress_without_branch(self):
        line = discord_lifecycle.render_state_line("in_progress")
        assert "In progress" in line
        assert "branch" not in line  # no empty " · branch ``" suffix

    def test_fixed_in_dev_lists_prs(self):
        line = discord_lifecycle.render_state_line(
            "fixed_in_dev", pr_lines=["backend#1086", "workspace#1222"]
        )
        assert "\U0001f7e2" in line  # 🟢
        assert "backend#1086" in line
        assert "workspace#1222" in line
        assert "merged to dev" in line
        assert "awaiting prod release" in line

    def test_fixed_in_dev_without_prs_renders_placeholder(self):
        line = discord_lifecycle.render_state_line("fixed_in_dev")
        assert "no PR recorded" in line

    def test_closed_no_fix_includes_reason(self):
        line = discord_lifecycle.render_state_line(
            "closed_no_fix", reason="duplicate of #999"
        )
        assert "⚪" in line
        assert "duplicate of #999" in line

    def test_closed_no_fix_trims_long_reason_to_first_line(self):
        """A long closing comment shouldn't blow up the Discord message."""
        long_reason = (
            "very long first line " * 30 + "\nsecond line that should be cut"
        )
        line = discord_lifecycle.render_state_line(
            "closed_no_fix", reason=long_reason
        )
        assert "second line" not in line
        # Within Discord's 2000-char message budget, comfortably.
        assert len(line) < 400

    def test_released_to_prod_includes_release_lines(self):
        line = discord_lifecycle.render_state_line(
            "released_to_prod", release_lines=["backend@v0.18.0 (abcd1234)"]
        )
        assert "\U0001f680" in line  # 🚀
        assert "backend@v0.18.0" in line
        assert "abcd1234" in line

    def test_unknown_state_raises(self):
        with pytest.raises(ValueError, match="unknown lifecycle state"):
            discord_lifecycle.render_state_line("totally_bogus")  # type: ignore[arg-type]


class TestReplaceStateLine:
    """The PATCH-time content rewriter.

    Always keeps everything up to and including the "Tracked as " anchor
    stamped by the initial error_monitor post; replaces any prior state
    line below it.
    """

    _ORIGINAL = (
        "\U0001f534 **feeds: New Error**\n"
        "`Traceback ...`\n"
        "1x in 15min | first 13:39 EDT\n"
        "`/prod-investigate 'Traceback ...'`\n"
        "Tracked as https://github.com/acme/workspace/issues/1220"
    )

    def test_appends_state_line_to_fresh_message(self):
        new = discord_lifecycle.replace_state_line(self._ORIGINAL, "🟡 In progress")
        # Original content preserved verbatim.
        assert self._ORIGINAL in new
        # State line appended below.
        assert new.endswith("🟡 In progress")

    def test_replaces_existing_state_line(self):
        already_progressing = self._ORIGINAL + "\n\n🟡 In progress · branch foo"
        new = discord_lifecycle.replace_state_line(
            already_progressing, "🟢 Fixed in dev"
        )
        # Old state line GONE.
        assert "In progress" not in new
        assert "branch foo" not in new
        # Original preserved + new state below.
        assert self._ORIGINAL in new
        assert new.endswith("🟢 Fixed in dev")

    def test_anchor_missing_appends_at_end(self):
        """Defensive: if the message was externally mangled and lost the anchor,
        we still append the state line rather than failing."""
        no_anchor = "🚨 some other message without our anchor"
        new = discord_lifecycle.replace_state_line(no_anchor, "🟢 Fixed in dev")
        assert new.startswith("🚨 some other message")
        assert new.endswith("🟢 Fixed in dev")

    def test_multiple_patches_compound_correctly(self):
        """Round-trip: 🟡 → 🟢 → 🚀 each replaces the prior state cleanly."""
        v1 = discord_lifecycle.replace_state_line(self._ORIGINAL, "🟡 In progress")
        v2 = discord_lifecycle.replace_state_line(v1, "🟢 Fixed in dev")
        v3 = discord_lifecycle.replace_state_line(v2, "🚀 Released to prod")
        # Each version has exactly one state line.
        assert v3.count("In progress") == 0
        assert v3.count("Fixed in dev") == 0
        assert v3.count("Released to prod") == 1
        # The original anchor + everything above survives all three rewrites.
        assert self._ORIGINAL in v3


class TestEditAlertForIssue:
    """Integration test for the GET → PATCH happy-path and failure modes."""

    def _gh_view_returning(self, body: str):
        return MagicMock(return_value={"body": body})

    @patch("otto.discord_lifecycle.gh.issue_view")
    def test_no_marker_in_body_is_silent_noop(self, mock_view):
        mock_view.return_value = {"body": _SAMPLE_BODY_WITHOUT_MARKER}
        # _http_* mocks should NOT be called.
        get = MagicMock()
        patch_fn = MagicMock()
        post = MagicMock()

        result = discord_lifecycle.edit_alert_for_issue(
            123, "in_progress",
            webhook_url="https://discord.test/webhook/abc",
            _http_get=get, _http_patch=patch_fn, _http_post=post,
        )
        assert result is False
        get.assert_not_called()
        patch_fn.assert_not_called()
        post.assert_not_called()

    @patch("otto.discord_lifecycle.gh.issue_view")
    def test_happy_path_get_then_patch(self, mock_view):
        mock_view.return_value = {"body": _SAMPLE_BODY_WITH_MARKER}
        get = MagicMock(return_value=(
            "🚨 **feeds: New Error**\n"
            "Tracked as https://github.com/acme/workspace/issues/1220"
        ))
        patch_fn = MagicMock()

        result = discord_lifecycle.edit_alert_for_issue(
            1220, "fixed_in_dev",
            webhook_url="https://discord.test/webhook/abc",
            pr_lines=["backend#1086"],
            _http_get=get, _http_patch=patch_fn,
        )
        assert result is True

        # Got with the right message_id from the marker.
        get.assert_called_once_with("https://discord.test/webhook/abc", "1506729856870781018")
        # Patched with the rewritten content.
        patch_fn.assert_called_once()
        args = patch_fn.call_args.args
        assert args[0] == "https://discord.test/webhook/abc"
        assert args[1] == "1506729856870781018"
        new_content = args[2]
        # New state line included.
        assert "Fixed in dev" in new_content
        assert "backend#1086" in new_content
        # Original anchor preserved.
        assert "Tracked as https://github.com/acme/workspace/issues/1220" in new_content

    @patch("otto.discord_lifecycle.gh.issue_view")
    def test_patch_404_falls_back_to_post(self, mock_view):
        mock_view.return_value = {"body": _SAMPLE_BODY_WITH_MARKER}
        get = MagicMock(return_value="some current content")

        def patch_404(url, mid, content):
            raise discord_lifecycle._DiscordHTTPError(404, "message deleted")

        patch_fn = MagicMock(side_effect=patch_404)
        post = MagicMock()

        result = discord_lifecycle.edit_alert_for_issue(
            1220, "released_to_prod",
            webhook_url="https://discord.test/webhook/abc",
            release_lines=["backend@v0.18.0 (abc1234)"],
            _http_get=get, _http_patch=patch_fn, _http_post=post,
        )
        assert result is True
        post.assert_called_once()
        # Fallback content references the issue + state.
        fallback_content = post.call_args.args[1]
        assert "workspace#1220" in fallback_content
        assert "Released to prod" in fallback_content

    @patch("otto.discord_lifecycle.gh.issue_view")
    def test_get_404_falls_back_to_post(self, mock_view):
        mock_view.return_value = {"body": _SAMPLE_BODY_WITH_MARKER}

        def get_404(url, mid):
            raise discord_lifecycle._DiscordHTTPError(404, "message deleted")

        get = MagicMock(side_effect=get_404)
        patch_fn = MagicMock()
        post = MagicMock()

        result = discord_lifecycle.edit_alert_for_issue(
            1220, "closed_no_fix",
            webhook_url="https://discord.test/webhook/abc",
            reason="duplicate of #999",
            _http_get=get, _http_patch=patch_fn, _http_post=post,
        )
        assert result is True
        patch_fn.assert_not_called()
        post.assert_called_once()

    @patch("otto.discord_lifecycle.gh.issue_view")
    def test_patch_5xx_returns_false_no_fallback_post(self, mock_view):
        """Transient server errors should NOT trigger a duplicate POST."""
        mock_view.return_value = {"body": _SAMPLE_BODY_WITH_MARKER}
        get = MagicMock(return_value="content")

        def patch_500(url, mid, content):
            raise discord_lifecycle._DiscordHTTPError(500, "discord on fire")

        patch_fn = MagicMock(side_effect=patch_500)
        post = MagicMock()

        result = discord_lifecycle.edit_alert_for_issue(
            1220, "in_progress",
            webhook_url="https://discord.test/webhook/abc",
            _http_get=get, _http_patch=patch_fn, _http_post=post,
        )
        assert result is False
        post.assert_not_called()  # No duplicate post on transient errors.

    @patch("otto.discord_lifecycle.gh.issue_view")
    def test_no_webhook_url_returns_false(self, mock_view):
        mock_view.return_value = {"body": _SAMPLE_BODY_WITH_MARKER}
        get = MagicMock()
        patch_fn = MagicMock()

        result = discord_lifecycle.edit_alert_for_issue(
            1220, "in_progress",
            webhook_url=None,
            _fetch_webhook=lambda: None,  # secret unreadable
            _http_get=get, _http_patch=patch_fn,
        )
        assert result is False
        get.assert_not_called()
        patch_fn.assert_not_called()

    @patch("otto.discord_lifecycle.gh.issue_view")
    def test_gh_failure_returns_false(self, mock_view):
        mock_view.side_effect = RuntimeError("gh boom")
        # Should NOT bubble. otto event paths cannot crash on lifecycle PATCH.
        result = discord_lifecycle.edit_alert_for_issue(
            1220, "in_progress",
            webhook_url="https://discord.test/webhook/abc",
        )
        assert result is False
