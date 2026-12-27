"""Rulesets for repos that release on merge: a GitHub App pushes the version
bump straight to the default branch, so it bypasses the merge gate. Bypass is
per ruleset, hence history protection lives in a second one with none.
"""

from __future__ import annotations

from rulesets import GITHUB_ACTIONS_APP_ID, ruleset

GATE_NAME = "repo-admin: merge gate"
HISTORY_NAME = "repo-admin: history"


def app_bypass(app_id: int) -> list[dict]:
    return [{"actor_type": "Integration", "actor_id": app_id, "bypass_mode": "always"}]


def rulesets(contexts: list[str], app_id: int) -> list[dict]:
    pull_request = {
        "type": "pull_request",
        "parameters": {
            "required_approving_review_count": 0,
            "dismiss_stale_reviews_on_push": False,
            "require_code_owner_review": False,
            "require_last_push_approval": False,
            "required_review_thread_resolution": False,
        },
    }
    checks = {
        "type": "required_status_checks",
        "parameters": {
            "strict_required_status_checks_policy": True,
            "required_status_checks": [
                {"context": c, "integration_id": GITHUB_ACTIONS_APP_ID}
                for c in sorted(contexts)
            ],
        },
    }
    return [
        ruleset(GATE_NAME, [pull_request, checks], app_bypass(app_id)),
        ruleset(HISTORY_NAME, [{"type": "non_fast_forward"}, {"type": "deletion"}], []),
    ]


def has_bypass(ruleset: dict) -> bool:
    """Whether this is a merge gate that lets a release App through."""
    return ruleset.get("name") == GATE_NAME and bool(ruleset.get("bypass_actors"))
