import json

import pytest

from nebuko.engine.lib.agent_script.features.reply_review_comment_tool.reply_review_comment_tool import (
    ReplyRefused,
    escape_except_suggestion_fences,
    list_pending_review_comments,
    parse_review_comment_url,
    reply_review_comment,
)
from nebuko.engine.lib.prepare_comment import escape_agent_triggers

ENV = {"REPO_NAME": "owner/repo"}
URL = "https://github.com/owner/repo/pull/7#discussion_r101"


class FakeGh:
    """Answers ``gh`` argv from a table keyed by the endpoint fragment."""

    def __init__(self, answers):
        self.answers = answers
        self.calls = []

    def __call__(self, argv):
        self.calls.append(argv)
        for fragment, answer in self.answers.items():
            if fragment in " ".join(argv):
                return answer
        raise AssertionError(f"unexpected gh call: {argv}")


def test_parse_url_extracts_pr_repo_and_comment_id():
    ref = parse_review_comment_url(URL)
    assert (ref.pr, ref.comment_id, ref.repo) == (7, 101, "owner/repo")


def test_parse_url_rejects_non_review_comment_url():
    with pytest.raises(ReplyRefused):
        parse_review_comment_url("https://github.com/owner/repo/issues/7")


def test_reply_posts_to_replies_endpoint():
    gh = FakeGh({
        "pulls/comments/101": json.dumps({"path": ".nebuko/epics/5/architecture.md"}),
        "POST": '{"id": 202}',
    })
    reply_review_comment(URL, "Please fix.", docs_pr=7, environ=ENV, runner=gh)
    post = gh.calls[-1]
    assert post[:4] == ["api", "--method", "POST", "/repos/owner/repo/pulls/7/comments/101/replies"]
    assert post[-1] == "body=Please fix."


def test_refuses_other_pr():
    gh = FakeGh({})
    with pytest.raises(ReplyRefused):
        reply_review_comment(URL, "x", docs_pr=8, environ=ENV, runner=gh)
    assert gh.calls == []


def test_refuses_file_outside_epics():
    gh = FakeGh({"pulls/comments/101": json.dumps({"path": "src/app.py"})})
    with pytest.raises(ReplyRefused):
        reply_review_comment(URL, "x", docs_pr=7, environ=ENV, runner=gh)
    assert not any("replies" in " ".join(c) for c in gh.calls)


def test_suggestion_fence_verbatim_other_fences_and_mentions_escaped():
    body = (
        "Use this:\n```suggestion\n/nebuko run @@architect\n```\n"
        "Also @@architect and\n```\n/nebuko run workflow\n```\n"
    )
    out = escape_except_suggestion_fences(body)
    assert "```suggestion\n/nebuko run @@architect\n```" in out
    assert "@@​architect" in out
    assert "/nebuko run workflow" in out
    assert escape_agent_triggers("@@architect") == "@@​architect"


def test_list_pending_skips_bot_last_threads_and_other_paths():
    comments = [
        {"id": 1, "user": {"login": "human", "type": "User"}, "path": ".nebuko/epics/5/architecture.md",
         "body": "Fix this", "line": 3, "side": "RIGHT", "diff_hunk": "@@"},
        {"id": 2, "in_reply_to_id": 1, "user": {"login": "bot[bot]", "type": "Bot"},
         "path": ".nebuko/epics/5/architecture.md", "body": "reply"},
        {"id": 3, "user": {"login": "human", "type": "User"}, "path": "src/app.py", "body": "x", "line": 1},
    ]
    gh = FakeGh({
        "/comments": json.dumps([comments]),
        "/pulls/7": json.dumps({"head": {"sha": "abc"}}),
        "contents": "line1\nline2\nline3\nline4\n",
    })
    assert list_pending_review_comments(docs_pr=7, environ=ENV, runner=gh) == []


def test_list_pending_caps_and_reports_head_lines():
    file_text = "a\nb\nc\nd\n"
    comments = [
        {"id": i, "user": {"login": "h", "type": "User"}, "path": ".nebuko/epics/5/architecture.md",
         "body": f"c{i}", "start_line": 2, "line": 3, "side": "RIGHT", "diff_hunk": "@@"}
        for i in range(1, 13)
    ]
    gh = FakeGh({
        "/comments": json.dumps([comments]),
        "/pulls/7": json.dumps({"head": {"sha": "abc"}}),
        "contents": file_text,
    })
    pending = list_pending_review_comments(docs_pr=7, environ=ENV, runner=gh)
    assert len(pending) == 10
    assert pending[0]["current_text"] == "b\nc"
    assert pending[0]["comment_url"].endswith("#discussion_r1")


def test_suggestion_built_from_listing_replaces_exactly_the_commented_lines():
    file_text = "keep1\nold2\nold3\nkeep4\n"
    comment = {"id": 9, "user": {"login": "h", "type": "User"}, "path": ".nebuko/epics/5/architecture.md",
               "body": "rewrite", "start_line": 2, "line": 3, "side": "RIGHT", "diff_hunk": "@@"}
    gh = FakeGh({
        "/comments": json.dumps([[comment]]),
        "/pulls/7": json.dumps({"head": {"sha": "abc"}}),
        "contents": file_text,
    })
    item = list_pending_review_comments(docs_pr=7, environ=ENV, runner=gh)[0]
    replacement = "new2\nnew3"
    lines = file_text.splitlines()
    start, end = item["start_line"], item["line"]
    applied = lines[: start - 1] + replacement.splitlines() + lines[end:]
    body = f"```suggestion\n{replacement}\n```"
    assert "```suggestion" in body
    assert applied == ["keep1", "new2", "new3", "keep4"]
    assert item["current_text"] == "old2\nold3"
