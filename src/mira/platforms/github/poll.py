"""Outbound-only delivery for a personal installation behind a firewall."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from fastapi import BackgroundTasks

from mira.index.indexer import index_repo
from mira.index.store import IndexStore
from mira.platforms.fetch import make_fetcher
from mira.platforms.github.auth import _GITHUB_API_URL, GitHubAppAuth
from mira.platforms.github.personal import author_id, eligible_pr, owned_by
from mira.platforms.github.webhook import (
    dispatch_github_event,
    handle_comment,
    handle_pull_request,
)
from mira.platforms.handlers import classify_command
from mira.platforms.index_handlers import _get_app_db
from mira.platforms.mentions import has_mention, mention_names

logger = logging.getLogger(__name__)


async def _pages(
    client: httpx.AsyncClient, path: str, **params: str
) -> AsyncIterator[dict[str, Any]]:
    page = 1
    while True:
        response = await client.get(path, params={**params, "per_page": 100, "page": page})
        response.raise_for_status()
        for item in response.json():
            yield item
        if "next" not in response.links:
            return
        page += 1


async def _refresh_index(repo: dict[str, Any], token: str) -> None:
    """Index a pinned default branch on demand, reusing unchanged file summaries."""
    db = _get_app_db()
    owner, name = repo["full_name"].split("/")
    fetcher = make_fetcher("github", token)
    sha = await fetcher.branch_head(owner, name, repo["default_branch"])
    key = f"github_index_head:{repo['id']}"
    record = db.get_repo(owner, name)
    if record and record.status == "ready" and db.get_setting(key) == sha:
        return
    if record and record.status == "indexing":
        return
    store = IndexStore.open(owner, name, platform="github", allow_fallback=False)
    try:
        run = store.claim_index_run()
        with store.index_write(run):
            db.set_repo_status(owner, name, "indexing")
        try:
            await index_repo(owner, name, fetcher=fetcher, branch=sha, store=store, run=run)
        except BaseException:
            with store.index_write(run):
                db.set_repo_status(owner, name, "failed", error="Index refresh interrupted")
            raise
        with store.index_write(run):
            db.set_repo_status(owner, name, "ready", len(store.all_paths()), bump_last_indexed=True)
            db.set_setting(key, sha)
    finally:
        store.close()


async def _dispatch(auth: GitHubAppAuth, bot: str, event: str, payload: dict[str, Any]) -> None:
    tasks = BackgroundTasks()
    await dispatch_github_event(event, payload, auth, bot, tasks)
    # Don't spend subscription quota indexing every installed repository at startup.
    if any(
        task.func is handle_pull_request
        or (
            task.func is handle_comment
            and classify_command(payload["comment"]["body"], [bot]) in {"review", "review_rest"}
        )
        for task in tasks.tasks
    ):
        try:
            token = await auth.get_installation_token(payload["installation"]["id"])
            await _refresh_index(payload["repository"], token)
        except Exception:
            logger.exception("Index refresh failed, continuing with available context")
    await tasks()


async def scan_repo(
    client: httpx.AsyncClient,
    auth: GitHubAppAuth,
    bot: str,
    installation: int,
    repo: dict[str, Any],
) -> None:
    expected = author_id()
    if expected is None:
        raise ValueError("Polling requires MIRA_GITHUB_AUTHOR_ID")
    db = _get_app_db()
    name = repo["full_name"]
    key = f"github_poll:{installation}:{repo['id']}:{expected}"
    previous = db.get_setting(key)
    state = json.loads(previous) if previous else {"heads": {}, "comments": {}}
    heads = state["heads"]
    comments = state["comments"]
    envelope = {"installation": {"id": installation}, "repository": repo}
    # Overlap the time boundary. IDs cover in-flight events and clock skew.
    cutoff = (datetime.now(UTC) - timedelta(seconds=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    pulls = {
        str(pr["number"]): pr
        async for pr in _pages(client, f"/repos/{name}/pulls", state="open")
        if eligible_pr(pr, repo["id"], expected) and pr["state"] == "open" and pr["head"].get("sha")
    }
    if not previous:
        # Establish a baseline without posting to all pre-existing PRs.
        heads.update({n: pr["head"]["sha"] for n, pr in pulls.items()})
        state["since"] = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        db.set_setting(key, json.dumps(state))
        logger.info("Recorded baseline for %s (%d eligible PRs)", name, len(heads))
        return

    for n, pr in pulls.items():
        sha = pr["head"]["sha"]
        if heads.get(n) == sha:
            continue
        action = "synchronize" if n in heads else "opened"
        await _dispatch(auth, bot, "pull_request", dict(envelope, action=action, pull_request=pr))
        heads[n] = sha
        db.set_setting(key, json.dumps(state))

    for n in set(heads) - pulls.keys():
        response = await client.get(f"/repos/{name}/pulls/{n}")
        if response.status_code != 404:
            response.raise_for_status()
            pr = response.json()
            if pr.get("merged") and eligible_pr(pr, repo["id"], expected):
                await _dispatch(
                    auth, bot, "pull_request", dict(envelope, action="closed", pull_request=pr)
                )
        del heads[n]
        db.set_setting(key, json.dumps(state))

    if pulls:
        names = mention_names(bot, await auth.get_bot_identity())
        for event, endpoint, link in (
            ("issue_comment", "issues", "issue_url"),
            ("pull_request_review_comment", "pulls", "pull_request_url"),
        ):
            async for comment in _pages(
                client, f"/repos/{name}/{endpoint}/comments", since=state["since"]
            ):
                marker = f"{event}:{comment['id']}"
                if (
                    marker in comments
                    or not owned_by(comment["user"], expected)
                    or comment["created_at"] <= state["since"]
                    or not has_mention(comment.get("body") or "", names)
                ):
                    continue
                target = pulls.get(comment[link].rsplit("/", 1)[-1])
                if not target:
                    continue
                payload = dict(
                    envelope,
                    action="created",
                    sender=comment["user"],
                    comment=comment,
                    pull_request=target,
                    issue=dict(target, pull_request={}),
                )
                await _dispatch(auth, bot, event, payload)
                comments[marker] = comment["created_at"]
                db.set_setting(key, json.dumps(state))
    state["since"] = max(cutoff, state["since"])
    state["comments"] = {k: v for k, v in comments.items() if v > state["since"]}
    db.set_setting(key, json.dumps(state))


async def poll_once(auth: GitHubAppAuth, bot: str) -> None:
    db = _get_app_db()
    for installation in await auth.list_installations():
        if installation.get("suspended_at"):
            continue
        installation_id = installation.get("id")
        if type(installation_id) is not int or installation_id <= 0:
            continue
        try:
            repos = await auth.list_installation_repos(installation_id)
        except Exception:
            logger.exception("Could not list repositories for installation %s", installation_id)
            continue
        for repo in repos:
            if repo.get("archived") or repo.get("disabled"):
                continue
            try:
                owner, name = str(repo["full_name"]).split("/")
                db.register_repo(owner, name, installation_id)
                db.set_repo_visibility(owner, name, bool(repo.get("private", True)))
                token = await auth.get_installation_token(installation_id)
                async with httpx.AsyncClient(
                    base_url=_GITHUB_API_URL,
                    timeout=30,
                    headers={"Authorization": f"Bearer {token}"},
                ) as client:
                    await scan_repo(client, auth, bot, installation_id, repo)
            except Exception:
                logger.exception("Could not poll %s", repo.get("full_name"))


async def run_forever(auth: GitHubAppAuth, bot: str, interval: int) -> None:
    while True:
        try:
            await poll_once(auth, bot)
        except Exception:
            logger.exception("GitHub polling failed")
        await asyncio.sleep(interval)
