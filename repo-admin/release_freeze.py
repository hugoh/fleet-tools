"""Freezes what a public repo has released: a tag ruleset stops version tags
being moved or deleted, and immutable releases stop release assets being
replaced. Where a GitHub App cuts the releases, only it may create tags.
"""

from __future__ import annotations

import release_bypass
from lib import GhError, Repo, RepoResult, Status, api_raw, error_message, result_line

TAGS_NAME = "repo-admin: release tags"
TAG_CREATION_NAME = "repo-admin: tag creation"
MAJOR_TAGS_NAME = "repo-admin: major tags"
# Major tags such as `v4` move on every release of a GitHub Action.
MOVABLE_TAGS = ("refs/tags/v[0-9]", "refs/tags/v[0-9][0-9]")


def tag_ruleset() -> dict:
    """Creating a tag stays open here: see `tag_app_rulesets`."""
    return release_bypass.ruleset(
        TAGS_NAME,
        [{"type": "update"}, {"type": "deletion"}],
        [],
        target="tag",
        include=("~ALL",),
        exclude=MOVABLE_TAGS,
    )


def tag_app_rulesets(app_id: int) -> list[dict]:
    """Separate from `tag_ruleset`, whose rules not even the App may bypass."""
    app = release_bypass.app_bypass(app_id)
    return [
        release_bypass.ruleset(
            TAG_CREATION_NAME,
            [{"type": "creation"}],
            app,
            target="tag",
            include=("~ALL",),
        ),
        release_bypass.ruleset(
            MAJOR_TAGS_NAME,
            [{"type": "update"}, {"type": "deletion"}],
            app,
            target="tag",
            include=MOVABLE_TAGS,
        ),
    ]


async def _immutable_releases_enabled(path: str) -> bool:
    response = await api_raw("GET", path)
    if response.status_code == 404:
        return False
    if not response.is_success:
        raise GhError(error_message(response), status_code=response.status_code)
    return bool(response.json().get("enabled"))


def make_release_freeze_worker(owner: str, dry_run: bool, tag_apps: dict[str, int]):
    async def worker(repo: Repo) -> RepoResult:
        wanted = [tag_ruleset()]
        if app_id := tag_apps.get(repo.name):
            wanted += tag_app_rulesets(app_id)
        writes = await release_bypass.stale_rulesets(owner, repo, wanted)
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
