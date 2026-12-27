import asyncio
import base64
import subprocess
import traceback
from pathlib import Path

import httpx
import httpx2
import lib
import pytest
import respx
from helpers import patch_api
from lib import API_BASE, GhError, unmatched_include_forks

REPOS_JSON = [
    {
        "name": "public-repo",
        "fork": False,
        "archived": False,
        "private": False,
        "default_branch": "main",
    },
    {
        "name": "maintained-fork",
        "fork": True,
        "archived": False,
        "private": True,
        "default_branch": "master",
    },
]


def test_unmatched_include_forks_returns_names_with_no_matching_repo():
    assert unmatched_include_forks({"maintained-fork", "typo-fork"}, REPOS_JSON) == {
        "typo-fork"
    }


def test_unmatched_include_forks_empty_when_all_match():
    assert (
        unmatched_include_forks({"maintained-fork", "public-repo"}, REPOS_JSON) == set()
    )


def test_unmatched_include_forks_empty_for_no_include_forks():
    assert unmatched_include_forks(set(), REPOS_JSON) == set()


def _mock_list_repos_endpoints(monkeypatch, httpx2_mock: respx.Router):
    monkeypatch.setattr("asyncgh.client._auth_token", lambda: "fake-token")
    httpx2_mock.get(f"{API_BASE}/user").mock(
        return_value=httpx.Response(200, json={"login": "someone-else"})
    )
    httpx2_mock.get(f"{API_BASE}/users/hugoh/repos").mock(
        return_value=httpx.Response(200, json=REPOS_JSON)
    )


async def test_list_repos_raises_gh_error_for_unmatched_explicit_repo(
    monkeypatch, httpx2_mock: respx.Router
):
    _mock_list_repos_endpoints(monkeypatch, httpx2_mock)
    with pytest.raises(GhError, match="typo-repo"):
        await lib.list_repos(
            "hugoh", only={"public-repo", "typo-repo"}, require_only_match=True
        )


async def test_list_repos_does_not_raise_when_require_only_match_is_false(
    monkeypatch, httpx2_mock: respx.Router
):
    _mock_list_repos_endpoints(monkeypatch, httpx2_mock)
    repos = await lib.list_repos("hugoh", only={"public-repo", "typo-repo"})
    assert [r.name for r in repos] == ["public-repo"]


async def test_list_repos_does_not_raise_when_explicit_repo_is_only_excluded_by_skip(
    monkeypatch, httpx2_mock: respx.Router
):
    # A real repo named explicitly but also excluded via `skip` (e.g.
    # branch-protection-exclude.txt) isn't a typo -- require_only_match
    # checks against every fetched repo name, before skip is applied.
    _mock_list_repos_endpoints(monkeypatch, httpx2_mock)
    repos = await lib.list_repos(
        "hugoh",
        only={"public-repo"},
        skip={"public-repo"},
        require_only_match=True,
    )
    assert repos == []


async def test_default_owner_uses_gh_owner_env_without_a_network_call(monkeypatch):
    monkeypatch.setenv("GH_OWNER", "env-owner")
    assert await lib.default_owner() == "env-owner"


def _mock_authenticated_user(monkeypatch, httpx2_mock: respx.Router):
    monkeypatch.delenv("GH_OWNER", raising=False)
    monkeypatch.setattr("asyncgh.client._auth_token", lambda: "fake-token")
    return httpx2_mock.get(f"{API_BASE}/user").mock(
        return_value=httpx.Response(200, json={"login": "authenticated-user"})
    )


async def test_default_owner_falls_back_to_authenticated_user(
    monkeypatch, httpx2_mock: respx.Router
):
    _mock_authenticated_user(monkeypatch, httpx2_mock)
    assert await lib.default_owner() == "authenticated-user"


async def test_default_owner_caches_the_resolved_value(
    monkeypatch, httpx2_mock: respx.Router
):
    route = _mock_authenticated_user(monkeypatch, httpx2_mock)
    await lib.default_owner()
    await lib.default_owner()
    assert route.call_count == 1


async def test_default_owner_concurrent_callers_share_one_request(
    monkeypatch, httpx2_mock: respx.Router
):
    route = _mock_authenticated_user(monkeypatch, httpx2_mock)
    results = await asyncio.gather(*(lib.default_owner() for _ in range(5)))
    assert results == ["authenticated-user"] * 5
    assert route.call_count == 1


def test_default_pages_domains_reads_mapping_from_file(tmp_path, monkeypatch):
    domains_file = tmp_path / "pages-domains.yaml"
    domains_file.write_text("awesome-jj: awesome-jj.larve.net\nhrd: hrd.larve.net\n")
    monkeypatch.setattr(lib, "PAGES_DOMAINS_FILE", domains_file)
    assert lib.default_pages_domains() == {
        "awesome-jj": "awesome-jj.larve.net",
        "hrd": "hrd.larve.net",
    }


def test_default_pages_domains_ignores_comments(tmp_path, monkeypatch):
    domains_file = tmp_path / "pages-domains.yaml"
    domains_file.write_text("# a comment\nawesome-jj: awesome-jj.larve.net\n")
    monkeypatch.setattr(lib, "PAGES_DOMAINS_FILE", domains_file)
    assert lib.default_pages_domains() == {"awesome-jj": "awesome-jj.larve.net"}


def test_default_branch_protection_exclude_reads_names_from_file(tmp_path, monkeypatch):
    exclude_file = tmp_path / "branch-protection-exclude.yaml"
    exclude_file.write_text("- homebrew-tap\n")
    monkeypatch.setattr(lib, "BRANCH_PROTECTION_EXCLUDE_FILE", exclude_file)
    monkeypatch.delenv("GH_BRANCH_PROTECTION_EXCLUDE", raising=False)
    assert lib.default_branch_protection_exclude() == {"homebrew-tap"}


def test_default_branch_protection_exclude_ignores_comments(tmp_path, monkeypatch):
    exclude_file = tmp_path / "branch-protection-exclude.yaml"
    exclude_file.write_text("# a comment\n- homebrew-tap\n")
    monkeypatch.setattr(lib, "BRANCH_PROTECTION_EXCLUDE_FILE", exclude_file)
    monkeypatch.delenv("GH_BRANCH_PROTECTION_EXCLUDE", raising=False)
    assert lib.default_branch_protection_exclude() == {"homebrew-tap"}


def test_default_branch_protection_exclude_empty_file_yields_empty_set(
    tmp_path, monkeypatch
):
    exclude_file = tmp_path / "branch-protection-exclude.yaml"
    exclude_file.write_text("# nothing yet\n")
    monkeypatch.setattr(lib, "BRANCH_PROTECTION_EXCLUDE_FILE", exclude_file)
    monkeypatch.delenv("GH_BRANCH_PROTECTION_EXCLUDE", raising=False)
    assert lib.default_branch_protection_exclude() == set()


def test_default_branch_protection_exclude_env_override(tmp_path, monkeypatch):
    exclude_file = tmp_path / "branch-protection-exclude.yaml"
    exclude_file.write_text("- homebrew-tap\n")
    monkeypatch.setattr(lib, "BRANCH_PROTECTION_EXCLUDE_FILE", exclude_file)
    monkeypatch.setenv("GH_BRANCH_PROTECTION_EXCLUDE", "other-repo,another-repo")
    assert lib.default_branch_protection_exclude() == {"other-repo", "another-repo"}


def test_default_required_check_ignore_maps_repo_to_check_names(tmp_path, monkeypatch):
    ignore_file = tmp_path / "required-check-ignore.yaml"
    ignore_file.write_text(
        "# housekeeping jobs\nhomebrew-tap:\n  - update-behind-prs\n"
    )
    monkeypatch.setattr(lib, "REQUIRED_CHECK_IGNORE_FILE", ignore_file)
    assert lib.default_required_check_ignore() == {
        "homebrew-tap": {"update-behind-prs"}
    }


def test_default_required_check_ignore_absent_file_yields_empty(tmp_path, monkeypatch):
    monkeypatch.setattr(lib, "REQUIRED_CHECK_IGNORE_FILE", tmp_path / "missing.yaml")
    assert lib.default_required_check_ignore() == {}


def test_default_include_forks_reads_yaml_list(tmp_path, monkeypatch):
    forks_file = tmp_path / "forks-include.yaml"
    forks_file.write_text("# maintained forks\n- Withings2Garmin\n")
    monkeypatch.setattr(lib, "FORKS_INCLUDE_FILE", forks_file)
    monkeypatch.delenv("GH_INCLUDE_FORKS", raising=False)
    assert lib.default_include_forks() == {"Withings2Garmin"}


def test_optional_config_files_are_empty_when_absent(tmp_path, monkeypatch):
    missing = tmp_path / "gone"
    monkeypatch.setattr(lib, "FORKS_INCLUDE_FILE", missing / "forks-include.yaml")
    monkeypatch.setattr(
        lib,
        "BRANCH_PROTECTION_EXCLUDE_FILE",
        missing / "branch-protection-exclude.yaml",
    )
    monkeypatch.setattr(lib, "PAGES_DOMAINS_FILE", missing / "pages-domains.yaml")
    monkeypatch.setattr(lib, "VARIABLES_FILE", missing / "variables.yaml")
    monkeypatch.delenv("GH_INCLUDE_FORKS", raising=False)
    monkeypatch.delenv("GH_BRANCH_PROTECTION_EXCLUDE", raising=False)
    assert lib.default_include_forks() == set()
    assert lib.default_branch_protection_exclude() == set()
    assert lib.default_pages_domains() == {}
    assert lib.default_variables() == {}


def test_config_dir_defaults_to_the_dir_next_to_lib(monkeypatch):
    monkeypatch.delenv("REPO_ADMIN_CONFIG_DIR", raising=False)
    assert lib._config_dir() == lib.LIB_DIR / "config"


def test_config_dir_honours_repo_admin_config_dir_env(tmp_path, monkeypatch):
    monkeypatch.setenv("REPO_ADMIN_CONFIG_DIR", str(tmp_path / "elsewhere"))
    assert lib._config_dir() == (tmp_path / "elsewhere").resolve()


def test_config_dir_expands_user_in_env(monkeypatch):
    monkeypatch.setenv("REPO_ADMIN_CONFIG_DIR", "~/fleet-config")
    assert lib._config_dir() == (Path.home() / "fleet-config").resolve()


@pytest.fixture
def enc_file(tmp_path, monkeypatch):
    path = tmp_path / "secrets.enc.yaml"
    monkeypatch.setattr(lib, "SECRETS_ENC_FILE", path)
    return path


_BINDINGS_YAML = (
    "TAP_GITHUB_TOKEN:\n"
    "  - repos: [hrd, jj-trim]\n"
    "    value: tok-a\n"
    "GIST_TOKEN:\n"
    "  - repos: [config]\n"
    "    value: tok-b\n"
    "  - repos: [gh-digest]\n"
    "    value: tok-c\n"
)


def test_load_secrets_parses_bindings_per_name(enc_file, monkeypatch):
    enc_file.write_text("placeholder")

    def fake_run(cmd, **kwargs):
        assert cmd == ["sops", "-d", str(enc_file)]
        return subprocess.CompletedProcess(cmd, 0, stdout=_BINDINGS_YAML, stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert lib.load_secrets() == {
        "TAP_GITHUB_TOKEN": [{"repos": ["hrd", "jj-trim"], "value": "tok-a"}],
        "GIST_TOKEN": [
            {"repos": ["config"], "value": "tok-b"},
            {"repos": ["gh-digest"], "value": "tok-c"},
        ],
    }


def test_load_secrets_strips_sops_metadata_key(enc_file, monkeypatch):
    enc_file.write_text("placeholder")

    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout="N:\n  - repos: [r]\n    value: v\nsops:\n    age: []\n",
            stderr="",
        )

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert lib.load_secrets() == {"N": [{"repos": ["r"], "value": "v"}]}


def test_load_secrets_rejects_non_list_spec(enc_file, monkeypatch):
    enc_file.write_text("placeholder")
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **kw: subprocess.CompletedProcess(
            cmd, 0, stdout="N: v\n", stderr=""
        ),
    )
    with pytest.raises(GhError, match="N: Input should be a valid list"):
        lib.load_secrets()


def test_load_secrets_keeps_environments_as_written(enc_file, monkeypatch):
    spec = [
        {"repos": ["a"], "value": "v", "environment": ["release", "prerelease"]},
        {"repos": ["a"], "value": "w", "environment": "test"},
        {"repos": ["a"], "value": "x"},
    ]
    monkeypatch.setattr(lib, "_decrypt_enc", lambda path: {"NAME": spec})
    assert lib.load_secrets() == {"NAME": spec}


def test_load_secrets_rejects_a_repo_twice_in_one_environment(enc_file, monkeypatch):
    spec = [
        {"repos": ["a"], "value": "v", "environment": ["release", "prerelease"]},
        {"repos": ["a"], "value": "w", "environment": "release"},
    ]
    monkeypatch.setattr(lib, "_decrypt_enc", lambda path: {"NAME": spec})
    with pytest.raises(GhError, match="more than one binding"):
        lib.load_secrets()


@pytest.mark.parametrize("environment", [[], [1], {"release": True}])
def test_load_secrets_rejects_a_malformed_environment(
    enc_file, monkeypatch, environment
):
    spec = [{"repos": ["a"], "value": "v", "environment": environment}]
    monkeypatch.setattr(lib, "_decrypt_enc", lambda path: {"NAME": spec})
    with pytest.raises(GhError, match="environment"):
        lib.load_secrets()


def test_load_secrets_rejects_repo_in_two_bindings(enc_file, monkeypatch):
    enc_file.write_text("placeholder")
    dup = "N:\n  - repos: [r]\n    value: a\n  - repos: [r]\n    value: b\n"
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout=dup, stderr=""),
    )
    with pytest.raises(GhError, match="more than one binding"):
        lib.load_secrets()


def _fake_run_nonzero_exit(cmd, **kwargs):
    return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="no key found")


def test_load_secrets_raises_gh_error_on_nonzero_exit(enc_file, monkeypatch):
    enc_file.write_text("placeholder")
    monkeypatch.setattr(subprocess, "run", _fake_run_nonzero_exit)
    with pytest.raises(GhError, match="no key found"):
        lib.load_secrets()


def test_load_secrets_raises_gh_error_when_sops_not_on_path(enc_file, monkeypatch):
    enc_file.write_text("placeholder")

    def fake_run(cmd, **kwargs):
        raise FileNotFoundError("sops")

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(GhError, match="sops not found"):
        lib.load_secrets()


def test_load_secrets_raises_gh_error_when_file_missing(enc_file, monkeypatch):
    def fail_run(cmd, **kwargs):
        raise AssertionError("should not shell out to sops when the file is missing")

    monkeypatch.setattr(subprocess, "run", fail_run)
    with pytest.raises(GhError, match="not found"):
        lib.load_secrets()


def test_init_secrets_file_encrypts_template_via_sops_stdin(
    enc_file, tmp_path, monkeypatch
):
    config_file = tmp_path / ".sops.yaml"
    monkeypatch.setattr(lib, "SOPS_CONFIG_FILE", config_file)

    def fake_run(cmd, **kwargs):
        assert cmd == [
            "sops",
            "--encrypt",
            "--config",
            str(config_file),
            "--filename-override",
            str(enc_file),
            "--input-type",
            "yaml",
            "--output-type",
            "yaml",
            "/dev/stdin",
        ]
        assert kwargs["input"] == "NAME: ''\n"
        return subprocess.CompletedProcess(cmd, 0, stdout="NAME: ENC[...]\n", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    lib.init_secrets_file("NAME: ''\n")
    assert enc_file.read_text() == "NAME: ENC[...]\n"


def test_init_secrets_file_raises_gh_error_on_nonzero_exit(enc_file, monkeypatch):
    monkeypatch.setattr(subprocess, "run", _fake_run_nonzero_exit)
    with pytest.raises(GhError, match="no key found"):
        lib.init_secrets_file("NAME: ''\n")
    assert not enc_file.exists()


def test_init_secrets_file_raises_gh_error_when_sops_not_on_path(enc_file, monkeypatch):
    def fake_run(cmd, **kwargs):
        raise FileNotFoundError("sops")

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(GhError, match="sops not found"):
        lib.init_secrets_file("NAME: ''\n")


def test_edit_secrets_file_runs_sops_on_the_file_and_returns_exit_code(
    enc_file, monkeypatch
):
    def fake_run(cmd, **kwargs):
        assert cmd == ["sops", str(enc_file)]
        assert "capture_output" not in kwargs  # inherits stdio for the editor session
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert lib.edit_secrets_file() == 0


def test_edit_secrets_file_returns_nonzero_exit_code(enc_file, monkeypatch):
    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 1)

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert lib.edit_secrets_file() == 1


def test_edit_secrets_file_raises_gh_error_when_sops_not_on_path(enc_file, monkeypatch):
    def fake_run(cmd, **kwargs):
        raise FileNotFoundError("sops")

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(GhError, match="sops not found"):
        lib.edit_secrets_file()


def test_default_variables_reads_repo_list(tmp_path, monkeypatch):
    variables_file = tmp_path / "variables.yaml"
    variables_file.write_text("SMTP_HOST:\n  repos: [gh-digest]\n")
    monkeypatch.setattr(lib, "VARIABLES_FILE", variables_file)
    assert lib.default_variables() == {"SMTP_HOST": ["gh-digest"]}


def test_decrypt_variables_reads_from_the_variables_enc_file(tmp_path, monkeypatch):
    enc = tmp_path / "variables.enc.yaml"
    enc.write_text("placeholder")
    monkeypatch.setattr(lib, "VARIABLES_ENC_FILE", enc)

    def fake_run(cmd, **kwargs):
        assert cmd == ["sops", "-d", str(enc)]
        return subprocess.CompletedProcess(
            cmd, 0, stdout="SMTP_PORT: '587'\n", stderr=""
        )

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert lib.decrypt_variables() == {"SMTP_PORT": "587"}


def test_edit_variables_file_runs_sops_on_the_variables_enc_file(tmp_path, monkeypatch):
    enc = tmp_path / "variables.enc.yaml"
    monkeypatch.setattr(lib, "VARIABLES_ENC_FILE", enc)

    def fake_run(cmd, **kwargs):
        assert cmd == ["sops", str(enc)]
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert lib.edit_variables_file() == 0


def test_write_enc_file_encrypts_a_mapping_via_sops_stdin(tmp_path, monkeypatch):
    enc = tmp_path / "variables.enc.yaml"
    config_file = tmp_path / ".sops.yaml"
    monkeypatch.setattr(lib, "SOPS_CONFIG_FILE", config_file)

    def fake_run(cmd, **kwargs):
        assert cmd[:2] == ["sops", "--encrypt"]
        assert "--filename-override" in cmd
        assert kwargs["input"] == "A: '1'\nB: two\n"
        return subprocess.CompletedProcess(cmd, 0, stdout="ENC\n", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    lib.write_enc_file(enc, {"A": "1", "B": "two"})
    assert enc.read_text() == "ENC\n"


def test_workflow_config_names_splits_secrets_and_vars_and_drops_github_token():
    text = (
        "run: echo ${{ secrets.PR_DIGEST_PAT }} ${{ secrets.GITHUB_TOKEN }}\n"
        "with:\n  host: ${{ vars.SMTP_HOST }}\n  host2: ${{  vars.SMTP_HOST  }}\n"
    )
    secrets, variables = lib.workflow_config_names([text])
    assert secrets == {"PR_DIGEST_PAT"}
    assert variables == {"SMTP_HOST"}


def test_workflow_config_names_finds_every_reference_in_an_expression():
    text = """
token: ${{ secrets.APP_TOKEN || secrets.FALLBACK || github.token }}
flag: ${{ inputs.x && format('{0}', vars.NESTED) }}
not_ours: ${{ needs.setup.outputs.secrets.NOPE }} secrets.ALSO_NOPE
"""
    assert lib.workflow_config_names([text]) == ({"APP_TOKEN", "FALLBACK"}, {"NESTED"})


@pytest.mark.parametrize(
    ("spec", "where"),
    [
        ([{"repos": ["r"], "value": ["hunter2"]}], "NAME.0.value"),
        ([{"repos": ["r"], "value": "hunter2", "env": "x"}], "NAME.0.env"),
        ("hunter2", "NAME"),
    ],
)
def test_a_malformed_secret_is_located_but_never_quoted(monkeypatch, spec, where):
    monkeypatch.setattr(lib, "_decrypt_enc", lambda path: {"NAME": spec})
    with pytest.raises(GhError, match=f"secrets.enc.yaml: {where}") as caught:
        lib.load_secrets()
    rendered = "".join(traceback.format_exception(caught.value))
    assert "hunter2" not in rendered


def test_load_secrets_reads_blanks_as_empty(monkeypatch):
    spec = [None, {"repos": None, "value": None}]
    monkeypatch.setattr(lib, "_decrypt_enc", lambda path: {"NAME": spec})
    assert lib.load_secrets() == {"NAME": [{"repos": [], "value": ""}] * 2}


@pytest.mark.parametrize(
    ("file", "text", "load"),
    [
        ("FORKS_INCLUDE_FILE", "- 123\n", "default_include_forks"),
        ("PAGES_DOMAINS_FILE", "a: [x]\n", "default_pages_domains"),
        ("REQUIRED_CHECK_IGNORE_FILE", "a: lint\n", "default_required_check_ignore"),
        ("RELEASE_BYPASS_FILE", "repos: [a]\n", "default_release_apps"),
        ("RELEASE_BYPASS_FILE", "app_id: x\nrepos: [a]\n", "default_release_apps"),
        ("VARIABLES_FILE", "A: {repo: [x]}\n", "default_variables"),
        ("VARIABLES_FILE", "A: [\n", "default_variables"),
    ],
)
def test_config_mistakes_name_the_file(monkeypatch, tmp_path, file, text, load):
    path = tmp_path / "the-file.yaml"
    path.write_text(text)
    monkeypatch.setattr(lib, file, path)
    with pytest.raises(GhError, match="the-file.yaml"):
        getattr(lib, load)()


async def test_fetch_workflow_texts_downloads_each_yaml_file(
    httpx2_mock: respx.Router, monkeypatch
):
    monkeypatch.setattr("asyncgh.client._auth_token", lambda: "fake-token")
    monkeypatch.setenv("GH_OWNER", "hugoh")
    httpx2_mock.get(
        f"{API_BASE}/repos/hugoh/gh-digest/contents/.github/workflows"
    ).mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "type": "file",
                    "name": "digest.yml",
                    "path": ".github/workflows/digest.yml",
                },
                {
                    "type": "file",
                    "name": "notes.md",
                    "path": ".github/workflows/notes.md",
                },
            ],
        )
    )
    httpx2_mock.get(
        f"{API_BASE}/repos/hugoh/gh-digest/contents/.github/workflows/digest.yml"
    ).mock(
        return_value=httpx.Response(
            200,
            json={
                "encoding": "base64",
                "content": base64.b64encode(b"on: push\n").decode(),
            },
        )
    )
    assert await lib.fetch_workflow_texts("hugoh", "gh-digest") == ["on: push\n"]


async def test_fetch_workflow_texts_returns_empty_when_no_workflows_dir(
    httpx2_mock: respx.Router, monkeypatch
):
    monkeypatch.setattr("asyncgh.client._auth_token", lambda: "fake-token")
    httpx2_mock.get(f"{API_BASE}/repos/hugoh/repo/contents/.github/workflows").mock(
        return_value=httpx.Response(404, json={"message": "Not Found"})
    )
    assert await lib.fetch_workflow_texts("hugoh", "repo") == []


def test_repo_features_merges_default_then_repo_override(tmp_path, monkeypatch):
    features_file = tmp_path / "features.yaml"
    features_file.write_text("'*': {issues: true, wiki: false}\nhrd: {wiki: true}\n")
    monkeypatch.setattr(lib, "FEATURES_FILE", features_file)
    assert lib.repo_features("other") == {"issues": True, "wiki": False}
    assert lib.repo_features("hrd") == {"issues": True, "wiki": True}


def test_repo_features_empty_when_file_absent(tmp_path, monkeypatch):
    monkeypatch.setattr(lib, "FEATURES_FILE", tmp_path / "features.yaml")
    assert lib.repo_features("hrd") == {}


@pytest.mark.parametrize("body", ["'*': {wikis: true}", "'*': {wiki: yes please}"])
def test_repo_features_rejects_unknown_key_or_non_bool(tmp_path, monkeypatch, body):
    features_file = tmp_path / "features.yaml"
    features_file.write_text(body)
    monkeypatch.setattr(lib, "FEATURES_FILE", features_file)
    with pytest.raises(GhError):
        lib.repo_features("hrd")


def test_startup_spinner_nests_without_a_second_live_display(monkeypatch):
    import io

    from rich.console import Console

    monkeypatch.setattr(
        lib, "console", Console(file=io.StringIO(), force_terminal=True)
    )
    with lib.startup_spinner("outer"), lib.startup_spinner("inner"):
        pass


async def test_default_owner_reuses_the_clients_viewer_request(
    monkeypatch, httpx2_mock: respx.Router
):
    route = _mock_authenticated_user(monkeypatch, httpx2_mock)
    await lib.default_owner()
    from asyncgh import viewer

    assert await viewer() == "authenticated-user"
    assert route.call_count == 1


@pytest.mark.parametrize("stdout", ["PORT: 587\n", "PORT: true\n", "PORT:\n", "- a\n"])
def test_a_variable_that_is_not_text_is_an_error(tmp_path, monkeypatch, stdout):
    enc = tmp_path / "variables.enc.yaml"
    enc.write_text("placeholder")
    monkeypatch.setattr(lib, "VARIABLES_ENC_FILE", enc)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **k: subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr=""),
    )
    with pytest.raises(GhError, match="variables.enc.yaml"):
        lib.decrypt_variables()


def test_workflow_config_names_reads_if_conditions_without_braces():
    text = """
jobs:
  a:
    if: vars.DEPLOY == 'true'  # not vars.COMMENT
    steps:
      - if: >-
          github.ref == 'x' &&
          vars.MULTILINE != ''
        run: echo vars.NOT_AN_EXPRESSION
"""
    assert lib.workflow_config_names([text]) == (set(), {"DEPLOY", "MULTILINE"})


def test_workflow_config_names_copes_with_a_file_that_is_not_yaml():
    assert lib.workflow_config_names(["a: [\n${{ vars.A }}"]) == (set(), {"A"})


async def test_fetch_workflow_texts_skips_a_file_without_text(monkeypatch):
    async def fake_api_raw(method, path, **kwargs):
        names = ("dangling.yml", "ok.yml")
        return httpx2.Response(200, json=[{"name": n, "type": "file"} for n in names])

    async def fake_file_text(owner, repo, path, *, ref):
        if path.endswith("dangling.yml"):
            raise ValueError("no text content")
        return "on: push"

    patch_api(monkeypatch, fake_api_raw)
    monkeypatch.setattr(lib, "file_text", fake_file_text)
    assert await lib.fetch_workflow_texts("hugoh", "r") == ["on: push"]
