"""`environments sync`: creates the deployment environments named in
environments.yaml and keeps which refs may deploy to each and who approves.
Environments the file doesn't name are left alone.
"""

from __future__ import annotations

from lib import (
    GhError,
    Repo,
    RepoResult,
    Status,
    api_raw,
    error_message,
    result_line,
    run_reconcile,
)

Write = tuple[str, str, dict | None]


def _policy(spec: dict) -> dict | None:
    """GitHub's `deployment_branch_policy`; None lets any ref deploy."""
    protected = bool(spec.get("protected_branches"))
    custom = "branches" in spec or "tags" in spec
    if not protected and not custom:
        return None
    return {"protected_branches": protected, "custom_branch_policies": custom}


async def _call(method: str, path: str, body: dict | None = None):
    response = await api_raw(method, path, json=body)
    if not response.is_success:
        raise GhError(error_message(response), status_code=response.status_code)
    return response


def _reviewer_logins(environment: dict) -> set[str]:
    return {
        entry["reviewer"].get("login", "").lower()
        for rule in environment.get("protection_rules", [])
        if rule["type"] == "required_reviewers"
        for entry in rule["reviewers"]
    }


async def _reviewer_settings(logins: list[str]) -> dict:
    """Self-review stays allowed: a sole maintainer approves their own runs."""
    users = [(await _call("GET", f"/users/{login}")).json() for login in logins]
    return {
        "reviewers": [{"type": "User", "id": user["id"]} for user in users],
        "prevent_self_review": False,
    }


async def _stale(owner: str, repo: str, name: str, spec: dict) -> list[Write]:
    base = f"/repos/{owner}/{repo}/environments/{name}"
    policies = f"{base}/deployment-branch-policies"
    wanted = [("branch", ref) for ref in spec.get("branches", [])]
    wanted += [("tag", ref) for ref in spec.get("tags", [])]
    policy = _policy(spec)

    writes: list[Write] = []
    entries = []
    response = await api_raw("GET", base)
    exists = response.status_code != 404
    if exists and not response.is_success:
        raise GhError(error_message(response), status_code=response.status_code)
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
        entries = (await _call("GET", policies)).json()["branch_policies"]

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
        desired = config[repo.name]

        async def fetch() -> dict[str, list[Write]]:
            stale = {}
            for name, spec in sorted(desired.items()):
                if writes := await _stale(owner, repo.name, name, spec):
                    stale[name] = writes
            return stale

        def result(stale: dict, verb: str) -> RepoResult:
            status = Status.OK if stale else Status.UNCHANGED
            detail = (
                f"{verb}: {', '.join(stale)}" if stale else ", ".join(sorted(desired))
            )
            return RepoResult(repo, result_line(repo.name, detail, status), status)

        async def apply_result(stale: dict) -> RepoResult:
            for writes in stale.values():
                for method, path, body in writes:
                    await _call(method, path, body)
            return result(stale, "updated")

        return await run_reconcile(
            dry_run=dry_run,
            fetch=fetch,
            plan_result=lambda stale: result(stale, "would update"),
            apply_result=apply_result,
        )

    return worker
