"""Shared helpers for repo-admin/*.py scripts. Not meant to be run directly.

Repo listing/filtering and CLI-entrypoint plumbing live in the `repokit`
workspace package (published separately since `digest-action` -- a
standalone GitHub Action repo -- depends on it too); GitHub REST transport
lives in `asyncgh` and the fetch-diff-apply kernel in `reconcilekit`. This
module re-exports all three for repo-admin's modules and adds repo-admin's
own config-file loading, sops glue, and fork/exclude policy -- none of
which belongs in a package with consumers outside this account.
"""

from __future__ import annotations

import asyncio
import base64
import os
import re
import subprocess
import sys
from collections.abc import Generator, Iterable
from contextlib import contextmanager
from pathlib import Path
from typing import cast

import yaml
from reconcilekit.render import console
from rich.progress import SpinnerColumn, TextColumn

from asyncgh import (
    API_BASE,
    GhError,
    GhRateLimitError,
    aclose_client,
    api_json,
    api_raw,
    encrypt_secret_value,
    error_message,
    fetch_repos,
    graphql,
    paginated,
    public_repos,
    set_repo_secret,
    set_repo_variable,
    viewer,
)
from reconcilekit import (
    ReconcileError,
    Status,
    classify_status,
    partition_fields,
    print_status,
    progress_bar,
    result_line,
    run_reconcile,
    summary_status,
    unavailable_suffix,
)
from repokit import (
    DEFAULT_JOBS,
    Repo,
    RepoResult,
    as_set,
    filter_repos,
    run_cli,
    run_parallel,
)

_spinner_active = False


@contextmanager
def startup_spinner(message: str) -> Generator[None]:
    """A transient spinner for the network wait before the main progress bar.
    Nested uses collapse into the outermost, since only one live display can
    be active at once.
    """
    global _spinner_active
    if _spinner_active:
        yield
        return
    _spinner_active = True
    try:
        with progress_bar(
            SpinnerColumn(),
            TextColumn("{task.description}"),
            console=console,
            transient=True,
        ) as progress:
            progress.add_task(message, total=None)
            yield
    finally:
        _spinner_active = False


_default_owner: str | None = None
_default_owner_lock = asyncio.Lock()


async def default_owner() -> str:
    """The account to operate on: GH_OWNER if set, otherwise whoever the
    current token authenticates as (`GET /user`) -- cached since it's the
    same account for the life of one invocation. Double-checked under a
    lock so concurrent callers racing the first resolution share one
    `GET /user` call instead of each firing their own.
    """
    global _default_owner
    if _default_owner is None:
        async with _default_owner_lock:
            if _default_owner is None:
                _default_owner = os.environ.get("GH_OWNER")
                if not _default_owner:
                    with startup_spinner("Resolving GitHub user…"):
                        _default_owner = await viewer()
    return _default_owner


__all__ = [  # re-exported from asyncgh / reconcilekit / repokit for repo-admin's modules
    "API_BASE",
    "DEFAULT_JOBS",
    "GhError",
    "GhRateLimitError",
    "ReconcileError",
    "Repo",
    "RepoResult",
    "Status",
    "aclose_client",
    "api_json",
    "api_raw",
    "as_set",
    "classify_status",
    "console",
    "default_owner",
    "encrypt_secret_value",
    "error_message",
    "fetch_repos",
    "filter_repos",
    "graphql",
    "list_repos",
    "paginated",
    "partition_fields",
    "print_status",
    "progress_bar",
    "public_repos",
    "result_line",
    "run_cli",
    "run_parallel",
    "run_reconcile",
    "set_repo_secret",
    "set_repo_variable",
    "startup_spinner",
    "summary_status",
    "unavailable_suffix",
    "unmatched_include_forks",
]

LIB_DIR = Path(__file__).resolve().parent


def _config_dir() -> Path:
    """Where the fleet config files live. Defaults to `config/` next to this
    module; `REPO_ADMIN_CONFIG_DIR` points it elsewhere, for keeping the
    config data in a separate repo with its own wrapper.
    """
    override = os.environ.get("REPO_ADMIN_CONFIG_DIR")
    return Path(override).expanduser().resolve() if override else LIB_DIR / "config"


CONFIG_DIR = _config_dir()
PAGES_DOMAINS_FILE = CONFIG_DIR / "pages-domains.yaml"
BRANCH_PROTECTION_EXCLUDE_FILE = CONFIG_DIR / "branch-protection-exclude.yaml"
REQUIRED_CHECK_IGNORE_FILE = CONFIG_DIR / "required-check-ignore.yaml"
FORKS_INCLUDE_FILE = CONFIG_DIR / "forks-include.yaml"
RELEASE_BYPASS_FILE = CONFIG_DIR / "release-bypass.yaml"
RELEASE_TAGS_FILE = CONFIG_DIR / "release-tags.yaml"
ENVIRONMENTS_FILE = CONFIG_DIR / "environments.yaml"
FEATURES_FILE = CONFIG_DIR / "features.yaml"
SECRETS_ENC_FILE = CONFIG_DIR / "secrets.enc.yaml"
VARIABLES_FILE = CONFIG_DIR / "variables.yaml"
VARIABLES_ENC_FILE = CONFIG_DIR / "variables.enc.yaml"
SOPS_CONFIG_FILE = CONFIG_DIR / ".sops.yaml"


def _load_yaml(path: Path):
    """Parsed YAML from `path`, or None if the file isn't there. The plaintext
    config files are all optional -- a config dir that omits one just means
    that policy is empty (unlike the sops files, whose absence is an error).
    """
    try:
        return yaml.safe_load(path.read_text())
    except FileNotFoundError:
        return None


def _yaml_name_set(path: Path) -> set[str]:
    """Repo names from a YAML sequence file (one `- name` per line, `#`
    comments native to YAML). An empty, absent, or comment-only file yields
    an empty set.
    """
    return set(_load_yaml(path) or [])


def default_include_forks() -> set[str]:
    """Forks hugoh actually maintains and wants managed like any other repo,
    read from forks-include.yaml (a YAML list of repo names). Override with
    GH_INCLUDE_FORKS (comma-separated) for a one-off run; edit the file to
    permanently add one.
    """
    env_value = os.environ.get("GH_INCLUDE_FORKS")
    if env_value is not None:
        return as_set(env_value) or set()
    return _yaml_name_set(FORKS_INCLUDE_FILE)


def unmatched_include_forks(
    include_forks: set[str], repos_json: list[dict]
) -> set[str]:
    """forks-include.yaml entries (or GH_INCLUDE_FORKS) that don't match any
    fetched repo -- a typo, a rename, or a repo that's gone, silently going
    stale otherwise since filter_repos() just never matches them.
    """
    repo_names = {entry["name"] for entry in repos_json}
    return include_forks - repo_names


def default_branch_protection_exclude() -> set[str]:
    """Repos excluded from branch-protection specifically (e.g. homebrew-tap,
    which has no CI/PR workflow), read from branch-protection-exclude.yaml
    (a YAML list of repo names). Override with GH_BRANCH_PROTECTION_EXCLUDE
    (comma-separated) for a one-off run; edit the file to permanently add
    more.
    """
    env_value = os.environ.get("GH_BRANCH_PROTECTION_EXCLUDE")
    if env_value is not None:
        return as_set(env_value) or set()
    return _yaml_name_set(BRANCH_PROTECTION_EXCLUDE_FILE)


def default_required_check_ignore() -> dict[str, set[str]]:
    """Check names never to require, per repo, read from required-check-ignore.yaml
    (a YAML mapping of repo name to a list of check names). For housekeeping jobs
    that post PR checks without gating merges.
    """
    raw = _load_yaml(REQUIRED_CHECK_IGNORE_FILE) or {}
    return {repo: set(checks or []) for repo, checks in raw.items()}


def _load_app_repos(path: Path) -> dict[str, int]:
    """Repo -> GitHub App ID, from a file with one `app_id` and its `repos`."""
    raw = _load_yaml(path) or {}
    return {repo: raw["app_id"] for repo in raw.get("repos") or []}


def default_release_apps() -> dict[str, int]:
    """Repo -> ID of the GitHub App allowed to push release commits to its
    default branch, read from release-bypass.yaml.
    """
    return _load_app_repos(RELEASE_BYPASS_FILE)


def default_tag_apps() -> dict[str, int]:
    """Repo -> ID of the only GitHub App allowed to create its tags, read from
    release-tags.yaml.
    """
    return _load_app_repos(RELEASE_TAGS_FILE)


ENVIRONMENT_KEYS = ("branches", "tags", "protected_branches", "reviewers")


def default_environments() -> dict[str, dict[str, dict]]:
    """`repo -> {environment: spec}` from environments.yaml, a list of
    `{name, repos, branches?, tags?, protected_branches?, reviewers?}` entries.
    A typo would silently leave an environment open, so it is an error.
    """
    config: dict[str, dict[str, dict]] = {}
    for entry in _load_yaml(ENVIRONMENTS_FILE) or []:
        spec = {k: v for k, v in entry.items() if k not in ("name", "repos")}
        name = entry["name"]
        if unknown := set(spec) - set(ENVIRONMENT_KEYS):
            raise GhError(
                f"{ENVIRONMENTS_FILE.name}: {name}: unknown key "
                f"{', '.join(sorted(unknown))}"
            )
        if "reviewers" in spec and not isinstance(spec["reviewers"], list):
            raise GhError(f"{ENVIRONMENTS_FILE.name}: {name}: reviewers must be a list")
        if spec.get("protected_branches") and {"branches", "tags"} & set(spec):
            raise GhError(
                f"{ENVIRONMENTS_FILE.name}: {name}: protected_branches "
                "excludes branches and tags"
            )
        for repo in entry["repos"]:
            if name in config.setdefault(repo, {}):
                raise GhError(
                    f"{ENVIRONMENTS_FILE.name}: {name} listed twice for {repo}"
                )
            config[repo][name] = spec
    return config


def default_pages_domains() -> dict[str, str]:
    """Repo -> GitHub Pages custom domain mapping, read from
    pages-domains.yaml -- the single source of truth, also consumed by the
    OpenTofu config that generates the matching DNS records.
    """
    return _load_yaml(PAGES_DOMAINS_FILE) or {}


FEATURE_KEYS = ("issues", "wiki", "projects", "discussions")


def repo_features(name: str) -> dict[str, bool]:
    """Desired repo features for `name`: features.yaml's `"*"` entry
    overlaid with the repo's own entry. Empty when the file is absent or
    names nothing, so an unconfigured fleet is left alone. An unknown
    feature or non-boolean value is an error rather than a silent no-op.
    """
    raw = _load_yaml(FEATURES_FILE) or {}
    merged = {**(raw.get("*") or {}), **(raw.get(name) or {})}
    for key, value in merged.items():
        if key not in FEATURE_KEYS or not isinstance(value, bool):
            raise GhError(
                f"{FEATURES_FILE.name}: {key}={value!r} for {name}: "
                f"expected one of {', '.join(FEATURE_KEYS)} set to true/false"
            )
    return merged


def _load_repo_map(path: Path) -> dict[str, list[str]]:
    """The `name -> {repos: [...]}` shape of variables.yaml, flattened to
    `name -> [repos]`.
    """
    raw = _load_yaml(path) or {}
    return {name: cfg.get("repos", []) for name, cfg in raw.items()}


def default_variables() -> dict[str, list[str]]:
    """Variable name -> target repo list, read from variables.yaml (the
    plaintext half; values live sops-encrypted in variables.enc.yaml). A
    repo's Actions variables aren't sensitive, so unlike secrets the
    name -> repo mapping stays in the clear.
    """
    return _load_repo_map(VARIABLES_FILE)


def binding_environments(binding: dict) -> list[str | None]:
    """The environments a secret goes to; `[None]` for a plain repo secret."""
    environment = binding.get("environment")
    return environment if isinstance(environment, list) else [environment]


def _normalize_bindings(name: str, spec: object) -> list[dict]:
    """Validates one secret's `[{repos, value, environment?}, ...]` spec and
    returns it with every field defaulted. A repo may appear under only one
    binding of a given name and environment -- two values for the same target
    is ambiguous, not a merge.
    """
    if not isinstance(spec, list):
        raise GhError(
            f"{name} in {SECRETS_ENC_FILE.name}: expected a list of "
            "{repos, value} bindings, got {type(spec).__name__}"
        )
    seen: dict[str | None, set[str]] = {}
    bindings: list[dict] = []
    for entry in spec:
        repos = list((entry or {}).get("repos", []))
        binding = {"repos": repos, "value": (entry or {}).get("value", "")}
        if (environment := (entry or {}).get("environment")) is not None:
            binding["environment"] = environment
        environments = binding_environments(binding)
        if environment is not None and not (
            environments and all(isinstance(e, str) for e in environments)
        ):
            raise GhError(
                f"{name} in {SECRETS_ENC_FILE.name}: environment must be a name "
                "or a list of names"
            )
        clash = {r for e in environments for r in seen.get(e, set()) & set(repos)}
        if clash:
            raise GhError(
                f"{name} in {SECRETS_ENC_FILE.name}: "
                f"{', '.join(sorted(clash))} listed in more than one binding"
            )
        for e in environments:
            seen.setdefault(e, set()).update(repos)
        bindings.append(binding)
    return bindings


def load_secrets() -> dict[str, list[dict]]:
    """Secret name -> list of `{repos: [...], value: str}` bindings,
    decrypted from secrets.enc.yaml. The whole mapping (repo names included)
    is sops-encrypted; the common case of one value across every target repo
    is a single-element list.
    """
    raw = _decrypt_enc(SECRETS_ENC_FILE)
    return {name: _normalize_bindings(name, spec) for name, spec in raw.items()}


def _decrypt_enc(path: Path) -> dict:
    """Decrypts a sops-encrypted YAML file via `sops -d`. Shells out rather
    than using a sops Python binding -- same external-trusted-CLI style as
    asyncgh's `gh auth token` call.
    """
    if not path.exists():
        raise GhError(
            f"{path.name} not found -- create it with `sops` "
            "(see the `.sops.yaml` next to it)"
        )
    try:
        result = subprocess.run(
            ["sops", "-d", str(path)],
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError as exc:
        raise GhError("sops not found on PATH") from exc
    if result.returncode != 0:
        raise GhError(f"sops -d {path.name} failed: {result.stderr.strip()}")
    data = yaml.safe_load(result.stdout) or {}
    data.pop("sops", None)  # sops metadata block, not a real entry
    return data


def decrypt_variables() -> dict[str, str]:
    """Variable name -> value, decrypted from variables.enc.yaml."""
    return _decrypt_enc(VARIABLES_ENC_FILE)


def write_enc_file(path: Path, values: dict) -> None:
    """(Re-)encrypts `values` to `path` via `sops --encrypt` -- a full
    file rewrite, not a partial sops edit, so callers merge onto the
    decrypted current contents first. Used to seed an enc file with the
    right keys (empty values) for `... edit`, and by `config bootstrap` to
    write freshly-prompted values without an interactive sops session.

    --filename-override is required here: sops picks a creation rule by
    matching .sops.yaml's path_regex against the file being encrypted, but
    the content comes from stdin (/dev/stdin), which matches nothing -- the
    override tells sops to match rules as if encrypting `path` itself.
    --config is required too: sops discovers .sops.yaml by walking up from
    the *current working directory*, not from the (overridden) file path,
    so without it this breaks whenever repo-admin.sh is invoked from
    outside repo-admin/.
    """
    try:
        result = subprocess.run(
            [
                "sops",
                "--encrypt",
                "--config",
                str(SOPS_CONFIG_FILE),
                "--filename-override",
                str(path),
                "--input-type",
                "yaml",
                "--output-type",
                "yaml",
                "/dev/stdin",
            ],
            input=yaml.safe_dump(values, sort_keys=False),
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError as exc:
        raise GhError("sops not found on PATH") from exc
    if result.returncode != 0:
        raise GhError(f"sops --encrypt failed: {result.stderr.strip()}")
    path.write_text(result.stdout)


def _edit_enc(path: Path) -> int:
    """Opens a sops-encrypted file in `sops` -- decrypts to $EDITOR,
    re-encrypts on save -- inheriting this process's stdio (not captured)
    since sops needs a real terminal/editor session. Returns sops' exit
    code.
    """
    try:
        result = subprocess.run(["sops", str(path)], check=False)
    except FileNotFoundError as exc:
        raise GhError("sops not found on PATH") from exc
    return result.returncode


def init_secrets_file(template_yaml: str) -> None:
    """Seed secrets.enc.yaml from a plaintext YAML template string."""
    write_enc_file(SECRETS_ENC_FILE, yaml.safe_load(template_yaml) or {})


def init_variables_file(template_yaml: str) -> None:
    """Seed variables.enc.yaml from a plaintext YAML template string."""
    write_enc_file(VARIABLES_ENC_FILE, yaml.safe_load(template_yaml) or {})


def edit_secrets_file() -> int:
    return _edit_enc(SECRETS_ENC_FILE)


def edit_variables_file() -> int:
    return _edit_enc(VARIABLES_ENC_FILE)


_WORKFLOW_CONFIG_REF = re.compile(r"\$\{\{\s*(secrets|vars)\.([A-Za-z_][A-Za-z0-9_]*)")


def workflow_config_names(texts: Iterable[str]) -> tuple[set[str], set[str]]:
    """Scans GitHub Actions workflow YAML for `${{ secrets.X }}` /
    `${{ vars.X }}` references, returning (secret_names, variable_names).
    GITHUB_TOKEN is dropped -- it's always injected, never configured.
    """
    secrets: set[str] = set()
    variables: set[str] = set()
    for text in texts:
        for kind, name in _WORKFLOW_CONFIG_REF.findall(text):
            if name == "GITHUB_TOKEN":
                continue
            (secrets if kind == "secrets" else variables).add(name)
    return secrets, variables


async def fetch_workflow_texts(owner: str, repo: str) -> list[str]:
    """Downloads every `.yml`/`.yaml` file under a repo's
    `.github/workflows/` (the files GitHub Actions would run), decoded to
    text. Returns [] when the repo has no workflows directory.
    """
    listing = await api_raw("GET", f"/repos/{owner}/{repo}/contents/.github/workflows")
    if listing.status_code == 404:
        return []
    if not listing.is_success:
        raise GhError(error_message(listing), status_code=listing.status_code)
    texts: list[str] = []
    for entry in listing.json():
        if entry.get("type") != "file" or not entry["name"].endswith((".yml", ".yaml")):
            continue
        blob = await api_json("GET", f"/repos/{owner}/{repo}/contents/{entry['path']}")
        texts.append(base64.b64decode(blob["content"]).decode())
    return texts


async def list_repos(
    owner: str | None = None,
    *,
    only: set[str] | None = None,
    skip: set[str] | None = None,
    include_forks: set[str] | None = None,
    require_only_match: bool = False,
) -> list[Repo]:
    """repokit.filter_repos over a fresh fetch, defaulting owner to
    default_owner() and include_forks to default_include_forks()
    (config/forks-include.yaml, or GH_INCLUDE_FORKS) when the caller doesn't
    pass one -- repokit itself has no file-backed default, since that's
    repo-admin-specific policy. Warns (once, using this same fetch) about
    any forks-include entry matching no repo.

    `require_only_match=True` raises GhError if any `only` entry matches no
    fetched repo at all (a typo or nonexistent repo name), regardless of
    skip/archived/fork filtering -- opt-in since some callers deliberately
    pass an `only` drawn from a config file that may list a since-removed
    repo (e.g. cmd_pages_sync's own domains-based validation), where a hard
    failure here would be unwelcome.
    """
    if owner is None:
        owner = await default_owner()
    if include_forks is None:
        include_forks = default_include_forks()
    # RepoJSON (a TypedDict) isn't assignable to plain dict per ty -- these
    # helpers work on repo JSON generically, not asyncgh's specific shape.
    with startup_spinner("Fetching repos…"):
        repos_json = cast("list[dict]", await fetch_repos(owner))
    for name in sorted(unmatched_include_forks(include_forks, repos_json)):
        print(
            f"warning: include-forks entry {name!r} doesn't match any repo",
            file=sys.stderr,
        )
    if require_only_match and only:
        repo_names = {entry["name"] for entry in repos_json}
        unmatched = only - repo_names
        if unmatched:
            raise GhError(f"not a known repo: {', '.join(sorted(unmatched))}")
    return filter_repos(repos_json, only=only, skip=skip, include_forks=include_forks)
