import copy

import release_bypass
import release_freeze
from helpers import REPO, _FakeResponse, _FakeResponseWithJson
from lib import Status


def _worker(monkeypatch, *, dry_run=False, existing=(), immutable=False):
    writes = []
    stored = {i: copy.deepcopy(rs) for i, rs in enumerate(existing, start=1)}

    async def fake_api_raw(method, path, **kwargs):
        if method != "GET":
            writes.append(
                (method, path.removeprefix("/repos/hugoh/repo/"), kwargs.get("json"))
            )
            return _FakeResponse(200)
        if path.endswith("/immutable-releases"):
            if immutable is None:
                return _FakeResponse(404)
            return _FakeResponseWithJson(200, {"enabled": immutable})
        if path.endswith("/rulesets"):
            return _FakeResponseWithJson(
                200, [{"id": i, "name": rs["name"]} for i, rs in stored.items()]
            )
        return _FakeResponseWithJson(200, stored[int(path.rsplit("/", 1)[1])])

    monkeypatch.setattr(release_freeze, "api_raw", fake_api_raw)
    monkeypatch.setattr(release_bypass, "api_raw", fake_api_raw)
    return release_freeze.make_release_freeze_worker("hugoh", dry_run), writes


def test_version_tags_can_be_created_but_not_moved_or_deleted():
    tags = release_freeze.tag_ruleset()
    assert tags["target"] == "tag"
    assert tags["bypass_actors"] == []
    assert tags["conditions"]["ref_name"] == {
        "include": ["~ALL"],
        "exclude": ["refs/tags/v[0-9]", "refs/tags/v[0-9][0-9]"],
    }
    assert {r["type"] for r in tags["rules"]} == {"update", "deletion"}


async def test_freezes_a_repo_with_neither_protection(monkeypatch):
    worker, writes = _worker(monkeypatch, immutable=None)
    result = await worker(REPO)
    assert result.status == Status.OK
    assert writes == [
        ("POST", "rulesets", release_freeze.tag_ruleset()),
        ("PUT", "immutable-releases", None),
    ]


async def test_dry_run_writes_nothing(monkeypatch):
    worker, writes = _worker(monkeypatch, dry_run=True)
    result = await worker(REPO)
    assert "would freeze releases" in result.line
    assert writes == []


async def test_frozen_repo_is_unchanged(monkeypatch):
    worker, writes = _worker(
        monkeypatch, existing=[release_freeze.tag_ruleset()], immutable=True
    )
    result = await worker(REPO)
    assert result.status == Status.UNCHANGED
    assert writes == []


async def test_repairs_a_drifted_tag_ruleset(monkeypatch):
    drifted = release_freeze.tag_ruleset()
    drifted["conditions"]["ref_name"]["exclude"] = []
    worker, writes = _worker(monkeypatch, existing=[drifted], immutable=True)
    await worker(REPO)
    assert [(m, p) for m, p, _ in writes] == [("PUT", "rulesets/1")]
