"""Thin GitHub client used by tools and the PR specialist."""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from github import (
    Auth,
    BadCredentialsException,
    Github,
    GithubException,
    RateLimitExceededException,
    UnknownObjectException,
)


class GitHubError(Exception):
    """A GitHub API failure, with the HTTP status this API should answer with."""

    def __init__(self, http_status: int, message: str):
        super().__init__(message)
        self.http_status = http_status


@contextmanager
def _translate(what: str) -> Iterator[None]:
    """Turn PyGithub exceptions into GitHubError with a clear message and status."""
    try:
        yield
    except UnknownObjectException as e:
        raise GitHubError(404, f"{what} not found (or GITHUB_TOKEN cannot see it)") from e
    except BadCredentialsException as e:
        raise GitHubError(502, f"GitHub rejected GITHUB_TOKEN while reading {what}") from e
    except RateLimitExceededException as e:
        raise GitHubError(503, f"GitHub API rate limit exceeded while reading {what}; retry later") from e
    except GithubException as e:
        raise GitHubError(502, f"GitHub error {e.status} for {what}: {e.data}") from e


class GitHubClient:
    def __init__(self, token: str | None = None):
        self.token = token or os.getenv("GITHUB_TOKEN")
        self._gh = Github(auth=Auth.Token(self.token)) if self.token else None

    @property
    def available(self) -> bool:
        return self._gh is not None

    def _pull(self, owner: str, repo: str, number: int):
        if not self._gh:
            raise RuntimeError("GITHUB_TOKEN not set")
        return self._gh.get_repo(f"{owner}/{repo}").get_pull(number)

    def get_pr_context(self, owner: str, repo: str, number: int) -> dict[str, Any]:
        """PR metadata plus a unified diff, fetched with one pass over the changed files."""
        files: list[str] = []
        parts: list[str] = []
        with _translate(f"Pull request {owner}/{repo}#{number}"):
            pr = self._pull(owner, repo, number)
            for f in pr.get_files():
                files.append(f.filename)
                if f.patch:  # binary or very large files have no patch
                    old = f.previous_filename or f.filename
                    parts.append(f"--- a/{old}\n+++ b/{f.filename}\n{f.patch}")
        return {
            "title": pr.title,
            "body": pr.body,
            "state": pr.state,
            "user": pr.user.login if pr.user else None,
            "additions": pr.additions,
            "deletions": pr.deletions,
            "changed_files": pr.changed_files,
            "head_sha": pr.head.sha,
            "base_ref": pr.base.ref,
            "html_url": pr.html_url,
            "files": files,
            "diff": "\n".join(parts),
        }

    def get_pr(self, owner: str, repo: str, number: int) -> dict[str, Any]:
        context = self.get_pr_context(owner, repo, number)
        context.pop("diff")
        return context

    def get_pr_diff(self, owner: str, repo: str, number: int) -> str:
        return self.get_pr_context(owner, repo, number)["diff"]

    def post_comment(self, owner: str, repo: str, number: int, body: str) -> str:
        with _translate(f"Pull request {owner}/{repo}#{number}"):
            return self._pull(owner, repo, number).create_issue_comment(body).html_url

    def _login(self) -> str | None:
        """Login of the token's user; None when the token cannot read /user (e.g. some app tokens)."""
        if not self._gh:
            return None
        try:
            return self._gh.get_user().login
        except Exception:  # noqa: BLE001 - treated as "unknown": we then never edit, only create
            return None

    def upsert_comment(self, owner: str, repo: str, number: int, body: str, marker: str) -> str:
        """Edit this token's own comment that carries `marker`, or create one.

        Only comments written by the same login are edited, so a marker copied into someone
        else's comment can never make the bot overwrite it.
        """
        login = self._login()
        with _translate(f"Pull request {owner}/{repo}#{number}"):
            pr = self._pull(owner, repo, number)
            if login:
                ours = [
                    c for c in pr.get_issue_comments() if c.user and c.user.login == login and marker in (c.body or "")
                ]
                if ours:
                    ours[-1].edit(body)
                    return ours[-1].html_url
            return pr.create_issue_comment(body).html_url

    def add_labels(self, owner: str, repo: str, number: int, labels: list[str]) -> None:
        if not self._gh:
            raise RuntimeError("GITHUB_TOKEN not set")
        self._gh.get_repo(f"{owner}/{repo}").get_issue(number).add_to_labels(*labels)
