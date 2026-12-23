import copy

import lib
import release_bypass
import release_freeze
from helpers import REPO, _FakeResponse, _FakeResponseWithJson
from lib import Status


def _worker(monkeypatch, *, dry_run=False, existing=(), immutable=False, tag_apps=None):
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
    return release_freeze.make_release_freeze_worker(
        "hugoh", dry_run, tag_apps or {}
    ), writes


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


def test_only_the_tag_app_may_create_tags_or_move_major_ones():
    creation, major = release_freeze.tag_app_rulesets(42)
    app = {"actor_type": "Integration", "actor_id": 42, "bypass_mode": "always"}
    for ruleset in (creation, major):
        assert ruleset["target"] == "tag"
        assert ruleset["enforcement"] == "active"
        assert ruleset["bypass_actors"] == [app]
    assert creation["rules"] == [{"type": "creation"}]
    assert creation["conditions"]["ref_name"] == {"include": ["~ALL"], "exclude": []}
    assert major["rules"] == [{"type": "update"}, {"type": "deletion"}]
    assert major["conditions"]["ref_name"] == {
        "include": ["refs/tags/v[0-9]", "refs/tags/v[0-9][0-9]"],
        "exclude": [],
    }


async def test_restricts_tags_of_a_repo_with_a_tag_app(monkeypatch):
    worker, writes = _worker(
        monkeypatch,
        existing=[release_freeze.tag_ruleset()],
        immutable=True,
        tag_apps={"repo": 42},
    )
    await worker(REPO)
    assert writes == [
        ("POST", "rulesets", ruleset) for ruleset in release_freeze.tag_app_rulesets(42)
    ]


async def test_leaves_tag_creation_open_without_a_tag_app(monkeypatch):
    worker, writes = _worker(
        monkeypatch,
        existing=[release_freeze.tag_ruleset()],
        immutable=True,
        tag_apps={"other": 42},
    )
    assert (await worker(REPO)).status == Status.UNCHANGED
    assert writes == []


def test_config_maps_repos_to_their_tag_app(monkeypatch, tmp_path):
    path = tmp_path / "release-tags.yaml"
    monkeypatch.setattr(lib, "RELEASE_TAGS_FILE", path)
    assert lib.default_tag_apps() == {}
    path.write_text("app_id: 42\nrepos: [a, b]\n")
    assert lib.default_tag_apps() == {"a": 42, "b": 42}
