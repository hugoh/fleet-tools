"""Reads parsed `.github/workflows` documents: jobs, triggers, and which jobs a
pull request runs. Pure functions of data, shared by `required_checks` and `audit`.
"""

from __future__ import annotations

import re
from fnmatch import fnmatchcase

GATE_JOB = re.compile(r"(^|-)gate$")


def jobs_of(doc: dict) -> dict[str, dict]:
    return {k: v for k, v in (doc.get("jobs") or {}).items() if isinstance(v, dict)}


def needs_of(job: dict) -> list[str]:
    needs = job.get("needs") or []
    return [needs] if isinstance(needs, str) else list(needs)


def closure(jobs: dict[str, dict], key: str) -> set[str]:
    """Every job `key` waits on, directly or through other jobs."""
    seen: set[str] = set()
    stack = needs_of(jobs.get(key, {}))
    while stack:
        need = stack.pop()
        if need in seen or need not in jobs:
            continue
        seen.add(need)
        stack.extend(needs_of(jobs[need]))
    return seen


def triggers(doc: dict) -> set[str]:
    on = doc.get("on", doc.get(True))  # YAML reads a bare `on:` key as True
    if isinstance(on, dict):
        return set(on)
    if isinstance(on, str):
        return {on}
    return set(on or [])


_NON_PR_EVENT = re.compile(
    r"(github\.)?event_name\s*(==\s*'(push|workflow_dispatch|schedule)'"
    r"|!=\s*'pull_request')"
)


_EXPR_TOKEN = re.compile(r"'[^']*'|\|\||&&|[()]")


def _split_top_level(expr: str, operator: str) -> list[str]:
    """Splits on `operator` where it is outside parentheses and strings."""
    parts, depth, start = [], 0, 0
    for token in _EXPR_TOKEN.finditer(expr):
        if token[0] == "(":
            depth += 1
        elif token[0] == ")":
            depth -= 1
        elif token[0] == operator and depth == 0:
            parts.append(expr[start : token.start()])
            start = token.end()
    return [*parts, expr[start:]]


def _never_runs_on_pull_request(condition: str) -> bool:
    """True only when every `||` branch has a `&&` term pinning a non-PR event.

    Any other branch (needs.* outputs, functions, a parenthesized event check)
    is assumed able to run on a PR.
    """
    expr = condition.strip().removeprefix("${{").removesuffix("}}")
    return all(
        any(
            _NON_PR_EVENT.fullmatch(term.strip())
            for term in _split_top_level(branch, "&&")
        )
        for branch in _split_top_level(expr, "||")
    )


def push_only_jobs(jobs: dict[str, dict]) -> set[str]:
    """Jobs that never run on a pull request: their `if` pins another event, or
    they wait on such a job without `always()`.
    """
    pinned = {
        key
        for key, job in jobs.items()
        if isinstance(job.get("if"), str) and _never_runs_on_pull_request(job["if"])
    }
    return pinned | {
        key
        for key, job in jobs.items()
        if pinned & closure(jobs, key) and "always()" not in str(job.get("if"))
    }


def _pull_request_options(doc: dict) -> dict:
    on = doc.get("on", doc.get(True))
    options = on.get("pull_request") if isinstance(on, dict) else None
    return options if isinstance(options, dict) else {}


def _patterns(value: str | list[str]) -> list[str]:
    return [value] if isinstance(value, str) else value


def runs_on_pull_requests_to(doc: dict, branch: str) -> bool:
    """Whether a pull request into `branch` can trigger the workflow. As on
    GitHub, the last of the `branches` patterns that matches decides.
    """
    if "pull_request" not in triggers(doc):
        return False
    options = _pull_request_options(doc)
    if ignored := options.get("branches-ignore"):
        return not any(fnmatchcase(branch, p) for p in _patterns(ignored))
    if not (wanted := options.get("branches")):
        return True
    matching = [
        p for p in _patterns(wanted) if fnmatchcase(branch, p.removeprefix("!"))
    ]
    return bool(matching) and not matching[-1].startswith("!")


def runs_on_every_pull_request(doc: dict, branch: str) -> bool:
    """Whether every pull request into `branch` triggers the workflow. False for
    a path-filtered trigger: a check it posts is missing from the pull requests
    it skips, which would leave them waiting for it forever.
    """
    options = _pull_request_options(doc)
    return runs_on_pull_requests_to(doc, branch) and not (
        options.get("paths") or options.get("paths-ignore")
    )
