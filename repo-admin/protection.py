"""Branch-protection engine for `repo_admin.py protection sync`: samples the
required status checks from recent pull requests, reconciles them against
classic branch protection and repository rulesets, and builds per-repo workers.
"""

from __future__ import annotations

import asyncio
import enum
from dataclasses import dataclass, field

import release_bypass
import rulesets
import yaml
from audit import RepoAudit, audit_workflows, red_workflows
from lib import (
    GhError,
    Repo,
    RepoResult,
    Status,
    Write,
    api_json,
    api_raw,
    file_text,
    raise_for_error,
    reconcile_writes,
    result_line,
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
# The gate can live in classic branch protection, in an active repository
# ruleset with a `required_status_checks` rule, or in both, and is updated
# wherever it is; a repo with neither gets classic protection. More than one
# such ruleset is reported rather than guessed at.
#
# A private repo on a plan without branch protection answers 403 for classic
# protection and rulesets alike, and is reported rather than treated as a
# failure.
# ---------------------------------------------------------------------------


def _protection_path(owner: str, repo: Repo) -> str:
    return f"/repos/{owner}/{repo.name}/branches/{repo.default_branch}/protection"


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


async def _classic_protection(owner: str, repo: Repo) -> tuple[dict | None, bool]:
    """`(current protection, plan_gated)` for the default branch."""
    response = await api_raw("GET", _protection_path(owner, repo))
    if response.status_code in (403, 404):
        return None, response.status_code == 403
    raise_for_error(response)
    return response.json(), False


def _current_contexts(classic: dict | None, gates: list[dict]) -> list[str]:
    found = set(current_protection_contexts(classic))
    return sorted(found.union(*map(rulesets.contexts, gates)))


async def required_contexts(owner: str, repo: Repo) -> list[str]:
    """The checks a repo's default branch requires right now."""
    (classic, _), gates = await asyncio.gather(
        _classic_protection(owner, repo), rulesets.gating(owner, repo)
    )
    return _current_contexts(classic, gates)


def _attention_result(repo: Repo, detail: str) -> RepoResult:
    status = Status.LIMITED_UNCHANGED
    return RepoResult(
        repo, result_line(repo.name, detail, status), status, tag=Tag.ATTENTION
    )


def _plan_gated_result(repo: Repo) -> RepoResult:
    status = Status.LIMITED_UNCHANGED
    detail = "private repo, plan disallows protection"
    return RepoResult(repo, result_line(repo.name, detail, status), status)


@dataclass
class _Plan:
    repo: Repo
    classic: dict | None
    gates: list[dict]
    contexts: list[str]
    docs: list[dict] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    incomplete: bool = False
    no_gate: bool = False
    plan_gated: bool = False
    final: RepoResult | None = None

    @property
    def existing(self) -> list[str]:
        return _current_contexts(self.classic, self.gates)

    @property
    def notes_suffix(self) -> str:
        return "".join(f"; {note}" for note in self.notes)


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
    docs, (classic, plan_gated), gates = await asyncio.gather(
        _workflow_docs(owner, repo.name, repo.default_branch),
        _classic_protection(owner, repo),
        rulesets.gating(owner, repo),
    )
    plan = _Plan(repo, classic, gates, required_checks(docs), docs)
    existing = plan.existing

    if plan_gated and not gates:
        plan.plan_gated = True
        plan.final = _plan_gated_result(repo)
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
    if len(gates) > 1:
        ids = ", ".join(sorted(str(rs["id"]) for rs in gates))
        detail = f"multiple rulesets enforce checks ({ids}) -- resolve manually"
        plan.final = _attention_result(repo, detail + plan.notes_suffix)
    return plan


def _gate_writes(owner: str, plan: _Plan) -> list[Write]:
    """What it takes for the gate to require `plan.contexts` wherever it is."""
    writes: list[Write] = []
    if (plan.classic is not None or not plan.gates) and (
        not branch_protection_up_to_date(plan.classic, plan.contexts)
    ):
        body = branch_protection_payload(plan.contexts)
        writes.append(("PUT", _protection_path(owner, plan.repo), body))
    for live in plan.gates:
        desired = rulesets.with_checks(live, plan.contexts)
        # The repo is no longer in release-bypass.yaml, or it wouldn't get here.
        if release_bypass.has_bypass(live):
            desired["bypass_actors"] = []
        writes += rulesets.update(owner, plan.repo, live, desired)
    return writes


def _changes(plan: _Plan) -> str:
    existing, contexts = set(plan.existing), set(plan.contexts)
    changes = [f"+{c}" for c in sorted(contexts - existing)]
    changes += [f"-{c}" for c in sorted(existing - contexts)]
    if any(map(release_bypass.has_bypass, plan.gates)):
        changes.append("release bypass revoked")
    return ", ".join(changes) or "baseline settings"


async def _reconcile_gate(
    owner: str, plan: _Plan, *, dry_run: bool, verbose: bool
) -> RepoResult:
    places = ["classic"] if plan.classic is not None and plan.gates else []
    places += ["ruleset"] if plan.gates else []
    where = " + ".join(places)
    count = len(plan.contexts)
    unchanged = f"{where}: " if where else ""
    unchanged += f"{count or 'no'} required check{'s' if count != 1 else ''}"
    if verbose and plan.contexts:
        unchanged += f": {', '.join(sorted(plan.contexts))}"

    new = plan.classic is None and not plan.gates
    what = f"{' ' if where else ''}{where}: {_changes(plan)}{plan.notes_suffix}"
    return await reconcile_writes(
        plan.repo,
        _gate_writes(owner, plan),
        dry_run=dry_run,
        planned=f"would {'protect' if new else 'update'}{what}",
        applied=f"{'protected' if new else 'updated'}{what}",
        unchanged=unchanged + plan.notes_suffix,
        at_target=not plan.incomplete,
        tag=Tag.NO_GATE if plan.no_gate else None,
    )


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
    writes = await rulesets.stale(owner, repo, wanted)
    replaces = ""
    if plan.classic is not None:
        # Last, so that a rejected ruleset leaves the classic protection in place.
        writes.append(("DELETE", _protection_path(owner, repo), None))
        replaces = ", replacing classic protection"
    return await reconcile_writes(
        repo,
        writes,
        dry_run=dry_run,
        planned=f"would update release rulesets{replaces}",
        applied=f"updated release rulesets{replaces}",
        unchanged=f"release rulesets: {len(plan.contexts)} required checks",
    )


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
        if plan.final:
            return plan.final
        app_id = (release_apps or {}).get(repo.name)
        if app_id is not None:
            return await _reconcile_release(owner, plan, app_id, dry_run=dry_run)
        return await _reconcile_gate(owner, plan, dry_run=dry_run, verbose=verbose)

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

    async def worker(repo: Repo) -> RepoResult:
        path = _protection_path(owner, repo)
        response = await api_raw("GET", path)
        # A private repo whose plan has no branch protection answers 403.
        absent = response.status_code == 404 or (
            repo.is_private and response.status_code == 403
        )
        if not absent:
            raise_for_error(response)
        return await reconcile_writes(
            repo,
            [] if absent else [("DELETE", path, None)],
            dry_run=dry_run,
            planned="would remove protection (excluded)",
            applied="removed protection (excluded)",
            unchanged="already unprotected (excluded)",
            tag=None if absent else Tag.UNPROTECTED,
        )

    return worker
