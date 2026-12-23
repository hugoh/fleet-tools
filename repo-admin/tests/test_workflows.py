import pytest
from workflows import _never_runs_on_pull_request, push_only_jobs


@pytest.mark.parametrize(
    ("condition", "expected"),
    [
        ("github.event_name == 'push'", True),
        ("${{ github.event_name == 'push' }}", True),
        ("event_name == 'schedule' || github.event_name == 'workflow_dispatch'", True),
        ("github.event_name == 'push' && needs.a.result == 'success'", True),
        ("github.event_name != 'pull_request'", True),
        ("${{ github.event_name != 'pull_request' }}", True),
        ("github.event_name != 'pull_request' && needs.a.result == 'success'", True),
        ("github.event_name != 'push'", False),
        ("github.event_name != 'pull_request' || x", False),
        ("github.event_name == 'push' || x", False),
        ("needs.a.outputs.b == 'true' || github.event_name == 'push'", False),
        ("github.event_name == 'pull_request' || github.event_name == 'push'", False),
        ("(github.event_name == 'push')", False),
        ("always()", False),
    ],
)
def test_never_runs_on_pull_request(condition, expected):
    assert _never_runs_on_pull_request(condition) is expected


@pytest.mark.parametrize(
    ("condition", "never"),
    [
        (
            (
                "!cancelled() && github.event_name != 'pull_request'"
                " && (github.ref == 'refs/heads/main' || inputs.dry-run)"
            ),
            True,
        ),
        (
            (
                "github.event_name == 'push' && contains(github.ref, '(')"
                " || github.event_name == 'schedule'"
            ),
            True,
        ),
        ("(github.event_name == 'push' || inputs.x) && inputs.y", False),
        ("github.event_name == 'push' || (inputs.x && inputs.y)", False),
    ],
)
def test_never_runs_on_pull_request_respects_parentheses(condition, never):
    assert _never_runs_on_pull_request(condition) is never


def test_push_only_jobs_include_those_waiting_on_one():
    jobs = {
        "hk": {},
        "release": {"if": "github.event_name == 'push'"},
        "publish": {"needs": "release"},
        "announce": {"needs": ["publish"]},
    }
    assert push_only_jobs(jobs) == {"release", "publish", "announce"}


def test_a_gate_that_always_runs_is_not_push_only():
    jobs = {
        "plan": {"if": "github.event_name == 'push'"},
        "ci-gate": {"needs": ["plan"], "if": "${{ always() }}"},
    }
    assert push_only_jobs(jobs) == {"plan"}


def test_a_job_conditioned_on_another_jobs_output_can_run_on_a_pull_request():
    assert push_only_jobs({"a": {"if": "needs.b.outputs.c == 'true'"}}) == set()
