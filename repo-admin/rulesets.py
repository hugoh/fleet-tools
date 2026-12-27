"""Repository rulesets, as `protection sync` uses them: the ones repo-admin owns
are compared whole against what they should be, and one somebody else made only
has its required checks updated.
"""

from __future__ import annotations

import asyncio
import copy
from fnmatch import fnmatch

from lib import Repo, Write, api_json, api_raw, raise_for_error

# The GitHub Actions app: pinned to it, a required check can't be satisfied by
# a status some other app reports under the same name.
GITHUB_ACTIONS_APP_ID = 15368

_CHECKS = "required_status_checks"
_WRITABLE = ("name", "target", "enforcement", "conditions", "rules", "bypass_actors")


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


def checks_rule(ruleset: dict) -> dict | None:
    for rule in ruleset.get("rules") or []:
        if rule.get("type") == _CHECKS:
            return rule
    return None


def _checks(ruleset: dict) -> list[dict]:
    parameters = (checks_rule(ruleset) or {}).get("parameters") or {}
    return parameters.get(_CHECKS) or []


def contexts(ruleset: dict) -> list[str]:
    return sorted(check["context"] for check in _checks(ruleset))


def with_checks(ruleset: dict, wanted: list[str]) -> dict:
    """`ruleset` as a PUT body that requires `wanted`. All the rest is kept, as
    is the app an already required check is pinned to.
    """
    updated = {k: copy.deepcopy(ruleset[k]) for k in _WRITABLE if k in ruleset}
    rule = checks_rule(updated)
    if rule is None:
        raise ValueError(f"ruleset has no {_CHECKS} rule")
    known = {check["context"]: check for check in _checks(updated)}
    changing = sorted(known) != sorted(wanted)
    checks = []
    for context in sorted(wanted):
        check: dict = {"context": context}
        previous = known.get(context, {})
        if "integration_id" in previous:
            check["integration_id"] = previous["integration_id"]
        elif changing:
            check["integration_id"] = GITHUB_ACTIONS_APP_ID
        checks.append(check)
    rule.setdefault("parameters", {}).update(
        {_CHECKS: checks, "strict_required_status_checks_policy": True}
    )
    return updated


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


def update(owner: str, repo: Repo, live: dict, desired: dict) -> list[Write]:
    """The write that turns `live` into `desired`, if it needs one."""
    if _covers(live, desired):
        return []
    return [("PUT", f"/repos/{owner}/{repo.name}/rulesets/{live['id']}", desired)]


async def stale(owner: str, repo: Repo, wanted: list[dict]) -> list[Write]:
    """The writes for each of our own rulesets that is missing or has drifted."""
    base = f"/repos/{owner}/{repo.name}/rulesets"
    ids = {entry["name"]: entry["id"] for entry in await api_json("GET", base)}
    writes: list[Write] = []
    for desired in wanted:
        if desired["name"] not in ids:
            writes.append(("POST", base, desired))
            continue
        ruleset_id = ids[desired["name"]]
        live = await api_json("GET", f"{base}/{ruleset_id}")
        writes += update(owner, repo, {**live, "id": ruleset_id}, desired)
    return writes


def _targets(ruleset: dict, branch: str) -> bool:
    ref = (ruleset.get("conditions") or {}).get("ref_name") or {}
    target = f"refs/heads/{branch}"

    def hit(pattern: str) -> bool:
        return pattern in ("~ALL", "~DEFAULT_BRANCH") or fnmatch(target, pattern)

    return any(map(hit, ref.get("include") or [])) and not any(
        map(hit, ref.get("exclude") or [])
    )


async def gating(owner: str, repo: Repo) -> list[dict]:
    """The active rulesets that require checks on the default branch."""
    base = f"/repos/{owner}/{repo.name}/rulesets"
    listing = await api_raw(
        "GET", base, params={"includes_parents": "false", "targets": "branch"}
    )
    # A private repo whose plan has no rulesets answers 403.
    if listing.status_code in (403, 404):
        return []
    raise_for_error(listing)
    found = await asyncio.gather(
        *(
            api_json("GET", f"{base}/{entry['id']}")
            for entry in listing.json()
            if entry.get("enforcement") == "active"
        )
    )
    return [
        rs
        for rs in found
        if _targets(rs, repo.default_branch) and checks_rule(rs) is not None
    ]
