"""Rulesets for repos that release on merge: a GitHub App pushes the version
bump straight to the default branch, so it bypasses the merge gate. Bypass is
per ruleset, hence history protection lives in a second one with none.
"""

from __future__ import annotations

from lib import GhError, Repo, api_raw, error_message

Write = tuple[str, str, dict | None]

GATE_NAME = "repo-admin: merge gate"
HISTORY_NAME = "repo-admin: history"
GITHUB_ACTIONS_APP_ID = 15368


def ruleset(
    name: str,
    rules: list[dict],
    bypass_actors: list[dict],
    *,
    target: str = "branch",
    include: tuple[str, ...] = ("~DEFAULT_BRANCH",),
    exclude: tuple[str, ...] = (),
) -> dict:
    return {
        "name": name,
        "target": target,
        "enforcement": "active",
        "conditions": {
            "ref_name": {"include": list(include), "exclude": list(exclude)}
        },
        "rules": rules,
        "bypass_actors": bypass_actors,
    }


def app_bypass(app_id: int) -> list[dict]:
    return [{"actor_type": "Integration", "actor_id": app_id, "bypass_mode": "always"}]


def rulesets(contexts: list[str], app_id: int) -> list[dict]:
    pull_request = {
        "type": "pull_request",
        "parameters": {
            "required_approving_review_count": 0,
            "dismiss_stale_reviews_on_push": False,
            "require_code_owner_review": False,
            "require_last_push_approval": False,
            "required_review_thread_resolution": False,
        },
    }
    checks = {
        "type": "required_status_checks",
        "parameters": {
            "strict_required_status_checks_policy": True,
            "required_status_checks": [
                {"context": c, "integration_id": GITHUB_ACTIONS_APP_ID}
                for c in sorted(contexts)
            ],
        },
    }
    return [
        ruleset(GATE_NAME, [pull_request, checks], app_bypass(app_id)),
        ruleset(HISTORY_NAME, [{"type": "non_fast_forward"}, {"type": "deletion"}], []),
    ]


def _covers(actual, desired) -> bool:
    """True when `actual` holds everything in `desired`; GitHub adds fields of
    its own. Lists must be the same length, so an extra rule or actor is drift.
    """
    if isinstance(desired, dict):
        return isinstance(actual, dict) and all(
            _covers(actual.get(k), v) for k, v in desired.items()
        )
    if isinstance(desired, list):
        return (
            isinstance(actual, list)
            and len(actual) == len(desired)
            and all(any(_covers(a, d) for a in actual) for d in desired)
        )
    return actual == desired


async def _get(path: str):
    response = await api_raw("GET", path)
    if not response.is_success:
        raise GhError(error_message(response), status_code=response.status_code)
    return response.json()


async def stale_rulesets(owner: str, repo: Repo, wanted: list[dict]) -> list[Write]:
    """`(method, path, body)` for each ruleset that is missing or has drifted."""
    base = f"/repos/{owner}/{repo.name}/rulesets"
    ids = {entry["name"]: entry["id"] for entry in await _get(base)}
    writes: list[Write] = []
    for desired in wanted:
        ruleset_id = ids.get(desired["name"])
        if ruleset_id is None:
            writes.append(("POST", base, desired))
        elif not _covers(await _get(f"{base}/{ruleset_id}"), desired):
            writes.append(("PUT", f"{base}/{ruleset_id}", desired))
    return writes


async def apply(
    owner: str, repo: Repo, writes: list[Write], *, drop_classic: bool
) -> None:
    """Classic protection goes last, so a rejected ruleset leaves it in place."""
    if drop_classic:
        path = f"/repos/{owner}/{repo.name}/branches/{repo.default_branch}/protection"
        writes = [*writes, ("DELETE", path, None)]
    for method, path, body in writes:
        response = await api_raw(method, path, json=body)
        if not response.is_success:
            raise GhError(error_message(response), status_code=response.status_code)
