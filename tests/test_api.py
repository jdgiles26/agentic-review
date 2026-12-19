"""HTTP API contract tests (offline)."""

from __future__ import annotations

import hashlib
import hmac
import json
import time

import pytest
from fastapi.testclient import TestClient

from api import jobs
from api.main import app

PR_EVENT = {
    "action": "opened",
    "number": 7,
    "pull_request": {"number": 7, "title": "Add login"},
    "repository": {"full_name": "acme/widgets"},
}


class FakeGitHub:
    """Stands in for tools.github.client.GitHubClient."""

    comments: list[tuple[str, str, int, str]] = []

    def __init__(self, token: str | None = None):
        self.available = True

    def get_pr_context(self, owner, repo, number):
        return {
            "title": "Add login",
            "body": "Implements login with a test plan and risk notes for reviewers.",
            "additions": 3,
            "deletions": 1,
            "files": ["src/auth.py"],
            "diff": "--- a/src/auth.py\n+++ b/src/auth.py\n@@ -1 +1,2 @@\n x = 1\n+print(password)\n",
        }

    def post_comment(self, owner, repo, number, body):
        FakeGitHub.comments.append((owner, repo, number, body))
        return "https://github.com/acme/widgets/pull/7#issuecomment-1"

    def upsert_comment(self, owner, repo, number, body, marker):
        assert body.startswith(marker)
        return self.post_comment(owner, repo, number, body)


@pytest.fixture
def client():
    FakeGitHub.comments = []
    with TestClient(app) as c:
        yield c


@pytest.fixture
def fake_github(monkeypatch):
    import api.main

    monkeypatch.setattr(jobs, "GitHubClient", FakeGitHub)
    monkeypatch.setattr(api.main, "GitHubClient", FakeGitHub)
    return FakeGitHub


def _sign(secret: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def _wait_for_job(client: TestClient, job_id: str, timeout: float = 10.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        job = client.get(f"/v1/jobs/{job_id}").json()
        if job["status"] in {"completed", "failed"}:
            return job
        time.sleep(0.05)
    raise AssertionError(f"job {job_id} did not finish")


def test_health_reports_integrations(client):
    body = client.get("/health").json()
    assert body["status"] == "ok"
    assert "style_linter" in body["agents_ready"]
    assert body["llm_configured"] is False
    assert body["github_configured"] is False


def test_review_diff_and_lookup(client):
    res = client.post("/v1/review", json={"diff": "+    print(password)\n"})
    assert res.status_code == 200
    result = res.json()
    assert any(f["title"] == "Secret logged" for f in result["findings"])

    saved = client.get(f"/v1/reviews/{result['request_id']}")
    assert saved.status_code == 200
    assert saved.json()["request_id"] == result["request_id"]

    listed = client.get("/v1/reviews").json()
    assert listed[0]["request_id"] == result["request_id"]


def test_review_rejects_invalid_focus(client):
    res = client.post("/v1/review", json={"diff": "+x", "focus": ["nonsense"]})
    assert res.status_code == 422


def test_unknown_review_is_404(client):
    assert client.get("/v1/reviews/nope").status_code == 404
    assert client.get("/v1/jobs/nope").status_code == 404


def test_github_review_requires_token(client):
    res = client.post("/v1/review/github/acme/widgets/7")
    assert res.status_code == 503


def test_github_review_with_focus_query(client, fake_github):
    res = client.post("/v1/review/github/acme/widgets/7?focus=security")
    assert res.status_code == 200
    body = res.json()
    assert "security_specialist" in body["agents_involved"]
    assert "style_linter" not in body["agents_involved"]
    assert body["findings"][0]["file_path"] == "src/auth.py"


def test_github_review_rejects_bad_focus(client, fake_github):
    assert client.post("/v1/review/github/acme/widgets/7?focus=bogus").status_code == 422


def test_webhook_refused_without_secret_by_default(client):
    res = client.post("/v1/webhooks/github", json=PR_EVENT, headers={"X-GitHub-Event": "pull_request"})
    assert res.status_code == 503


def test_webhook_rejects_bad_signature(client, monkeypatch):
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", "s3cret")
    body = json.dumps(PR_EVENT).encode()
    res = client.post(
        "/v1/webhooks/github",
        content=body,
        headers={
            "X-GitHub-Event": "pull_request",
            "X-Hub-Signature-256": _sign("wrong", body),
            "Content-Type": "application/json",
        },
    )
    assert res.status_code == 401


def test_webhook_ping(client, monkeypatch):
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", "s3cret")
    body = json.dumps({"zen": "Keep it simple."}).encode()
    res = client.post(
        "/v1/webhooks/github",
        content=body,
        headers={"X-GitHub-Event": "ping", "X-Hub-Signature-256": _sign("s3cret", body)},
    )
    assert res.status_code == 200
    assert res.json()["status"] == "pong"


def test_webhook_ignores_other_actions(client, monkeypatch):
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", "s3cret")
    body = json.dumps({**PR_EVENT, "action": "closed"}).encode()
    res = client.post(
        "/v1/webhooks/github",
        content=body,
        headers={"X-GitHub-Event": "pull_request", "X-Hub-Signature-256": _sign("s3cret", body)},
    )
    assert res.json()["status"] == "ignored"


def test_signed_webhook_queues_review_without_posting_by_default(client, monkeypatch, fake_github):
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", "s3cret")
    body = json.dumps(PR_EVENT).encode()
    res = client.post(
        "/v1/webhooks/github",
        content=body,
        headers={"X-GitHub-Event": "pull_request", "X-Hub-Signature-256": _sign("s3cret", body)},
    )
    assert res.status_code == 200
    queued = res.json()
    assert queued["status"] == "queued"
    assert queued["repo"] == "acme/widgets"

    job = _wait_for_job(client, queued["job_id"])
    assert job["status"] == "completed", job["error"]
    assert job["result"]["recommendation"] in {"approve", "comment", "request_changes"}
    assert job["comment_url"] is None
    assert fake_github.comments == []  # HITL gate: posting is opt-in

    assert any(j["id"] == queued["job_id"] for j in client.get("/v1/jobs").json())


def test_comment_posted_when_enabled(client, monkeypatch, fake_github):
    monkeypatch.setenv("ALLOW_UNSIGNED_WEBHOOKS", "true")
    monkeypatch.setenv("REVIEW_POST_COMMENTS", "true")
    res = client.post("/v1/webhooks/github", json=PR_EVENT, headers={"X-GitHub-Event": "pull_request"})
    job = _wait_for_job(client, res.json()["job_id"])
    assert job["status"] == "completed", job["error"]
    assert job["comment_url"].endswith("issuecomment-1")
    ((_, _, number, comment),) = fake_github.comments
    assert number == 7
    assert "Secret logged" in comment


def test_failed_job_reports_error(client, monkeypatch):
    monkeypatch.setenv("ALLOW_UNSIGNED_WEBHOOKS", "1")
    res = client.post("/v1/webhooks/github", json=PR_EVENT, headers={"X-GitHub-Event": "pull_request"})
    job = _wait_for_job(client, res.json()["job_id"])
    assert job["status"] == "failed"
    assert "GITHUB_TOKEN" in job["error"]


def test_job_registry_is_bounded():
    jobs.reset()
    try:
        for i in range(jobs.MAX_JOBS + 5):
            job = jobs.Job(id=f"j{i}", kind="github_pr_review", payload={}, status="completed")
            jobs._register(job)
        assert len(jobs.list_jobs(limit=10_000)) == jobs.MAX_JOBS
        assert jobs.get_job("j0") is None
    finally:
        jobs.reset()


def test_webhook_rejects_non_object_payload(client, monkeypatch):
    monkeypatch.setenv("ALLOW_UNSIGNED_WEBHOOKS", "true")
    for body in (b"[1, 2]", b"not json"):
        res = client.post("/v1/webhooks/github", content=body, headers={"X-GitHub-Event": "pull_request"})
        assert res.status_code == 400


def test_queue_rejects_when_full(monkeypatch):
    import asyncio

    async def scenario():
        jobs.reset()
        monkeypatch.setattr(jobs, "MAX_JOBS", 2)
        jobs._queue = asyncio.Queue(maxsize=jobs.MAX_JOBS)
        try:
            jobs.enqueue("github_pr_review", {})
            jobs.enqueue("github_pr_review", {})
            with pytest.raises(RuntimeError, match="full"):
                jobs.enqueue("github_pr_review", {})
            assert len(jobs.list_jobs(limit=100)) == 2
        finally:
            jobs._queue = None
            jobs.reset()

    asyncio.run(scenario())


def test_enqueue_once_coalesces_queued_job_for_same_pr():
    import asyncio

    async def scenario():
        jobs.reset()
        jobs._queue = asyncio.Queue(maxsize=10)
        try:
            first, created1 = jobs.enqueue_once("github_pr_review", {"n": 1}, dedupe_key="acme/widgets#7")
            second, created2 = jobs.enqueue_once("github_pr_review", {"n": 2}, dedupe_key="acme/widgets#7")
            other, created3 = jobs.enqueue_once("github_pr_review", {"n": 3}, dedupe_key="acme/widgets#8")
            assert (created1, created2, created3) == (True, False, True)
            assert second.id == first.id
            assert other.id != first.id
            assert jobs._queue.qsize() == 2
            # Once the first job is running, a new push needs a fresh review.
            first.status = "running"
            third, created4 = jobs.enqueue_once("github_pr_review", {"n": 4}, dedupe_key="acme/widgets#7")
            assert created4 and third.id != first.id
        finally:
            jobs._queue = None
            jobs.reset()

    asyncio.run(scenario())


def test_enqueue_once_dedupes_delivery_ids():
    import asyncio

    async def scenario():
        jobs.reset()
        jobs._queue = asyncio.Queue(maxsize=10)
        try:
            first, _ = jobs.enqueue_once("github_pr_review", {}, delivery_id="d-1")
            first.status = "completed"
            again, created = jobs.enqueue_once("github_pr_review", {}, delivery_id="d-1")
            assert not created and again.id == first.id
            assert jobs._queue.qsize() == 1
        finally:
            jobs._queue = None
            jobs.reset()

    asyncio.run(scenario())


def test_webhook_redelivery_returns_same_job(client, monkeypatch, fake_github):
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", "s3cret")
    body = json.dumps(PR_EVENT).encode()
    headers = {
        "X-GitHub-Event": "pull_request",
        "X-Hub-Signature-256": _sign("s3cret", body),
        "X-GitHub-Delivery": "72d3162e-cc78-11e3-81ab-4c9367dc0958",
    }
    first = client.post("/v1/webhooks/github", content=body, headers=headers).json()
    second = client.post("/v1/webhooks/github", content=body, headers=headers).json()
    assert first["job_id"] == second["job_id"]
    assert first["deduplicated"] is False
    assert second["deduplicated"] is True
    assert len([j for j in client.get("/v1/jobs").json() if j["id"] == first["job_id"]]) == 1


def test_github_review_missing_pr_is_404(client, monkeypatch):
    import api.main
    from tools.github.client import GitHubError

    class MissingPR(FakeGitHub):
        def get_pr_context(self, owner, repo, number):
            raise GitHubError(404, f"Pull request {owner}/{repo}#{number} not found")

    monkeypatch.setattr(api.main, "GitHubClient", MissingPR)
    res = client.post("/v1/review/github/acme/widgets/999")
    assert res.status_code == 404
    assert "acme/widgets#999" in res.json()["detail"]


def test_health_agents_match_the_graph(client):
    from graphs.review_graph import RUNNERS
    from schemas.models import AgentRole

    expected = [AgentRole.SUPERVISOR.value, *(r.value for r in RUNNERS), AgentRole.PR_SPECIALIST.value]
    assert client.get("/health").json()["agents_ready"] == expected
    # Pin the literal list too, so dropping a runner from the graph cannot pass silently.
    assert expected == [
        "supervisor",
        "code_reviewer",
        "security_specialist",
        "architecture_reviewer",
        "test_specialist",
        "style_linter",
        "pr_specialist",
    ]


def test_review_history_is_typed_in_openapi(client):
    spec = client.get("/openapi.json").json()
    schema = spec["paths"]["/v1/reviews"]["get"]["responses"]["200"]["content"]["application/json"]["schema"]
    assert schema["items"]["$ref"].endswith("/ReviewSummary")
    props = spec["components"]["schemas"]["ReviewSummary"]["properties"]
    assert {"request_id", "created_at", "recommendation", "score", "summary", "findings"} <= set(props)


def test_redelivery_of_a_failed_job_retries():
    """GitHub redelivery is the retry path: a failed job must not swallow it."""
    import asyncio

    async def scenario():
        jobs.reset()
        jobs._queue = asyncio.Queue(maxsize=10)
        try:
            first, _ = jobs.enqueue_once("github_pr_review", {}, dedupe_key="a/b#1", delivery_id="d-9")
            first.status = "failed"
            retry, created = jobs.enqueue_once("github_pr_review", {}, dedupe_key="a/b#1", delivery_id="d-9")
            assert created and retry.id != first.id
            again, created2 = jobs.enqueue_once("github_pr_review", {}, delivery_id="d-9")
            assert not created2 and again.id == retry.id  # the delivery now points at the retry
        finally:
            jobs._queue = None
            jobs.reset()

    asyncio.run(scenario())
