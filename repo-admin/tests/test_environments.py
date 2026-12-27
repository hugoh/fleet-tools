import environments
import lib
import pytest
from helpers import REPO, FakeGitHub, _FakeResponse, _FakeResponseWithJson, patch_api
from lib import Status

CUSTOM = {"protected_branches": False, "custom_branch_policies": True}
BASE = "environments/release"
USER_IDS = {"hugoh": 1, "octocat": 2}


def _worker(monkeypatch, spec, *, live=None, policies=(), reviewers=(), dry_run=False):
    """`live` is the environment's deployment_branch_policy, or "absent"."""
    writes = []

    async def fake_api_raw(method, path, **kwargs):
        if method != "GET":
            short = path.removeprefix("/repos/hugoh/repo/")
            writes.append((method, short, kwargs.get("json")))
            return _FakeResponse(200)
        if path.endswith("/deployment-branch-policies"):
            entries = [
                {"id": i, "type": kind, "name": name}
                for i, (kind, name) in enumerate(policies, start=1)
            ]
            return _FakeResponseWithJson(200, {"branch_policies": entries})
        if path.startswith("/users/"):
            return _FakeResponseWithJson(200, {"id": USER_IDS[path[7:]]})
        if live == "absent":
            return _FakeResponse(404)
        rules = [{"type": "branch_policy"}]
        if reviewers:
            people = [{"type": "User", "reviewer": {"login": r}} for r in reviewers]
            rules.append({"type": "required_reviewers", "reviewers": people})
        return _FakeResponseWithJson(
            200, {"deployment_branch_policy": live, "protection_rules": rules}
        )

    patch_api(monkeypatch, fake_api_raw)
    worker = environments.make_environments_worker(
        "hugoh", dry_run, {"repo": {"release": spec}}
    )
    return worker, writes


async def test_creates_an_environment_limited_to_its_branches(monkeypatch):
    worker, writes = _worker(monkeypatch, {"branches": ["main"]}, live="absent")
    result = await worker(REPO)
    assert result.status == Status.OK
    assert writes == [
        ("PUT", BASE, {"deployment_branch_policy": CUSTOM}),
        (
            "POST",
            f"{BASE}/deployment-branch-policies",
            {"type": "branch", "name": "main"},
        ),
    ]


async def test_adds_and_removes_policies_to_match(monkeypatch):
    worker, writes = _worker(
        monkeypatch,
        {"branches": ["main"], "tags": ["v*"]},
        live=CUSTOM,
        policies=[("branch", "main"), ("branch", "dev")],
    )
    await worker(REPO)
    assert writes == [
        ("DELETE", f"{BASE}/deployment-branch-policies/2", None),
        ("POST", f"{BASE}/deployment-branch-policies", {"type": "tag", "name": "v*"}),
    ]


@pytest.mark.parametrize(
    ("spec", "live", "policies"),
    [
        ({}, None, []),
        (
            {"protected_branches": True},
            {**CUSTOM, "protected_branches": True, "custom_branch_policies": False},
            [],
        ),
        ({"branches": ["main"]}, CUSTOM, [("branch", "main")]),
    ],
)
async def test_matching_environment_is_left_alone(monkeypatch, spec, live, policies):
    worker, writes = _worker(monkeypatch, spec, live=live, policies=policies)
    assert (await worker(REPO)).status == Status.UNCHANGED
    assert writes == []


@pytest.mark.parametrize("live", ["absent", None])
async def test_sets_required_reviewers(monkeypatch, live):
    worker, writes = _worker(monkeypatch, {"reviewers": ["hugoh"]}, live=live)
    assert (await worker(REPO)).status == Status.OK
    assert writes == [
        (
            "PUT",
            BASE,
            {
                "deployment_branch_policy": None,
                "reviewers": [{"type": "User", "id": 1}],
                "prevent_self_review": False,
            },
        )
    ]


async def test_replaces_other_reviewers(monkeypatch):
    worker, writes = _worker(
        monkeypatch, {"reviewers": ["hugoh"]}, reviewers=["octocat"]
    )
    await worker(REPO)
    assert writes[0][2]["reviewers"] == [{"type": "User", "id": 1}]


async def test_reviewer_change_keeps_branch_policies_in_sync(monkeypatch):
    worker, writes = _worker(
        monkeypatch,
        {"branches": ["main"], "reviewers": ["hugoh"]},
        live=CUSTOM,
        policies=[("branch", "main"), ("branch", "dev")],
    )
    await worker(REPO)
    assert [(method, path) for method, path, _ in writes] == [
        ("PUT", BASE),
        ("DELETE", f"{BASE}/deployment-branch-policies/2"),
    ]


@pytest.mark.parametrize("spec", [{"reviewers": ["HugoH"]}, {}])
async def test_matching_or_unlisted_reviewers_are_left_alone(monkeypatch, spec):
    worker, writes = _worker(monkeypatch, spec, reviewers=["hugoh"])
    assert (await worker(REPO)).status == Status.UNCHANGED
    assert writes == []


async def test_dry_run_reports_without_writing(monkeypatch):
    worker, writes = _worker(monkeypatch, {}, live="absent", dry_run=True)
    result = await worker(REPO)
    assert "would update: release" in result.line
    assert writes == []


def test_config_maps_repos_to_their_environments(monkeypatch, tmp_path):
    path = tmp_path / "environments.yaml"
    monkeypatch.setattr(lib, "ENVIRONMENTS_FILE", path)
    assert lib.default_environments() == {}
    path.write_text(
        "- {name: pypi, repos: [a, b]}\n"
        "- {name: release, branches: [main], reviewers: [hugoh], repos: [a]}\n"
    )
    assert lib.default_environments() == {
        "a": {"pypi": {}, "release": {"branches": ["main"], "reviewers": ["hugoh"]}},
        "b": {"pypi": {}},
    }


@pytest.mark.parametrize(
    "text",
    [
        "- {name: x, repos: [a]}\n- {name: x, repos: [a]}\n",
        "- {name: x, repos: [a], branch: [main]}\n",
        "- {name: x, repos: [a], protected_branches: true, branches: [main]}\n",
        "- {name: x, repos: [a], reviewers: hugoh}\n",
        "- {name: x, repos: [a], reviewers: }\n",
    ],
)
def test_config_mistakes_are_errors(monkeypatch, tmp_path, text):
    path = tmp_path / "environments.yaml"
    path.write_text(text)
    monkeypatch.setattr(lib, "ENVIRONMENTS_FILE", path)
    with pytest.raises(lib.GhError):
        lib.default_environments()


async def test_an_environment_name_is_quoted_in_the_url(monkeypatch):
    github = FakeGitHub(monkeypatch)
    worker = environments.make_environments_worker(
        "hugoh", False, {"repo": {"prod/eu": {}}}
    )
    await worker(REPO)
    assert [path for _, path, _ in github.writes] == ["/environments/prod%2Feu"]
