import copy

import lib
import protection
import pytest
import release_bypass
from helpers import REPO, _FakeResponse, _FakeResponseWithJson, patch_api
from lib import Status

APP_ID = 42
CHECKS = ["ci-gate"]


class _Rejectable(_FakeResponseWithJson):
    text = "rejected"


def _desired():
    return release_bypass.rulesets(CHECKS, APP_ID)


def _worker(
    monkeypatch,
    *,
    dry_run=False,
    existing=(),
    classic=True,
    post_code=201,
    contexts=CHECKS,
    released=True,
):
    writes = []
    stored = {i: copy.deepcopy(rs) for i, rs in enumerate(existing, start=1)}

    async def fake_shas(owner, name):
        return []

    async def fake_docs(*a):
        return []

    async def fake_api_raw(method, path, **kwargs):
        if method != "GET":
            writes.append(
                (method, path.removeprefix("/repos/hugoh/repo/"), kwargs.get("json"))
            )
            code = post_code if method == "POST" else 200
            return _Rejectable(code, {"message": "rejected"})
        if path.endswith("/protection"):
            if not classic:
                return _FakeResponse(404)
            return _FakeResponseWithJson(
                200, {"required_status_checks": {"contexts": CHECKS, "strict": True}}
            )
        if path.endswith("/rulesets"):
            return _FakeResponseWithJson(
                200,
                [
                    {"id": i, "name": rs["name"], "enforcement": rs["enforcement"]}
                    for i, rs in stored.items()
                ],
            )
        ruleset_id = int(path.rsplit("/", 1)[1])
        return _FakeResponseWithJson(200, {**stored[ruleset_id], "id": ruleset_id})

    monkeypatch.setattr(protection, "_recent_pr_head_shas", fake_shas)
    monkeypatch.setattr(
        protection, "required_checks", lambda docs, branch: list(contexts)
    )
    monkeypatch.setattr(protection, "_workflow_docs", fake_docs)
    patch_api(monkeypatch, fake_api_raw)
    worker = protection.make_branch_protection_worker(
        "hugoh",
        dry_run,
        release_apps={"repo": APP_ID} if released else {},
    )
    return worker, writes


def test_only_the_merge_gate_has_a_bypass():
    gate, history = _desired()
    assert gate["bypass_actors"] == [
        {"actor_type": "Integration", "actor_id": APP_ID, "bypass_mode": "always"}
    ]
    assert {r["type"] for r in gate["rules"]} == {
        "pull_request",
        "required_status_checks",
    }
    assert history["bypass_actors"] == []
    assert {r["type"] for r in history["rules"]} == {"non_fast_forward", "deletion"}


async def test_creates_both_rulesets_before_removing_classic(monkeypatch):
    worker, writes = _worker(monkeypatch)
    result = await worker(REPO)
    assert result.status == Status.OK
    assert [(m, p) for m, p, _ in writes] == [
        ("POST", "rulesets"),
        ("POST", "rulesets"),
        ("DELETE", "branches/main/protection"),
    ]
    assert [body for _, _, body in writes[:2]] == _desired()


async def test_dry_run_writes_nothing(monkeypatch):
    worker, writes = _worker(monkeypatch, dry_run=True)
    result = await worker(REPO)
    assert "would update release rulesets" in result.line
    assert writes == []


async def test_in_sync_is_unchanged_despite_server_added_fields(monkeypatch):
    existing = _desired()
    existing[0]["rules"][0]["parameters"]["allowed_merge_methods"] = ["squash"]
    existing[0]["node_id"] = "x"
    worker, writes = _worker(monkeypatch, existing=existing, classic=False)
    result = await worker(REPO)
    assert result.status == Status.UNCHANGED
    assert writes == []


async def test_repairs_a_drifted_bypass(monkeypatch):
    existing = _desired()
    existing[1]["bypass_actors"] = [{"actor_type": "RepositoryRole", "actor_id": 5}]
    worker, writes = _worker(monkeypatch, existing=existing, classic=False)
    await worker(REPO)
    assert [(m, p) for m, p, _ in writes] == [("PUT", "rulesets/2")]


@pytest.mark.parametrize("dry_run", [True, False])
async def test_a_repo_dropped_from_the_config_loses_its_bypass(monkeypatch, dry_run):
    worker, writes = _worker(
        monkeypatch,
        existing=_desired(),
        classic=False,
        released=False,
        dry_run=dry_run,
    )
    result = await worker(REPO)
    assert result.status == Status.OK
    assert "release bypass revoked" in result.line
    if dry_run:
        assert writes == []
        return
    [(method, path, body)] = writes
    assert (method, path) == ("PUT", "rulesets/1")
    assert body["bypass_actors"] == []
    assert body["rules"] == _desired()[0]["rules"]


async def test_rejected_ruleset_keeps_classic_protection(monkeypatch):
    worker, writes = _worker(monkeypatch, post_code=422)
    with pytest.raises(lib.GhError):
        await worker(REPO)
    assert not any(m == "DELETE" for m, _, _ in writes)


async def test_refuses_without_required_checks(monkeypatch):
    worker, writes = _worker(monkeypatch, contexts=[], classic=False)
    result = await worker(REPO)
    assert result.tag == protection.Tag.ATTENTION
    assert writes == []


def test_config_maps_each_repo_to_the_app(monkeypatch, tmp_path):
    path = tmp_path / "release-bypass.yaml"
    monkeypatch.setattr(lib, "RELEASE_BYPASS_FILE", path)
    assert lib.default_release_apps() == {}
    path.write_text("app_id: 42\nrepos:\n  - a\n  - b\n")
    assert lib.default_release_apps() == {"a": 42, "b": 42}


async def test_a_repo_without_a_gate_is_reported_as_such(monkeypatch):
    worker, _ = _worker(
        monkeypatch, contexts=[], existing=_desired(), classic=False, dry_run=True
    )
    result = await worker(REPO)
    assert result.tag == protection.Tag.NO_GATE
    assert result.status == Status.LIMITED_UNCHANGED
    assert "no gate job" in result.line


async def test_a_check_held_back_is_named(monkeypatch):
    worker, _ = _worker(monkeypatch, contexts=["ci-gate", "new-gate"], dry_run=True)

    async def reported(*args):
        return [{"name": "ci-gate"}]

    async def shas(*args):
        return ["sha"]

    monkeypatch.setattr(protection, "_github_actions_check_runs", reported)
    monkeypatch.setattr(protection, "_recent_pr_head_shas", shas)
    result = await worker(REPO)
    assert result.status == Status.LIMITED
    assert "held back new-gate" in result.line
