"""Sequential processing of webhook deliveries for a personal installation."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from functools import partial
from typing import Any

from fastapi import BackgroundTasks

from mira.index.indexer import index_repo
from mira.index.status import tracker
from mira.index.store import IndexStore
from mira.platforms.fetch import make_fetcher
from mira.platforms.github.auth import GitHubAppAuth
from mira.platforms.github.personal import OutsidePolicy
from mira.platforms.github.webhook import (
    handle_comment,
    handle_pr_merged,
    handle_pull_request,
    handle_thread_reject,
)
from mira.platforms.handlers import classify_command
from mira.platforms.index_handlers import _get_app_db
from mira.providers import create_provider

logger = logging.getLogger(__name__)

# These can call the model. Everything else, such as pausing reviews, stays immediate.
_MODEL_HANDLERS = {handle_comment, handle_pr_merged, handle_pull_request, handle_thread_reject}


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
    # A stored "indexing" status can outlive its job, so only trust a running one.
    if any(job.repo == repo["full_name"] for job in tracker.get_active()):
        return
    job = tracker.start(repo["full_name"])
    store = None
    try:
        store = IndexStore.open(owner, name, platform="github", allow_fallback=False)
        run = store.claim_index_run()
        with store.index_write(run):
            db.set_repo_status(owner, name, "indexing")
        try:
            count = await index_repo(
                owner,
                name,
                fetcher=fetcher,
                branch=sha,
                store=store,
                run=run,
                cancel_check=lambda: job.cancel_requested,
            )
        except BaseException:
            with store.index_write(run):
                db.set_repo_status(owner, name, "failed", error="Index refresh interrupted")
            raise
        with store.index_write(run):
            db.set_repo_status(owner, name, "ready", len(store.all_paths()), bump_last_indexed=True)
            db.set_setting(key, sha)
            tracker.complete(job.repo, count, expected=job)
    finally:
        if job.status == "indexing":
            tracker.discard(job)
        if store is not None:
            store.close()


@dataclass
class _Delivery:
    payload: dict[str, Any]
    tasks: BackgroundTasks
    received_at: float = field(default_factory=time.monotonic)


class PersonalQueue:
    """Runs one delivery at a time.

    Mira drops a push that arrives while the same PR is under review. Running in
    order also keeps one delivery's index refresh from racing another's.
    """

    def __init__(self, auth: GitHubAppAuth, bot: str) -> None:
        self._auth = auth
        self._bot = bot
        self._deliveries: asyncio.Queue[_Delivery] = asyncio.Queue()
        self._reviewed_at: dict[tuple[str, int], float] = {}

    def accept(
        self, payload: dict[str, Any], tasks: BackgroundTasks, immediate: BackgroundTasks
    ) -> None:
        if any(task.func in _MODEL_HANDLERS for task in tasks.tasks):
            self._deliveries.put_nowait(_Delivery(payload, tasks))
        else:
            immediate.tasks.extend(tasks.tasks)

    async def run_forever(self) -> None:
        """Run under the server's lifespan, so shutdown cancels an active review
        and Mira can still close its GitHub check."""
        while True:
            delivery = await self._deliveries.get()
            try:
                await self._process(delivery)
            except Exception:
                logger.exception("Could not process a GitHub delivery")
            finally:
                self._deliveries.task_done()

    async def join(self) -> None:
        await self._deliveries.join()

    async def _process(self, delivery: _Delivery) -> None:
        payload = delivery.payload
        tasks = delivery.tasks
        is_automatic_review = any(task.func is handle_pull_request for task in tasks.tasks)
        is_requested_review = any(
            task.func is handle_comment for task in tasks.tasks
        ) and classify_command(payload["comment"]["body"], [self._bot]) in {"review", "review_rest"}

        if is_automatic_review and not await self._needs_review(delivery):
            tasks.tasks = [task for task in tasks.tasks if task.func is not handle_pull_request]
            is_automatic_review = False

        is_review = is_automatic_review or is_requested_review
        if is_review:
            await self._prepare_index(payload)
        await tasks()
        if is_review:
            number = (payload.get("pull_request") or payload["issue"])["number"]
            self._reviewed_at[payload["repository"]["full_name"], number] = time.monotonic()

    async def _needs_review(self, delivery: _Delivery) -> bool:
        """Whether this delivery still has something to review once its turn comes.

        A review covers the live head, so it also settles the pushes queued behind it.
        Later deliveries for the same head, such as reopening the PR, run again.
        """
        payload = delivery.payload
        full_name = payload["repository"]["full_name"]
        owner, name = full_name.split("/")
        number = payload["pull_request"]["number"]
        provider = create_provider(
            "github", partial(self._auth.get_installation_token, payload["installation"]["id"])
        )
        try:
            pr = await provider.get_pr_info(f"https://github.com/{full_name}/pull/{number}")
        except OutsidePolicy:
            logger.info("PR %s#%d no longer qualifies for review", full_name, number)
            return False
        except Exception:
            # The review reports its own failure if GitHub is still unreachable.
            logger.exception("Could not check the head of %s#%d", full_name, number)
            return True

        was_queued_during_review = delivery.received_at < self._reviewed_at.get(
            (full_name, number), 0
        )
        is_same_head = pr.head_sha == _get_app_db().get_last_reviewed_sha(owner, name, number)
        if was_queued_during_review and is_same_head:
            logger.info("The last review of %s#%d already covered this push", full_name, number)
            return False
        return True

    async def _prepare_index(self, payload: dict[str, Any]) -> None:
        # Index on demand, so installing the App never spends quota on idle repositories.
        repo = payload["repository"]
        owner, name = repo["full_name"].split("/")
        installation = payload["installation"]["id"]
        try:
            db = _get_app_db()
            db.register_repo(owner, name, installation)
            db.set_repo_visibility(owner, name, bool(repo.get("private", True)))
            await _refresh_index(repo, await self._auth.get_installation_token(installation))
        except Exception:
            logger.exception("Index refresh failed, continuing with available context")
