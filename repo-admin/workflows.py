"""Reads parsed `.github/workflows` documents: jobs, triggers, and which jobs a
pull request runs. Pure functions of data, shared by `required_checks` and `audit`.
"""

from __future__ import annotations

import re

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


def runs_on_every_pull_request(doc: dict) -> bool:
    """False for a path-filtered trigger too: a check it posts is missing from
    the pull requests it skips, which would leave them waiting for it forever.
    """
    if "pull_request" not in triggers(doc):
        return False
    on = doc.get("on", doc.get(True))
    options = on.get("pull_request") if isinstance(on, dict) else None
    return not (
        isinstance(options, dict)
        and (options.get("paths") or options.get("paths-ignore"))
    )
