import environments
import lib
import pytest
from helpers import REPO, _FakeResponse, _FakeResponseWithJson
from lib import Status

CUSTOM = {"protected_branches": False, "custom_branch_policies": True}
BASE = "environments/release"


def _worker(monkeypatch, spec, *, live=None, policies=(), dry_run=False):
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
        if live == "absent":
            return _FakeResponse(404)
        return _FakeResponseWithJson(200, {"deployment_branch_policy": live})

    monkeypatch.setattr(environments, "api_raw", fake_api_raw)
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
        "- {name: pypi, repos: [a, b]}\n- {name: release, branches: [main], repos: [a]}\n"
    )
    assert lib.default_environments() == {
        "a": {"pypi": {}, "release": {"branches": ["main"]}},
        "b": {"pypi": {}},
    }


@pytest.mark.parametrize(
    "text",
    [
        "- {name: x, repos: [a]}\n- {name: x, repos: [a]}\n",
        "- {name: x, repos: [a], branch: [main]}\n",
        "- {name: x, repos: [a], protected_branches: true, branches: [main]}\n",
    ],
)
def test_config_mistakes_are_errors(monkeypatch, tmp_path, text):
    path = tmp_path / "environments.yaml"
    path.write_text(text)
    monkeypatch.setattr(lib, "ENVIRONMENTS_FILE", path)
    with pytest.raises(lib.GhError):
        lib.default_environments()
