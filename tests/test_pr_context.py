"""GitHub PR → ReviewRequest mapping and PR comment formatting."""

import pytest
from github import BadCredentialsException, RateLimitExceededException, UnknownObjectException

from schemas.models import (
    AgentRole,
    Finding,
    PRAction,
    ReviewCategory,
    ReviewResult,
    Severity,
)
from tools.github.pr_context import build_pr_review_request, format_review_comment


class Source:
    def get_pr_context(self, owner, repo, number):
        return {
            "title": "Add login",
            "body": "Body",
            "additions": 5,
            "deletions": 2,
            "files": ["a.py"],
            "head_sha": "abc123",
            "diff": "--- a/a.py\n+++ b/a.py\n@@ -0,0 +1 @@\n+x = 1\n",
        }


def test_build_request_carries_pr_metadata():
    req = build_pr_review_request(Source(), "acme", "widgets", 3, focus=[ReviewCategory.SECURITY])
    assert req.repo_url == "https://github.com/acme/widgets"
    assert (req.pr_number, req.title, req.body, req.additions, req.deletions) == (
        3,
        "Add login",
        "Body",
        5,
        2,
    )
    assert req.commit_sha == "abc123"
    assert req.focus == [ReviewCategory.SECURITY]


def test_comment_lists_findings_with_locations_and_escapes_pipes():
    result = ReviewResult(
        request_id="rid",
        status="completed",
        summary="One issue.",
        findings=[
            Finding(
                id="f1",
                category=ReviewCategory.SECURITY,
                severity=Severity.HIGH,
                title="a | b",
                description="d",
                file_path="a.py",
                line_start=4,
            )
        ],
        agents_involved=[AgentRole.SUPERVISOR],
        recommendation="comment",
        score=6.0,
        actions=[PRAction(action="comment", body="Expand the description.")],
    )
    body = format_review_comment(result)
    assert "`a.py:4`" in body
    assert "a \\| b" in body
    assert "> Expand the description." in body
    assert "`rid`" in body


def test_client_builds_diff_in_one_pass(monkeypatch):
    from types import SimpleNamespace

    from tools.github.client import GitHubClient

    files = [
        SimpleNamespace(filename="src/new.py", previous_filename="src/old.py", patch="@@ -1 +1 @@\n-a\n+b"),
        SimpleNamespace(filename="logo.png", previous_filename=None, patch=None),
    ]
    calls = {"get_files": 0}

    def get_files():
        calls["get_files"] += 1
        return files

    pr = SimpleNamespace(
        title="T",
        body="B",
        state="open",
        user=SimpleNamespace(login="dev"),
        additions=1,
        deletions=1,
        changed_files=2,
        head=SimpleNamespace(sha="h"),
        base=SimpleNamespace(ref="main"),
        html_url="https://github.com/acme/widgets/pull/1",
        get_files=get_files,
    )
    client = GitHubClient(token="t")
    monkeypatch.setattr(client, "_pull", lambda *a: pr)
    ctx = client.get_pr_context("acme", "widgets", 1)
    assert calls["get_files"] == 1
    assert ctx["files"] == ["src/new.py", "logo.png"]
    assert ctx["diff"] == "--- a/src/old.py\n+++ b/src/new.py\n@@ -1 +1 @@\n-a\n+b"
    assert ctx["head_sha"] == "h"


def test_client_without_token_is_unavailable():
    import pytest

    from tools.github.client import GitHubClient

    client = GitHubClient()
    assert client.available is False
    with pytest.raises(RuntimeError, match="GITHUB_TOKEN"):
        client.get_pr_context("a", "b", 1)


def _result_with(**overrides):
    base = dict(
        request_id="rid",
        status="completed",
        summary="ok",
        findings=[],
        agents_involved=[AgentRole.SUPERVISOR],
        recommendation="comment",
        score=7.5,
    )
    base.update(overrides)
    return ReviewResult(**base)


def test_comment_neutralizes_mentions_everywhere():
    result = _result_with(
        summary="Thanks @octocat, cc @acme/security-team",
        findings=[
            Finding(
                id="f1",
                category=ReviewCategory.SECURITY,
                severity=Severity.HIGH,
                title="Ping @admin",
                description="d",
            )
        ],
        actions=[PRAction(action="comment", body="Ask @maintainers")],
    )
    body = format_review_comment(result)
    for handle in ("@octocat", "@acme/security-team", "@admin", "@maintainers"):
        assert handle not in body
    assert "@\u200boctocat" in body  # still readable, but no notification


def test_comment_cells_cannot_break_the_table():
    result = _result_with(
        findings=[
            Finding(
                id="f1",
                category=ReviewCategory.STYLE,
                severity=Severity.LOW,
                title="line one\nline two | piped",
                description="d",
                file_path="we`ird.py",
                line_start=3,
            )
        ]
    )
    rows = [line for line in format_review_comment(result).splitlines() if line.startswith("| low")]
    assert len(rows) == 1
    assert "line one line two \\| piped" in rows[0]
    assert "`we'ird.py:3`" in rows[0]


def test_comment_is_marked_and_bounded():
    from tools.github.pr_context import COMMENT_MARKER, MAX_COMMENT_CHARS

    body = format_review_comment(_result_with(summary="x" * 100_000))
    assert body.startswith(COMMENT_MARKER)
    assert len(body) <= MAX_COMMENT_CHARS
    assert "truncated" in body


class _Comment:
    def __init__(self, body, login, url):
        self.body, self.user, self.html_url = body, type("U", (), {"login": login})(), url
        self.edited_to = None

    def edit(self, body):
        self.edited_to = body


def _client_with_comments(monkeypatch, comments, login="review-bot"):
    from types import SimpleNamespace

    from tools.github.client import GitHubClient

    created = []

    def create_issue_comment(body):
        created.append(body)
        return SimpleNamespace(html_url="https://github.com/acme/widgets/pull/1#issuecomment-new")

    pr = SimpleNamespace(get_issue_comments=lambda: comments, create_issue_comment=create_issue_comment)
    client = GitHubClient(token="t")
    monkeypatch.setattr(client, "_pull", lambda *a: pr)
    monkeypatch.setattr(client, "_login", lambda: login)
    return client, created


def test_upsert_comment_edits_our_existing_comment(monkeypatch):
    from tools.github.pr_context import COMMENT_MARKER

    ours = _Comment(f"{COMMENT_MARKER}\nold", "review-bot", "https://x/1#issuecomment-1")
    client, created = _client_with_comments(monkeypatch, [ours])
    url = client.upsert_comment("acme", "widgets", 1, f"{COMMENT_MARKER}\nnew", COMMENT_MARKER)
    assert url == "https://x/1#issuecomment-1"
    assert ours.edited_to.endswith("new")
    assert created == []


def test_upsert_comment_never_edits_someone_elses_comment(monkeypatch):
    from tools.github.pr_context import COMMENT_MARKER

    theirs = _Comment(f"{COMMENT_MARKER}\nspoofed", "mallory", "https://x/1#issuecomment-9")
    client, created = _client_with_comments(monkeypatch, [theirs])
    url = client.upsert_comment("acme", "widgets", 1, f"{COMMENT_MARKER}\nnew", COMMENT_MARKER)
    assert theirs.edited_to is None
    assert created and url.endswith("issuecomment-new")


def test_upsert_comment_creates_when_login_unknown(monkeypatch):
    """Tokens that cannot read /user (e.g. some app tokens) fall back to a new comment."""
    from tools.github.pr_context import COMMENT_MARKER

    ours = _Comment(f"{COMMENT_MARKER}\nold", "review-bot", "https://x/1#issuecomment-1")
    client, created = _client_with_comments(monkeypatch, [ours], login=None)
    client.upsert_comment("acme", "widgets", 1, f"{COMMENT_MARKER}\nnew", COMMENT_MARKER)
    assert ours.edited_to is None
    assert len(created) == 1


@pytest.mark.parametrize(
    ("exc", "status", "phrase"),
    [
        (UnknownObjectException(404, {"message": "Not Found"}), 404, "not found"),
        (BadCredentialsException(401, {"message": "Bad credentials"}), 502, "GITHUB_TOKEN"),
        (RateLimitExceededException(403, {"message": "API rate limit exceeded"}), 503, "rate limit"),
    ],
)
def test_github_errors_are_classified(monkeypatch, exc, status, phrase):
    from tools.github.client import GitHubClient, GitHubError

    client = GitHubClient(token="t")

    def boom(*_a):
        raise exc

    monkeypatch.setattr(client, "_pull", boom)
    with pytest.raises(GitHubError) as info:
        client.get_pr_context("acme", "widgets", 7)
    assert info.value.http_status == status
    assert phrase.lower() in str(info.value).lower()
    assert "acme/widgets#7" in str(info.value)
