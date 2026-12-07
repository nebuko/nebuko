"""Tests for github_client.py."""

import json
import os
from unittest.mock import patch, MagicMock

import pytest

from nebuko.engine.lib.github_client import (
    BOT_MARKER,
    COMMENTS_PER_PAGE,
    ApiCallResult,
    ApiErrorKind,
    GitHubTransport,
    add_label_to_issue,
    create_issue,
    ensure_label,
    list_issues,
    get_comment_body,
    get_authenticated_user,
    get_issue_comments,
    get_comment_node_id,
    post_comment,
    minimize_comment,
    ensure_bot_marker,
    remove_label_from_issue,
    token_login,
    unsubscribe_issue,
)


def _transport(**kwargs):
    """A transport with retries disabled and no real sleeping."""
    kwargs.setdefault("max_attempts", 1)
    kwargs.setdefault("sleep", lambda _seconds: None)
    kwargs.setdefault("jitter", lambda: 0.0)
    return GitHubTransport(**kwargs)


class TestEnsureBotMarker:
    """Test ensure_bot_marker function."""

    def test_prepends_marker_on_plain_body(self):
        result = ensure_bot_marker("Hello\nworld")
        assert result == f"{BOT_MARKER}\nHello\nworld"

    def test_marker_is_first_line(self):
        result = ensure_bot_marker("text")
        assert result.split("\n")[0] == BOT_MARKER

    def test_idempotent_when_marker_already_first_line(self):
        body = f"{BOT_MARKER}\nHello"
        assert ensure_bot_marker(body) == body

    def test_idempotent_no_duplicate(self):
        body = "text"
        assert ensure_bot_marker(ensure_bot_marker(body)) == ensure_bot_marker(body)

    def test_preserves_blank_leading_lines(self):
        result = ensure_bot_marker("\n\nHello")
        assert result.startswith(BOT_MARKER)
        assert result.count(BOT_MARKER) == 1

    def test_empty_body(self):
        result = ensure_bot_marker("")
        assert result.count(BOT_MARKER) == 1


class TestPostCommentMarker:
    """Test that post_comment tags bodies with the universal bot marker."""

    @patch("nebuko.engine.lib.github_client.subprocess.run")
    def test_posts_comment_with_bot_marker(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout=json.dumps({"id": "1"}))

        post_comment("owner/repo", 42, "Hello")

        body = json.loads(mock_run.call_args.kwargs["input"])["body"]
        assert body.split("\n")[0] == BOT_MARKER

    @patch("nebuko.engine.lib.github_client.subprocess.run")
    def test_does_not_duplicate_existing_marker(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout=json.dumps({"id": "1"}))

        post_comment("owner/repo", 42, f"{BOT_MARKER}\nHello")

        body = json.loads(mock_run.call_args.kwargs["input"])["body"]
        assert body.count(BOT_MARKER) == 1


class TestGetIssueComments:
    """Test get_issue_comments function."""

    def test_dry_run_returns_empty(self):
        result = get_issue_comments("owner/repo", 42, dry_run=True)
        assert result == []

    @patch("nebuko.engine.lib.github_client.subprocess.run")
    def test_fetches_comments_successfully(self, mock_run):
        comments = [
            {"id": "1", "body": "Hello", "user": {"login": "user1"}},
            {"id": "2", "body": "World", "user": {"login": "user2"}},
        ]
        # ``gh api --paginate --slurp`` wraps the page(s) in an outer array.
        mock_run.return_value = MagicMock(
            returncode=0, stdout=json.dumps([comments])
        )

        result = get_issue_comments("owner/repo", 42)
        assert len(result) == 2
        assert result[0]["body"] == "Hello"
        mock_run.assert_called_once()

    @patch("nebuko.engine.lib.github_client.subprocess.run")
    def test_paginates_the_fetch(self, mock_run):
        """Regression (issue #750): an unpaginated fetch returns only the oldest
        page, so any ``comments[-N:]`` "last N" slice picks the wrong end."""
        mock_run.return_value = MagicMock(returncode=0, stdout=json.dumps([[]]))

        result = get_issue_comments("owner/repo", 42)

        assert result == []
        args = mock_run.call_args[0][0]
        assert "--paginate" in args
        assert "--slurp" in args

    @patch("nebuko.engine.lib.github_client.subprocess.run")
    def test_flattens_all_pages_preserving_order(self, mock_run):
        page1 = [{"id": "1", "body": "oldest"}, {"id": "2", "body": "older"}]
        page2 = [{"id": "3", "body": "newer"}, {"id": "4", "body": "newest"}]
        mock_run.return_value = MagicMock(
            returncode=0, stdout=json.dumps([page1, page2])
        )

        result = get_issue_comments("owner/repo", 42)

        assert [c["id"] for c in result] == ["1", "2", "3", "4"]
        assert result[-1]["body"] == "newest"

    @patch("nebuko.engine.lib.github_client.subprocess.run")
    def test_handles_api_error(self, mock_run):
        mock_run.return_value = MagicMock(returncode=1, stdout="", stderr="rate limited")

        result = get_issue_comments("owner/repo", 42, transport=_transport())
        assert result == []

    @patch("nebuko.engine.lib.github_client.subprocess.run")
    def test_handles_invalid_json(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout="not json")

        result = get_issue_comments("owner/repo", 42)
        assert result == []

    @patch("nebuko.engine.lib.github_client.subprocess.run")
    def test_limit_keeps_the_last_comments(self, mock_run):
        page = [{"id": str(index), "body": f"c{index}"} for index in range(5)]
        mock_run.return_value = MagicMock(returncode=0, stdout=json.dumps([page]))

        result = get_issue_comments("owner/repo", 42, limit=2)

        assert [c["body"] for c in result] == ["c3", "c4"]

    @patch("nebuko.engine.lib.github_client.subprocess.run")
    def test_tail_fetch_falls_back_when_link_header_is_missing(self, mock_run):
        """A multi-page thread whose ``Link`` header is absent must not be
        mistaken for a single page of the *newest* comments (issue #805)."""
        first_page = [
            {"id": str(i), "body": f"old{i}"} for i in range(COMMENTS_PER_PAGE)
        ]
        newest = [{"id": "n1", "body": "newer"}, {"id": "n2", "body": "newest"}]
        # First a full first page with no Link header, then the paginated read.
        mock_run.side_effect = [
            MagicMock(returncode=0, stdout=json.dumps(first_page)),
            MagicMock(returncode=0, stdout=json.dumps([first_page, newest])),
        ]

        result = get_issue_comments("owner/repo", 42, limit=2)

        assert [c["body"] for c in result] == ["newer", "newest"]
        assert mock_run.call_count == 2
        assert "--paginate" in mock_run.call_args_list[1][0][0]


class TestGetAuthenticatedUser:
    """``GET /user`` self-identity anchors ledger bot-ness (issue #872 review)."""

    def test_dry_run_returns_none(self):
        assert get_authenticated_user(dry_run=True) is None

    @patch("nebuko.engine.lib.github_client.subprocess.run")
    def test_returns_id_login_and_type(self, mock_run):
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout=json.dumps({"id": 42, "login": "nebuko-engine", "type": "User"}),
        )

        result = get_authenticated_user(transport=_transport())

        assert result == {"id": 42, "login": "nebuko-engine", "type": "User"}
        args = mock_run.call_args[0][0]
        assert args[:2] == ["gh", "api"]
        assert "/user" in args

    @patch("nebuko.engine.lib.github_client.subprocess.run")
    def test_api_error_returns_none(self, mock_run):
        mock_run.return_value = MagicMock(returncode=1, stdout="", stderr="bad creds")

        assert get_authenticated_user(transport=_transport()) is None

    @patch("nebuko.engine.lib.github_client.subprocess.run")
    def test_invalid_json_returns_none(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout="not json")

        assert get_authenticated_user(transport=_transport()) is None


class TestGetCommentNodeId:
    """Test get_comment_node_id function."""

    def test_dry_run_returns_none(self):
        result = get_comment_node_id("123", "owner/repo", dry_run=True)
        assert result is None

    @patch("nebuko.engine.lib.github_client.subprocess.run")
    def test_returns_node_id(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout="C_kwPOTQ")

        result = get_comment_node_id("123", "owner/repo")
        assert result == "C_kwPOTQ"

    @patch("nebuko.engine.lib.github_client.subprocess.run")
    def test_returns_none_on_error(self, mock_run):
        mock_run.return_value = MagicMock(returncode=1, stdout="", stderr="error")

        result = get_comment_node_id("123", "owner/repo", transport=_transport())
        assert result is None


class TestGetCommentBody:
    """Test get_comment_body function."""

    def test_dry_run_returns_none(self):
        result = get_comment_body("123", "owner/repo", dry_run=True)
        assert result is None

    @patch("nebuko.engine.lib.github_client.subprocess.run")
    def test_returns_body(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout="This is the comment body")

        result = get_comment_body("123", "owner/repo")
        assert result == "This is the comment body"

    @patch("nebuko.engine.lib.github_client.subprocess.run")
    def test_returns_none_on_error(self, mock_run):
        mock_run.return_value = MagicMock(returncode=1, stdout="", stderr="error")

        result = get_comment_body("123", "owner/repo", transport=_transport())
        assert result is None


class TestPostComment:
    """Test post_comment function."""

    def test_dry_run(self):
        result = post_comment("owner/repo", 42, "Hello", dry_run=True)
        assert result.ok is True

    @patch("nebuko.engine.lib.github_client.subprocess.run")
    def test_large_body_is_sent_on_stdin_not_argv(self, mock_run):
        """A 200 KB body in argv fails with E2BIG; it must travel on stdin."""
        mock_run.return_value = MagicMock(returncode=0, stdout=json.dumps({"id": 7}))
        big = "x" * 200_000

        result = post_comment("owner/repo", 42, big)

        assert result.ok is True
        args = mock_run.call_args.args[0]
        assert not [a for a in args if a.startswith("body=") or big[:100] in a]
        assert json.loads(mock_run.call_args.kwargs["input"])["body"].endswith(big)

    @pytest.mark.skipif(os.name != "posix", reason="fake gh is a POSIX shell script")
    def test_real_subprocess_posts_200kb_body_via_stdin(self, tmp_path, monkeypatch):
        """Exercise the real exec path: a gh-like executable records argv and stdin."""
        argv_log = tmp_path / "argv.txt"
        stdin_log = tmp_path / "stdin.json"
        fake_gh = tmp_path / "gh"
        fake_gh.write_text(
            "#!/bin/sh\n"
            f'printf "%s\\n" "$@" > "{argv_log}"\n'
            f'cat > "{stdin_log}"\n'
            "printf '%s' '{\"id\": 9, \"html_url\": \"https://example.test/c/9\"}'\n"
        )
        fake_gh.chmod(0o755)
        monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
        big = "y" * 200_000

        result = post_comment("owner/repo", 42, big, transport=_transport())

        assert result.ok is True, result.detail
        recorded_argv = argv_log.read_text().splitlines()
        assert not [a for a in recorded_argv if a.startswith("body=")]
        assert "--input" in recorded_argv
        posted = json.loads(stdin_log.read_text())["body"]
        assert len(posted) >= 200_000

    def test_oserror_from_exec_is_a_failed_result_and_not_retried(self):
        """E2BIG fails the same way on every attempt, so no retry and no backoff."""
        sleep = MagicMock()
        transport = _transport(max_attempts=3, sleep=sleep)
        with patch.object(
            GitHubTransport,
            "_exec",
            side_effect=OSError(7, "Argument list too long", "gh"),
        ) as exec_mock:
            result = post_comment("owner/repo", 42, "Hello", transport=transport)

        assert result.ok is False
        assert "Argument list too long" in result.detail
        assert exec_mock.call_count == 1
        sleep.assert_not_called()
        assert transport.retries == 0

    @patch("nebuko.engine.lib.github_client.subprocess.run")
    def test_posts_comment(self, mock_run):
        response = {"id": 999, "html_url": "https://example.test/c/999"}
        mock_run.return_value = MagicMock(returncode=0, stdout=json.dumps(response))

        result = post_comment("owner/repo", 42, "Hello")

        assert result.ok is True
        assert result.comment_id == 999
        assert result.comment_url == "https://example.test/c/999"

    @patch("nebuko.engine.lib.github_client.subprocess.run")
    def test_failure_is_reported_not_swallowed(self, mock_run):
        """The regression of issue #805: a dropped write must be visible."""
        mock_run.return_value = MagicMock(
            returncode=1,
            stdout="",
            stderr='gh: You have exceeded a secondary rate limit (HTTP 403)',
        )

        result = post_comment("owner/repo", 42, "Hello", transport=_transport())

        assert result.ok is False
        assert result.error_kind == ApiErrorKind.SECONDARY_RATE_LIMIT


class TestLabels:
    """Run-status labels (issue #1336): create-if-missing, add, remove."""

    @patch("nebuko.engine.lib.github_client.subprocess.run")
    def test_ensure_label_creates_a_missing_label(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout=json.dumps({"name": "nebuko:gated"}))

        assert ensure_label("owner/repo", "nebuko:gated") is True

        args = mock_run.call_args[0][0]
        assert "POST" in args
        assert "/repos/owner/repo/labels" in args

    @patch("nebuko.engine.lib.github_client.subprocess.run")
    def test_ensure_label_treats_already_exists_as_success(self, mock_run):
        mock_run.return_value = MagicMock(
            returncode=1, stdout="", stderr="Validation Failed (HTTP 422)"
        )

        assert ensure_label("owner/repo", "nebuko:gated", transport=_transport()) is True

    @patch("nebuko.engine.lib.github_client.subprocess.run")
    def test_remove_label_treats_an_absent_label_as_success(self, mock_run):
        mock_run.return_value = MagicMock(returncode=1, stdout="", stderr="Not Found (HTTP 404)")

        assert (
            remove_label_from_issue("owner/repo", 42, "nebuko:running", transport=_transport())
            is True
        )

    @patch("nebuko.engine.lib.github_client.subprocess.run")
    def test_add_label_targets_the_issue_labels_endpoint(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout="[]")

        assert add_label_to_issue("owner/repo", 42, "nebuko:gated") is True

        args = mock_run.call_args[0][0]
        assert "/repos/owner/repo/issues/42/labels" in args


def _response(state: str) -> str:
    return json.dumps(
        {"data": {"updateSubscription": {"subscribable": {"viewerSubscription": state}}}}
    )


_IGNORED_RESPONSE = _response("IGNORED")


class TestUnsubscribeIssue:
    """Test unsubscribe_issue: mutes the token's own thread, never raises."""

    @patch("nebuko.engine.lib.github_client.subprocess.run")
    def test_reads_node_id_then_sets_ignored_state(self, mock_run):
        mock_run.side_effect = [
            MagicMock(returncode=0, stdout="I_node1"),
            MagicMock(returncode=0, stdout=_IGNORED_RESPONSE),
        ]

        assert unsubscribe_issue("owner/repo", 42, transport=_transport()) is True

        first, second = (call[0][0] for call in mock_run.call_args_list)
        assert "/repos/owner/repo/issues/42" in first
        assert "--jq" in first
        assert "graphql" in second
        assert "state: IGNORED" in " ".join(second)
        assert "id=I_node1" in second

    @patch("nebuko.engine.lib.github_client.subprocess.run")
    def test_ok_but_not_ignored_returns_false_and_reports_state_and_login(self, mock_run, capsys):
        mock_run.side_effect = [
            MagicMock(returncode=0, stdout="I_node1"),
            MagicMock(returncode=0, stdout=_response("SUBSCRIBED")),
            MagicMock(returncode=0, stdout="nebuko-bot\n"),
        ]

        assert unsubscribe_issue("owner/repo", 42, transport=_transport()) is False

        err = capsys.readouterr().err
        assert "SUBSCRIBED" in err
        assert "nebuko-bot" in err

    @patch("nebuko.engine.lib.github_client.subprocess.run")
    def test_names_the_bot_login_when_rest_user_is_refused(self, mock_run, capsys):
        calls = []

        def answer(cmd, **_kwargs):
            calls.append(cmd)
            if any("viewer { login }" in arg for arg in cmd):
                return MagicMock(returncode=0, stdout="nebuko-app[bot]\n", stderr="")
            if "graphql" in cmd:
                return MagicMock(returncode=0, stdout=_response("SUBSCRIBED"), stderr="")
            return MagicMock(returncode=0, stdout="I_node1", stderr="")

        mock_run.side_effect = answer

        assert unsubscribe_issue("owner/repo", 42, transport=_transport()) is False

        assert "nebuko-app[bot]" in capsys.readouterr().err
        assert not any("/user" in arg for cmd in calls for arg in cmd)

    @patch("nebuko.engine.lib.github_client.subprocess.run")
    def test_token_login_reads_graphql_viewer(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout="octocat\n", stderr="")

        assert token_login(transport=_transport()) == "octocat"
        assert "viewer" in " ".join(mock_run.call_args[0][0])

    @patch("nebuko.engine.lib.github_client.subprocess.run")
    def test_token_login_is_empty_when_viewer_fails(self, mock_run):
        mock_run.return_value = MagicMock(returncode=1, stdout="", stderr="HTTP 401")

        assert token_login(transport=_transport()) == ""

    @patch("nebuko.engine.lib.github_client.subprocess.run")
    def test_failure_returns_false_without_raising(self, mock_run):
        mock_run.return_value = MagicMock(returncode=1, stdout="", stderr="HTTP 500")

        assert unsubscribe_issue("owner/repo", 42, transport=_transport()) is False

    def test_dry_run_makes_no_call(self):
        transport = MagicMock()

        assert unsubscribe_issue("owner/repo", 42, dry_run=True, transport=transport) is True
        transport.call.assert_not_called()


class TestMinimizeComment:
    """Test minimize_comment function."""

    def test_dry_run(self):
        assert minimize_comment("node123", dry_run=True) is True

    @patch("nebuko.engine.lib.github_client.subprocess.run")
    def test_minimizes_successfully(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout='{"minimizedComment":{}}')

        assert minimize_comment("node123") is True

    @patch("nebuko.engine.lib.github_client.subprocess.run")
    def test_handles_error(self, mock_run):
        mock_run.return_value = MagicMock(returncode=1, stdout="", stderr="fail")

        assert minimize_comment("node123", transport=_transport()) is False


class TestGitHubTransport:
    """The rate-limit-aware choke point (issue #805)."""

    def _ok(self, stdout="{}", headers=""):
        head = "HTTP/2.0 200 OK" + (f"\n{headers}" if headers else "")
        return MagicMock(returncode=0, stdout=f"{head}\n\n{stdout}", stderr="")

    def _error(self, status, message, headers=""):
        return MagicMock(
            returncode=1,
            stdout="",
            stderr=f"gh: {message} (HTTP {status})",
        )

    @patch("nebuko.engine.lib.github_client.subprocess.run")
    def test_success_parses_status_and_body(self, mock_run):
        mock_run.return_value = self._ok(stdout='{"id": 7}')

        result = _transport().call(["api", "/repos/o/r/issues/1"], mutative=False)

        assert result.ok is True
        assert result.status == 200
        assert result.payload == '{"id": 7}'

    @patch("nebuko.engine.lib.github_client.subprocess.run")
    def test_classifies_a_secondary_rate_limit(self, mock_run):
        mock_run.return_value = self._error(403, "You have exceeded a secondary rate limit")

        result = _transport().call(["api", "/x"], mutative=True)

        assert result.error_kind == ApiErrorKind.SECONDARY_RATE_LIMIT

    @patch("nebuko.engine.lib.github_client.subprocess.run")
    def test_classifies_a_primary_rate_limit_from_zero_remaining(self, mock_run):
        mock_run.return_value = MagicMock(
            returncode=1,
            stdout="HTTP/2.0 403 Forbidden\nx-ratelimit-remaining: 0\n\n{}",
            stderr="gh: API rate limit exceeded (HTTP 403)",
        )

        result = _transport().call(["api", "/x"], mutative=False)

        assert result.error_kind == ApiErrorKind.PRIMARY_RATE_LIMIT

    @patch("nebuko.engine.lib.github_client.subprocess.run")
    def test_classifies_auth_and_not_found_as_terminal(self, mock_run):
        for status, message, expected in (
            (401, "Bad credentials", ApiErrorKind.AUTH),
            (404, "Not Found", ApiErrorKind.NOT_FOUND),
        ):
            mock_run.return_value = self._error(status, message)
            result = _transport().call(["api", "/x"], mutative=False)
            assert result.error_kind == expected

    @patch("nebuko.engine.lib.github_client.subprocess.run")
    def test_classifies_an_empty_body_decode_error(self, mock_run):
        mock_run.return_value = MagicMock(
            returncode=1,
            stdout="",
            stderr="unexpected end of JSON input",
        )

        result = _transport().call(["api", "/x"], mutative=False)

        assert result.error_kind == ApiErrorKind.DECODE

    @patch("nebuko.engine.lib.github_client.subprocess.run")
    def test_retries_a_secondary_block_then_succeeds(self, mock_run):
        sleeps = []
        mock_run.side_effect = [
            self._error(403, "You have exceeded a secondary rate limit"),
            self._ok(stdout="{}"),
        ]
        transport = GitHubTransport(
            max_attempts=3,
            sleep=sleeps.append,
            jitter=lambda: 0.0,
            secondary_cooldown_s=5.0,
        )

        result = transport.call(["api", "/x"], mutative=True)

        assert result.ok is True
        assert transport.retries == 1
        assert sleeps and sleeps[0] >= 5.0

    @patch("nebuko.engine.lib.github_client.subprocess.run")
    def test_does_not_retry_a_terminal_failure(self, mock_run):
        mock_run.return_value = self._error(401, "Bad credentials")

        transport = _transport(max_attempts=4)
        result = transport.call(["api", "/x"], mutative=False)

        assert result.error_kind == ApiErrorKind.AUTH
        assert mock_run.call_count == 1

    @patch("nebuko.engine.lib.github_client.subprocess.run")
    def test_honours_retry_after_before_retrying(self, mock_run):
        sleeps = []
        mock_run.side_effect = [
            MagicMock(
                returncode=1,
                stdout="HTTP/2.0 403 Forbidden\nretry-after: 7\n\n{}",
                stderr="gh: secondary rate limit (HTTP 403)",
            ),
            self._ok(stdout="{}"),
        ]
        transport = GitHubTransport(
            max_attempts=2, sleep=sleeps.append, jitter=lambda: 0.0
        )

        transport.call(["api", "/x"], mutative=True)

        # The server-mandated Retry-After is honoured, not the 60s default.
        assert sleeps and sleeps[0] == pytest.approx(7.0, abs=0.2)

    @patch("nebuko.engine.lib.github_client.subprocess.run")
    def test_paces_mutative_requests(self, mock_run):
        clock = {"now": 0.0}
        sleeps = []

        def sleep(seconds):
            sleeps.append(seconds)
            clock["now"] += seconds

        mock_run.return_value = self._ok(stdout="{}")
        transport = GitHubTransport(
            max_attempts=1,
            min_write_gap_s=1.0,
            sleep=sleep,
            monotonic=lambda: clock["now"],
            jitter=lambda: 0.0,
        )

        transport.call(["api", "/a"], mutative=True)
        transport.call(["api", "/b"], mutative=True)

        assert any(seconds >= 1.0 for seconds in sleeps)

    @patch("nebuko.engine.lib.github_client.subprocess.run")
    def test_reads_do_not_add_headers_for_paginated_calls(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout="[]", stderr="")

        _transport().call(["api", "--paginate", "--slurp", "/x"], mutative=False)

        args = mock_run.call_args[0][0]
        assert "--include" not in args

    @patch("nebuko.engine.lib.github_client.subprocess.run")
    def test_forwards_cwd_and_timeout_to_subprocess(self, mock_run):
        """``ensure_pr`` runs git/gh from the real checkout, so the transport
        must pass ``cwd``/``timeout`` through to ``subprocess.run``."""
        mock_run.return_value = self._ok(stdout="{}")

        _transport().call(
            ["api", "/x"], mutative=False, cwd="/real/checkout", timeout=30
        )

        kwargs = mock_run.call_args.kwargs
        assert kwargs["cwd"] == "/real/checkout"
        assert kwargs["timeout"] == 30


class TestBodyTooLongClassification:
    """GitHub's 422 for an oversized body is its own kind and is never retried (issue #1528)."""

    @staticmethod
    def _classify(status, detail):
        from nebuko.engine.lib.github_client import ApiCallResult

        result = ApiCallResult(
            ok=False, status=status, payload="", error_kind=None, detail=detail
        )
        return GitHubTransport()._classify(result)

    def test_422_too_long_is_body_too_long(self):
        kind = self._classify(422, "HTTP 422: Body is too long (maximum is 65536 characters)")
        assert kind is ApiErrorKind.BODY_TOO_LONG

    def test_other_422_is_not_body_too_long(self):
        kind = self._classify(422, "HTTP 422: Validation Failed")
        assert kind is not ApiErrorKind.BODY_TOO_LONG

    def test_500_is_still_transient(self):
        assert self._classify(500, "HTTP 500: server error") is ApiErrorKind.TRANSIENT

    def test_body_too_long_is_not_retried(self):
        from nebuko.engine.lib.github_client import _RETRYABLE_KINDS

        assert ApiErrorKind.BODY_TOO_LONG not in _RETRYABLE_KINDS


class _RecordingTransport:
    """Answers every call with ``payload`` and records the calls made."""

    def __init__(self, payload="[]"):
        self.payload = payload
        self.calls = []

    def call(self, args, *, mutative, env=None, input_data=None, cwd=None, timeout=None):
        self.calls.append((list(args), mutative, input_data))
        return ApiCallResult(
            ok=True, status=200, payload=self.payload, error_kind=None, detail=""
        )


class TestCreateIssue:
    def test_body_is_sent_on_stdin_not_in_args(self):
        transport = _RecordingTransport(payload='{"number": 12}')
        body = "x" * 200_000

        created = create_issue("owner/repo", "Title", body, transport=transport)

        assert created == {"number": 12}
        args, mutative, input_data = transport.calls[0]
        assert mutative is True
        assert args == ["api", "--method", "POST", "/repos/owner/repo/issues", "--input", "-"]
        assert all(body not in arg for arg in args)
        assert json.loads(input_data) == {"title": "Title", "body": body}

    def test_failure_returns_none(self):
        transport = MagicMock()
        transport.call.return_value = ApiCallResult(
            ok=False, status=422, payload="", error_kind=None, detail="nope"
        )
        assert create_issue("owner/repo", "T", "B", transport=transport) is None


class TestListIssues:
    def test_builds_query_string(self):
        transport = _RecordingTransport(payload='[{"number": 1}]')

        issues = list_issues(
            "owner/repo", state="open", since="2026-01-01T00:00:00Z", page=3, transport=transport
        )

        assert issues == [{"number": 1}]
        args, mutative, _ = transport.calls[0]
        assert mutative is False
        assert args == [
            "api",
            "/repos/owner/repo/issues?state=open&per_page=100&page=3&since=2026-01-01T00%3A00%3A00Z",
        ]

    def test_defaults_to_first_page_of_all_states(self):
        transport = _RecordingTransport()
        list_issues("owner/repo", transport=transport)
        assert transport.calls[0][0] == [
            "api",
            "/repos/owner/repo/issues?state=all&per_page=100&page=1",
        ]

    def test_paginates_until_empty_page(self):
        pages = {1: [{"number": 1}], 2: [{"number": 2}], 3: []}

        class Paged(_RecordingTransport):
            def call(self, args, **kwargs):
                page = int(args[1].rsplit("page=", 1)[1])
                self.payload = json.dumps(pages[page])
                return super().call(args, **kwargs)

        transport = Paged()
        collected, page = [], 1
        while True:
            batch = list_issues("owner/repo", page=page, transport=transport)
            if not batch:
                break
            collected.extend(batch)
            page += 1

        assert [issue["number"] for issue in collected] == [1, 2]
        assert len(transport.calls) == 3

