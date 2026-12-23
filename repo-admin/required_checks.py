"""Which checks a repo's default branch should require, read from its workflows.

The convention: every job that must pass before a merge is behind a `*-gate` job
(`ci-gate`: `if: always()`, `needs:` the rest), and `semantic-pr` checks the pull
request title. Those are the required checks. GitHub names a check after its job,
so no pull request has to run first.
"""

from __future__ import annotations

from workflows import (
    GATE_JOB,
    closure,
    jobs_of,
    push_only_jobs,
    runs_on_every_pull_request,
    triggers,
)

_SEMANTIC_PR = "semantic-pr"


def _check_name(key: str, job: dict) -> str:
    name = str(job.get("name") or key)
    # gh-workflows' semantic-pr.yml names its job after itself.
    return f"{name} / {_SEMANTIC_PR}" if job.get("uses") else name


def _pull_request_jobs(doc: dict) -> dict[str, dict]:
    jobs = jobs_of(doc)
    skipped = push_only_jobs(jobs)
    return {key: job for key, job in jobs.items() if key not in skipped}


def _required_jobs(doc: dict) -> dict[str, dict]:
    if not runs_on_every_pull_request(doc):
        return {}
    return {
        key: job
        for key, job in _pull_request_jobs(doc).items()
        if key == _SEMANTIC_PR or (GATE_JOB.search(key) and not job.get("uses"))
    }


def required_checks(docs: list[dict]) -> list[str]:
    return sorted(
        _check_name(key, job)
        for doc in docs
        for key, job in _required_jobs(doc).items()
    )


def ungated_jobs(docs: list[dict]) -> list[str]:
    """Jobs that run on pull requests without a required check waiting on them,
    so a pull request can merge while they fail.
    """
    ungated = []
    for doc in docs:
        if "pull_request" not in triggers(doc):
            continue
        required = _required_jobs(doc)
        jobs = jobs_of(doc)
        behind = set(required).union(*(closure(jobs, key) for key in required))
        ungated += [
            key
            for key in _pull_request_jobs(doc)
            if key not in behind and not required.keys() & closure(jobs, key)
        ]
    return sorted(ungated)
