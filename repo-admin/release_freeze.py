"""Freezes what a public repo has released: a tag ruleset stops version tags
being moved or deleted, and immutable releases stop release assets being
replaced.
"""

from __future__ import annotations

import rulesets
from lib import Repo, RepoResult, api_raw, raise_for_error, reconcile_writes

TAGS_NAME = "repo-admin: release tags"
# Major tags such as `v4` move on every release of a GitHub Action.
MOVABLE_TAGS = ("refs/tags/v[0-9]", "refs/tags/v[0-9][0-9]")


def tag_ruleset() -> dict:
    """Creating a tag stays open: that is how a release is cut."""
    return rulesets.ruleset(
        TAGS_NAME,
        [{"type": "update"}, {"type": "deletion"}],
        [],
        target="tag",
        include=("~ALL",),
        exclude=MOVABLE_TAGS,
    )


async def _immutable_releases_enabled(path: str) -> bool:
    response = await api_raw("GET", path)
    if response.status_code == 404:
        return False
    raise_for_error(response)
    return bool(response.json().get("enabled"))


def make_release_freeze_worker(owner: str, dry_run: bool):
    async def worker(repo: Repo) -> RepoResult:
        writes = await rulesets.stale(owner, repo, [tag_ruleset()])
        immutable = f"/repos/{owner}/{repo.name}/immutable-releases"
        if not await _immutable_releases_enabled(immutable):
            writes.append(("PUT", immutable, None))
        return await reconcile_writes(
            repo,
            writes,
            dry_run=dry_run,
            planned="would freeze releases",
            applied="froze releases",
            unchanged="releases frozen",
        )

    return worker
