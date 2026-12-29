import argparse
import dataclasses

import lib
import protection
import pytest
import repo_admin
from helpers import PRIVATE_REPO, REPO, FakeGitHub, _FakeResponseWithJson
from lib import GhError, Repo, Status


class _MissingPath:
    name = "secrets.enc.yaml"

    def exists(self):
        return False


class _PresentPath:
    def exists(self):
        return True


def _async_return(value):
    async def _fake(*args, **kwargs):
        return value

    return _fake


def _capturing_list_repos():
    seen = {}

    async def fake_list_repos(owner, *, only=None, skip=None, require_only_match=False):
        seen["only"] = only
        seen["skip"] = skip
        seen["require_only_match"] = require_only_match
        return []

    return seen, fake_list_repos


def _capturing_list_repos_calls():
    calls = []

    async def fake_list_repos(owner, *, only=None, skip=None, require_only_match=False):
        calls.append(
            {"only": only, "skip": skip, "require_only_match": require_only_match}
        )
        return []

    return calls, fake_list_repos


# ---------------------------------------------------------------------------
# repos list
# ---------------------------------------------------------------------------


async def test_cmd_repos_list_prints_a_row_per_repo(monkeypatch, capsys):
    async def fake_list_repos(owner, *, only=None, skip=None, require_only_match=False):
        return [
            Repo(name="repo-a", default_branch="main", is_private=False, is_fork=False),
            Repo(name="repo-b", default_branch="master", is_private=True, is_fork=True),
        ]

    monkeypatch.setattr(repo_admin, "list_repos", fake_list_repos)
    args = argparse.Namespace(repos=[], skip=None)
    assert await repo_admin.cmd_repos_list(args) == 0
    out = capsys.readouterr().out
    assert "repo-a" in out
    assert "repo-b" in out
    assert "NAME" in out
    assert "DEFAULT BRANCH" in out


async def test_cmd_repos_list_passes_through_repos_and_skip_filters(monkeypatch):
    seen, fake_list_repos = _capturing_list_repos()
    monkeypatch.setattr(repo_admin, "list_repos", fake_list_repos)
    args = argparse.Namespace(repos=["repo-a"], skip="repo-b")
    await repo_admin.cmd_repos_list(args)
    assert seen == {
        "only": {"repo-a"},
        "skip": {"repo-b"},
        "require_only_match": True,
    }


async def test_cmd_repos_list_does_not_require_a_match_with_no_repo_args(monkeypatch):
    seen, fake_list_repos = _capturing_list_repos()
    monkeypatch.setattr(repo_admin, "list_repos", fake_list_repos)
    args = argparse.Namespace(repos=[], skip=None)
    await repo_admin.cmd_repos_list(args)
    assert seen["require_only_match"] is False


# ---------------------------------------------------------------------------
# merge sync
# ---------------------------------------------------------------------------

MERGE_ON = {
    "allow_auto_merge": True,
    "delete_branch_on_merge": True,
    "allow_update_branch": True,
}
SQUASH_ON = {
    "squash_merge_commit_title": "PR_TITLE",
    "squash_merge_commit_message": "COMMIT_MESSAGES",
    "allow_squash_merge": True,
    "allow_merge_commit": False,
    "allow_rebase_merge": False,
}


@pytest.mark.parametrize("dry_run", [True, False])
async def test_merge_settings_already_on_are_left_alone(monkeypatch, dry_run):
    github = FakeGitHub(monkeypatch, {"": MERGE_ON})
    result = await repo_admin.make_merge_settings_worker("hugoh", dry_run)(REPO)
    assert result.status == Status.UNCHANGED
    assert github.writes == []


@pytest.mark.parametrize("dry_run", [True, False])
async def test_merge_settings_send_only_what_differs(monkeypatch, dry_run):
    github = FakeGitHub(monkeypatch, {"": {**MERGE_ON, "allow_auto_merge": False}})
    result = await repo_admin.make_merge_settings_worker("hugoh", dry_run)(REPO)
    assert result.status == Status.OK
    verb = "would set" if dry_run else "set"
    assert result.line == f"{'repo':<30} {verb}: allow_auto_merge=True"
    expected = [] if dry_run else [("PATCH", "", {"allow_auto_merge": True})]
    assert github.writes == expected


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize(
    ("delete_branch", "status"),
    [(True, Status.LIMITED_UNCHANGED), (False, Status.LIMITED)],
)
async def test_auto_merge_a_private_repo_cannot_have_is_unavailable(
    monkeypatch, dry_run, delete_branch, status
):
    settings = {
        **MERGE_ON,
        "allow_auto_merge": False,
        "delete_branch_on_merge": delete_branch,
    }
    FakeGitHub(monkeypatch, {"": settings}, ignored=["allow_auto_merge"])
    worker = repo_admin.make_merge_settings_worker("hugoh", dry_run)
    result = await worker(PRIVATE_REPO)
    assert result.status == status
    assert result.line.endswith("(unavailable: allow_auto_merge)")
    assert "allow_auto_merge=True" not in result.line
    assert ("set: delete_branch_on_merge=True" in result.line) is not delete_branch


async def test_a_private_repo_whose_plan_has_auto_merge_gets_it(monkeypatch):
    FakeGitHub(monkeypatch, {"": {**MERGE_ON, "allow_auto_merge": False}})
    worker = repo_admin.make_merge_settings_worker("hugoh", False)
    assert (await worker(PRIVATE_REPO)).status == Status.OK


# ---------------------------------------------------------------------------
# squash-merge commit title
# ---------------------------------------------------------------------------


def test_has_semantic_pr_check():
    assert repo_admin._has_semantic_pr_check(["hk / lint", "semantic-pr"])
    assert repo_admin._has_semantic_pr_check(["semantic-pr / semantic-pr"])
    assert not repo_admin._has_semantic_pr_check(["hk / lint", "goci"])
    assert not repo_admin._has_semantic_pr_check(["not-semantic-pr / x"])


def _squash_github(monkeypatch, settings, contexts=("semantic-pr / semantic-pr",)):
    checks = {"required_status_checks": {"contexts": list(contexts)}}
    state = {"": settings, "/branches/main/protection": checks}
    return FakeGitHub(monkeypatch, state)


async def test_squash_title_needs_semantic_pr_to_be_required(monkeypatch):
    github = _squash_github(monkeypatch, {}, contexts=["hk / lint"])
    result = await repo_admin.make_squash_title_worker("hugoh", False)(REPO)
    assert result.status == Status.UNCHANGED
    assert "semantic-pr not a required check" in result.line
    assert github.writes == []


async def test_squash_title_unprotected_repo_is_left_alone(monkeypatch):
    github = FakeGitHub(monkeypatch, {"": {}})
    result = await repo_admin.make_squash_title_worker("hugoh", False)(REPO)
    assert result.status == Status.UNCHANGED
    assert github.writes == []


async def test_squash_title_at_target_is_unchanged(monkeypatch):
    github = _squash_github(monkeypatch, SQUASH_ON)
    result = await repo_admin.make_squash_title_worker("hugoh", False)(REPO)
    assert result.status == Status.UNCHANGED
    assert github.writes == []


@pytest.mark.parametrize("dry_run", [True, False])
async def test_squash_title_is_sent_with_the_message_it_needs(monkeypatch, dry_run):
    before = {**SQUASH_ON, "squash_merge_commit_title": "COMMIT_OR_PR_TITLE"}
    github = _squash_github(monkeypatch, before)
    result = await repo_admin.make_squash_title_worker("hugoh", dry_run)(REPO)
    assert result.status == Status.OK
    assert "set: squash_merge_commit_title=PR_TITLE" in result.line
    assert github.writes == ([] if dry_run else [("PATCH", "", SQUASH_ON)])


# ---------------------------------------------------------------------------
# security sync
# ---------------------------------------------------------------------------


def _security_state(*, alerts=True, reporting=True, scanning="configured", **analysis):
    enabled = {
        "secret_scanning": "enabled",
        "secret_scanning_push_protection": "enabled",
        "dependabot_security_updates": "disabled",
        **analysis,
    }
    state = {
        "": {"security_and_analysis": {k: {"status": v} for k, v in enabled.items()}},
        "/private-vulnerability-reporting": {"enabled": reporting},
        "/code-scanning/default-setup": {"state": scanning},
    }
    return state | ({"/vulnerability-alerts": {}} if alerts else {})


# A private repo without GitHub Advanced Security.
PRIVATE_STATE = {
    "": {"security_and_analysis": {}},
    "/vulnerability-alerts": {},
    "/code-scanning/default-setup": 403,
}
PRIVATE_GAPS = (
    "(unavailable: secret_scanning, push_protection, private_vuln_reporting, "
    "code_scanning)"
)


@pytest.mark.parametrize("dry_run", [True, False])
async def test_security_all_on_makes_no_writes(monkeypatch, dry_run):
    github = FakeGitHub(monkeypatch, _security_state())
    result = await repo_admin.make_security_features_worker("hugoh", dry_run)(REPO)
    assert result.status == Status.UNCHANGED
    assert result.line == f"{'repo':<30} unchanged: enabled"
    assert github.writes == []


async def test_security_dry_run_lists_what_is_off(monkeypatch):
    state = _security_state(alerts=False, secret_scanning="disabled")
    github = FakeGitHub(monkeypatch, state)
    result = await repo_admin.make_security_features_worker("hugoh", True)(REPO)
    assert result.status == Status.OK
    assert result.line.endswith("would enable: vuln_alerts, secret_scanning")
    assert github.writes == []


async def test_security_turns_on_only_what_is_off(monkeypatch):
    state = _security_state(
        alerts=False,
        reporting=False,
        scanning="not-configured",
        secret_scanning="disabled",
        secret_scanning_push_protection="disabled",
        dependabot_security_updates="enabled",
    )
    github = FakeGitHub(monkeypatch, state)
    result = await repo_admin.make_security_features_worker("hugoh", False)(REPO)
    assert result.status == Status.OK
    assert result.tag is None

    def analysis(key):
        return {"security_and_analysis": {key: {"status": "enabled"}}}

    assert github.writes == [
        ("PUT", "/vulnerability-alerts", None),
        ("DELETE", "/automated-security-fixes", None),
        ("PATCH", "", analysis("secret_scanning")),
        ("PATCH", "", analysis("secret_scanning_push_protection")),
        ("PUT", "/private-vulnerability-reporting", None),
        ("PATCH", "/code-scanning/default-setup", {"state": "configured"}),
    ]


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize(
    ("alerts", "status"),
    [(True, Status.LIMITED_UNCHANGED), (False, Status.LIMITED)],
)
async def test_security_reports_what_a_private_repo_cannot_have(
    monkeypatch, dry_run, alerts, status
):
    state = dict(PRIVATE_STATE)
    if not alerts:
        del state["/vulnerability-alerts"]
    github = FakeGitHub(monkeypatch, state)
    worker = repo_admin.make_security_features_worker("hugoh", dry_run)
    result = await worker(PRIVATE_REPO)
    assert result.status == status
    assert result.tag == repo_admin.Tag.UNAVAILABLE
    assert result.line.endswith(PRIVATE_GAPS)
    expected = [] if alerts or dry_run else [("PUT", "/vulnerability-alerts", None)]
    assert github.writes == expected


async def test_security_code_scanning_without_a_supported_language(monkeypatch):
    path = "/code-scanning/default-setup"
    state = _security_state(scanning="not-configured")
    FakeGitHub(monkeypatch, state, refused={path: 422})
    result = await repo_admin.make_security_features_worker("hugoh", False)(REPO)
    assert result.status == Status.LIMITED_UNCHANGED
    assert result.line.endswith("(unavailable: code_scanning)")


async def test_security_a_failed_write_fails_the_repo(monkeypatch):
    state = _security_state(alerts=False)
    FakeGitHub(monkeypatch, state, refused={"/vulnerability-alerts": 500})
    with pytest.raises(GhError):
        await repo_admin.make_security_features_worker("hugoh", False)(REPO)


def _stub_cmd_protection_sync(monkeypatch, *, results=()):
    seen = {}

    async def fake_list_repos(owner, *, only=None, skip=None, require_only_match=False):
        return [REPO]

    async def fake_run_parallel(
        repos, worker, *, verbose=False, jobs=None, dry_run=False
    ):
        seen["verbose"] = verbose
        return list(results)

    monkeypatch.setattr(repo_admin, "list_repos", fake_list_repos)
    monkeypatch.setattr(repo_admin, "run_parallel", fake_run_parallel)
    monkeypatch.setattr(repo_admin, "default_branch_protection_exclude", set)
    return seen


async def test_cmd_protection_sync_lists_repos_without_a_gate(monkeypatch, capsys):
    _stub_cmd_protection_sync(
        monkeypatch,
        results=[
            repo_admin.RepoResult(
                REPO,
                "repo: no gate job",
                Status.LIMITED_UNCHANGED,
                tag=protection.Tag.NO_GATE,
            )
        ],
    )
    args = argparse.Namespace(repos=[], skip=None, dry_run=True, verbose=False)
    await repo_admin.cmd_protection_sync(args)
    out = capsys.readouterr().out
    assert "No gate job, checks left as they are" in out
    assert out.rstrip().endswith(": repo")
    assert "Would be" not in out


async def test_cmd_protection_sync_merges_exclude_list_into_skip(monkeypatch):
    calls, fake_list_repos = _capturing_list_repos_calls()
    monkeypatch.setattr(repo_admin, "list_repos", fake_list_repos)
    monkeypatch.setattr(
        repo_admin, "default_branch_protection_exclude", lambda: {"homebrew-tap"}
    )
    args = argparse.Namespace(repos=[], skip="other-repo", dry_run=True, verbose=False)
    await repo_admin.cmd_protection_sync(args)
    assert calls[0]["skip"] == {"homebrew-tap", "other-repo"}


async def test_cmd_protection_sync_excludes_even_without_explicit_skip(monkeypatch):
    calls, fake_list_repos = _capturing_list_repos_calls()
    monkeypatch.setattr(repo_admin, "list_repos", fake_list_repos)
    monkeypatch.setattr(
        repo_admin, "default_branch_protection_exclude", lambda: {"homebrew-tap"}
    )
    args = argparse.Namespace(repos=[], skip=None, dry_run=True, verbose=False)
    await repo_admin.cmd_protection_sync(args)
    assert calls[0]["skip"] == {"homebrew-tap"}


async def test_cmd_protection_sync_fetches_excluded_repos_to_unprotect(monkeypatch):
    calls, fake_list_repos = _capturing_list_repos_calls()
    monkeypatch.setattr(repo_admin, "list_repos", fake_list_repos)
    monkeypatch.setattr(
        repo_admin, "default_branch_protection_exclude", lambda: {"homebrew-tap"}
    )
    args = argparse.Namespace(repos=[], skip=None, dry_run=True, verbose=False)
    await repo_admin.cmd_protection_sync(args)
    assert {
        "only": {"homebrew-tap"},
        "skip": None,
        "require_only_match": False,
    } in calls


async def test_cmd_protection_sync_does_not_refetch_when_nothing_excluded(monkeypatch):
    calls, fake_list_repos = _capturing_list_repos_calls()
    monkeypatch.setattr(repo_admin, "list_repos", fake_list_repos)
    monkeypatch.setattr(repo_admin, "default_branch_protection_exclude", set)
    args = argparse.Namespace(repos=[], skip=None, dry_run=True, verbose=False)
    await repo_admin.cmd_protection_sync(args)
    assert len(calls) == 1


async def test_cmd_protection_sync_passes_verbose_to_run_parallel(monkeypatch):
    seen = _stub_cmd_protection_sync(monkeypatch, results=[])
    args = argparse.Namespace(repos=[], skip=None, dry_run=True, verbose=True)
    await repo_admin.cmd_protection_sync(args)
    assert seen["verbose"] is True


async def test_cmd_protection_sync_unprotects_excluded_repos_and_reports_them(
    monkeypatch, capsys
):
    async def fake_list_repos(owner, *, only=None, skip=None, require_only_match=False):
        return [REPO] if only == {"homebrew-tap"} else []

    call_count = 0

    async def fake_run_parallel(
        repos, worker, *, verbose=False, jobs=None, dry_run=False
    ):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return []
        result = await worker(REPO)
        return [result]

    monkeypatch.setattr(repo_admin, "list_repos", fake_list_repos)
    monkeypatch.setattr(repo_admin, "run_parallel", fake_run_parallel)
    monkeypatch.setattr(
        repo_admin, "default_branch_protection_exclude", lambda: {"homebrew-tap"}
    )

    github = FakeGitHub(monkeypatch, {"/branches/main/protection": {}})
    args = argparse.Namespace(repos=[], skip=None, dry_run=False, verbose=False)
    await repo_admin.cmd_protection_sync(args)
    out = capsys.readouterr().out
    assert "Removed protection (excluded): repo" in out
    assert github.writes == [("DELETE", "/branches/main/protection", None)]


@pytest.mark.parametrize(("is_private", "passes"), [(False, 2), (True, 1)])
async def test_cmd_protection_sync_freezes_releases_of_public_repos_only(
    monkeypatch, is_private, passes
):
    calls = []
    repo = dataclasses.replace(REPO, is_private=is_private)

    async def fake_list_repos(owner, **kwargs):
        return [repo]

    async def fake_run_parallel(repos, worker, **kwargs):
        calls.append(repos)
        return []

    monkeypatch.setattr(repo_admin, "list_repos", fake_list_repos)
    monkeypatch.setattr(repo_admin, "run_parallel", fake_run_parallel)
    monkeypatch.setattr(repo_admin, "default_branch_protection_exclude", set)
    args = argparse.Namespace(repos=[], skip=None, dry_run=True, verbose=False)
    await repo_admin.cmd_protection_sync(args)
    assert len(calls) == passes


def _protection_sync_with_failing_repo(monkeypatch, error):
    other = dataclasses.replace(REPO, name="other")
    frozen = []

    async def fake_list_repos(owner, **kwargs):
        return [REPO, other]

    def fake_protection_worker(*a, **k):
        async def worker(repo):
            if repo is REPO:
                raise error
            return repo_admin.RepoResult(
                repo, repo.name, Status.LIMITED, tag=protection.Tag.NO_GATE
            )

        return worker

    def fake_freeze_worker(*a, **k):
        async def worker(repo):
            frozen.append(repo.name)
            return repo_admin.RepoResult(repo, repo.name, Status.OK)

        return worker

    monkeypatch.setattr(repo_admin, "list_repos", fake_list_repos)
    monkeypatch.setattr(repo_admin, "default_branch_protection_exclude", set)
    monkeypatch.setattr(
        protection, "make_branch_protection_worker", fake_protection_worker
    )
    monkeypatch.setattr(
        repo_admin.release_freeze, "make_release_freeze_worker", fake_freeze_worker
    )
    return frozen


async def test_a_failing_repo_does_not_keep_releases_from_being_frozen(
    monkeypatch, capsys
):
    frozen = _protection_sync_with_failing_repo(monkeypatch, GhError("boom"))
    args = argparse.Namespace(repos=[], skip=None, dry_run=False, verbose=False)
    assert await repo_admin.cmd_protection_sync(args) == 1
    assert sorted(frozen) == ["other", "repo"]
    captured = capsys.readouterr()
    assert "1 target(s) failed: repo" in captured.err
    assert "No gate job, checks left as they are: other" in captured.out


async def test_a_rate_limit_stops_protection_sync(monkeypatch):
    frozen = _protection_sync_with_failing_repo(
        monkeypatch, repo_admin.GhRateLimitError("limit")
    )
    args = argparse.Namespace(repos=[], skip=None, dry_run=False, verbose=False)
    with pytest.raises(repo_admin.GhRateLimitError):
        await repo_admin.cmd_protection_sync(args)
    assert frozen == []


# ---------------------------------------------------------------------------
# sync (meta)
# ---------------------------------------------------------------------------


async def test_cmd_sync_runs_squash_title_after_protection(monkeypatch):
    calls = []

    def recorder(name):
        async def fake(args):
            calls.append(name)
            return 0

        return fake

    monkeypatch.setattr(repo_admin, "_merge_settings_sync", recorder("merge-settings"))
    monkeypatch.setattr(repo_admin, "_features_sync", recorder("features"))
    monkeypatch.setattr(
        repo_admin, "cmd_protection_sync", recorder("branch-protection")
    )
    monkeypatch.setattr(repo_admin, "_squash_title_sync", recorder("squash-title"))
    monkeypatch.setattr(repo_admin, "cmd_security_sync", recorder("security-features"))
    monkeypatch.setattr(repo_admin, "cmd_pages_sync", recorder("pages"))
    monkeypatch.setattr(repo_admin, "_watch_sync", recorder("watch"))
    args = argparse.Namespace(dry_run=True, repos=[], skip=None, verbose=False)
    assert await repo_admin.cmd_sync(args) == 0
    assert calls == [
        "merge-settings",
        "features",
        "branch-protection",
        "squash-title",
        "security-features",
        "pages",
        "watch",
    ]


async def test_cmd_sync_continues_after_a_command_fails_and_returns_nonzero(
    monkeypatch,
):
    calls = []

    async def failing(args):
        calls.append("merge-settings")
        raise GhError("boom")

    async def fake_branch_protection(args):
        calls.append("branch-protection")
        return 0

    async def fake_features(args):
        calls.append("features")
        return 0

    async def fake_squash_title(args):
        calls.append("squash-title")
        return 0

    async def fake_security_features(args):
        calls.append("security-features")
        return 0

    async def fake_watch(args):
        calls.append("watch")
        return 0

    monkeypatch.setattr(repo_admin, "_merge_settings_sync", failing)
    monkeypatch.setattr(repo_admin, "_features_sync", fake_features)
    monkeypatch.setattr(repo_admin, "_squash_title_sync", fake_squash_title)
    monkeypatch.setattr(repo_admin, "cmd_protection_sync", fake_branch_protection)
    monkeypatch.setattr(repo_admin, "cmd_security_sync", fake_security_features)
    monkeypatch.setattr(repo_admin, "_watch_sync", fake_watch)
    args = argparse.Namespace(dry_run=True, repos=[], skip=None, verbose=False)
    assert await repo_admin.cmd_sync(args) == 1
    assert calls == [
        "merge-settings",
        "features",
        "branch-protection",
        "squash-title",
        "security-features",
        "watch",
    ]


async def test_cmd_sync_returns_nonzero_when_a_command_returns_nonzero(monkeypatch):
    async def fake_one(args):
        return 1

    async def fake_zero(args):
        return 0

    monkeypatch.setattr(repo_admin, "_merge_settings_sync", fake_one)
    monkeypatch.setattr(repo_admin, "_features_sync", fake_zero)
    monkeypatch.setattr(repo_admin, "_squash_title_sync", fake_zero)
    monkeypatch.setattr(repo_admin, "cmd_protection_sync", fake_zero)
    monkeypatch.setattr(repo_admin, "cmd_security_sync", fake_zero)
    monkeypatch.setattr(repo_admin, "_watch_sync", fake_zero)
    args = argparse.Namespace(dry_run=True, repos=[], skip=None, verbose=False)
    assert await repo_admin.cmd_sync(args) == 1


async def test_cmd_sync_runs_pages_sync_for_mapped_repos_only(monkeypatch):
    seen = []

    async def fake_zero(args):
        return 0

    async def fake_pages(args):
        seen.append(args.repos)
        return 0

    monkeypatch.setattr(repo_admin, "_merge_settings_sync", fake_zero)
    monkeypatch.setattr(repo_admin, "_features_sync", fake_zero)
    monkeypatch.setattr(repo_admin, "_squash_title_sync", fake_zero)
    monkeypatch.setattr(repo_admin, "cmd_protection_sync", fake_zero)
    monkeypatch.setattr(repo_admin, "cmd_security_sync", fake_zero)
    monkeypatch.setattr(repo_admin, "_watch_sync", fake_zero)
    monkeypatch.setattr(repo_admin, "cmd_pages_sync", fake_pages)
    monkeypatch.setattr(
        repo_admin.lib, "default_pages_domains", lambda: {"awesome-jj": DOMAIN}
    )
    args = argparse.Namespace(
        dry_run=True, repos=["awesome-jj", "other"], skip=None, verbose=False
    )
    assert await repo_admin.cmd_sync(args) == 0
    assert seen == [["awesome-jj"]]

    seen.clear()
    args = argparse.Namespace(dry_run=True, repos=["other"], skip=None, verbose=False)
    assert await repo_admin.cmd_sync(args) == 0
    assert seen == []


def test_sync_subcommand_is_registered_in_parser():
    args = repo_admin.build_parser().parse_args(["sync", "--dry-run"])
    assert args.func == repo_admin.cmd_sync
    assert args.dry_run is True


def test_short_flags_match_long_flags():
    parse = repo_admin.build_parser().parse_args
    a = parse(["protection", "sync", "-n", "-v", "-s", "x", "-c"])
    assert (a.dry_run, a.verbose, a.skip) == (True, True, "x")
    assert a.clear_stale_checks
    assert parse(["pages", "sync", "-e"]).enable is True
    assert parse(["pages", "config", "-d", "larve.net"]).domain == "larve.net"
    assert parse(["secrets", "sync", "-S", "a"]).secret == "a"
    assert parse(["variables", "sync", "-V", "a"]).variable == "a"
    b = parse(["activity", "-w", "3", "-H", "7", "-l", "5"])
    assert (b.window_months, b.half_life_days, b.limit) == (3, 7, 5)


# ---------------------------------------------------------------------------
# pages sync
# ---------------------------------------------------------------------------

DOMAIN = "awesome-jj.larve.net"

PAGES_REPO = Repo(
    name="repo",
    default_branch="main",
    is_private=False,
    is_fork=False,
    homepage=f"https://{DOMAIN}",
)


PAGES_LIVE = {"cname": DOMAIN, "https_enforced": True}


def _pages_worker(monkeypatch, pages, *, dry_run=False, enable=False):
    github = FakeGitHub(monkeypatch, {} if pages is None else {"/pages": pages})
    worker = repo_admin.make_pages_domain_worker(
        "hugoh", dry_run, {"repo": DOMAIN}, enable=enable
    )
    return worker, github


async def test_pages_at_target_is_unchanged(monkeypatch):
    worker, github = _pages_worker(monkeypatch, PAGES_LIVE)
    result = await worker(PAGES_REPO)
    assert result.status == Status.UNCHANGED
    assert result.line.endswith(f"unchanged: cname={DOMAIN}, https enforced")
    assert github.writes == []


@pytest.mark.parametrize("dry_run", [True, False])
async def test_pages_sets_the_domain_and_waits_for_its_certificate(
    monkeypatch, dry_run
):
    # Enforced for the old domain, so it says nothing about the new one.
    live = {"cname": "old.example", "https_enforced": True}
    worker, github = _pages_worker(monkeypatch, live, dry_run=dry_run)
    result = await worker(PAGES_REPO)
    assert result.status == Status.LIMITED
    assert f"set cname -> {DOMAIN}; https cert pending" in result.line
    assert github.writes == ([] if dry_run else [("PUT", "/pages", {"cname": DOMAIN})])


@pytest.mark.parametrize("dry_run", [True, False])
async def test_pages_enforces_https_once_the_certificate_is_there(monkeypatch, dry_run):
    live = {
        "cname": DOMAIN,
        "https_enforced": False,
        "https_certificate": {"state": "approved"},
    }
    worker, github = _pages_worker(monkeypatch, live, dry_run=dry_run)
    result = await worker(PAGES_REPO)
    assert result.status == Status.OK
    assert "set https_enforced -> true" in result.line
    expected = [] if dry_run else [("PUT", "/pages", {"https_enforced": True})]
    assert github.writes == expected


@pytest.mark.parametrize("certificate", [{}, {"https_certificate": {"state": "new"}}])
async def test_pages_without_a_certificate_yet_is_limited(monkeypatch, certificate):
    live = {"cname": DOMAIN, "https_enforced": False, **certificate}
    worker, github = _pages_worker(monkeypatch, live)
    result = await worker(PAGES_REPO)
    assert result.status == Status.LIMITED_UNCHANGED
    assert "https cert pending" in result.line
    assert github.writes == []


@pytest.mark.parametrize("dry_run", [True, False])
async def test_pages_points_the_homepage_at_the_domain(monkeypatch, dry_run):
    worker, github = _pages_worker(monkeypatch, PAGES_LIVE, dry_run=dry_run)
    result = await worker(REPO)
    assert result.status == Status.OK
    assert f"set homepage -> https://{DOMAIN}" in result.line
    expected = [] if dry_run else [("PATCH", "", {"homepage": f"https://{DOMAIN}"})]
    assert github.writes == expected


async def test_pages_not_enabled_is_an_error_without_enable(monkeypatch):
    worker, github = _pages_worker(monkeypatch, None)
    with pytest.raises(GhError, match="Pages is not enabled on hugoh/repo"):
        await worker(PAGES_REPO)
    assert github.writes == []


@pytest.mark.parametrize("dry_run", [True, False])
async def test_pages_enable_creates_the_site_then_sets_its_domain(monkeypatch, dry_run):
    worker, github = _pages_worker(monkeypatch, None, dry_run=dry_run, enable=True)
    result = await worker(PAGES_REPO)
    assert result.status == Status.LIMITED
    assert f"set Pages -> built by a workflow, cname -> {DOMAIN}" in result.line
    writes = [
        ("POST", "/pages", {"build_type": "workflow"}),
        ("PUT", "/pages", {"cname": DOMAIN}),
    ]
    assert github.writes == ([] if dry_run else writes)


def test_pages_sync_enable_flag_is_parsed():
    args = repo_admin.build_parser().parse_args(["pages", "sync", "--enable"])
    assert args.enable is True


@pytest.mark.parametrize("dry_run", [True, False])
async def test_pages_disable_deletes_the_site(monkeypatch, dry_run):
    github = FakeGitHub(monkeypatch, {"/pages": {"cname": DOMAIN}})
    result = await repo_admin.make_pages_disable_worker("hugoh", dry_run)(PAGES_REPO)
    assert result.status == Status.OK
    assert f"Pages (cname={DOMAIN})" in result.line
    assert github.writes == ([] if dry_run else [("DELETE", "/pages", None)])


async def test_pages_disable_unchanged_when_already_disabled(monkeypatch):
    github = FakeGitHub(monkeypatch)
    result = await repo_admin.make_pages_disable_worker("hugoh", False)(PAGES_REPO)
    assert result.status == Status.UNCHANGED
    assert github.writes == []


@pytest.mark.parametrize("dry_run", [True, False])
async def test_pages_unset_url_clears_the_homepage(monkeypatch, dry_run):
    github = FakeGitHub(monkeypatch)
    worker = repo_admin.make_pages_unset_url_worker("hugoh", dry_run)
    result = await worker(PAGES_REPO)
    assert result.status == Status.OK
    assert f"homepage {PAGES_REPO.homepage}" in result.line
    assert github.writes == ([] if dry_run else [("PATCH", "", {"homepage": ""})])
    github.writes.clear()
    assert (await worker(REPO)).status == Status.UNCHANGED
    assert github.writes == []


@pytest.mark.parametrize("cmd", ["cmd_pages_disable", "cmd_pages_unset_url"])
async def test_pages_teardown_commands_require_unmapped_repos(monkeypatch, capsys, cmd):
    monkeypatch.setattr(
        repo_admin.lib, "default_pages_domains", lambda: {"awesome-jj": DOMAIN}
    )
    fn = getattr(repo_admin, cmd)
    for repos in ([], ["awesome-jj"]):
        args = argparse.Namespace(dry_run=True, repos=repos, skip=None, verbose=False)
        assert await fn(args) == 1
    assert "awesome-jj" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("verb", "func"),
    [("disable", "cmd_pages_disable"), ("unset-url", "cmd_pages_unset_url")],
)
def test_pages_teardown_subcommands_are_registered(verb, func):
    args = repo_admin.build_parser().parse_args(["pages", verb, "r", "--dry-run"])
    assert args.func == getattr(repo_admin, func)
    assert args.repos == ["r"]


async def test_cmd_pages_sync_defaults_to_mapped_repos(monkeypatch):
    monkeypatch.setattr(
        repo_admin.lib, "default_pages_domains", lambda: {"awesome-jj": DOMAIN}
    )
    seen, fake_list_repos = _capturing_list_repos()
    monkeypatch.setattr(repo_admin, "list_repos", fake_list_repos)
    args = argparse.Namespace(dry_run=True, repos=[], skip=None, verbose=False)
    assert await repo_admin.cmd_pages_sync(args) == 0
    assert seen == {
        "only": {"awesome-jj"},
        "skip": None,
        "require_only_match": False,
    }


async def test_cmd_pages_sync_with_an_empty_mapping_touches_no_repo(monkeypatch):
    monkeypatch.setattr(repo_admin.lib, "default_pages_domains", dict)

    async def fail(*a, **k):
        raise AssertionError("an empty mapping must not mean every repo")

    monkeypatch.setattr(repo_admin, "list_repos", fail)
    args = argparse.Namespace(dry_run=False, repos=[], skip=None, verbose=False)
    assert await repo_admin.cmd_pages_sync(args) == 0


async def test_cmd_pages_sync_errors_on_unmapped_repo(monkeypatch, capsys):
    monkeypatch.setattr(
        repo_admin.lib, "default_pages_domains", lambda: {"awesome-jj": DOMAIN}
    )
    args = argparse.Namespace(
        dry_run=True, repos=["not-mapped"], skip=None, verbose=False
    )
    assert await repo_admin.cmd_pages_sync(args) == 1
    assert "not-mapped" in capsys.readouterr().err


def test_pages_sync_subcommand_is_registered_in_parser():
    args = repo_admin.build_parser().parse_args(["pages", "sync", "--dry-run"])
    assert args.func == repo_admin.cmd_pages_sync
    assert args.dry_run is True


# ---------------------------------------------------------------------------
# pages status
# ---------------------------------------------------------------------------


async def test_cmd_pages_status_lists_enabled_repos_and_flags_unmapped(
    monkeypatch, capsys
):
    mapped_repo = Repo(
        name="awesome-jj",
        default_branch="main",
        is_private=False,
        is_fork=False,
        homepage=f"https://{DOMAIN}",
    )
    unmapped_repo = Repo(
        name="other-repo", default_branch="main", is_private=False, is_fork=False
    )
    disabled_repo = Repo(
        name="no-pages", default_branch="main", is_private=False, is_fork=False
    )

    async def fake_list_repos(owner, *, only=None, skip=None, require_only_match=False):
        return [mapped_repo, unmapped_repo, disabled_repo]

    pages_configs = {
        "awesome-jj": _FakeResponseWithJson(
            200,
            {
                "cname": DOMAIN,
                "https_enforced": True,
                "html_url": f"https://{DOMAIN}",
            },
        ),
        "other-repo": _FakeResponseWithJson(
            200,
            {
                "cname": None,
                "https_enforced": False,
                "html_url": "https://hugoh.github.io/other-repo/",
            },
        ),
        "no-pages": _FakeResponseWithJson(404, {}),
    }

    async def fake_api_raw(method, path, **kwargs):
        name = path.split("/")[3]
        return pages_configs[name]

    monkeypatch.setenv("COLUMNS", "200")
    monkeypatch.setattr(repo_admin, "list_repos", fake_list_repos)
    monkeypatch.setattr(repo_admin, "api_raw", fake_api_raw)
    monkeypatch.setattr(
        repo_admin.lib, "default_pages_domains", lambda: {"awesome-jj": DOMAIN}
    )

    args = argparse.Namespace(repos=[], skip=None)
    assert await repo_admin.cmd_pages_status(args) == 0
    out = capsys.readouterr().out
    assert "awesome-jj" in out
    assert "other-repo" in out
    assert "no-pages" not in out
    assert f"https://{DOMAIN}" in out
    assert "https://hugoh.github.io/other-repo/" in out
    assert "not in config/pages-domains.yaml" in out
    assert "other-repo" in out.split("not in config/pages-domains.yaml")[1]
    assert "HOMEPAGE" in out
    assert "(none)" in out


def test_pages_status_subcommand_is_registered_in_parser():
    args = repo_admin.build_parser().parse_args(["pages", "status"])
    assert args.func == repo_admin.cmd_pages_status


# ---------------------------------------------------------------------------
# pages config
# ---------------------------------------------------------------------------


def test_pages_domain_suggest_appends_domain():
    assert repo_admin.pages_domain_suggest("awesome-jj", "larve.net") == (
        "awesome-jj.larve.net"
    )


def test_pages_domain_suggest_replaces_dots_in_repo_name_with_dashes():
    assert repo_admin.pages_domain_suggest("AppBadgeWatcher.spoon", "larve.net") == (
        "AppBadgeWatcher-spoon.larve.net"
    )


async def test_cmd_pages_config_uses_explicit_repos_without_api_calls(
    monkeypatch, capsys
):
    async def fail_list_repos(*a, **k):
        raise AssertionError("should not query GitHub when --only is given")

    monkeypatch.setattr(repo_admin, "list_repos", fail_list_repos)
    args = argparse.Namespace(
        domain="larve.net", repos=["awesome-jj", "hrd"], skip=None
    )
    assert await repo_admin.cmd_pages_config(args) == 0
    out = capsys.readouterr().out
    assert "awesome-jj: awesome-jj.larve.net" in out
    assert "hrd: hrd.larve.net" in out


async def test_cmd_pages_config_auto_discovers_unmapped_enabled_repos(
    monkeypatch, capsys
):
    mapped_repo = Repo(
        name="awesome-jj", default_branch="main", is_private=False, is_fork=False
    )
    unmapped_repo = Repo(
        name="AppBadgeWatcher.spoon",
        default_branch="main",
        is_private=False,
        is_fork=False,
    )

    async def fake_list_repos(owner, *, only=None, skip=None, require_only_match=False):
        return [mapped_repo, unmapped_repo]

    async def fake_pages_enabled_repos(repos):
        return [
            (mapped_repo, {"cname": DOMAIN}),
            (unmapped_repo, {"cname": None}),
        ]

    monkeypatch.setattr(repo_admin, "list_repos", fake_list_repos)
    monkeypatch.setattr(repo_admin, "_pages_enabled_repos", fake_pages_enabled_repos)
    monkeypatch.setattr(
        repo_admin.lib, "default_pages_domains", lambda: {"awesome-jj": DOMAIN}
    )

    args = argparse.Namespace(domain="larve.net", repos=[], skip=None)
    assert await repo_admin.cmd_pages_config(args) == 0
    out = capsys.readouterr().out
    assert "AppBadgeWatcher-spoon.larve.net" in out
    assert "awesome-jj" not in out


def test_pages_config_subcommand_is_registered_in_parser():
    args = repo_admin.build_parser().parse_args(
        ["pages", "config", "--domain", "larve.net"]
    )
    assert args.func == repo_admin.cmd_pages_config
    assert args.domain == "larve.net"


# ---------------------------------------------------------------------------
# secrets sync
# ---------------------------------------------------------------------------


def test_secrets_sync_line_dry_run():
    assert repo_admin.secrets_sync_line("NAME", "repo", dry_run=True) == (
        f"{'repo':<30} would set NAME"
    )


def test_secrets_sync_line_apply():
    assert repo_admin.secrets_sync_line("NAME", "repo", dry_run=False) == (
        f"{'repo':<30} set NAME"
    )


async def test_secrets_sync_worker_dry_run_does_not_call_set_repo_secret(monkeypatch):
    async def fail_set_repo_secret(*a, **k):
        raise AssertionError("dry-run should not call set_repo_secret")

    monkeypatch.setattr(repo_admin.lib, "set_repo_secret", fail_set_repo_secret)
    worker = repo_admin.make_secrets_sync_worker(
        owner="hugoh", dry_run=True, secret_name="NAME", value="the-value"
    )
    result = await worker(REPO)
    assert result.status == Status.OK
    assert "would set NAME" in result.line


async def test_secrets_sync_worker_apply_calls_set_repo_secret(monkeypatch):
    calls = []

    async def fake_set_repo_secret(owner, repo_name, secret_name, value):
        calls.append((owner, repo_name, secret_name, value))

    monkeypatch.setattr(repo_admin.lib, "set_repo_secret", fake_set_repo_secret)
    worker = repo_admin.make_secrets_sync_worker(
        owner="hugoh", dry_run=False, secret_name="NAME", value="the-value"
    )
    result = await worker(REPO)
    assert result.status == Status.OK
    assert calls == [("hugoh", "repo", "NAME", "the-value")]


def _recording_list_repos(monkeypatch):
    seen_only = []

    async def fake_set(*a, **k):
        pass

    monkeypatch.setattr(repo_admin.lib, "set_repo_secret", fake_set)
    monkeypatch.setattr(repo_admin.lib, "set_repo_variable", fake_set)

    async def fake_list_repos(owner, *, only=None, skip=None, require_only_match=False):
        seen_only.append(only)
        return [dataclasses.replace(REPO, name=name) for name in sorted(only or [])]

    return seen_only, fake_list_repos


def _binding(repos, value):
    return {"repos": list(repos), "value": value}


async def test_cmd_secrets_sync_defaults_to_all_configured_secrets(monkeypatch):
    monkeypatch.setattr(
        repo_admin.lib,
        "load_secrets",
        lambda: {
            "NAME_A": [_binding(["repo-a"], "va")],
            "NAME_B": [_binding(["repo-b"], "vb")],
        },
    )
    seen_only, fake_list_repos = _recording_list_repos(monkeypatch)
    monkeypatch.setattr(repo_admin, "list_repos", fake_list_repos)
    args = argparse.Namespace(
        dry_run=False, repos=[], skip=None, secret=None, verbose=False
    )
    assert await repo_admin.cmd_secrets_sync(args) == 0
    assert seen_only == [{"repo-a", "repo-b"}]


async def test_cmd_secrets_sync_pushes_each_binding_with_its_own_value(monkeypatch):
    monkeypatch.setattr(
        repo_admin.lib,
        "load_secrets",
        lambda: {
            "GIST_TOKEN": [
                _binding(["config"], "tok-config"),
                _binding(["gh-digest"], "tok-digest"),
            ]
        },
    )

    async def fake_list_repos(owner, *, only=None, skip=None, require_only_match=False):
        return [
            Repo(name=n, default_branch="main", is_private=False, is_fork=False)
            for n in sorted(only or [])
        ]

    monkeypatch.setattr(repo_admin, "list_repos", fake_list_repos)
    calls = []

    async def fake_set_repo_secret(owner, repo_name, secret_name, value):
        calls.append((repo_name, value))

    monkeypatch.setattr(repo_admin.lib, "set_repo_secret", fake_set_repo_secret)
    args = argparse.Namespace(
        dry_run=False, repos=[], skip=None, secret=None, verbose=False
    )
    assert await repo_admin.cmd_secrets_sync(args) == 0
    assert sorted(calls) == [("config", "tok-config"), ("gh-digest", "tok-digest")]


async def test_cmd_secrets_sync_skips_secret_when_filters_leave_no_repos(monkeypatch):
    monkeypatch.setattr(
        repo_admin.lib, "load_secrets", lambda: {"NAME_A": [_binding(["repo-a"], "va")]}
    )

    async def fake_list_repos(owner, *, only=None, skip=None, require_only_match=False):
        raise AssertionError(
            "must not call list_repos when the target repo set is empty"
        )

    monkeypatch.setattr(repo_admin, "list_repos", fake_list_repos)
    args = argparse.Namespace(
        dry_run=False, repos=[], skip="repo-a", secret=None, verbose=False
    )
    assert await repo_admin.cmd_secrets_sync(args) == 0


async def test_cmd_secrets_sync_errors_on_unknown_secret_name(monkeypatch, capsys):
    monkeypatch.setattr(
        repo_admin.lib, "load_secrets", lambda: {"NAME_A": [_binding(["repo-a"], "va")]}
    )
    args = argparse.Namespace(
        dry_run=True, repos=[], skip=None, secret="NOT_CONFIGURED", verbose=False
    )
    assert await repo_admin.cmd_secrets_sync(args) == 1
    assert "NOT_CONFIGURED" in capsys.readouterr().err


async def test_cmd_secrets_sync_sets_every_environment_of_a_binding(
    monkeypatch, capsys
):
    binding = {**_binding(["repo-a"], "va"), "environment": ["release", "prerelease"]}
    monkeypatch.setattr(repo_admin.lib, "load_secrets", lambda: {"NAME_A": [binding]})
    calls = []

    async def fake_set_repo_secret(owner, repo, name, value, **scope):
        calls.append((repo, name, value, scope))

    monkeypatch.setattr(repo_admin.lib, "set_repo_secret", fake_set_repo_secret)

    async def fake_list_repos(owner, *, only=None, **kwargs):
        return [
            Repo(name="repo-a", default_branch="main", is_private=False, is_fork=False)
        ]

    monkeypatch.setattr(repo_admin, "list_repos", fake_list_repos)
    args = argparse.Namespace(
        dry_run=False, repos=[], skip=None, secret=None, verbose=True
    )
    assert await repo_admin.cmd_secrets_sync(args) == 0
    assert calls == [
        ("repo-a", "NAME_A", "va", {"environment": "release"}),
        ("repo-a", "NAME_A", "va", {"environment": "prerelease"}),
    ]
    assert "set NAME_A (prerelease)" in capsys.readouterr().out


async def test_cmd_secrets_sync_only_filters_within_each_binding(monkeypatch):
    monkeypatch.setattr(
        repo_admin.lib,
        "load_secrets",
        lambda: {
            "NAME_A": [_binding(["repo-a", "repo-shared"], "va")],
            "NAME_B": [_binding(["repo-b", "repo-shared"], "vb")],
        },
    )
    seen_only, fake_list_repos = _recording_list_repos(monkeypatch)
    monkeypatch.setattr(repo_admin, "list_repos", fake_list_repos)
    args = argparse.Namespace(
        dry_run=False, repos=["repo-shared"], skip=None, secret=None, verbose=False
    )
    assert await repo_admin.cmd_secrets_sync(args) == 0
    assert seen_only == [{"repo-shared"}]


async def test_cmd_secrets_sync_errors_on_empty_value(monkeypatch, capsys):
    monkeypatch.setattr(
        repo_admin.lib,
        "load_secrets",
        lambda: {
            "NAME_A": [_binding(["repo-a"], "")],
            "NAME_B": [_binding(["repo-b"], "vb")],
        },
    )
    processed, fake_list_repos = _recording_list_repos(monkeypatch)
    monkeypatch.setattr(repo_admin, "list_repos", fake_list_repos)
    args = argparse.Namespace(
        dry_run=False, repos=[], skip=None, secret=None, verbose=False
    )
    assert await repo_admin.cmd_secrets_sync(args) == 1
    assert "NAME_A" in capsys.readouterr().err
    assert processed == [{"repo-b"}]


async def test_cmd_secrets_sync_reports_a_repo_it_cannot_find(monkeypatch, capsys):
    monkeypatch.setattr(
        repo_admin.lib,
        "load_secrets",
        lambda: {"NAME_A": [_binding(["repo", "typo"], "va")]},
    )

    async def fake_list_repos(owner, **kwargs):
        return [REPO]

    monkeypatch.setattr(repo_admin, "list_repos", fake_list_repos)
    calls = []

    async def fake_set_repo_secret(owner, repo_name, secret_name, value):
        calls.append(repo_name)

    monkeypatch.setattr(repo_admin.lib, "set_repo_secret", fake_set_repo_secret)
    args = argparse.Namespace(
        dry_run=False, repos=[], skip=None, secret=None, verbose=False
    )
    assert await repo_admin.cmd_secrets_sync(args) == 1
    assert calls == ["repo"]
    err = capsys.readouterr().err
    assert "NAME_A" in err
    assert "typo" in err


async def test_cmd_environments_sync_reports_a_repo_it_cannot_find(monkeypatch, capsys):
    monkeypatch.setattr(
        repo_admin.lib, "default_environments", lambda: {"typo": {"pypi": {}}}
    )

    async def fake_list_repos(owner, **kwargs):
        return []

    monkeypatch.setattr(repo_admin, "list_repos", fake_list_repos)
    args = argparse.Namespace(dry_run=True, repos=[], skip=None, verbose=False)
    assert await repo_admin.cmd_environments_sync(args) == 1
    assert "typo" in capsys.readouterr().err


async def test_cmd_secrets_sync_dry_run_still_reads_the_mapping(monkeypatch):
    monkeypatch.setattr(
        repo_admin.lib, "load_secrets", lambda: {"NAME_A": [_binding(["repo-a"], "")]}
    )
    seen_only, fake_list_repos = _recording_list_repos(monkeypatch)
    monkeypatch.setattr(repo_admin, "list_repos", fake_list_repos)

    async def fail_set(*a, **k):
        raise AssertionError("dry-run must not call set_repo_secret")

    monkeypatch.setattr(repo_admin.lib, "set_repo_secret", fail_set)
    args = argparse.Namespace(
        dry_run=True, repos=[], skip=None, secret=None, verbose=False
    )
    assert await repo_admin.cmd_secrets_sync(args) == 0
    assert seen_only == [{"repo-a"}]


def _count_default_owner_calls(monkeypatch):
    calls = []
    real_default_owner = repo_admin.default_owner

    async def counting_default_owner():
        calls.append(1)
        return await real_default_owner()

    monkeypatch.setattr(repo_admin, "default_owner", counting_default_owner)
    return calls


async def test_cmd_secrets_sync_resolves_owner_once(monkeypatch):
    monkeypatch.setattr(
        repo_admin.lib, "load_secrets", lambda: {"NAME_A": [_binding(["repo-a"], "va")]}
    )
    _, fake_list_repos = _recording_list_repos(monkeypatch)
    monkeypatch.setattr(repo_admin, "list_repos", fake_list_repos)
    calls = _count_default_owner_calls(monkeypatch)
    args = argparse.Namespace(
        dry_run=False, repos=[], skip=None, secret=None, verbose=False
    )
    assert await repo_admin.cmd_secrets_sync(args) == 0
    assert calls == [1]


def test_secrets_sync_subcommand_is_registered_in_parser():
    args = repo_admin.build_parser().parse_args(
        ["secrets", "sync", "--dry-run", "--secret", "NAME"]
    )
    assert args.func == repo_admin.cmd_secrets_sync
    assert args.secret == "NAME"


# ---------------------------------------------------------------------------
# secrets edit
# ---------------------------------------------------------------------------


def test_secrets_edit_template_seeds_empty_values_for_each_name():
    assert repo_admin.secrets_edit_template({"NAME_B", "NAME_A"}) == (
        "NAME_A: ''\nNAME_B: ''\n"
    )


async def test_cmd_secrets_edit_seeds_example_when_file_missing(monkeypatch):
    monkeypatch.setattr(repo_admin.lib, "SECRETS_ENC_FILE", _MissingPath())
    seeded = []
    monkeypatch.setattr(repo_admin.lib, "init_secrets_file", seeded.append)
    monkeypatch.setattr(repo_admin.lib, "edit_secrets_file", lambda: 0)
    monkeypatch.setattr(repo_admin.lib, "load_secrets", dict)

    assert await repo_admin.cmd_secrets_edit(argparse.Namespace()) == 0
    assert seeded == [repo_admin._SECRETS_EDIT_EXAMPLE]


async def test_cmd_secrets_edit_does_not_seed_when_file_present(monkeypatch):
    monkeypatch.setattr(repo_admin.lib, "SECRETS_ENC_FILE", _PresentPath())

    def fail_init(*a, **k):
        raise AssertionError("should not seed when the file already exists")

    monkeypatch.setattr(repo_admin.lib, "init_secrets_file", fail_init)
    monkeypatch.setattr(repo_admin.lib, "edit_secrets_file", lambda: 0)
    monkeypatch.setattr(repo_admin.lib, "load_secrets", lambda: {"N": []})

    assert await repo_admin.cmd_secrets_edit(argparse.Namespace()) == 0


async def test_cmd_secrets_edit_returns_error_when_sops_exits_nonzero(
    monkeypatch, capsys
):
    monkeypatch.setattr(repo_admin.lib, "SECRETS_ENC_FILE", _PresentPath())
    monkeypatch.setattr(repo_admin.lib, "edit_secrets_file", lambda: 1)

    def fail_load():
        raise AssertionError("should not re-parse when the edit itself failed")

    monkeypatch.setattr(repo_admin.lib, "load_secrets", fail_load)

    assert await repo_admin.cmd_secrets_edit(argparse.Namespace()) == 1
    assert "sops" in capsys.readouterr().err


async def test_cmd_secrets_edit_warns_about_a_malformed_binding(monkeypatch, capsys):
    monkeypatch.setattr(repo_admin.lib, "SECRETS_ENC_FILE", _PresentPath())
    monkeypatch.setattr(repo_admin.lib, "edit_secrets_file", lambda: 0)

    def bad_load():
        raise GhError("NAME in secrets.enc.yaml: expected a list of {repos, value}")

    monkeypatch.setattr(repo_admin.lib, "load_secrets", bad_load)

    assert await repo_admin.cmd_secrets_edit(argparse.Namespace()) == 0
    assert "expected a list" in capsys.readouterr().err


def test_secrets_edit_subcommand_is_registered_in_parser():
    args = repo_admin.build_parser().parse_args(["secrets", "edit"])
    assert args.func == repo_admin.cmd_secrets_edit


# ---------------------------------------------------------------------------
# variables sync / edit
# ---------------------------------------------------------------------------


async def test_variables_sync_worker_apply_calls_set_repo_variable(monkeypatch):
    calls = []

    async def fake_set_repo_variable(owner, repo_name, name, value):
        calls.append((owner, repo_name, name, value))

    monkeypatch.setattr(repo_admin.lib, "set_repo_variable", fake_set_repo_variable)
    worker = repo_admin.make_variables_sync_worker(
        owner="hugoh", dry_run=False, name="SMTP_HOST", value="mail.example"
    )
    result = await worker(REPO)
    assert result.status == Status.OK
    assert calls == [("hugoh", "repo", "SMTP_HOST", "mail.example")]


async def test_variables_sync_worker_dry_run_does_not_call_set_repo_variable(
    monkeypatch,
):
    async def fail(*a, **k):
        raise AssertionError("dry-run must not call set_repo_variable")

    monkeypatch.setattr(repo_admin.lib, "set_repo_variable", fail)
    worker = repo_admin.make_variables_sync_worker(
        owner="hugoh", dry_run=True, name="SMTP_HOST", value="x"
    )
    result = await worker(REPO)
    assert "would set SMTP_HOST" in result.line


async def test_cmd_variables_sync_defaults_to_all_configured_variables(monkeypatch):
    monkeypatch.setattr(
        repo_admin.lib, "default_variables", lambda: {"A": ["repo-a"], "B": ["repo-b"]}
    )
    monkeypatch.setattr(
        repo_admin.lib, "decrypt_variables", lambda: {"A": "1", "B": "2"}
    )
    seen_only, fake_list_repos = _recording_list_repos(monkeypatch)
    monkeypatch.setattr(repo_admin, "list_repos", fake_list_repos)
    args = argparse.Namespace(
        dry_run=False, repos=[], skip=None, variable=None, verbose=False
    )
    assert await repo_admin.cmd_variables_sync(args) == 0
    assert seen_only == [{"repo-a", "repo-b"}]


async def test_cmd_variables_sync_errors_on_unknown_variable_name(monkeypatch, capsys):
    monkeypatch.setattr(repo_admin.lib, "default_variables", lambda: {"A": ["repo-a"]})
    args = argparse.Namespace(
        dry_run=True, repos=[], skip=None, variable="NOPE", verbose=False
    )
    assert await repo_admin.cmd_variables_sync(args) == 1
    err = capsys.readouterr().err
    assert "NOPE" in err
    assert "config/variables.yaml" in err


async def test_cmd_variables_sync_resolves_owner_once(monkeypatch):
    monkeypatch.setattr(repo_admin.lib, "default_variables", lambda: {"A": ["repo-a"]})
    monkeypatch.setattr(repo_admin.lib, "decrypt_variables", lambda: {"A": "1"})
    _, fake_list_repos = _recording_list_repos(monkeypatch)
    monkeypatch.setattr(repo_admin, "list_repos", fake_list_repos)
    calls = _count_default_owner_calls(monkeypatch)
    args = argparse.Namespace(
        dry_run=False, repos=[], skip=None, variable=None, verbose=False
    )
    assert await repo_admin.cmd_variables_sync(args) == 0
    assert calls == [1]


def test_variables_sync_subcommand_is_registered_in_parser():
    args = repo_admin.build_parser().parse_args(
        ["variables", "sync", "--dry-run", "--variable", "SMTP_HOST"]
    )
    assert args.func == repo_admin.cmd_variables_sync
    assert args.variable == "SMTP_HOST"


def test_variables_edit_subcommand_is_registered_in_parser():
    args = repo_admin.build_parser().parse_args(["variables", "edit"])
    assert args.func == repo_admin.cmd_variables_edit


async def test_cmd_variables_edit_seeds_variables_enc_file_when_missing(monkeypatch):
    monkeypatch.setattr(
        repo_admin.lib, "default_variables", lambda: {"SMTP_HOST": ["r"]}
    )
    monkeypatch.setattr(repo_admin.lib, "VARIABLES_ENC_FILE", _MissingPath())
    seeded = []
    monkeypatch.setattr(repo_admin.lib, "init_variables_file", seeded.append)
    monkeypatch.setattr(repo_admin.lib, "edit_variables_file", lambda: 0)
    monkeypatch.setattr(repo_admin.lib, "decrypt_variables", lambda: {"SMTP_HOST": "v"})
    assert await repo_admin.cmd_variables_edit(argparse.Namespace()) == 0
    assert seeded == ["SMTP_HOST: ''\n"]


# ---------------------------------------------------------------------------
# config bootstrap
# ---------------------------------------------------------------------------


def test_add_repo_to_config_map_appends_repo_and_reports_it(tmp_path):
    path = tmp_path / "variables.yaml"
    path.write_text("EXISTING:\n  repos: [other]\n")
    added = repo_admin._add_repo_to_config_map(path, {"EXISTING", "NEW"}, "gh-digest")
    assert sorted(added) == ["EXISTING", "NEW"]
    import yaml

    written = yaml.safe_load(path.read_text())
    assert written["EXISTING"]["repos"] == ["other", "gh-digest"]
    assert written["NEW"]["repos"] == ["gh-digest"]


def test_add_repo_to_config_map_no_write_when_repo_already_listed(tmp_path):
    path = tmp_path / "variables.yaml"
    path.write_text("N:\n  repos:   [gh-digest]\n")
    before = path.read_text()
    assert repo_admin._add_repo_to_config_map(path, {"N"}, "gh-digest") == []
    assert path.read_text() == before


@pytest.mark.parametrize("pad", ["", "  "])
def test_add_repo_to_config_map_keeps_comments_and_layout(tmp_path, pad):
    path = tmp_path / "variables.yaml"
    path.write_text(
        f"""# Hand-written header.

ZED: # not sorted
  repos:
  {pad}- "b" # why b
  {pad}- a

# About HOST.
HOST:
  repos: [x] # inline
"""
    )
    repo_admin._add_repo_to_config_map(path, {"ZED", "HOST", "NEW"}, "c")
    assert path.read_text() == (
        f"""# Hand-written header.

ZED: # not sorted
  repos:
  {pad}- "b" # why b
  {pad}- a
  {pad}- c

# About HOST.
HOST:
  repos: [x, c] # inline
NEW:
  repos:
  {pad}- c
"""
    )


def test_add_repo_to_config_map_keeps_a_file_of_only_comments(tmp_path):
    path = tmp_path / "variables.yaml"
    path.write_text("# Nothing yet.\n")
    repo_admin._add_repo_to_config_map(path, {"N"}, "r")
    assert path.read_text() == "# Nothing yet.\nN:\n  repos:\n    - r\n"


def test_add_repo_to_config_map_creates_the_file(tmp_path):
    path = tmp_path / "variables.yaml"
    repo_admin._add_repo_to_config_map(path, {"N"}, "r")
    header = repo_admin.CONFIG_MAP_HEADER
    assert path.read_text() == header + "N:\n  repos:\n    - r\n"


def test_prompt_missing_values_skips_present_and_writes_new(monkeypatch, tmp_path):
    enc = _PresentPath()
    monkeypatch.setattr(repo_admin.lib, "decrypt_variables", lambda: {"HAVE": "old"})
    written = {}
    monkeypatch.setattr(
        repo_admin.lib, "write_enc_file", lambda path, values: written.update(values)
    )
    got = repo_admin._prompt_missing_values(
        enc,
        {"HAVE", "NEED", "SKIP"},
        repo_admin.lib.decrypt_variables,
        lambda prompt: "typed" if "NEED" in prompt else "",
    )
    assert got == ["NEED"]
    assert written == {"HAVE": "old", "NEED": "typed"}


def test_bootstrap_secret_bindings_new_name_prompts_and_writes(monkeypatch):
    monkeypatch.setattr(repo_admin.lib, "SECRETS_ENC_FILE", _PresentPath())
    monkeypatch.setattr(repo_admin.lib, "load_secrets", dict)
    written = {}
    monkeypatch.setattr(
        repo_admin.lib, "write_enc_file", lambda path, values: written.update(values)
    )
    added = repo_admin._bootstrap_secret_bindings({"NEW"}, "gh-digest", lambda p: "tok")
    assert added == ["NEW"]
    assert written == {"NEW": [{"repos": ["gh-digest"], "value": "tok"}]}


def test_bootstrap_secret_bindings_skips_a_blank_value(monkeypatch):
    monkeypatch.setattr(repo_admin.lib, "SECRETS_ENC_FILE", _PresentPath())
    monkeypatch.setattr(repo_admin.lib, "load_secrets", dict)
    written = {}
    monkeypatch.setattr(
        repo_admin.lib, "write_enc_file", lambda path, values: written.update(values)
    )

    def prompt(text):
        return "tok" if "GIVEN" in text else ""

    names = {"BLANK", "GIVEN"}
    assert repo_admin._bootstrap_secret_bindings(names, "r", prompt) == ["GIVEN"]
    assert written == {"GIVEN": [{"repos": ["r"], "value": "tok"}]}


def test_bootstrap_secret_bindings_existing_name_joins_first_binding(monkeypatch):
    monkeypatch.setattr(repo_admin.lib, "SECRETS_ENC_FILE", _PresentPath())
    monkeypatch.setattr(
        repo_admin.lib,
        "load_secrets",
        lambda: {"PAT": [{"repos": ["repo-a"], "value": "shared"}]},
    )
    written = {}
    monkeypatch.setattr(
        repo_admin.lib, "write_enc_file", lambda path, values: written.update(values)
    )

    def fail_prompt(_):
        raise AssertionError("must not prompt when the name already has a value")

    added = repo_admin._bootstrap_secret_bindings({"PAT"}, "gh-digest", fail_prompt)
    assert added == ["PAT"]
    assert written == {"PAT": [{"repos": ["gh-digest", "repo-a"], "value": "shared"}]}


def test_bootstrap_secret_bindings_no_write_when_repo_already_bound(monkeypatch):
    monkeypatch.setattr(repo_admin.lib, "SECRETS_ENC_FILE", _PresentPath())
    monkeypatch.setattr(
        repo_admin.lib,
        "load_secrets",
        lambda: {"PAT": [{"repos": ["gh-digest"], "value": "v"}]},
    )

    def fail_write(*a, **k):
        raise AssertionError("nothing changed; should not re-encrypt")

    monkeypatch.setattr(repo_admin.lib, "write_enc_file", fail_write)
    assert repo_admin._bootstrap_secret_bindings({"PAT"}, "gh-digest", input) == []


async def test_cmd_config_bootstrap_adds_repo_and_prints_next_steps(
    monkeypatch, capsys
):
    monkeypatch.setattr(
        repo_admin.lib,
        "fetch_workflow_texts",
        _async_return(["${{ secrets.PAT }} ${{ vars.HOST }}"]),
    )
    var_added = []
    monkeypatch.setattr(
        repo_admin,
        "_add_repo_to_config_map",
        lambda path, names, repo: var_added.append((set(names), repo)),
    )
    monkeypatch.setattr(repo_admin, "_prompt_missing_values", lambda *a, **k: [])
    sec_added = []
    monkeypatch.setattr(
        repo_admin,
        "_bootstrap_secret_bindings",
        lambda names, repo, prompt: sec_added.append((set(names), repo)),
    )
    assert (
        await repo_admin.cmd_config_bootstrap(argparse.Namespace(repo="gh-digest")) == 0
    )
    out = capsys.readouterr().out
    assert "secrets sync gh-digest --dry-run" in out
    assert "variables sync gh-digest --dry-run" in out
    assert sec_added == [({"PAT"}, "gh-digest")]
    assert var_added == [({"HOST"}, "gh-digest")]


async def test_cmd_config_bootstrap_errors_when_no_workflows(monkeypatch, capsys):
    monkeypatch.setattr(repo_admin.lib, "fetch_workflow_texts", _async_return([]))
    assert await repo_admin.cmd_config_bootstrap(argparse.Namespace(repo="r")) == 1
    assert "no .github/workflows/" in capsys.readouterr().err


def test_config_bootstrap_subcommand_is_registered_in_parser():
    args = repo_admin.build_parser().parse_args(["config", "bootstrap", "gh-digest"])
    assert args.func == repo_admin.cmd_config_bootstrap
    assert args.repo == "gh-digest"


# ---------------------------------------------------------------------------
# activity
# ---------------------------------------------------------------------------


def test_activity_subcommand_is_registered_in_parser():
    args = repo_admin.build_parser().parse_args(["activity"])
    assert args.func == repo_admin.activity.run
    assert args.window_months == 12
    assert args.half_life_days == 30
    assert args.limit == 20


def test_activity_subcommand_accepts_custom_knobs():
    args = repo_admin.build_parser().parse_args(
        ["activity", "--window-months", "3", "--half-life-days", "7", "--limit", "5"]
    )
    assert args.window_months == 3
    assert args.half_life_days == 7
    assert args.limit == 5


# ---------------------------------------------------------------------------
# features sync
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("dry_run", [True, False])
async def test_features_send_only_what_differs(monkeypatch, dry_run):
    desired = {"issues": True, "wiki": False, "projects": False}
    monkeypatch.setattr(repo_admin.lib, "repo_features", lambda name: desired)
    live = {"has_issues": False, "has_wiki": True, "has_projects": False}
    github = FakeGitHub(monkeypatch, {"": live})
    result = await repo_admin.make_features_worker("hugoh", dry_run)(REPO)
    assert result.status == Status.OK
    assert "set: has_issues=True, has_wiki=False" in result.line
    todo = {"has_issues": True, "has_wiki": False}
    assert github.writes == ([] if dry_run else [("PATCH", "", todo)])


@pytest.mark.parametrize("desired", [{"wiki": False}, {}])
async def test_features_at_target_or_not_configured_are_left_alone(
    monkeypatch, desired
):
    monkeypatch.setattr(repo_admin.lib, "repo_features", lambda name: desired)
    github = FakeGitHub(monkeypatch, {"": {"has_wiki": False}})
    result = await repo_admin.make_features_worker("hugoh", False)(REPO)
    assert result.status == Status.UNCHANGED
    assert github.writes == []


def test_features_sync_subcommand_is_registered_in_parser():
    args = repo_admin.build_parser().parse_args(["features", "sync", "--dry-run"])
    assert args.func == repo_admin._features_sync


async def test_cmd_protection_sync_prints_nothing_when_nothing_needs_action(
    monkeypatch, capsys
):
    _stub_cmd_protection_sync(
        monkeypatch,
        results=[
            repo_admin.RepoResult(REPO, "repo: ok", Status.OK, tag=None),
        ],
    )
    args = argparse.Namespace(repos=[], skip=None, dry_run=False, verbose=False)
    await repo_admin.cmd_protection_sync(args)
    assert capsys.readouterr().out == ""


async def test_cmd_protection_sync_lists_repos_needing_manual_attention(
    monkeypatch, capsys
):
    _stub_cmd_protection_sync(
        monkeypatch,
        results=[
            repo_admin.RepoResult(
                REPO,
                "repo: multiple rulesets",
                Status.LIMITED_UNCHANGED,
                tag=protection.Tag.ATTENTION,
            )
        ],
    )
    args = argparse.Namespace(repos=[], skip=None, dry_run=False, verbose=False)
    await repo_admin.cmd_protection_sync(args)
    assert "Needs manual attention: repo" in capsys.readouterr().out


async def test_cmd_sync_stops_after_rate_limit_error(monkeypatch, capsys):
    ran = []

    async def limited(args):
        ran.append("merge")
        raise repo_admin.GhRateLimitError("GitHub API rate limit exceeded")

    async def later(args):
        ran.append("later")
        return 0

    monkeypatch.setattr(repo_admin, "_merge_settings_sync", limited)
    for name in (
        "_features_sync",
        "cmd_protection_sync",
        "_squash_title_sync",
        "cmd_security_sync",
        "_cmd_pages_sync_mapped_only",
        "_watch_sync",
    ):
        monkeypatch.setattr(repo_admin, name, later)
    args = argparse.Namespace()
    assert await repo_admin.cmd_sync(args) == 1
    assert ran == ["merge"]
    assert capsys.readouterr().err.count("rate limit") == 1


async def test_cmd_protection_sync_prints_the_audit_lines(monkeypatch, capsys):
    _stub_cmd_protection_sync(monkeypatch)

    def fake_worker(owner, dry_run, **kwargs):
        kwargs["audit"]["repo"] = repo_admin.audit.RepoAudit(
            ungated=["release"], red=["ci"]
        )

        async def worker(repo):
            raise AssertionError("run_parallel is stubbed")

        return worker

    monkeypatch.setattr(protection, "make_branch_protection_worker", fake_worker)
    args = argparse.Namespace(repos=[], skip=None, dry_run=True, verbose=False)
    await repo_admin.cmd_protection_sync(args)
    out = capsys.readouterr().out
    assert "Release not behind a gate: repo (release)" in out
    assert "Red default branch: repo (ci)" in out


async def test_features_in_the_listing_are_not_fetched_again(monkeypatch):
    monkeypatch.setattr(repo_admin.lib, "repo_features", lambda name: {"wiki": True})
    github = FakeGitHub(monkeypatch)
    listed = dataclasses.replace(REPO, features={"issues": True, "wiki": False})
    result = await repo_admin.make_features_worker("hugoh", True)(listed)
    assert "would set: has_wiki=True" in result.line
    assert github.reads == []


# ---------------------------------------------------------------------------
# watch sync
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["repo", "REPO"])
async def test_watch_leaves_a_watched_repo_alone(monkeypatch, name):
    github = FakeGitHub(monkeypatch)
    worker = repo_admin.make_watch_worker("hugoh", False, {"hugoh/repo"})
    result = await worker(dataclasses.replace(REPO, name=name))
    assert result.status == Status.UNCHANGED
    assert github.writes == []


@pytest.mark.parametrize("dry_run", [True, False])
async def test_watch_subscribes_when_not_watching(monkeypatch, dry_run):
    github = FakeGitHub(monkeypatch)
    result = await repo_admin.make_watch_worker("hugoh", dry_run, set())(REPO)
    assert result.status == Status.OK
    subscribed = ("PUT", "/subscription", {"subscribed": True, "ignored": False})
    assert github.writes == ([] if dry_run else [subscribed])


async def test_watched_repos_reads_the_users_subscriptions_in_one_listing(
    monkeypatch,
):
    seen = []

    async def fake_paginated(method, path, params=None):
        seen.append((method, path))
        return [{"full_name": "hugoh/A"}, {"full_name": "someone/b"}]

    monkeypatch.setattr(repo_admin, "paginated", fake_paginated)
    assert await repo_admin._watched_repos() == {"hugoh/a", "someone/b"}
    assert seen == [("GET", "/user/subscriptions")]


def test_watch_sync_subcommand_is_registered_in_parser():
    args = repo_admin.build_parser().parse_args(["watch", "sync", "--dry-run"])
    assert args.func == repo_admin._watch_sync


async def test_secrets_sync_worker_passes_the_environment(monkeypatch):
    seen = []

    async def fake_set_repo_secret(owner, repo_name, name, value, **kwargs):
        seen.append(kwargs)

    monkeypatch.setattr(repo_admin.lib, "set_repo_secret", fake_set_repo_secret)
    worker = repo_admin.make_secrets_sync_worker(
        "hugoh", False, "NAME", "v", environment="release"
    )
    await worker(lib.Repo("r", "main", False, False))
    assert seen == [{"environment": "release"}]


def test_bootstrap_does_not_put_a_repo_in_another_ones_environment(monkeypatch):
    in_release = {"repos": ["a"], "value": "v", "environment": "release"}
    plain = {"repos": ["b"], "value": "shared"}
    stored = {"NEW": [in_release], "BOTH": [in_release, plain], "BLANK": [in_release]}
    monkeypatch.setattr(repo_admin.lib, "SECRETS_ENC_FILE", _PresentPath())
    monkeypatch.setattr(repo_admin.lib, "load_secrets", lambda: stored)
    written = {}
    monkeypatch.setattr(
        repo_admin.lib, "write_enc_file", lambda path, values: written.update(values)
    )

    def prompt(text):
        assert "BOTH" not in text
        return "tok" if "NEW" in text else ""

    added = repo_admin._bootstrap_secret_bindings(set(stored), "r", prompt)
    assert added == ["BOTH", "NEW"]
    assert written == {
        "NEW": [in_release, {"repos": ["r"], "value": "tok"}],
        "BOTH": [in_release, {"repos": ["b", "r"], "value": "shared"}],
        "BLANK": [in_release],
    }


def _one_of_two_repos_fails(monkeypatch, *factories):
    """Has each worker factory fail for `repo` and not for `other`."""
    ran = []

    async def fake_list_repos(owner, **kwargs):
        return [REPO, dataclasses.replace(REPO, name="other")]

    def failing(factory):
        def make_worker(*args):
            async def worker(repo):
                ran.append((factory, repo.name))
                if repo is REPO:
                    raise GhError("boom")
                return repo_admin.RepoResult(
                    repo, repo.name, Status.LIMITED, tag=repo_admin.Tag.UNAVAILABLE
                )

            return worker

        return make_worker

    monkeypatch.setattr(repo_admin, "list_repos", fake_list_repos)
    for factory in factories:
        monkeypatch.setattr(repo_admin, factory, failing(factory))
    return ran


async def test_a_failing_repo_does_not_keep_squash_titles_from_being_set(monkeypatch):
    factories = ("make_merge_settings_worker", "make_squash_title_worker")
    ran = _one_of_two_repos_fails(monkeypatch, *factories)
    args = argparse.Namespace(repos=[], skip=None, dry_run=False, verbose=False)
    assert await repo_admin.cmd_merge_sync(args) == 1
    assert sorted(ran) == [(f, name) for f in factories for name in ("other", "repo")]


async def test_a_failing_repo_does_not_hide_the_security_summary(monkeypatch, capsys):
    _one_of_two_repos_fails(monkeypatch, "make_security_features_worker")
    args = argparse.Namespace(repos=[], skip=None, dry_run=False, verbose=False)
    assert await repo_admin.cmd_security_sync(args) == 1
    captured = capsys.readouterr()
    assert "Repos with unavailable features: other" in captured.out
    assert "1 target(s) failed: repo" in captured.err
