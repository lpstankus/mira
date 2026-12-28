"""Optional deployment boundary for a personal GitHub App installation."""

from __future__ import annotations

import os
from typing import Any

from mira.exceptions import ConfigError, ProviderError


class OutsidePolicy(ProviderError):
    """The current PR no longer qualifies for the personal deployment."""


def author_id() -> int | None:
    """Only the operator can change the identity. A blank setting must fail closed."""
    raw = os.getenv("MIRA_GITHUB_AUTHOR_ID")
    if raw is None:
        return None
    if not raw.isascii() or not raw.isdecimal() or int(raw) <= 0:
        raise ConfigError("MIRA_GITHUB_AUTHOR_ID must be a positive GitHub user ID")
    return int(raw)


def owned_by(user: Any, expected: int) -> bool:
    return isinstance(user, dict) and type(user.get("id")) is int and user["id"] == expected


def eligible_pr(pr: dict[str, Any], repo_id: int | None, expected: int) -> bool:
    """Exclude forks, deleted heads, drafts, and incomplete identities."""
    return (
        type(repo_id) is int
        and repo_id > 0
        and owned_by(pr.get("user"), expected)
        and pr.get("draft") is False
        and all(
            ((pr.get(side) or {}).get("repo") or {}).get("id") == repo_id
            for side in ("base", "head")
        )
    )


def allow_event(event: str, payload: dict[str, Any]) -> bool:
    expected = author_id()
    if expected is None or event not in {
        "pull_request",
        "pull_request_review",
        "pull_request_review_comment",
        "issue_comment",
    }:
        return True

    # Commands and learning signals must also come from the configured account.
    if event != "pull_request":
        key = "review" if event == "pull_request_review" else "comment"
        if not owned_by((payload.get(key) or {}).get("user"), expected):
            return False
        if not owned_by(payload.get("sender"), expected):
            return False

    if event == "issue_comment":
        # GitHub sends issue.user (the PR author) but no head repository here.
        # The dispatcher additionally checks the live PR before scheduling work.
        issue = payload.get("issue") or {}
        return "pull_request" in issue and owned_by(issue.get("user"), expected)

    pr = payload.get("pull_request") or {}
    if not eligible_pr(pr, (payload.get("repository") or {}).get("id"), expected):
        return False
    if event == "pull_request" and payload.get("action") == "closed":
        return pr.get("state") == "closed"
    return pr.get("state") == "open"
