import copy

import lib
import protection
import pytest
import release_bypass
from helpers import REPO, _FakeResponse, _FakeResponseWithJson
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
    immutable=False,
):
    writes = []
    stored = {i: copy.deepcopy(rs) for i, rs in enumerate(existing, start=1)}

    async def fake_shas(owner, name):
        return ["sha"]

    async def fake_contexts(*a, **k):
        return list(contexts)

    async def fake_docs(*a):
        return []

    async def fake_matching(owner, name, default_branch):
        return [rs for rs in stored.values() if protection._ruleset_contexts(rs)], []

    async def fake_base_checks(*a):
        return set()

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
        if path.endswith("/immutable-releases"):
            return _FakeResponseWithJson(200, {"enabled": immutable})
        if path.endswith("/rulesets"):
            return _FakeResponseWithJson(
                200, [{"id": i, "name": rs["name"]} for i, rs in stored.items()]
            )
        return _FakeResponseWithJson(200, stored[int(path.rsplit("/", 1)[1])])

    monkeypatch.setattr(protection, "_recent_pr_head_shas", fake_shas)
    monkeypatch.setattr(protection, "_check_run_contexts", fake_contexts)
    monkeypatch.setattr(protection, "_workflow_docs", fake_docs)
    monkeypatch.setattr(protection, "_matching_rulesets", fake_matching)
    monkeypatch.setattr(protection, "_base_branch_check_names", fake_base_checks)
    monkeypatch.setattr(protection, "api_raw", fake_api_raw)
    monkeypatch.setattr(release_bypass, "api_raw", fake_api_raw)
    worker = protection.make_branch_protection_worker(
        "hugoh",
        dry_run,
        release_apps={"repo": APP_ID},
    )
    return worker, writes


def test_only_the_merge_gate_has_a_bypass():
    gate, history, tags = _desired()
    assert gate["bypass_actors"] == [
        {"actor_type": "Integration", "actor_id": APP_ID, "bypass_mode": "always"}
    ]
    assert {r["type"] for r in gate["rules"]} == {
        "pull_request",
        "required_status_checks",
    }
    assert history["bypass_actors"] == []
    assert {r["type"] for r in history["rules"]} == {"non_fast_forward", "deletion"}
    assert tags["bypass_actors"] == []


def test_tags_can_be_created_but_not_moved_or_deleted():
    tags = _desired()[2]
    assert tags["target"] == "tag"
    assert tags["conditions"]["ref_name"]["include"] == ["~ALL"]
    assert {r["type"] for r in tags["rules"]} == {"update", "deletion"}


async def test_creates_protection_before_removing_classic(monkeypatch):
    worker, writes = _worker(monkeypatch)
    result = await worker(REPO)
    assert result.status == Status.OK
    assert [(m, p) for m, p, _ in writes] == [
        ("POST", "rulesets"),
        ("POST", "rulesets"),
        ("POST", "rulesets"),
        ("PUT", "immutable-releases"),
        ("DELETE", "branches/main/protection"),
    ]
    assert [body for _, _, body in writes[:3]] == _desired()


async def test_dry_run_writes_nothing(monkeypatch):
    worker, writes = _worker(monkeypatch, dry_run=True)
    result = await worker(REPO)
    assert "would update release protection" in result.line
    assert writes == []


async def test_in_sync_is_unchanged_despite_server_added_fields(monkeypatch):
    existing = _desired()
    existing[0]["rules"][0]["parameters"]["allowed_merge_methods"] = ["squash"]
    existing[0]["node_id"] = "x"
    worker, writes = _worker(
        monkeypatch, existing=existing, classic=False, immutable=True
    )
    result = await worker(REPO)
    assert result.status == Status.UNCHANGED
    assert writes == []


async def test_repairs_a_drifted_bypass(monkeypatch):
    existing = _desired()
    existing[1]["bypass_actors"] = [{"actor_type": "RepositoryRole", "actor_id": 5}]
    worker, writes = _worker(
        monkeypatch, existing=existing, classic=False, immutable=True
    )
    await worker(REPO)
    assert [(m, p) for m, p, _ in writes] == [("PUT", "rulesets/2")]


async def test_turns_on_immutable_releases(monkeypatch):
    worker, writes = _worker(monkeypatch, existing=_desired(), classic=False)
    await worker(REPO)
    assert writes == [("PUT", "immutable-releases", None)]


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
