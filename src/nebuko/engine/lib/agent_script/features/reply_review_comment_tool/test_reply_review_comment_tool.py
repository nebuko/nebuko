import json

import pytest

from nebuko.engine.lib.agent_script.features.reply_review_comment_tool.reply_review_comment_tool import (
    ReplyRefused,
    ReviewTarget,
    escape_except_suggestion_fences,
    list_pending_review_comments,
    parse_review_comment_url,
    reply_review_comment,
    review_target_from_env,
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


def test_generic_reply_accepts_any_file_on_the_bound_pr():
    gh = FakeGh({
        "pulls/comments/101": json.dumps({"path": "docs/guide.md"}),
        "POST": '{"id": 202}',
    })
    reply_review_comment(URL, "Fixed.", docs_pr=7, path_prefix=None, environ=ENV, runner=gh)
    assert gh.calls[-1][2] == "POST"


def test_generic_reply_still_refuses_other_pr_and_parent_segments():
    with pytest.raises(ReplyRefused):
        reply_review_comment(URL, "x", docs_pr=8, path_prefix=None, environ=ENV, runner=FakeGh({}))
    gh = FakeGh({"pulls/comments/101": json.dumps({"path": "docs/../../secret"})})
    with pytest.raises(ReplyRefused):
        reply_review_comment(URL, "x", docs_pr=7, path_prefix=None, environ=ENV, runner=gh)


def test_generic_list_returns_threads_under_src_and_docs():
    comments = [
        {"id": 101, "path": "src/app.py", "body": "rename", "line": 2, "side": "RIGHT", "user": {"login": "h"}},
        {"id": 102, "path": "docs/a.md", "body": "typo", "line": 1, "side": "RIGHT", "user": {"login": "h"}},
    ]
    gh = FakeGh({
        "pulls/7/comments": json.dumps([comments]),
        "pulls/7": json.dumps({"head": {"sha": "abc"}}),
        "contents/src/app.py": "a\nb\nc",
        "contents/docs/a.md": "x\ny",
    })
    items = list_pending_review_comments(docs_pr=7, path_prefix=None, environ=ENV, runner=gh)
    assert [item["path"] for item in items] == ["src/app.py", "docs/a.md"]


def test_session_target_binds_to_target_number_when_it_is_a_pr():
    gh = FakeGh({"pulls/7": '{"number": 7}'})
    env = {**ENV, "WORKFLOW_NAME": "session", "TARGET_NUMBER": "7"}
    target = review_target_from_env(env, runner=gh)
    assert target == ReviewTarget(pr=7, path_prefix=None)
    assert gh.calls == [["api", "/repos/owner/repo/pulls/7"]]


def test_unset_workflow_uses_target_number_too():
    gh = FakeGh({"pulls/9": '{"number": 9}'})
    target = review_target_from_env({**ENV, "TARGET_NUMBER": "9"}, runner=gh)
    assert target.pr == 9 and target.path_prefix is None


def test_no_pr_context_is_refused():
    with pytest.raises(ReplyRefused, match="no pull request is bound"):
        review_target_from_env({**ENV, "WORKFLOW_NAME": "session"}, runner=FakeGh({}))


def test_non_pr_target_number_is_refused():
    import subprocess

    def not_found(argv):
        raise subprocess.CalledProcessError(1, ["gh", *argv])

    env = {**ENV, "WORKFLOW_NAME": "session", "TARGET_NUMBER": "12"}
    with pytest.raises(ReplyRefused, match="TARGET_NUMBER=12"):
        review_target_from_env(env, runner=not_found)


def test_epic_doc_update_keeps_epic_binding(monkeypatch):
    from nebuko.engine.lib.agent_script.features.reply_review_comment_tool import reply_review_comment_tool as mod

    monkeypatch.setattr(mod, "docs_pr_from_env", lambda environ: 5)
    target = review_target_from_env({"WORKFLOW_NAME": "epic-doc-update"})
    assert target == ReviewTarget(pr=5, path_prefix=mod.EPICS_PREFIX)
