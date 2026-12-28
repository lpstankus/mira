"""Personal GitHub installations must gate the work before invoking Mira."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from contextlib import suppress
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import BackgroundTasks

from mira.exceptions import ConfigError
from mira.platforms.github import personal_queue, webhook
from mira.platforms.github.personal import OutsidePolicy, allow_event, author_id
from mira.platforms.server import create_app
from mira.providers.github import GitHubProvider

USER = {"id": 21, "login": "owner"}
OTHER = {"id": 32, "login": "writer"}
REPO = {
    "id": 7,
    "full_name": "org/lib",
    "owner": {"login": "org"},
    "name": "lib",
    "default_branch": "main",
}


def pull(number=1, user=USER, sha="new", **changes):
    return {
        "number": number,
        "user": user,
        "state": "open",
        "draft": False,
        "head": {"repo": REPO, "ref": "work", "sha": sha},
        "base": {"repo": REPO, "ref": "main"},
        **changes,
    }


def event(pr, sender=USER, action="created"):
    return {
        "action": action,
        "installation": {"id": 99},
        "repository": REPO,
        "sender": sender,
        "pull_request": pr,
        "issue": dict(pr, pull_request={}),
        "comment": {"user": sender, "body": "@mira review"},
        "review": {"user": sender},
    }


@pytest.fixture(autouse=True)
def personal(monkeypatch):
    monkeypatch.setenv("MIRA_GITHUB_AUTHOR_ID", "21")


@pytest.mark.parametrize("invalid", ["0", "-1", "", "owner", "21.0"])
def test_invalid_id_cannot_turn_off_policy(invalid, monkeypatch):
    monkeypatch.setenv("MIRA_GITHUB_AUTHOR_ID", invalid)
    with pytest.raises(ConfigError):
        author_id()


@pytest.mark.parametrize(
    "action", ["opened", "reopened", "synchronize", "ready_for_review", "closed"]
)
@pytest.mark.parametrize("user", [OTHER, None, {"login": "owner"}, {"id": "21"}])
async def test_no_work_even_when_trusted_user_triggers_other_pr(action, user):
    tasks = BackgroundTasks()
    payload = event(pull(user=user, merged=action == "closed"), action=action)
    assert (
        await webhook.dispatch_github_event("pull_request", payload, AsyncMock(), "mira", tasks)
        == "ignored"
    )
    assert not tasks.tasks


@pytest.mark.parametrize(
    "kind", ["issue_comment", "pull_request_review_comment", "pull_request_review"]
)
def test_only_author_can_trigger_own_threads(kind):
    assert allow_event(kind, event(pull()))
    assert not allow_event(kind, event(pull(user=OTHER)))
    assert not allow_event(kind, event(pull(), OTHER))
    assert not allow_event(kind, dict(event(pull()), sender=OTHER))


@pytest.mark.parametrize(
    "pr",
    [
        pull(draft=True),
        pull(head={"repo": None}),
        pull(head={"repo": {"id": 8}}),
        pull(state="closed"),
    ],
)
def test_ineligible_head(pr):
    assert not allow_event("pull_request", event(pr, action="opened"))


async def test_issue_command_checks_live_head_before_any_task(monkeypatch):
    client = MagicMock()
    repo = client.get_repo.return_value
    repo.id = 7
    pr = repo.get_pull.return_value
    pr.state = "open"
    pr.raw_data = pull(head={"repo": {"id": 42}})
    provider = GitHubProvider("test")
    monkeypatch.setattr(provider, "_make_client", lambda token: client)
    with pytest.raises(OutsidePolicy):
        await provider.get_pr_info("https://github.com/org/lib/pull/1")
    monkeypatch.setattr(webhook, "create_provider", lambda *args: provider)
    auth = AsyncMock()
    auth.get_bot_identity.return_value = "mira"
    tasks = BackgroundTasks()
    result = await webhook.dispatch_github_event(
        "issue_comment", event(pull()), auth, "mira", tasks
    )
    assert result == "ignored"
    assert not tasks.tasks


@pytest.fixture
async def server(monkeypatch, tmp_path):
    """The webhook app with GitHub, indexing and the review engine stubbed out."""
    from mira.dashboard.db import AppDatabase

    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    db = AppDatabase(admin_password="test-only")
    live = {"head": "a"}
    provider = AsyncMock()
    provider.get_repo_permission.return_value = "write"

    async def get_pr_info(url):
        if live["head"] is None:
            raise OutsidePolicy("closed")
        return SimpleNamespace(head_sha=live["head"])

    async def review(provider, owner, repo, number, *args, **kwargs):
        reviewed.append(live["head"])
        await release.wait()
        db.set_last_reviewed_sha(owner, repo, number, reviewed[-1])

    reviewed = []
    release = asyncio.Event()
    release.set()
    provider.get_pr_info.side_effect = get_pr_info
    index = AsyncMock()
    command = AsyncMock()
    auth = AsyncMock()
    auth.get_bot_identity.return_value = "mira"
    for module in (webhook, personal_queue):
        monkeypatch.setattr(module, "create_provider", lambda *args: provider)
        monkeypatch.setattr(module, "_get_app_db", lambda: db)
    monkeypatch.setattr(personal_queue, "_refresh_index", index)
    monkeypatch.setattr(webhook, "run_pr_review", review)
    monkeypatch.setattr(webhook, "run_pr_command", command)
    app = create_app(app_auth=auth, webhook_secret="secret", bot_name="mira")
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")

    async def deliver(kind, payload, secret="secret"):
        body = json.dumps(payload).encode()
        signature = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        return await client.post(
            "/github/webhook",
            content=body,
            headers={"X-GitHub-Event": kind, "X-Hub-Signature-256": f"sha256={signature}"},
        )

    monkeypatch.setattr("mira.platforms.server.backfill_missing_indexes", AsyncMock())
    monkeypatch.setattr("mira.security.poller.run_forever", asyncio.Event().wait)
    lifespan = app.router.lifespan_context(app)
    await lifespan.__aenter__()
    yield SimpleNamespace(
        client=client,
        provider=provider,
        stop=lambda: lifespan.__aexit__(None, None, None),
        settle=app.state.personal_queue.join,
        deliver=deliver,
        live=live,
        reviewed=reviewed,
        release=release,
        index=index,
        command=command,
        db=db,
    )
    with suppress(RuntimeError):
        await lifespan.__aexit__(None, None, None)
    db.close()


async def test_signed_delivery_registers_indexes_and_reviews(server):
    response = await server.deliver("pull_request", event(pull(), action="opened"))
    assert response.json() == {"status": "processing"}
    await server.settle()
    assert server.reviewed == ["a"]
    server.index.assert_awaited_once()
    assert server.db.get_repo("org", "lib").installation_id == 99


async def test_unsigned_and_oversized_deliveries_do_no_work(server, monkeypatch):
    payload = event(pull(), action="opened")
    assert (await server.deliver("pull_request", payload, "wrong")).status_code == 401
    monkeypatch.setattr("mira.platforms.server._MAX_GITHUB_PAYLOAD_BYTES", 10)
    assert (await server.deliver("pull_request", payload)).status_code == 413
    assert not server.reviewed
    server.index.assert_not_awaited()


async def test_other_authors_do_no_work(server):
    response = await server.deliver("pull_request", event(pull(user=OTHER), action="opened"))
    assert response.json() == {"status": "ignored"}
    assert not server.reviewed


async def test_pushes_during_a_review_get_one_review_of_the_latest_head(server):
    server.release.clear()
    await server.deliver("pull_request", event(pull(), action="opened"))
    while not server.reviewed:
        await asyncio.sleep(0)

    server.live["head"] = "c"
    for sha in ("b", "c"):
        await server.deliver("pull_request", event(pull(sha=sha), action="synchronize"))
    assert server.reviewed == ["a"]

    server.release.set()
    await server.settle()
    assert server.reviewed == ["a", "c"]


async def test_reopening_reviews_the_same_head_again(server):
    for action in ("opened", "reopened"):
        await server.deliver("pull_request", event(pull(), action=action))
        await server.settle()
    assert server.reviewed == ["a", "a"]


async def test_pause_does_not_wait_for_a_running_review(server):
    server.release.clear()
    await server.deliver("pull_request", event(pull(), action="opened"))
    while not server.reviewed:
        await asyncio.sleep(0)
    payload = event(pull())
    payload["comment"]["body"] = "@mira pause"
    await server.deliver("issue_comment", payload)
    server.provider.add_label.assert_awaited_once()


async def test_shutdown_cancels_the_running_review(server, monkeypatch):
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def review(*args, **kwargs):
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    monkeypatch.setattr(webhook, "run_pr_review", review)
    await server.deliver("pull_request", event(pull(), action="opened"))
    await asyncio.wait_for(started.wait(), 2)
    await asyncio.wait_for(server.stop(), 2)
    assert cancelled.is_set()


async def test_malformed_and_stalled_requests_are_refused(server, monkeypatch):
    response = await server.client.post(
        "/github/webhook", content=b"{}", headers={"X-Hub-Signature-256": b"sha256=\xff"}
    )
    assert response.status_code == 401

    async def stalled():
        yield b"{"
        await asyncio.Event().wait()

    monkeypatch.setattr("mira.platforms.server._GITHUB_DELIVERY_SECONDS", 0.01)
    response = await server.client.post("/github/webhook", content=stalled())
    assert response.status_code == 408


async def test_pr_closed_while_queued_is_skipped_before_indexing(server):
    server.live["head"] = None
    await server.deliver("pull_request", event(pull(), action="synchronize"))
    await server.settle()
    assert not server.reviewed
    server.index.assert_not_awaited()


async def test_requested_review_runs_again_and_questions_do_not_index(server):
    server.db.set_last_reviewed_sha("org", "lib", 1, "a")
    payload = event(pull())
    await server.deliver("issue_comment", payload)
    await server.settle()
    server.command.assert_awaited_once()
    server.index.assert_awaited_once()

    payload["comment"]["body"] = "@mira why is this safe?"
    await server.deliver("issue_comment", payload)
    await server.settle()
    assert server.command.await_count == 2
    server.index.assert_awaited_once()


async def test_index_failure_still_reviews(server):
    server.index.side_effect = RuntimeError("quota")
    await server.deliver("pull_request", event(pull(), action="opened"))
    await server.settle()
    assert server.reviewed == ["a"]


async def test_index_reuses_pinned_revision_and_recovers_from_failure(monkeypatch, tmp_path):
    from mira.dashboard.db import AppDatabase

    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    db = AppDatabase(admin_password="test-only")
    db.register_repo("org", "lib", 99)
    monkeypatch.setattr(personal_queue, "_get_app_db", lambda: db)
    fetcher = AsyncMock()
    fetcher.branch_head.side_effect = ["old", "old", "new", "new"]
    monkeypatch.setattr(personal_queue, "make_fetcher", lambda *args: fetcher)
    index = AsyncMock(side_effect=[1, RuntimeError("interrupted"), 1])
    monkeypatch.setattr(personal_queue, "index_repo", index)
    await personal_queue._refresh_index(REPO, "token")
    await personal_queue._refresh_index(REPO, "token")
    index.assert_awaited_once()
    assert index.await_args.kwargs["branch"] == "old"
    assert db.get_repo("org", "lib").status == "ready"
    with pytest.raises(RuntimeError):
        await personal_queue._refresh_index(REPO, "token")
    assert db.get_repo("org", "lib").status == "failed"
    await personal_queue._refresh_index(REPO, "token")
    assert index.await_count == 3
    assert index.await_args.kwargs["branch"] == "new"
    db.close()


async def test_leftover_indexing_status_does_not_block_a_refresh(monkeypatch, tmp_path):
    from mira.dashboard.db import AppDatabase

    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    db = AppDatabase(admin_password="test-only")
    db.register_repo("org", "lib", 99)
    db.set_repo_status("org", "lib", "indexing")
    monkeypatch.setattr(personal_queue, "_get_app_db", lambda: db)
    monkeypatch.setattr(personal_queue, "make_fetcher", lambda *args: AsyncMock())
    index = AsyncMock(return_value=1)
    monkeypatch.setattr(personal_queue, "index_repo", index)

    job = personal_queue.tracker.start("org/lib")
    await personal_queue._refresh_index(REPO, "token")
    index.assert_not_awaited()

    personal_queue.tracker.discard(job)
    fetcher = AsyncMock()
    fetcher.branch_head.return_value = "sha"
    monkeypatch.setattr(personal_queue, "make_fetcher", lambda *args: fetcher)
    await personal_queue._refresh_index(REPO, "token")
    index.assert_awaited_once()
    assert not personal_queue.tracker.get_active()
    db.close()
