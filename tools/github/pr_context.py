"""Turn a GitHub PR into a ReviewRequest, and a ReviewResult into a PR comment."""

from __future__ import annotations

import re
from typing import Protocol

from schemas.models import ReviewCategory, ReviewRequest, ReviewResult

COMMENT_MAX_FINDINGS = 15
# Hidden marker so the bot can find and update its own comment instead of adding one per push.
COMMENT_MARKER = "<!-- agentic-review -->"
# GitHub rejects comment bodies over 65536 characters; stay well under it.
MAX_COMMENT_CHARS = 60_000

_MENTION = re.compile(r"@(?=[A-Za-z0-9])")


def _no_mentions(text: str) -> str:
    """Break @user / @org/team mentions with a zero-width space so posting notifies nobody."""
    return _MENTION.sub("@\u200b", text)


def _cell(text: str) -> str:
    """Make text safe inside a single markdown table cell."""
    return _no_mentions(" ".join(text.split())).replace("|", "\\|")


def _code(text: str) -> str:
    """Inline code span that is also safe inside a table cell."""
    return "`" + " ".join(text.split()).replace("`", "'").replace("|", "\\|") + "`"


class PRSource(Protocol):
    def get_pr_context(self, owner: str, repo: str, number: int) -> dict: ...


def build_pr_review_request(
    client: PRSource,
    owner: str,
    repo: str,
    number: int,
    focus: list[ReviewCategory] | None = None,
    model: str | None = None,
) -> ReviewRequest:
    pr = client.get_pr_context(owner, repo, number)
    return ReviewRequest(
        repo_url=f"https://github.com/{owner}/{repo}",
        pr_number=number,
        commit_sha=pr.get("head_sha"),
        diff=pr.get("diff") or "",
        files=pr.get("files"),
        focus=focus or None,
        model=model,
        title=pr.get("title"),
        body=pr.get("body"),
        additions=pr.get("additions") or 0,
        deletions=pr.get("deletions") or 0,
    )


def format_review_comment(result: ReviewResult) -> str:
    """Markdown comment summarising a review for a GitHub PR.

    Text that came from the PR or the model is untrusted: mentions are neutralised so the
    comment never notifies anyone, and table cells are escaped so they cannot break the layout.
    """
    footer = f"\n\n<sub>review id `{result.request_id}`</sub>"
    lines = [
        COMMENT_MARKER,
        "## Agentic review",
        "",
        f"**Recommendation:** `{result.recommendation}` · **Score:** {result.score}/10",
        "",
        _no_mentions(result.summary),
    ]
    if result.findings:
        lines += ["", "| Severity | Category | Finding | Location |", "|---|---|---|---|"]
        for f in result.findings[:COMMENT_MAX_FINDINGS]:
            if f.file_path and f.line_start:
                where = _code(f"{f.file_path}:{f.line_start}")
            else:
                where = _code(f.file_path) if f.file_path else "—"
            lines.append(f"| {f.severity.value} | {f.category.value} | {_cell(f.title)} | {where} |")
        if len(result.findings) > COMMENT_MAX_FINDINGS:
            lines.append(f"\n_{len(result.findings) - COMMENT_MAX_FINDINGS} more findings omitted._")
    for action in result.actions:
        if action.body:
            lines += ["", f"> {_no_mentions(' '.join(action.body.split()))}"]
    body = "\n".join(lines)
    if len(body) + len(footer) > MAX_COMMENT_CHARS:
        note = "\n\n_…comment truncated; see the full review in the API._"
        body = body[: MAX_COMMENT_CHARS - len(footer) - len(note)] + note
    return body + footer
