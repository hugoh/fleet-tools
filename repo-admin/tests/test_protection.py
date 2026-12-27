import asyncio

import protection
import pytest
from helpers import PRIVATE_REPO, REPO, _FakeResponse, _FakeResponseWithJson
from lib import GhError, Status

# ---------------------------------------------------------------------------
# protection sync
# ---------------------------------------------------------------------------


def _run(name, conclusion, app_slug="github-actions", suite=1):
    return {
        "name": name,
        "conclusion": conclusion,
        "app": {"slug": app_slug},
        "check_suite": {"id": suite},
    }


def _protection_state(*, contexts=("build", "test"), **overrides):
    state = {
        "required_status_checks": {"contexts": list(contexts), "strict": True},
        "enforce_admins": {"enabled": True},
        "allow_force_pushes": {"enabled": False},
        "allow_deletions": {"enabled": False},
        "required_pull_request_reviews": {"required_approving_review_count": 0},
    }
    state.update(overrides)
    return state


def test_branch_protection_up_to_date_matches_baseline():
    current = _protection_state(contexts=["build", "test"])
    assert protection.branch_protection_up_to_date(current, ["test", "build"]) is True


def test_branch_protection_up_to_date_false_when_contexts_differ():
    current = _protection_state(contexts=["build"])
    assert protection.branch_protection_up_to_date(current, ["test", "build"]) is False


def test_branch_protection_up_to_date_false_when_unprotected():
    assert protection.branch_protection_up_to_date(None, ["build"]) is False


def test_branch_protection_payload():
    payload = protection.branch_protection_payload(["build", "test"])
    assert payload == {
        "required_status_checks": {"strict": True, "contexts": ["build", "test"]},
        "enforce_admins": True,
        "required_pull_request_reviews": {"required_approving_review_count": 0},
        "restrictions": None,
        "allow_force_pushes": False,
        "allow_deletions": False,
    }


def test_branch_protection_payload_no_contexts_omits_required_status_checks():
    payload = protection.branch_protection_payload([])
    assert payload["required_status_checks"] is None
    assert payload["enforce_admins"] is True
    assert payload["allow_force_pushes"] is False
    assert payload["allow_deletions"] is False


def test_branch_protection_up_to_date_true_with_no_contexts_and_none_required():
    current = _protection_state(required_status_checks=None)
    assert protection.branch_protection_up_to_date(current, []) is True


def _branch_protection_worker(
    monkeypatch,
    *,
    dry_run,
    shas=(),
    contexts=(),
    current=None,
    status_code=200,
    track_calls=False,
    clear_stale_checks=False,
    repo_rulesets=(),
    org_rulesets=(),
    reported=(),
    ignored_checks=None,
    verbose=False,
):
    async def fake_shas(owner, name):
        return list(shas)

    if current is not None:

        class _ProtectionResponse(_FakeResponse):
            def json(self):
                return current

        response = _ProtectionResponse(status_code)
    else:
        response = _FakeResponse(status_code)

    calls = [] if track_calls else None

    async def fake_api_raw(method, *a, **k):
        if calls is not None:
            calls.append(method)
        return response

    async def fake_docs(owner, name, ref):
        return []

    async def fake_check_runs(owner, name, sha):
        return [_run(check, "success") for check in reported]

    async def fake_rulesets(owner, name, default_branch):
        return list(repo_rulesets), list(org_rulesets)

    monkeypatch.setattr(protection, "_recent_pr_head_shas", fake_shas)
    monkeypatch.setattr(protection, "required_checks", lambda docs: list(contexts))
    monkeypatch.setattr(protection, "_workflow_docs", fake_docs)
    monkeypatch.setattr(protection, "_matching_rulesets", fake_rulesets)
    monkeypatch.setattr(protection, "_github_actions_check_runs", fake_check_runs)
    monkeypatch.setattr(protection, "api_raw", fake_api_raw)
    worker = protection.make_branch_protection_worker(
        owner="hugoh",
        dry_run=dry_run,
        clear_stale_checks=clear_stale_checks,
        ignored_checks=ignored_checks,
        verbose=verbose,
    )
    return (worker, calls) if track_calls else worker


async def test_branch_protection_worker_dry_run_ok_when_no_prs(monkeypatch):
    worker = _branch_protection_worker(monkeypatch, dry_run=True, status_code=404)
    result = await worker(REPO)
    assert result.status == Status.OK
    assert result.line == f"{'repo':<30} would protect: baseline settings; no gate job"


async def test_branch_protection_worker_apply_ok_when_no_prs_yet(monkeypatch):
    async def fake_shas(owner, name):
        return []

    calls = []

    async def fake_api_raw(method, *a, **k):
        calls.append(method)
        return _FakeResponse(404) if method == "GET" else _FakeResponse(200)

    monkeypatch.setattr(protection, "_recent_pr_head_shas", fake_shas)
    monkeypatch.setattr(protection, "api_raw", fake_api_raw)
    worker = protection.make_branch_protection_worker(owner="hugoh", dry_run=False)
    result = await worker(REPO)
    assert result.status == Status.OK
    assert result.tag is None
    assert result.line == f"{'repo':<30} protected: baseline settings; no gate job"
    assert "PUT" in calls


async def test_branch_protection_worker_dry_run_limited_unchanged_when_plan_gated(
    monkeypatch,
):
    worker = _branch_protection_worker(
        monkeypatch, dry_run=True, shas=["sha"], contexts=[], status_code=403
    )
    result = await worker(REPO)
    assert result.status == Status.LIMITED_UNCHANGED
    assert result.line == (
        f"{'repo':<30} unchanged: private repo, plan disallows protection"
    )


async def test_branch_protection_worker_apply_limited_unchanged_when_plan_gated(
    monkeypatch,
):
    worker = _branch_protection_worker(
        monkeypatch, dry_run=False, shas=["sha"], contexts=[], status_code=403
    )
    result = await worker(REPO)
    assert result.status == Status.LIMITED_UNCHANGED
    assert result.line == (
        f"{'repo':<30} unchanged: private repo, plan disallows protection"
    )


async def test_branch_protection_worker_dry_run_unchanged_line(monkeypatch):
    worker = _branch_protection_worker(
        monkeypatch,
        dry_run=True,
        shas=["sha"],
        contexts=["build", "test"],
        current=_protection_state(contexts=["build", "test"]),
    )
    result = await worker(REPO)
    assert result.status == Status.UNCHANGED
    assert result.line == f"{'repo':<30} unchanged: 2 required checks"


async def test_branch_protection_worker_verbose_lists_the_required_checks(
    monkeypatch,
):
    worker = _branch_protection_worker(
        monkeypatch,
        dry_run=True,
        shas=["sha"],
        contexts=["hk / lint", "ci-gate"],
        current=_protection_state(contexts=["hk / lint", "ci-gate"]),
        verbose=True,
    )
    result = await worker(REPO)
    assert result.line == (
        f"{'repo':<30} unchanged: 2 required checks: ci-gate, hk / lint"
    )


async def test_branch_protection_worker_ignored_check_is_not_required(monkeypatch):
    worker = _branch_protection_worker(
        monkeypatch,
        dry_run=True,
        shas=["sha"],
        contexts=["hk / lint", "update-behind-prs"],
        current=_protection_state(contexts=["hk / lint"]),
        ignored_checks={"repo": {"update-behind-prs"}},
    )
    result = await worker(REPO)
    assert result.status == Status.UNCHANGED
    assert result.line == f"{'repo':<30} unchanged: 1 required check"


async def test_branch_protection_worker_drops_ignored_check_already_required(
    monkeypatch,
):
    worker = _branch_protection_worker(
        monkeypatch,
        dry_run=True,
        shas=["sha"],
        contexts=["hk / lint", "update-behind-prs"],
        current=_protection_state(contexts=["hk / lint", "update-behind-prs"]),
        ignored_checks={"repo": {"update-behind-prs"}},
    )
    result = await worker(REPO)
    assert result.status == Status.OK
    assert result.line == f"{'repo':<30} would update: -update-behind-prs"


async def test_branch_protection_worker_ignore_list_is_per_repo(monkeypatch):
    worker = _branch_protection_worker(
        monkeypatch,
        dry_run=True,
        shas=["sha"],
        contexts=["hk / lint", "update-behind-prs"],
        current=_protection_state(contexts=["hk / lint"]),
        ignored_checks={"other-repo": {"update-behind-prs"}},
    )
    result = await worker(REPO)
    assert result.line == f"{'repo':<30} would update: +update-behind-prs"


async def test_branch_protection_worker_dry_run_shows_old_contexts(monkeypatch):
    worker = _branch_protection_worker(
        monkeypatch,
        dry_run=True,
        shas=["sha"],
        contexts=["build", "test"],
        current=_protection_state(contexts=["build"]),
    )
    result = await worker(REPO)
    assert result.status == Status.OK
    assert result.line == (f"{'repo':<30} would update: +test")


async def test_branch_protection_worker_keeps_checks_when_sampling_yields_none(
    monkeypatch,
):
    worker = _branch_protection_worker(
        monkeypatch,
        dry_run=True,
        shas=["eba79c"],
        contexts=[],
        current=_protection_state(contexts=["check", "lychee"]),
    )
    result = await worker(REPO)
    assert result.status == Status.LIMITED_UNCHANGED
    assert "kept existing" in result.line
    assert "would update" not in result.line
    assert "eba79c" not in result.line


async def test_branch_protection_worker_apply_keeps_stale_checks_without_put(
    monkeypatch,
):
    worker, calls = _branch_protection_worker(
        monkeypatch,
        dry_run=False,
        shas=["eba79c"],
        contexts=[],
        current=_protection_state(contexts=["check", "lychee"]),
        track_calls=True,
    )
    result = await worker(REPO)
    assert result.status == Status.LIMITED_UNCHANGED
    assert "PUT" not in calls


async def test_branch_protection_worker_clears_stale_checks_when_opted_in(monkeypatch):
    worker = _branch_protection_worker(
        monkeypatch,
        dry_run=True,
        shas=["eba79c"],
        contexts=[],
        current=_protection_state(contexts=["check", "lychee"]),
        clear_stale_checks=True,
    )
    result = await worker(REPO)
    assert result.status == Status.OK
    assert result.line == f"{'repo':<30} would update: -check, -lychee; no gate job"


async def test_branch_protection_worker_apply_unchanged_when_already_protected(
    monkeypatch,
):
    worker, calls = _branch_protection_worker(
        monkeypatch,
        dry_run=False,
        shas=["sha"],
        contexts=["build", "test"],
        current=_protection_state(contexts=["build", "test"]),
        track_calls=True,
    )
    result = await worker(REPO)
    assert result.status == Status.UNCHANGED
    assert result.line == f"{'repo':<30} unchanged: 2 required checks"
    assert result.tag is None
    assert "PUT" not in calls


async def test_branch_protection_worker_apply_ok_when_updating_from_stale_state(
    monkeypatch,
):
    worker = _branch_protection_worker(
        monkeypatch,
        dry_run=False,
        shas=["sha"],
        contexts=["build", "test"],
        current=_protection_state(contexts=["build"]),
    )
    result = await worker(REPO)
    assert result.status == Status.OK
    assert result.line == f"{'repo':<30} updated: +test"
    assert result.tag is None


# ---------------------------------------------------------------------------
# protection sync -- unprotecting excluded repos
#
# A repo added to branch-protection-exclude.yaml after already being
# protected (e.g. before the config existed) must have that protection
# actively removed -- excluding a repo from the "apply" list alone leaves
# whatever protection it already has in place forever, since nothing else
# ever calls the API to remove it.
# ---------------------------------------------------------------------------


async def test_a_repo_without_pull_requests_gets_its_gate_required(monkeypatch):
    worker = _branch_protection_worker(
        monkeypatch, dry_run=True, contexts=["ci-gate"], status_code=404
    )
    result = await worker(REPO)
    assert result.status == Status.OK
    assert result.line.endswith("would protect: +ci-gate")


async def test_a_check_no_recent_pull_request_reported_is_held_back(monkeypatch):
    worker = _branch_protection_worker(
        monkeypatch,
        dry_run=True,
        contexts=["ci-gate"],
        shas=["old"],
        reported=["hk / lint"],
        current=_protection_state(contexts=["hk / lint"]),
    )
    result = await worker(REPO)
    assert result.status == Status.LIMITED_UNCHANGED
    assert "1 required check; held back ci-gate" in result.line


async def test_a_reported_gate_replaces_the_checks_required_before(monkeypatch):
    worker = _branch_protection_worker(
        monkeypatch,
        dry_run=True,
        contexts=["ci-gate"],
        shas=["new"],
        reported=["hk / lint", "ci-gate"],
        current=_protection_state(contexts=["hk / lint", "release / release"]),
    )
    result = await worker(REPO)
    assert result.status == Status.OK
    assert "+ci-gate, -hk / lint, -release / release" in result.line


async def test_pull_requests_whose_check_runs_expired_hold_nothing_back(monkeypatch):
    worker = _branch_protection_worker(
        monkeypatch, dry_run=True, contexts=["ci-gate"], shas=["old"], status_code=404
    )
    assert "+ci-gate" in (await worker(REPO)).line


async def test_checks_kept_without_a_gate_are_tagged(monkeypatch):
    worker = _branch_protection_worker(
        monkeypatch, dry_run=True, current=_protection_state(contexts=["hk / lint"])
    )
    assert (await worker(REPO)).tag is protection.Tag.NO_GATE


async def test_only_github_actions_check_runs_count_as_reported(monkeypatch):
    async def fake_api_json(method, path, **k):
        return {
            "check_runs": [
                _run("ci-gate", "success"),
                _run("Codecov", "success", app_slug="codecov"),
            ]
        }

    monkeypatch.setattr(protection, "api_json", fake_api_json)
    runs = await protection._github_actions_check_runs("hugoh", "repo", "sha")
    assert [run["name"] for run in runs] == ["ci-gate"]


def _branch_unprotect_worker(monkeypatch, *, dry_run, status_code, track_calls=False):
    response = _FakeResponse(status_code)
    calls = [] if track_calls else None

    async def fake_api_raw(method, *a, **k):
        if calls is not None:
            calls.append(method)
        return response

    monkeypatch.setattr(protection, "api_raw", fake_api_raw)
    worker = protection.make_branch_unprotect_worker(owner="hugoh", dry_run=dry_run)
    return (worker, calls) if track_calls else worker


async def test_branch_unprotect_worker_removes_existing_protection(monkeypatch):
    worker, calls = _branch_unprotect_worker(
        monkeypatch, dry_run=False, status_code=200, track_calls=True
    )
    result = await worker(REPO)
    assert result.status == Status.OK
    assert result.tag == protection.Tag.UNPROTECTED
    assert "removed protection" in result.line
    assert calls == ["GET", "DELETE"]


async def test_branch_unprotect_worker_dry_run_does_not_delete(monkeypatch):
    worker, calls = _branch_unprotect_worker(
        monkeypatch, dry_run=True, status_code=200, track_calls=True
    )
    result = await worker(REPO)
    assert result.status == Status.OK
    assert result.tag == protection.Tag.UNPROTECTED
    assert "would remove protection" in result.line
    assert calls == ["GET"]


async def test_branch_unprotect_worker_leaves_a_plan_gated_private_repo(monkeypatch):
    worker = _branch_unprotect_worker(monkeypatch, dry_run=False, status_code=403)
    assert (await worker(PRIVATE_REPO)).status == Status.UNCHANGED


async def test_branch_unprotect_worker_already_unprotected_is_unchanged(monkeypatch):
    worker, calls = _branch_unprotect_worker(
        monkeypatch, dry_run=False, status_code=404, track_calls=True
    )
    result = await worker(REPO)
    assert result.status == Status.UNCHANGED
    assert result.tag is None
    assert calls == ["GET"]


# ---------------------------------------------------------------------------
# protection sync -- reusable-workflow recognition (signal 2)
# ---------------------------------------------------------------------------


async def test_workflow_docs_skips_files_it_cannot_parse(monkeypatch):
    async def fake_api_raw(method, path, **kwargs):
        names = ("binary.yml", "broken.yml", "ok.yml")
        return _FakeResponseWithJson(200, [{"name": n, "type": "file"} for n in names])

    async def fake_file_text(owner, repo, path, *, ref):
        if path.endswith("binary.yml"):
            raise ValueError("no text content")
        return "a: [" if path.endswith("broken.yml") else "jobs: {}"

    monkeypatch.setattr(protection, "api_raw", fake_api_raw)
    monkeypatch.setattr(protection, "file_text", fake_file_text)
    assert await protection._workflow_docs("hugoh", "r", "main") == [{"jobs": {}}]


async def test_workflow_docs_does_not_hide_a_failed_request(monkeypatch):
    async def fake_api_raw(method, path, **kwargs):
        return _FakeResponseWithJson(200, [{"name": "ci.yml", "type": "file"}])

    async def fake_file_text(owner, repo, path, *, ref):
        raise GhError("down", status_code=500)

    monkeypatch.setattr(protection, "api_raw", fake_api_raw)
    monkeypatch.setattr(protection, "file_text", fake_file_text)
    with pytest.raises(GhError, match="down"):
        await protection._workflow_docs("hugoh", "r", "main")


async def test_workflow_docs_empty_when_no_workflows_dir(monkeypatch):
    async def fake_api_raw(method, path, **kwargs):
        return _FakeResponse(404)

    monkeypatch.setattr(protection, "api_raw", fake_api_raw)
    assert await protection._workflow_docs("hugoh", "r", "main") == []


# ---------------------------------------------------------------------------
# protection sync -- ChecksTarget / ruleset helpers
# ---------------------------------------------------------------------------


def _checks_rule(contexts, *, strict=True, integration=None):
    return {
        "type": "required_status_checks",
        "parameters": {
            "strict_required_status_checks_policy": strict,
            "required_status_checks": [
                {
                    "context": c,
                    **({"integration_id": integration} if integration else {}),
                }
                for c in contexts
            ],
        },
    }


def _ruleset(contexts=("hk / lint",), *, rid=1, enforcement="active", **over):
    rs = {
        "id": rid,
        "name": "main-protection",
        "target": "branch",
        "enforcement": enforcement,
        "source_type": "Repository",
        "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}},
        "rules": [
            {"type": "pull_request"},
            _checks_rule(contexts),
            {"type": "deletion"},
        ],
        "bypass_actors": [
            {"actor_id": 5, "actor_type": "Integration", "bypass_mode": "pull_request"}
        ],
    }
    rs.update(over)
    return rs


def test_checks_target_current_contexts_union():
    classic = {"required_status_checks": {"contexts": ["a"], "strict": True}}
    target = protection.ChecksTarget(
        classic=classic, repo_rulesets=[_ruleset(["b", "c"])]
    )
    assert target.mechanism == "both"
    assert target.current_contexts() == ["a", "b", "c"]


def test_checks_target_mechanism_ruleset_only():
    target = protection.ChecksTarget(classic=None, repo_rulesets=[_ruleset()])
    assert target.mechanism == "ruleset"
    assert target.current_contexts() == ["hk / lint"]


def test_ruleset_ref_matches():
    m = protection._ruleset_ref_matches
    assert m({"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}}, "main")
    assert m({"ref_name": {"include": ["~ALL"]}}, "trunk")
    assert m({"ref_name": {"include": ["refs/heads/main"]}}, "main")
    assert not m({"ref_name": {"include": ["refs/heads/release/*"]}}, "main")
    assert not m(
        {"ref_name": {"include": ["~ALL"], "exclude": ["refs/heads/main"]}}, "main"
    )


def test_ruleset_checks_payload_round_trips_everything_else():
    ruleset = _ruleset(["check"], integration=None)
    payload = protection.ruleset_checks_payload(ruleset, ["hk / lint"])
    assert set(payload) == {
        "name",
        "target",
        "enforcement",
        "conditions",
        "rules",
        "bypass_actors",
    }
    assert payload["bypass_actors"] == ruleset["bypass_actors"]
    assert payload["conditions"] == ruleset["conditions"]
    rule_types = [r["type"] for r in payload["rules"]]
    assert rule_types == ["pull_request", "required_status_checks", "deletion"]
    checks_rule = payload["rules"][1]["parameters"]
    assert checks_rule["required_status_checks"] == [
        {"context": "hk / lint", "integration_id": protection.GITHUB_ACTIONS_APP_ID}
    ]
    assert checks_rule["strict_required_status_checks_policy"] is True


def test_ruleset_checks_payload_preserves_null_integration_when_set_unchanged():
    ruleset = _ruleset(["hk / lint"], integration=None)
    payload = protection.ruleset_checks_payload(ruleset, ["hk / lint"])
    assert payload["rules"][1]["parameters"]["required_status_checks"] == [
        {"context": "hk / lint"}
    ]


def test_checks_target_up_to_date_ruleset():
    target = protection.ChecksTarget(
        classic=None, repo_rulesets=[_ruleset(["hk / lint"])]
    )
    assert protection.checks_target_up_to_date(target, ["hk / lint"]) is True
    assert protection.checks_target_up_to_date(target, ["check"]) is False


# ---------------------------------------------------------------------------
# protection sync -- ruleset worker
# ---------------------------------------------------------------------------


def _patch_branch_protection_lookups(monkeypatch, *, contexts, matching_rulesets=()):
    async def fake_shas(owner, name):
        return []

    async def fake_docs(owner, name, ref):
        return []

    async def fake_rulesets(owner, name, default_branch):
        return list(matching_rulesets), []

    monkeypatch.setattr(protection, "_recent_pr_head_shas", fake_shas)
    monkeypatch.setattr(protection, "required_checks", lambda docs: list(contexts))
    monkeypatch.setattr(protection, "_workflow_docs", fake_docs)
    monkeypatch.setattr(protection, "_matching_rulesets", fake_rulesets)


def _ruleset_worker(monkeypatch, *, dry_run, contexts, repo_rulesets, classic_code=404):
    calls = []
    _patch_branch_protection_lookups(
        monkeypatch, contexts=contexts, matching_rulesets=repo_rulesets
    )

    async def fake_api_raw(method, path, **kwargs):
        calls.append((method, path, kwargs.get("json")))
        if path.endswith("/protection"):
            return _FakeResponse(classic_code)
        return _FakeResponse(200)

    monkeypatch.setattr(protection, "api_raw", fake_api_raw)
    worker = protection.make_branch_protection_worker(owner="hugoh", dry_run=dry_run)
    return worker, calls


async def test_ruleset_worker_dry_run_reports_would_update_without_put(monkeypatch):
    worker, calls = _ruleset_worker(
        monkeypatch,
        dry_run=True,
        contexts=["hk / lint"],
        repo_rulesets=[_ruleset(["check"])],
    )
    result = await worker(REPO)
    assert result.status == Status.OK
    assert "would update ruleset: +hk / lint, -check" in result.line
    assert not any(m == "PUT" for m, _p, _j in calls)


async def test_ruleset_worker_apply_puts_full_round_tripped_body(monkeypatch):
    ruleset = _ruleset(["check"])
    worker, calls = _ruleset_worker(
        monkeypatch, dry_run=False, contexts=["hk / lint"], repo_rulesets=[ruleset]
    )
    result = await worker(REPO)
    assert result.tag is None
    put = [c for c in calls if c[0] == "PUT"]
    assert len(put) == 1
    _method, path, body = put[0]
    assert path == "/repos/hugoh/repo/rulesets/1"
    assert body["bypass_actors"] == ruleset["bypass_actors"]
    assert body["rules"][1]["parameters"]["required_status_checks"] == [
        {"context": "hk / lint", "integration_id": protection.GITHUB_ACTIONS_APP_ID}
    ]


async def test_ruleset_worker_evaluate_mode_is_limited(monkeypatch):
    worker, _calls = _ruleset_worker(
        monkeypatch,
        dry_run=False,
        contexts=["hk / lint"],
        repo_rulesets=[_ruleset(["check"], enforcement="evaluate")],
    )
    result = await worker(REPO)
    assert result.status == Status.LIMITED
    assert result.tag == protection.Tag.ATTENTION
    assert "evaluate mode" in result.line


async def test_ruleset_worker_multiple_rulesets_reports_and_skips(monkeypatch):
    worker, calls = _ruleset_worker(
        monkeypatch,
        dry_run=False,
        contexts=["hk / lint"],
        repo_rulesets=[_ruleset(["check"], rid=1), _ruleset(["check"], rid=2)],
    )
    result = await worker(REPO)
    assert result.status == Status.LIMITED_UNCHANGED
    assert result.tag == protection.Tag.ATTENTION
    assert "multiple rulesets enforce checks (1, 2)" in result.line
    assert not any(m == "PUT" for m, _p, _j in calls)


async def test_both_mechanism_writes_classic_and_ruleset(monkeypatch):
    worker, calls = _ruleset_worker(
        monkeypatch,
        dry_run=False,
        contexts=["hk / lint"],
        repo_rulesets=[_ruleset(["hk / lint"])],
        classic_code=200,
    )
    # classic GET returns 200 with empty body -> not up to date -> both PUTs
    result = await worker(REPO)
    assert result.tag is None
    puts = [p for m, p, _j in calls if m == "PUT"]
    assert any(p.endswith("/protection") for p in puts)
    assert any(p == "/repos/hugoh/repo/rulesets/1" for p in puts)


# ---------------------------------------------------------------------------
# protection sync -- ruleset fallback for plan-gated private repos
# ---------------------------------------------------------------------------


def test_new_ruleset_payload_shape():
    payload = protection.new_ruleset_payload("main", ["hk / lint", "build"])
    assert payload["name"] == protection.MANAGED_RULESET_NAME
    assert payload["target"] == "branch"
    assert payload["enforcement"] == "active"
    assert payload["conditions"]["ref_name"]["include"] == ["~DEFAULT_BRANCH"]
    assert [r["type"] for r in payload["rules"]] == [
        "pull_request",
        "required_status_checks",
        "non_fast_forward",
        "deletion",
    ]
    assert payload["rules"][0]["parameters"]["required_approving_review_count"] == 0
    checks = payload["rules"][1]["parameters"]
    assert checks["strict_required_status_checks_policy"] is True
    assert checks["required_status_checks"] == [
        {"context": "build", "integration_id": protection.GITHUB_ACTIONS_APP_ID},
        {"context": "hk / lint", "integration_id": protection.GITHUB_ACTIONS_APP_ID},
    ]
    assert payload["bypass_actors"] == [
        {
            "actor_type": "RepositoryRole",
            "actor_id": protection.REPO_ADMIN_ROLE_ID,
            "bypass_mode": "always",
        }
    ]


def test_new_ruleset_payload_no_contexts_omits_checks_rule():
    payload = protection.new_ruleset_payload("main", [])
    assert [r["type"] for r in payload["rules"]] == [
        "pull_request",
        "non_fast_forward",
        "deletion",
    ]


def _plan_gated_ruleset_worker(
    monkeypatch,
    *,
    dry_run,
    contexts=("hk / lint",),
    ruleset_listing=(),
    ruleset_list_status=200,
    matching=(),
):
    calls = []
    _patch_branch_protection_lookups(
        monkeypatch, contexts=contexts, matching_rulesets=matching
    )

    async def fake_api_raw(method, path, **kwargs):
        calls.append((method, path, kwargs.get("json")))
        if path.endswith("/protection"):
            return _FakeResponse(403)
        if method == "GET" and path.endswith("/rulesets"):
            if ruleset_list_status != 200:
                return _FakeResponse(ruleset_list_status)
            return _FakeResponseWithJson(200, list(ruleset_listing))
        return _FakeResponse(200)

    monkeypatch.setattr(protection, "api_raw", fake_api_raw)
    worker = protection.make_branch_protection_worker(owner="hugoh", dry_run=dry_run)
    return worker, calls


async def test_plan_gated_worker_creates_ruleset_when_contexts_sampled(monkeypatch):
    worker, calls = _plan_gated_ruleset_worker(
        monkeypatch, dry_run=False, contexts=["hk / lint"]
    )
    result = await worker(REPO)
    assert result.status == Status.OK
    assert result.tag is None
    posts = [c for c in calls if c[0] == "POST"]
    assert len(posts) == 1
    _method, path, body = posts[0]
    assert path == "/repos/hugoh/repo/rulesets"
    assert [r["type"] for r in body["rules"]] == [
        "pull_request",
        "required_status_checks",
        "non_fast_forward",
        "deletion",
    ]
    assert body["bypass_actors"][0]["actor_type"] == "RepositoryRole"
    assert "created ruleset: +hk / lint" in result.line


async def test_plan_gated_worker_dry_run_reports_would_create_no_post(monkeypatch):
    worker, calls = _plan_gated_ruleset_worker(
        monkeypatch, dry_run=True, contexts=["hk / lint"]
    )
    result = await worker(REPO)
    assert result.status == Status.OK
    assert "would create ruleset: +hk / lint" in result.line
    assert not any(m == "POST" for m, _p, _j in calls)


async def test_plan_gated_worker_reports_skip_when_rulesets_also_plan_gated(
    monkeypatch,
):
    # A private repo on a plan without branch protection also can't create
    # repository rulesets -- GET /rulesets 403s. Dry-run must say so, not
    # promise "would create ruleset" (which apply then can't deliver).
    worker, calls = _plan_gated_ruleset_worker(
        monkeypatch, dry_run=True, contexts=["hk / lint"], ruleset_list_status=403
    )
    result = await worker(REPO)
    assert result.status == Status.LIMITED_UNCHANGED
    assert result.status == Status.LIMITED_UNCHANGED
    assert "plan disallows protection" in result.line
    assert "would create ruleset" not in result.line
    assert not any(m == "POST" for m, _p, _j in calls)


async def test_plan_gated_worker_apply_skips_when_rulesets_also_plan_gated(monkeypatch):
    worker, calls = _plan_gated_ruleset_worker(
        monkeypatch, dry_run=False, contexts=["hk / lint"], ruleset_list_status=403
    )
    result = await worker(REPO)
    assert result.status == Status.LIMITED_UNCHANGED
    assert not any(m == "POST" for m, _p, _j in calls)


async def test_plan_gated_worker_still_skips_when_no_contexts(monkeypatch):
    worker, calls = _plan_gated_ruleset_worker(monkeypatch, dry_run=False, contexts=[])
    result = await worker(REPO)
    assert result.status == Status.LIMITED_UNCHANGED
    assert result.status == Status.LIMITED_UNCHANGED
    assert "plan disallows protection" in result.line
    assert not any(m == "POST" for m, _p, _j in calls)


async def test_plan_gated_worker_idempotent_once_ruleset_exists(monkeypatch):
    worker, calls = _plan_gated_ruleset_worker(
        monkeypatch,
        dry_run=False,
        contexts=["hk / lint"],
        matching=[_ruleset(["hk / lint"])],
    )
    result = await worker(REPO)
    assert result.status == Status.UNCHANGED
    assert not any(m in ("POST", "PUT") for m, _p, _j in calls)


async def test_plan_gated_worker_manual_attention_when_plain_branch_ruleset_exists(
    monkeypatch,
):
    worker, calls = _plan_gated_ruleset_worker(
        monkeypatch,
        dry_run=False,
        contexts=["hk / lint"],
        ruleset_listing=[{"id": 9, "enforcement": "active"}],
    )
    result = await worker(REPO)
    assert result.status == Status.LIMITED_UNCHANGED
    assert result.tag == protection.Tag.ATTENTION
    assert not any(m == "POST" for m, _p, _j in calls)


async def test_ruleset_worker_dry_run_multiple_rulesets_is_tagged(monkeypatch):
    worker, _calls = _ruleset_worker(
        monkeypatch,
        dry_run=True,
        contexts=["hk / lint"],
        repo_rulesets=[_ruleset(["check"], rid=1), _ruleset(["check"], rid=2)],
    )
    result = await worker(REPO)
    assert result.tag == protection.Tag.ATTENTION


async def test_branch_protection_worker_fetches_workflow_files_once(monkeypatch):
    fetches = []

    async def counting_docs(owner, name, ref):
        fetches.append(ref)
        return []

    worker = _branch_protection_worker(
        monkeypatch,
        dry_run=True,
        shas=["sha"],
        contexts=["build"],
        current=_protection_state(contexts=["build"]),
    )
    monkeypatch.setattr(protection, "_workflow_docs", counting_docs)
    await worker(REPO)
    assert fetches == ["main"]


async def test_branch_protection_worker_keeps_existing_checks_when_repo_has_no_prs(
    monkeypatch,
):
    worker, calls = _branch_protection_worker(
        monkeypatch,
        dry_run=False,
        shas=[],
        current=_protection_state(contexts=["check"]),
        track_calls=True,
    )
    result = await worker(REPO)
    assert result.status == Status.LIMITED_UNCHANGED
    assert "no gate job" in result.line
    assert "PUT" not in calls


async def test_worker_records_the_audit_with_the_contexts_it_decided_on(monkeypatch):
    async def fake_shas(owner, name):
        return []

    async def fake_api_raw(method, *a, **k):
        return _FakeResponse(404) if method == "GET" else _FakeResponse(200)

    seen = {}

    async def fake_audit(owner, repo, plan, ignored):
        seen["required"] = plan.contexts
        return protection.RepoAudit(ungated=["release"])

    monkeypatch.setattr(protection, "_recent_pr_head_shas", fake_shas)
    monkeypatch.setattr(protection, "api_raw", fake_api_raw)
    monkeypatch.setattr(protection, "audit_repo", fake_audit)
    audits = {}
    worker = protection.make_branch_protection_worker(
        owner="hugoh", dry_run=True, audit=audits
    )
    await worker(REPO)
    assert audits == {"repo": protection.RepoAudit(ungated=["release"])}
    assert seen["required"] == []


async def test_a_failing_audit_does_not_fail_the_sync(monkeypatch):
    async def fake_shas(owner, name):
        return []

    async def fake_api_raw(method, *a, **k):
        return _FakeResponse(404) if method == "GET" else _FakeResponse(200)

    async def broken_audit(owner, repo, plan, ignored):
        raise protection.GhError("boom", status_code=500)

    monkeypatch.setattr(protection, "_recent_pr_head_shas", fake_shas)
    monkeypatch.setattr(protection, "api_raw", fake_api_raw)
    monkeypatch.setattr(protection, "audit_repo", broken_audit)
    audits = {}
    worker = protection.make_branch_protection_worker(
        owner="hugoh", dry_run=True, audit=audits
    )
    result = await worker(REPO)
    assert result.status == Status.OK
    assert audits == {}


def _pull(sha, *, state="open", merged_at=None):
    return {"head": {"sha": sha}, "state": state, "merged_at": merged_at}


async def test_recent_pr_head_shas_skips_closed_unmerged_prs(monkeypatch):
    pulls = [
        _pull("abandoned", state="closed"),
        _pull("merged", state="closed", merged_at="2026-11-22T17:04:04Z"),
        _pull("open"),
    ]

    async def fake_api_json(method, path, **kwargs):
        return pulls

    monkeypatch.setattr(protection, "api_json", fake_api_json)
    assert await protection._recent_pr_head_shas("hugoh", "upd") == ["merged", "open"]


async def test_recent_pr_head_shas_looks_past_abandoned_prs_to_fill_the_sample(
    monkeypatch,
):
    pulls = [_pull(f"abandoned-{i}", state="closed") for i in range(10)] + [
        _pull(f"merged-{i}", state="closed", merged_at="2026-11-22T00:00:00Z")
        for i in range(8)
    ]
    seen = {}

    async def fake_api_json(method, path, **kwargs):
        seen.update(kwargs["params"])
        return pulls[: int(kwargs["params"]["per_page"])]

    monkeypatch.setattr(protection, "api_json", fake_api_json)
    shas = await protection._recent_pr_head_shas("hugoh", "upd")
    assert shas == [f"merged-{i}" for i in range(5)]
    assert int(seen["per_page"]) >= 15


class _Concurrency:
    """Wraps a fake so a test can see how many calls overlapped."""

    def __init__(self, fake):
        self._fake = fake
        self._in_flight = 0
        self.peak = 0

    async def __call__(self, *args, **kwargs):
        self._in_flight += 1
        self.peak = max(self.peak, self._in_flight)
        try:
            await asyncio.sleep(0)
            return await self._fake(*args, **kwargs)
        finally:
            self._in_flight -= 1


async def test_workflow_docs_fetches_files_concurrently(monkeypatch):
    async def fake_api_raw(method, path, **kwargs):
        return _FakeResponseWithJson(
            200,
            [
                {"name": "a.yml", "type": "file"},
                {"name": "b.yml", "type": "file"},
                {"name": "c.yml", "type": "file"},
            ],
        )

    async def fake_file_text(owner, repo, path, *, ref):
        return "jobs: {}"

    tracked = _Concurrency(fake_file_text)
    monkeypatch.setattr(protection, "api_raw", fake_api_raw)
    monkeypatch.setattr(protection, "file_text", tracked)
    assert len(await protection._workflow_docs("hugoh", "repo", "main")) == 3
    assert tracked.peak == 3


async def test_audit_repo_reads_its_sources_concurrently(monkeypatch):
    async def fake_api_json(method, path, **k):
        return {"workflow_runs": [], "workflows": []}

    tracked = _Concurrency(fake_api_json)
    monkeypatch.setattr(protection, "api_json", tracked)
    plan = protection._Plan(REPO, protection.ChecksTarget(None), [], [])
    await protection.audit_repo("hugoh", REPO, plan)
    assert tracked.peak == 2


@pytest.mark.parametrize(("plan_gated", "unlisted"), [(True, []), (False, ["lint"])])
async def test_jobs_outside_a_gate_are_only_reported_where_a_gate_can_be_required(
    monkeypatch, plan_gated, unlisted
):
    async def fake_api_json(method, path, **k):
        return {"workflow_runs": [], "workflows": []}

    monkeypatch.setattr(protection, "api_json", fake_api_json)
    docs = [{"on": "pull_request", "jobs": {"lint": {}}}]
    target = protection.ChecksTarget(None)
    plan = protection._Plan(REPO, target, [], [], docs, plan_gated=plan_gated)
    assert (await protection.audit_repo("hugoh", REPO, plan)).unlisted == unlisted
