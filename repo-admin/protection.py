"""Branch-protection engine for `repo_admin.py protection sync`: samples the
required status checks from recent pull requests, reconciles them against
classic branch protection and repository rulesets, and builds per-repo workers.
"""

from __future__ import annotations

import asyncio
import copy
import enum
from dataclasses import dataclass, field
from fnmatch import fnmatch

import release_bypass
import yaml
from audit import RepoAudit, audit_workflows, red_workflows
from lib import (
    GhError,
    Repo,
    RepoResult,
    Status,
    api_json,
    api_raw,
    file_text,
    raise_for_error,
    result_line,
    run_reconcile,
)
from required_checks import required_checks


class Tag(enum.StrEnum):
    """What `cmd_protection_sync` reports at the end of a run."""

    ATTENTION = "attention"
    NO_GATE = "no_gate"
    UNPROTECTED = "unprotected"


# ---------------------------------------------------------------------------
# protection sync
#
# Applies a baseline branch-protection policy (required status checks, PR
# required with 0 approvals, enforce-for-admins, no force-push/deletion) to
# each repo's default branch. Matches the convention already established by
# go-tools' `mise run gh-repo-setup`: required_pull_request_reviews must be
# a non-null object (required_approving_review_count: 0 works) to force
# GitHub's "require a pull request before merging" -- a null value doesn't
# reliably block direct pushes to the branch, only null-vs-object controls
# that, independent of required_status_checks.
#
# Which checks to require comes from the workflow files on the default branch
# (see required_checks.py), so a repo is protected before its first pull request.
# Recent pull requests are only a safety net: a check about to be added that none
# of them reported is held back, as requiring it would block every merge.
#
# A repo whose workflows have no gate job keeps the checks it already requires
# and is reported.
#
# The required-checks gate can live in classic branch protection, in a
# repository ruleset's `required_status_checks` rule, or both -- ChecksTarget
# abstracts over that. A ruleset is adopted (its checks rule updated) when it is
# active/evaluate, targets the default branch, and already has a
# `required_status_checks` rule; the whole ruleset object is round-tripped on
# write so `bypass_actors`, `conditions`, and other rules are preserved
# verbatim. `evaluate`-mode, multiple-matching, and org-level rulesets are
# reported (Status.LIMITED) rather than guessed at. New repos with neither
# mechanism still get classic protection.
#
# Private repos on a plan that doesn't expose branch protection return a 403
# ("Upgrade to GitHub Pro..."); those are collected and reported at the end
# rather than treated as a hard failure (unless a ruleset already enforces the
# gate, in which case that ruleset is used).
# ---------------------------------------------------------------------------


def branch_protection_payload(contexts: list[str]) -> dict:
    return {
        "required_status_checks": (
            {"strict": True, "contexts": contexts} if contexts else None
        ),
        "enforce_admins": True,
        "required_pull_request_reviews": {"required_approving_review_count": 0},
        "restrictions": None,
        "allow_force_pushes": False,
        "allow_deletions": False,
    }


def current_protection_contexts(current: dict | None) -> list[str]:
    required_status_checks = (current or {}).get("required_status_checks") or {}
    return sorted(required_status_checks.get("contexts") or [])


def branch_protection_up_to_date(current: dict | None, contexts: list[str]) -> bool:
    current = current or {}
    required_status_checks = current.get("required_status_checks") or {}
    current_contexts = required_status_checks.get("contexts") or []
    if contexts:
        checks_ok = (
            sorted(current_contexts) == sorted(contexts)
            and required_status_checks.get("strict") is True
        )
    else:
        # No known checks to require yet (no PRs, or no check runs on the
        # latest one) -- the baseline (no force-push/deletion, PR required,
        # admins enforced) still applies without gating on specific contexts.
        checks_ok = not current_contexts
    return (
        checks_ok
        and (current.get("enforce_admins") or {}).get("enabled") is True
        and (current.get("allow_force_pushes") or {}).get("enabled") is False
        and (current.get("allow_deletions") or {}).get("enabled") is False
        and (current.get("required_pull_request_reviews") or {}).get(
            "required_approving_review_count"
        )
        == 0
    )


_PR_SAMPLE_SIZE = 5
_PR_LISTING_SIZE = "20"


async def _recent_pr_head_shas(owner: str, name: str) -> list[str]:
    """Head shas of the most recently updated open or merged PRs.

    A PR closed without merging is skipped: bots close stale ones long after
    their checks went out of date (Renovate's "abandoned" cleanup, say), which
    makes them the most recently updated PR while their head predates the
    repo's current gates.
    """
    pulls = await api_json(
        "GET",
        f"/repos/{owner}/{name}/pulls",
        params={
            "state": "all",
            "per_page": _PR_LISTING_SIZE,
            "sort": "updated",
            "direction": "desc",
        },
    )
    kept = [
        pull["head"]["sha"]
        for pull in pulls
        if pull["state"] == "open" or pull.get("merged_at")
    ]
    return kept[:_PR_SAMPLE_SIZE]


async def _github_actions_check_runs(owner: str, name: str, sha: str) -> list[dict]:
    data = await api_json("GET", f"/repos/{owner}/{name}/commits/{sha}/check-runs")
    return [
        run
        for run in data["check_runs"]
        if (run.get("app") or {}).get("slug") == "github-actions"
    ]


async def _workflow_docs(owner: str, name: str, ref: str) -> list[dict]:
    """Parsed `.github/workflows/*.y(a)ml` documents at `ref`."""
    listing = await api_raw(
        "GET",
        f"/repos/{owner}/{name}/contents/.github/workflows",
        params={"ref": ref},
    )
    if listing.status_code == 404:
        return []
    raise_for_error(listing)
    entries = listing.json()
    if not isinstance(entries, list):
        return []

    filenames = [
        entry.get("name", "")
        for entry in entries
        if entry.get("type") == "file"
        and entry.get("name", "").endswith((".yml", ".yaml"))
    ]
    texts = await asyncio.gather(
        *(
            file_text(owner, name, f".github/workflows/{filename}", ref=ref)
            for filename in filenames
        ),
        return_exceptions=True,
    )
    docs: list[dict] = []
    for text in texts:
        if isinstance(text, ValueError):
            continue
        if isinstance(text, BaseException):
            raise text
        try:
            doc = yaml.safe_load(text) or {}
        except yaml.YAMLError:
            continue
        if isinstance(doc, dict):
            docs.append(doc)
    return docs


# The GitHub Actions app id on github.com. Pinning a ruleset's required-check
# context to it is the ruleset-mode equivalent of classic mode's "only the
# github-actions app can satisfy this gate" filter.
GITHUB_ACTIONS_APP_ID = 15368

# Name of the branch ruleset this tool creates for a plan-gated private repo
# (see _create_protection_ruleset). Stable so a later run recognises its own
# ruleset via _matching_rulesets rather than creating a second one.
MANAGED_RULESET_NAME = "repo-admin: branch protection"

# GitHub's built-in "Repository admin" base role id, used as a bypass actor on
# the managed ruleset so the account owner keeps direct-push access to the
# default branch while every pull request still goes through the checks gate.
REPO_ADMIN_ROLE_ID = 5

_RULESET_ROUND_TRIP_FIELDS = (
    "name",
    "target",
    "enforcement",
    "conditions",
    "rules",
    "bypass_actors",
)


def _ruleset_ref_matches(conditions: dict, default_branch: str) -> bool:
    ref = (conditions or {}).get("ref_name") or {}
    target = f"refs/heads/{default_branch}"

    def hit(pattern: str) -> bool:
        if pattern in ("~ALL", "~DEFAULT_BRANCH"):
            return True
        return pattern == target or fnmatch(target, pattern)

    include = ref.get("include") or []
    exclude = ref.get("exclude") or []
    return any(hit(p) for p in include) and not any(hit(p) for p in exclude)


def _ruleset_checks_rule(ruleset: dict) -> dict | None:
    for rule in ruleset.get("rules") or []:
        if rule.get("type") == "required_status_checks":
            return rule
    return None


def _ruleset_contexts(ruleset: dict) -> list[str]:
    rule = _ruleset_checks_rule(ruleset)
    if rule is None:
        return []
    checks = (rule.get("parameters") or {}).get("required_status_checks") or []
    return sorted(entry["context"] for entry in checks)


def _has_revoked_bypass(ruleset: dict) -> bool:
    """The merge gate of a repo that is no longer in release-bypass.yaml still
    lets the release App through. A repo that is in there never gets here: it
    goes through `_reconcile_release`.
    """
    return ruleset.get("name") == release_bypass.GATE_NAME and bool(
        ruleset.get("bypass_actors")
    )


def _ruleset_up_to_date(ruleset: dict, contexts: list[str]) -> bool:
    rule = _ruleset_checks_rule(ruleset)
    if rule is None:
        return False
    params = rule.get("parameters") or {}
    return (
        not _has_revoked_bypass(ruleset)
        and _ruleset_contexts(ruleset) == sorted(contexts)
        and params.get("strict_required_status_checks_policy") is True
    )


def ruleset_checks_payload(ruleset: dict, contexts: list[str]) -> dict:
    """The whole-object PUT body for a ruleset with only its
    `required_status_checks` rule mutated to require `contexts`, and a revoked
    release bypass dropped.

    Everything else -- `bypass_actors`, `conditions`, other rule types, name,
    enforcement -- is carried through verbatim from the fetched object.
    """
    updated = copy.deepcopy(ruleset)
    rule = _ruleset_checks_rule(updated)
    if rule is None:
        raise ValueError("ruleset has no required_status_checks rule")
    params = rule.setdefault("parameters", {})
    existing = params.get("required_status_checks") or []
    prev_by_context = {entry["context"]: entry for entry in existing}
    changing = sorted(prev_by_context) != sorted(contexts)

    new_entries = []
    for context in sorted(contexts):
        prev = prev_by_context.get(context)
        if prev is not None and "integration_id" in prev:
            new_entries.append(
                {"context": context, "integration_id": prev["integration_id"]}
            )
        elif changing:
            new_entries.append(
                {"context": context, "integration_id": GITHUB_ACTIONS_APP_ID}
            )
        else:
            new_entries.append({"context": context})
    params["required_status_checks"] = new_entries
    params["strict_required_status_checks_policy"] = True
    if _has_revoked_bypass(updated):
        updated["bypass_actors"] = []
    return {key: updated[key] for key in _RULESET_ROUND_TRIP_FIELDS if key in updated}


def new_ruleset_payload(default_branch: str, contexts: list[str]) -> dict:
    """The POST body for a fresh branch ruleset mirroring the classic baseline:
    PR required (0 approvals), required status checks pinned to the Actions app,
    no force-push, no deletion. The account owner bypasses so direct pushes to
    the default branch still work -- the deliberate difference from the classic
    protection on public repos, which has no bypass.
    """
    rules: list[dict] = [
        {
            "type": "pull_request",
            "parameters": {
                "required_approving_review_count": 0,
                "dismiss_stale_reviews_on_push": False,
                "require_code_owner_review": False,
                "require_last_push_approval": False,
                "required_review_thread_resolution": False,
            },
        }
    ]
    if contexts:
        rules.append(
            {
                "type": "required_status_checks",
                "parameters": {
                    "strict_required_status_checks_policy": True,
                    "required_status_checks": [
                        {"context": c, "integration_id": GITHUB_ACTIONS_APP_ID}
                        for c in sorted(contexts)
                    ],
                },
            }
        )
    rules += [{"type": "non_fast_forward"}, {"type": "deletion"}]
    return {
        "name": MANAGED_RULESET_NAME,
        "target": "branch",
        "enforcement": "active",
        "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}},
        "rules": rules,
        "bypass_actors": [
            {
                "actor_type": "RepositoryRole",
                "actor_id": REPO_ADMIN_ROLE_ID,
                "bypass_mode": "always",
            }
        ],
    }


@dataclass
class ChecksTarget:
    """Where a repo's required-status-check gate is enforced -- classic branch
    protection, one or more repository rulesets, both, or neither.
    """

    classic: dict | None
    repo_rulesets: list[dict] = field(default_factory=list)
    org_rulesets: list[dict] = field(default_factory=list)

    @property
    def mechanism(self) -> str:
        has_classic = self.classic is not None
        has_ruleset = bool(self.repo_rulesets) or bool(self.org_rulesets)
        if has_classic and has_ruleset:
            return "both"
        if has_ruleset:
            return "ruleset"
        if has_classic:
            return "classic"
        return "none"

    def current_contexts(self) -> list[str]:
        contexts = set(current_protection_contexts(self.classic))
        for ruleset in [*self.repo_rulesets, *self.org_rulesets]:
            contexts.update(_ruleset_contexts(ruleset))
        return sorted(contexts)


def checks_target_up_to_date(target: ChecksTarget, contexts: list[str]) -> bool:
    mechanism = target.mechanism
    if mechanism in ("classic", "both", "none") and not branch_protection_up_to_date(
        target.classic, contexts
    ):
        return False
    if mechanism in ("ruleset", "both"):
        for ruleset in target.repo_rulesets:
            if not _ruleset_up_to_date(ruleset, contexts):
                return False
    for ruleset in target.org_rulesets:
        if _ruleset_contexts(ruleset) != sorted(contexts):
            return False
    return True


async def _matching_rulesets(
    owner: str, name: str, default_branch: str
) -> tuple[list[dict], list[dict]]:
    """`(repo_rulesets, org_rulesets)` -- active/evaluate branch rulesets that
    target the default branch and carry a `required_status_checks` rule,
    fetched as full objects. Org-level rulesets can't be edited by a
    repo-scoped PUT; they're returned separately so callers can report them.
    """
    listing = await api_raw(
        "GET",
        f"/repos/{owner}/{name}/rulesets",
        params={"includes_parents": "true", "targets": "branch"},
    )
    if listing.status_code in (403, 404):
        return [], []
    raise_for_error(listing)
    summaries = listing.json()
    if not isinstance(summaries, list):
        return [], []

    repo_rulesets: list[dict] = []
    org_rulesets: list[dict] = []
    enforced = [s for s in summaries if s.get("enforcement") in ("active", "evaluate")]
    details = await asyncio.gather(
        *(api_raw("GET", f"/repos/{owner}/{name}/rulesets/{s['id']}") for s in enforced)
    )
    for summary, detail in zip(enforced, details):
        if not detail.is_success:
            continue
        ruleset = detail.json()
        if not isinstance(ruleset, dict):
            continue
        ruleset.setdefault("id", summary.get("id"))
        if not _ruleset_ref_matches(ruleset.get("conditions") or {}, default_branch):
            continue
        if _ruleset_checks_rule(ruleset) is None:
            continue
        source_type = ruleset.get("source_type") or summary.get("source_type")
        if source_type == "Organization":
            org_rulesets.append(ruleset)
        else:
            repo_rulesets.append(ruleset)
    return repo_rulesets, org_rulesets


async def _put_ruleset_checks(
    owner: str, name: str, ruleset: dict, contexts: list[str]
) -> None:
    payload = ruleset_checks_payload(ruleset, contexts)
    response = await api_raw(
        "PUT", f"/repos/{owner}/{name}/rulesets/{ruleset['id']}", json=payload
    )
    raise_for_error(response)


def _attention_result(repo: Repo, detail: str) -> RepoResult:
    status = Status.LIMITED_UNCHANGED
    return RepoResult(
        repo, result_line(repo.name, detail, status), status, tag=Tag.ATTENTION
    )


def _plan_gated_result(repo: Repo) -> RepoResult:
    status = Status.LIMITED_UNCHANGED
    detail = "private repo, plan disallows protection"
    return RepoResult(repo, result_line(repo.name, detail, status), status)


async def _ruleset_creation_blocker(owner: str, repo: Repo) -> RepoResult | None:
    """A plan-gated private repo can't use classic branch protection, but
    repository rulesets are available on *some* plans where it isn't, so one
    is created as a fallback. Returns why that isn't possible -- the plan
    gates rulesets too (`GET /rulesets` -> 403), or a branch ruleset without a
    required-checks rule already exists -- or None when creation can proceed.
    Once created, a later run finds the ruleset via `_matching_rulesets` and
    takes the normal ruleset path, so this only ever creates.
    """
    listing = await api_raw(
        "GET", f"/repos/{owner}/{repo.name}/rulesets", params={"targets": "branch"}
    )
    if listing.status_code in (403, 404):
        return _plan_gated_result(repo)
    summaries = listing.json() if listing.is_success else None
    if isinstance(summaries, list) and any(
        s.get("enforcement") in ("active", "evaluate") for s in summaries
    ):
        return _attention_result(
            repo, "plan-gated; a branch ruleset lacks a checks rule -- add it manually"
        )
    return None


async def _create_protection_ruleset(
    owner: str, repo: Repo, contexts: list[str]
) -> bool:
    response = await api_raw(
        "POST",
        f"/repos/{owner}/{repo.name}/rulesets",
        json=new_ruleset_payload(repo.default_branch, contexts),
    )
    if response.status_code in (403, 404):
        return False
    raise_for_error(response)
    return True


@dataclass
class _Plan:
    repo: Repo
    target: ChecksTarget
    existing: list[str]
    contexts: list[str]
    docs: list[dict] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    incomplete: bool = False
    no_gate: bool = False
    plan_gated: bool = False
    create_ruleset: bool = False
    final: RepoResult | None = None

    @property
    def up_to_date(self) -> bool:
        return checks_target_up_to_date(self.target, self.contexts)

    @property
    def evaluate_mode(self) -> bool:
        return any(
            rs.get("enforcement") == "evaluate" for rs in self.target.repo_rulesets
        )

    @property
    def tag(self) -> Tag | None:
        if self.evaluate_mode:
            return Tag.ATTENTION
        return Tag.NO_GATE if self.no_gate else None


async def _classic_protection(owner: str, repo: Repo) -> tuple[dict | None, bool]:
    """`(current protection, plan_gated)` for the default branch."""
    response = await api_raw(
        "GET",
        f"/repos/{owner}/{repo.name}/branches/{repo.default_branch}/protection",
    )
    if response.status_code in (403, 404):
        return None, response.status_code == 403
    raise_for_error(response)
    return response.json(), False


async def _never_reported(owner: str, repo: Repo, checks: set[str]) -> set[str]:
    """Those of `checks` that recent pull requests ran without reporting. Empty
    when there is nothing to go by: no pull request, or none with check runs left.
    """
    if not checks:
        return set()
    shas = await _recent_pr_head_shas(owner, repo.name)
    runs = await asyncio.gather(
        *(_github_actions_check_runs(owner, repo.name, sha) for sha in shas)
    )
    reported = {run["name"] for head in runs for run in head}
    return checks - reported if reported else set()


async def _plan_protection(
    owner: str,
    repo: Repo,
    *,
    clear_stale_checks: bool,
    ignored_checks: frozenset[str] = frozenset(),
) -> _Plan:
    """Reads a repo's state and decides what protection it should end up with.

    Without a gate job, a repo that already requires checks keeps them rather
    than having them silently cleared; --clear-stale-checks opts into dropping
    them. With nothing to require, the baseline (PR required, no
    force-push/deletion, admins enforced) still applies.
    """
    docs, (classic, plan_gated), (repo_rulesets, org_rulesets) = await asyncio.gather(
        _workflow_docs(owner, repo.name, repo.default_branch),
        _classic_protection(owner, repo),
        _matching_rulesets(owner, repo.name, repo.default_branch),
    )
    target = ChecksTarget(
        classic=classic, repo_rulesets=repo_rulesets, org_rulesets=org_rulesets
    )
    existing = target.current_contexts()
    plan = _Plan(repo, target, existing, required_checks(docs), docs)

    if plan_gated and target.mechanism != "ruleset":
        plan.plan_gated = True
        if not plan.contexts:
            plan.final = _plan_gated_result(repo)
        else:
            plan.final = await _ruleset_creation_blocker(owner, repo)
            plan.create_ruleset = plan.final is None
        return plan

    if plan.contexts:
        added = set(plan.contexts) - set(existing)
        if held_back := await _never_reported(owner, repo, added):
            plan.contexts = sorted(set(plan.contexts) - held_back | set(existing))
            plan.incomplete = True
            plan.notes.append(
                f"held back {', '.join(sorted(held_back))}: no recent PR reported it"
            )
    else:
        plan.notes.append("no gate job")
        if existing and not clear_stale_checks:
            plan.contexts = existing
            plan.incomplete = True
            plan.no_gate = True
            plan.notes.append("kept existing (--clear-stale-checks to drop)")

    plan.contexts = [name for name in plan.contexts if name not in ignored_checks]
    plan.final = _unmanageable_rulesets(plan)
    return plan


def _unmanageable_rulesets(plan: _Plan) -> RepoResult | None:
    suffix = "".join(f"; {note}" for note in plan.notes)
    if len(plan.target.repo_rulesets) > 1:
        ids = ", ".join(sorted(str(rs["id"]) for rs in plan.target.repo_rulesets))
        detail = f"multiple rulesets enforce checks ({ids}) -- resolve manually"
        return _attention_result(plan.repo, detail + suffix)
    if plan.target.org_rulesets and not plan.up_to_date:
        ids = ", ".join(str(rs["id"]) for rs in plan.target.org_rulesets)
        detail = f"org ruleset {ids} enforces checks; not managed here"
        return _attention_result(plan.repo, detail + suffix)
    return None


_MECHANISM_LABEL = {
    "none": "",
    "classic": "",
    "ruleset": "ruleset",
    "both": "classic + ruleset",
}


def _changes(existing: list[str], contexts: list[str]) -> str:
    added = [f"+{c}" for c in sorted(set(contexts) - set(existing))]
    removed = [f"-{c}" for c in sorted(set(existing) - set(contexts))]
    return ", ".join(added + removed) or "baseline settings"


def _result(plan: _Plan, *, applied: bool, verbose: bool = False) -> RepoResult:
    limited = plan.incomplete or plan.evaluate_mode
    notes = [*plan.notes]
    if plan.evaluate_mode:
        notes.append("evaluate mode, not enforcing")
    suffix = "".join(f"; {note}" for note in notes)

    if plan.up_to_date:
        status = Status.LIMITED_UNCHANGED if limited else Status.UNCHANGED
        count = len(plan.contexts)
        label = _MECHANISM_LABEL[plan.target.mechanism]
        detail = (f"{label}: " if label else "") + (
            f"{count} required check{'s' if count != 1 else ''}"
            if count
            else "no required checks"
        )
        if verbose and plan.contexts:
            detail += f": {', '.join(sorted(plan.contexts))}"
    else:
        status = Status.LIMITED if limited else Status.OK
        detail = _change_description(plan, applied=applied)
    return RepoResult(
        plan.repo,
        result_line(plan.repo.name, detail + suffix, status),
        status,
        tag=plan.tag,
    )


def _change_description(plan: _Plan, *, applied: bool) -> str:
    changes = _changes(plan.existing, plan.contexts)
    if any(_has_revoked_bypass(rs) for rs in plan.target.repo_rulesets):
        changes += ", release bypass revoked"
    if plan.create_ruleset:
        return f"{'created' if applied else 'would create'} ruleset: {changes}"
    mechanism = plan.target.mechanism
    if mechanism == "none":
        return f"{'protected' if applied else 'would protect'}: {changes}"
    label = _MECHANISM_LABEL[mechanism]
    verb = "updated" if applied else "would update"
    return f"{verb} {label}: {changes}" if label else f"{verb}: {changes}"


async def _apply_plan(owner: str, plan: _Plan) -> RepoResult:
    repo, mechanism = plan.repo, plan.target.mechanism
    if plan.create_ruleset:
        if not await _create_protection_ruleset(owner, repo, plan.contexts):
            return _plan_gated_result(repo)
    elif not plan.up_to_date:
        if mechanism in ("ruleset", "both"):
            if mechanism == "both":
                await _put_classic_protection(owner, repo, plan.contexts)
            for ruleset in plan.target.repo_rulesets:
                await _put_ruleset_checks(owner, repo.name, ruleset, plan.contexts)
        elif not await _put_classic_protection(owner, repo, plan.contexts):
            return _plan_gated_result(repo)
    return _result(plan, applied=True)


async def _put_classic_protection(owner: str, repo: Repo, contexts: list[str]) -> bool:
    """False when the plan gates classic protection."""
    response = await api_raw(
        "PUT",
        f"/repos/{owner}/{repo.name}/branches/{repo.default_branch}/protection",
        json=branch_protection_payload(contexts),
    )
    if response.status_code == 403:
        return False
    raise_for_error(response)
    return True


async def audit_repo(
    owner: str, repo: Repo, plan: _Plan, ignored: frozenset[str] = frozenset()
) -> RepoAudit:
    """What `protection sync` reports beyond the checks it requires."""
    runs, workflows = await asyncio.gather(
        api_json(
            "GET",
            f"/repos/{owner}/{repo.name}/actions/runs",
            params={
                "branch": repo.default_branch,
                "status": "completed",
                "per_page": "40",
            },
        ),
        api_json(
            "GET",
            f"/repos/{owner}/{repo.name}/actions/workflows",
            params={"per_page": "100"},
        ),
    )
    report = audit_workflows(plan.docs, plan.contexts, ignored)
    if plan.plan_gated:
        report.unlisted = []
    active = {w["id"] for w in workflows.get("workflows", []) if w["state"] == "active"}
    report.red = red_workflows(runs.get("workflow_runs", []), active)
    return report


async def _reconcile_release(
    owner: str, plan: _Plan, app_id: int, *, dry_run: bool
) -> RepoResult:
    repo = plan.repo
    if not plan.contexts:
        detail = "release bypass: no required checks known, left as is"
        return _attention_result(repo, detail)
    wanted = release_bypass.rulesets(plan.contexts, app_id)
    writes = await release_bypass.stale_rulesets(owner, repo, wanted)
    drop_classic = plan.target.classic is not None
    if not writes and not drop_classic:
        status = Status.UNCHANGED
        detail = f"release rulesets: {len(plan.contexts)} required checks"
    else:
        status = Status.OK
        if not dry_run:
            await release_bypass.apply(owner, repo, writes, drop_classic=drop_classic)
        verb = "would update" if dry_run else "updated"
        detail = f"{verb} release rulesets"
        if drop_classic:
            detail += ", replacing classic protection"
    return RepoResult(repo, result_line(repo.name, detail, status), status)


def make_branch_protection_worker(
    owner: str,
    dry_run: bool,
    clear_stale_checks: bool = False,
    audit: dict[str, RepoAudit] | None = None,
    ignored_checks: dict[str, set[str]] | None = None,
    verbose: bool = False,
    release_apps: dict[str, int] | None = None,
):
    async def worker(repo: Repo) -> RepoResult:
        async def fetch() -> _Plan:
            ignored = frozenset((ignored_checks or {}).get(repo.name, ()))
            plan = await _plan_protection(
                owner,
                repo,
                clear_stale_checks=clear_stale_checks,
                ignored_checks=ignored,
            )
            if audit is not None:
                try:
                    audit[repo.name] = await audit_repo(owner, repo, plan, ignored)
                except GhError:
                    pass
            return plan

        def plan_result(plan: _Plan) -> RepoResult:
            return plan.final or _result(plan, applied=False, verbose=verbose)

        async def apply_result(plan: _Plan) -> RepoResult:
            return plan.final or await _apply_plan(owner, plan)

        app_id = (release_apps or {}).get(repo.name)
        if app_id is not None:
            plan = await fetch()
            if plan.final:
                return plan.final
            return await _reconcile_release(owner, plan, app_id, dry_run=dry_run)

        return await run_reconcile(
            dry_run=dry_run,
            fetch=fetch,
            plan_result=plan_result,
            apply_result=apply_result,
        )

    return worker


def make_branch_unprotect_worker(owner: str, dry_run: bool):
    """Removes classic branch protection from a repo listed in
    branch-protection-exclude.yaml. Being excluded only keeps `protection
    sync` from applying protection going forward -- a repo protected before
    it was added to the exclude file (or added there by mistake and fixed)
    would otherwise stay protected forever, since nothing else ever calls
    the API to remove it.

    # ponytail: classic protection only, no ruleset teardown -- excluded
    # repos are meant to have no CI/PR workflow and haven't needed one;
    # add ruleset removal if one of them ever gets one.
    """
    path = lambda repo: (
        f"/repos/{owner}/{repo.name}/branches/{repo.default_branch}/protection"
    )

    async def worker(repo: Repo) -> RepoResult:
        response = await api_raw("GET", path(repo))
        # A private repo whose plan has no branch protection answers 403.
        if response.status_code == 404 or (
            repo.is_private and response.status_code == 403
        ):
            line = result_line(
                repo.name, "already unprotected (excluded)", Status.UNCHANGED
            )
            return RepoResult(repo, line, Status.UNCHANGED)
        raise_for_error(response)

        if not dry_run:
            deleted = await api_raw("DELETE", path(repo))
            raise_for_error(deleted)

        verb = "would remove" if dry_run else "removed"
        line = result_line(repo.name, f"{verb} protection (excluded)", Status.OK)
        return RepoResult(repo, line, Status.OK, tag=Tag.UNPROTECTED)

    return worker
