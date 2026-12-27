import pytest
import yaml
from required_checks import required_checks, ungated_jobs

CI = """
on: {push: {branches: [main]}, pull_request: }
jobs:
  hk: {uses: hugoh/gh-workflows/.github/workflows/hk.yml@x}
  ci-gate: {if: always(), needs: [hk], runs-on: ubuntu-latest}
  release: {needs: ci-gate, if: "github.event_name == 'push'", uses: x/release.yml@y}
"""
SEMANTIC_PR = """
on: {pull_request: {types: [opened, edited]}}
jobs:
  semantic-pr: {uses: hugoh/gh-workflows/.github/workflows/semantic-pr.yml@x}
"""


def _docs(*texts):
    return [yaml.safe_load(text) for text in texts]


def test_requires_the_gate_and_the_semantic_pr_check():
    assert required_checks(_docs(CI, SEMANTIC_PR), "main") == [
        "ci-gate",
        "semantic-pr / semantic-pr",
    ]


def test_requires_every_gate_by_the_name_github_reports():
    cross = """
on: [push, pull_request]
jobs:
  cross-gate: {name: All platforms, runs-on: ubuntu-latest}
"""
    assert required_checks(_docs(CI, cross), "main") == ["All platforms", "ci-gate"]


def test_a_semantic_pr_job_with_its_own_steps_reports_under_its_own_name():
    local = "on: pull_request\njobs: {semantic-pr: {runs-on: ubuntu-latest}}"
    assert required_checks(_docs(local), "main") == ["semantic-pr"]


@pytest.mark.parametrize(
    "workflow",
    [
        "on: push\njobs: {x-gate: {runs-on: a}}",
        "on: workflow_call\njobs: {x-gate: {runs-on: a}}",
        "on: {pull_request: {paths: [src/**]}}\njobs: {x-gate: {runs-on: a}}",
        "on: {pull_request: {paths-ignore: [docs/**]}}\njobs: {x-gate: {runs-on: a}}",
        "on: [pull_request]\njobs: {x-gate: {if: \"event_name == 'push'\"}}",
    ],
    ids=["push", "workflow_call", "paths", "paths-ignore", "push-only job"],
)
def test_never_requires_a_check_that_some_pull_requests_would_not_report(workflow):
    assert required_checks(_docs(workflow), "main") == []


def test_no_workflows_require_nothing():
    assert required_checks([], "main") == []
    assert required_checks(_docs("on: pull_request"), "main") == []


def test_ungated_jobs_are_those_a_red_pull_request_could_merge_with():
    site = "on: [push, pull_request]\njobs: {site-build: {runs-on: a}}"
    assert ungated_jobs(_docs(CI, SEMANTIC_PR, site), "main") == ["site-build"]


def test_jobs_behind_a_gate_directly_or_not_are_gated():
    nested = """
on: pull_request
jobs:
  changes: {runs-on: a}
  build: {needs: changes, runs-on: a}
  x-gate: {needs: [build], runs-on: a}
"""
    assert ungated_jobs(_docs(nested), "main") == []


def test_a_path_filtered_gate_leaves_its_jobs_ungated():
    filtered = """
on: {pull_request: {paths: [src/**]}}
jobs:
  build: {runs-on: a}
  x-gate: {needs: build, runs-on: a}
"""
    assert ungated_jobs(_docs(filtered), "main") == ["build", "x-gate"]


def _gate_with(filters):
    return f"on: {{pull_request: {filters}}}\njobs: {{lint: {{}}, x-gate: {{needs: lint}}}}"


@pytest.mark.parametrize(
    "filters",
    [
        "{branches: [develop]}",
        "{branches: develop}",
        "{branches: ['**', '!main']}",
        "{branches-ignore: [main]}",
        "{branches-ignore: ['ma*']}",
    ],
)
def test_a_gate_the_default_branch_never_sees_is_not_required(filters):
    docs = _docs(_gate_with(filters))
    assert required_checks(docs, "main") == []
    assert ungated_jobs(docs, "main") == []


@pytest.mark.parametrize(
    "filters",
    [
        "{branches: [main]}",
        "{branches: [develop, 'm*']}",
        "{branches: ['!main', main]}",
        "{branches-ignore: [develop]}",
    ],
)
def test_a_gate_filtered_to_the_default_branch_is_required(filters):
    docs = _docs(_gate_with(filters))
    assert required_checks(docs, "main") == ["x-gate"]
    assert ungated_jobs(docs, "main") == []
