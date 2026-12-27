"""`environments sync`: creates the deployment environments named in
environments.yaml and keeps which refs may deploy to each and who approves.
Environments the file doesn't name are left alone.
"""

from __future__ import annotations

from urllib.parse import quote

from lib import (
    Repo,
    RepoResult,
    Write,
    api_json,
    api_raw,
    raise_for_error,
    reconcile_writes,
)


def _policy(spec: dict) -> dict | None:
    """GitHub's `deployment_branch_policy`; None lets any ref deploy."""
    protected = bool(spec.get("protected_branches"))
    custom = "branches" in spec or "tags" in spec
    if not protected and not custom:
        return None
    return {"protected_branches": protected, "custom_branch_policies": custom}


def _reviewer_logins(environment: dict) -> set[str]:
    return {
        entry["reviewer"].get("login", "").lower()
        for rule in environment.get("protection_rules", [])
        if rule["type"] == "required_reviewers"
        for entry in rule["reviewers"]
    }


async def _reviewer_settings(logins: list[str]) -> dict:
    """Self-review stays allowed: a sole maintainer approves their own runs."""
    users = [await api_json("GET", f"/users/{login}") for login in logins]
    return {
        "reviewers": [{"type": "User", "id": user["id"]} for user in users],
        "prevent_self_review": False,
    }


async def _stale(owner: str, repo: str, name: str, spec: dict) -> list[Write]:
    base = f"/repos/{owner}/{repo}/environments/{quote(name, safe='')}"
    policies = f"{base}/deployment-branch-policies"
    wanted = [("branch", ref) for ref in spec.get("branches", [])]
    wanted += [("tag", ref) for ref in spec.get("tags", [])]
    policy = _policy(spec)

    writes: list[Write] = []
    entries = []
    response = await api_raw("GET", base)
    exists = response.status_code != 404
    if exists:
        raise_for_error(response)
    live_env = response.json() if exists else {}
    policy_matches = exists and live_env.get("deployment_branch_policy") == policy
    reviewers = spec.get("reviewers")
    reviewers_match = reviewers is None or (
        _reviewer_logins(live_env) == {login.lower() for login in reviewers}
    )
    if not policy_matches or not reviewers_match:
        body: dict = {"deployment_branch_policy": policy}
        if reviewers is not None:
            body |= await _reviewer_settings(reviewers)
        writes.append(("PUT", base, body))
    if policy_matches and wanted:
        entries = (await api_json("GET", policies))["branch_policies"]

    live = {(e.get("type", "branch"), e["name"]): e["id"] for e in entries}
    writes += [
        ("DELETE", f"{policies}/{ident}", None)
        for key, ident in live.items()
        if key not in wanted
    ]
    writes += [
        ("POST", policies, {"type": kind, "name": ref})
        for kind, ref in wanted
        if (kind, ref) not in live
    ]
    return writes


def make_environments_worker(
    owner: str, dry_run: bool, config: dict[str, dict[str, dict]]
):
    async def worker(repo: Repo) -> RepoResult:
        writes: list[Write] = []
        stale = []
        for name, spec in sorted(config[repo.name].items()):
            if needed := await _stale(owner, repo.name, name, spec):
                stale.append(name)
                writes += needed
        return await reconcile_writes(
            repo,
            writes,
            dry_run=dry_run,
            planned=f"would update: {', '.join(stale)}",
            applied=f"updated: {', '.join(stale)}",
            unchanged=", ".join(sorted(config[repo.name])),
        )

    return worker
