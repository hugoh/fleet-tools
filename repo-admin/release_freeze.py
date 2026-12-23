"""Freezes what a public repo has released: a tag ruleset stops version tags
being moved or deleted, and immutable releases stop release assets being
replaced.
"""

from __future__ import annotations

import release_bypass
from lib import GhError, Repo, RepoResult, Status, api_raw, error_message, result_line

TAGS_NAME = "repo-admin: release tags"
# Major tags such as `v4` move on every release of a GitHub Action.
MOVABLE_TAGS = ("refs/tags/v[0-9]", "refs/tags/v[0-9][0-9]")


def tag_ruleset() -> dict:
    """Creating a tag stays open: that is how a release is cut."""
    return release_bypass.ruleset(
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
    if not response.is_success:
        raise GhError(error_message(response), status_code=response.status_code)
    return bool(response.json().get("enabled"))


def make_release_freeze_worker(owner: str, dry_run: bool):
    async def worker(repo: Repo) -> RepoResult:
        writes = await release_bypass.stale_rulesets(owner, repo, [tag_ruleset()])
        immutable = f"/repos/{owner}/{repo.name}/immutable-releases"
        if not await _immutable_releases_enabled(immutable):
            writes.append(("PUT", immutable, None))
        if not writes:
            status, detail = Status.UNCHANGED, "releases frozen"
        else:
            status = Status.OK
            detail = f"{'would freeze' if dry_run else 'froze'} releases"
            if not dry_run:
                await release_bypass.apply(owner, repo, writes, drop_classic=False)
        return RepoResult(repo, result_line(repo.name, detail, status), status)

    return worker
