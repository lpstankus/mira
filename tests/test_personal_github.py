"""Personal GitHub installations must gate the work before invoking Mira."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from click.testing import CliRunner
from fastapi import BackgroundTasks

from mira.cli import main
from mira.exceptions import ConfigError
from mira.platforms.github import poll, webhook
from mira.platforms.github.personal import OutsidePolicy, allow_event, author_id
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


def test_polling_without_id_or_with_webhook_secret_is_rejected(monkeypatch):
    monkeypatch.delenv("MIRA_GITHUB_AUTHOR_ID")
    args = ["serve", "--app-id", "1", "--private-key", "test", "--github-poll-seconds", "60"]
    assert "MIRA_GITHUB_AUTHOR_ID" in CliRunner().invoke(main, args).output
    monkeypatch.setenv("MIRA_GITHUB_AUTHOR_ID", "21")
    assert "no webhook secret" in CliRunner().invoke(main, [*args, "--webhook-secret", "a"]).output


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


async def test_polling_baseline_dedup_updates_commands_and_merge(monkeypatch):
    state = {}
    db = MagicMock()
    db.get_setting.side_effect = state.get
    db.set_setting.side_effect = state.__setitem__
    monkeypatch.setattr(poll, "_get_app_db", lambda: db)
    dispatch = AsyncMock()
    monkeypatch.setattr(poll, "_dispatch", dispatch)
    pulls = [pull(), pull(2, OTHER), pull(3, draft=True)]
    comments = []

    def respond(request):
        path = request.url.path
        if path.endswith("/pulls"):
            return httpx.Response(200, json=pulls)
        if path.endswith("/issues/comments"):
            return httpx.Response(200, json=comments)
        if path.endswith("/pulls/comments"):
            return httpx.Response(200, json=[])
        if path.endswith("/pulls/1"):
            return httpx.Response(200, json=pull(merged=True, state="closed"))
        raise AssertionError(path)

    async with httpx.AsyncClient(
        base_url="https://api.github.com", transport=httpx.MockTransport(respond)
    ) as client:

        async def scan():
            auth = AsyncMock()
            auth.get_bot_identity.return_value = "mira"
            await poll.scan_repo(client, auth, "mira", 99, REPO)

        await scan()
        await scan()
        dispatch.assert_not_awaited()
        pulls[0] = pull(sha="next")
        pulls[2] = pull(3)
        pulls.append(pull(4, head={"repo": {"id": 8}, "sha": "fork"}))
        for i, (user, number) in enumerate([(USER, 1), (USER, 2), (OTHER, 1)]):
            comments.append(
                {
                    "id": i,
                    "user": user,
                    "issue_url": f"/issues/{number}",
                    "created_at": "2099-01-01T01:00:00Z",
                    "body": "@mira review",
                }
            )
        await scan()
        await scan()
        pulls.pop(0)
        await scan()
        await scan()
    assert [
        (call.args[2], call.args[3]["action"], call.args[3]["pull_request"]["number"])
        for call in dispatch.await_args_list
    ] == [
        ("pull_request", "synchronize", 1),
        ("pull_request", "opened", 3),
        ("issue_comment", "created", 1),
        ("pull_request", "closed", 1),
    ]


async def test_authorized_pr_uses_normal_review_and_index(monkeypatch):
    auth = AsyncMock()
    auth.get_bot_identity.return_value = "mira"
    review = AsyncMock()
    index = AsyncMock()
    monkeypatch.setattr(poll, "_refresh_index", index)
    monkeypatch.setattr(webhook, "run_pr_review", review)
    monkeypatch.setattr(webhook, "_record_pr_contribution", MagicMock())
    monkeypatch.setattr(webhook, "_record_pr_lifecycle", MagicMock())
    await poll._dispatch(auth, "mira", "pull_request", event(pull(), action="opened"))
    index.assert_awaited_once()
    review.assert_awaited_once()
    assert review.await_args.args[4] == "https://github.com/org/lib/pull/1"


async def test_index_reuses_pinned_revision_and_recovers_from_failure(monkeypatch, tmp_path):
    from mira.dashboard.db import AppDatabase

    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    db = AppDatabase(admin_password="test-only")
    db.register_repo("org", "lib", 99)
    monkeypatch.setattr(poll, "_get_app_db", lambda: db)
    fetcher = AsyncMock()
    fetcher.branch_head.side_effect = ["old", "old", "new", "new"]
    monkeypatch.setattr(poll, "make_fetcher", lambda *args: fetcher)
    index = AsyncMock(side_effect=[1, RuntimeError("interrupted"), 1])
    monkeypatch.setattr(poll, "index_repo", index)
    await poll._refresh_index(REPO, "token")
    await poll._refresh_index(REPO, "token")
    index.assert_awaited_once()
    assert index.await_args.kwargs["branch"] == "old"
    assert db.get_repo("org", "lib").status == "ready"
    with pytest.raises(RuntimeError):
        await poll._refresh_index(REPO, "token")
    assert db.get_repo("org", "lib").status == "failed"
    await poll._refresh_index(REPO, "token")
    assert index.await_count == 3
    assert index.await_args.kwargs["branch"] == "new"
    db.close()


async def test_poll_server_starts_once_and_shuts_down_cleanly(monkeypatch):
    import asyncio

    from httpx import ASGITransport

    from mira.platforms.server import create_app
    from mira.security import poller as vulnerabilities

    started = asyncio.Event()
    stopped = asyncio.Event()
    errors = []

    async def worker(auth, bot, interval):
        assert interval == 120
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    monkeypatch.setattr(poll, "run_forever", worker)
    monkeypatch.setattr(webhook, "_reconcile_repo_statuses", lambda: None)
    monkeypatch.setattr(vulnerabilities, "run_forever", asyncio.Event().wait)
    server = create_app(app_auth=AsyncMock(), github_poll_seconds=120)
    loop = asyncio.get_running_loop()
    previous = loop.get_exception_handler()
    loop.set_exception_handler(lambda loop, context: errors.append(context))
    try:
        async with server.router.lifespan_context(server):
            await asyncio.wait_for(started.wait(), 2)
            async with httpx.AsyncClient(
                transport=ASGITransport(app=server), base_url="http://test"
            ) as client:
                for path in ("/webhook", "/github/webhook"):
                    assert (await client.post(path, json={})).status_code == 404
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert stopped.is_set()
        assert not errors
    finally:
        loop.set_exception_handler(previous)
