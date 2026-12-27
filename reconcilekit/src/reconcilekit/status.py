"""The status vocabulary every reconcile result is classified into."""

from __future__ import annotations

import enum


class Status(enum.Enum):
    """How a target's result relates to the desired end state -- distinct from
    a Result's tag, which is per-command bookkeeping for end-of-run summaries.
    """

    OK = "ok"  # full target reached, changed this run
    UNCHANGED = "unchanged"  # full target reached, already was
    LIMITED = "limited"  # best-effort (capped by plan/data) reached, changed this run
    LIMITED_UNCHANGED = "limited_unchanged"  # best-effort reached, already was
    FAILED = "failed"  # worker raised, or returned this


QUIET_STATUSES = (Status.UNCHANGED, Status.LIMITED_UNCHANGED)


def classify_status(at_target: bool, changed: bool) -> Status:
    """The 2x2 -> Status mapping every worker's plan/apply step reduces to:
    did this run reach the full desired state (`at_target`), and did it
    change anything to get there (`changed`)?
    """
    if at_target:
        return Status.OK if changed else Status.UNCHANGED
    return Status.LIMITED if changed else Status.LIMITED_UNCHANGED


def unavailable_suffix(unavailable: list[str]) -> str:
    """A trailing " (unavailable: ...)" note for a result line, naming what the
    plan or the target doesn't have, or "" when nothing's gated.
    """
    return f" (unavailable: {', '.join(unavailable)})" if unavailable else ""
