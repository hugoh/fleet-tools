# repo-admin

Bulk-applies account-wide repo settings across all of hugoh's non-archived
repos, via the GitHub REST API (authenticated through `gh auth token`, so it
reuses `gh`'s existing login rather than managing a separate credential). A
single Python CLI (`repo_admin.py`, run through `uv`) with `<resource> <verb>`
subcommands, `gh`/`aws`/`docker`-style; repos are processed in parallel
(`GH_JOBS`, default 12). Config data (the `config/*.yaml` files referenced
below) lives under `repo-admin/config/` by default; set `REPO_ADMIN_CONFIG_DIR`
to keep it in a separate repo, checked out and run through a wrapper that
exports that variable. The stateless fetch-diff-apply reconcile loop each
`sync` command runs on (`run_reconcile` / `run_parallel` / `Status`) lives in
[`reconcilekit/`](../reconcilekit/README.md), a domain-agnostic uv-workspace
package; the GitHub REST + GraphQL transport (`api_json` / `graphql` /
pagination / auth via `gh`) lives in a second one,
[`asyncgh/`](../asyncgh/README.md); repo listing/filtering and CLI-entrypoint
plumbing (`list_repos` / `filter_repos` / `run_cli`) live in a third,
[`repokit/`](../repokit/README.md) — `lib.py` layers this repo's own
config-file loading, sops glue, and fork/exclude policy on top of all
three. Forks are excluded by default — except
those listed in `config/forks-include.yaml`; edit that file to add more, or
override per-run with `GH_INCLUDE_FORKS` (comma-separated). Every subcommand
accepts trailing repo names to scope to a subset (default: every repo) and
`--skip name1,name2` to exclude instead; `GH_OWNER` overrides the default
owner.

```text
cd repo-admin
uv run repo_admin.py <resource> <verb> [repo ...] \
  [--dry-run] [--verbose] [--skip name1,name2]
```

- **`repos list`** — lists repos as a table: name, default branch, private,
  fork

- **`repo scaffold PATH [flags]`** — renders a new fleet repo's baseline
  files from [`templates/`](templates/): the shared dev-tooling
  (`hk.pkl`, `mise.toml`, `.renovaterc.json`, editor/lint config, `LICENSE`)
  plus the workflow callers the feature flags ask for (`--release`,
  `--pypi`, `--pages`, `--action`; `ci.yml` holds `hk`,
  the `ci-gate` job and, with `--release`, the release jobs that wait on it;
  `--private` saves Actions minutes: `hk` also runs the secret scan, `ci-gate`
  is kept only for a release, and Renovate rebases only on conflict),
  then `jj git init`. One-shot,
  not `copier update`: after this Renovate keeps every version line current
  (the repo inherits `github>hugoh/renovate-config`). Tool versions in the
  rendered `mise.toml`/`hk.pkl` are read from **this repo's own**
  `mise.toml`/`hk.pkl` at render time — the one place Renovate already keeps
  the canonical toolchain — so a scaffold is never stale and the templates
  carry no version numbers. Idempotent: existing files are kept (`--force`
  to overwrite), an existing git/jj repo is left as-is. `--dry-run` to
  preview. See `repo scaffold --help` for the full flag list.

- **`features sync [--dry-run]`** — sets issues, wiki, projects and
  discussions from `config/features.yaml`: a `"*"` entry plus optional
  per-repo overrides. Keys the config doesn't name are left alone. The
  Releases/Packages/Deployments sidebar toggles have no API.

- **`watch sync [--dry-run]`** — subscribes you to every repo in scope
  (`PUT /repos/{owner}/{repo}/subscription`), switching "ignored" repos back
  to watching. GitHub then emails new issues, PRs and their comments, provided
  email is enabled for "Watching" at github.com/settings/notifications. That
  setting, and the "Custom: Issues + Pull requests" watch level, have no API.
  Not part of the meta `sync`, since it changes your account, not the repos.

- **`merge sync [--dry-run]`** — enables auto-merge,
  delete-branch-on-merge, and PR-branch auto-update (the last one matters
  because branch protection requires PR branches to be up to date before
  merging; without auto-update, auto-merge PRs stall needing a manual
  "Update branch" click). Also sets the squash-merge subject to the PR
  title (`squash_merge_commit_title=PR_TITLE`) and makes squash the only
  merge method for repos where `semantic-pr` is already a required status
  check, so it needs no opt-in list.

- **`protection sync [--dry-run] [--clear-stale-checks]
  [--adopt-renamed-checks]`** — requires status checks to pass and a
  PR (0 approvals needed, no direct pushes) before merging, matching the
  convention `go-tools`' `mise run gh-repo-setup` already established.
  Required contexts are detected from the most recent pull request's check
  runs (not the default branch tip — see `repo_admin.py`'s header comment
  for why), classified by the workflow files at that same commit (so a PR
  that adds a `ci-gate` is read with its own gate), limited to jobs from the
  repo's own `.github/workflows/` files:
  third-party apps and GitHub-managed setups (CodeQL default setup's
  "Analyze (...)", the "github-advanced-security" check) never become merge
  gates. A `hk / lint`-style check produced by a job that calls a reusable
  workflow via `uses:` is recognised as the repo's own (matched by job
  name against the workflow files), so a C2-migrated repo no longer keeps a
  stale `check` context. A `*-gate` job (such as `ci-gate`, an aggregator
  over `needs:`) is required in place of the jobs it lists, including a
  caller job's `<job> / <inner>` checks (`hk / lint`). GitHub sometimes
  reports that check bare (`lint`)
  on one run and prefixed (`hk / lint`) on another; when a sampled context
  is only the prefix-stripped/-added form of one already required, the
  existing spelling is kept — unless recent default-branch commits show the
  old spelling is gone and the new one has taken over, which marks a genuine
  rename and the sample wins. When the rename lives only on an open PR (so the
  base branch still reports the old name and the blocked PR is the one doing
  the rename), `--adopt-renamed-checks` takes the sampled name anyway — the
  run's summary lists such repos as candidates for the flag.
  The required-checks gate is read and written
  wherever it lives — classic branch protection, a repository ruleset's
  `required_status_checks` rule, or both; a ruleset is updated via a
  whole-object round-trip PUT that preserves `bypass_actors`, `conditions`,
  and other rules. `evaluate`-mode, multiple-matching, and org-level
  rulesets are reported for manual attention rather than guessed at.
  `--dry-run` diffs each repo's current protection against the
  baseline and prints "unchanged: ..." or "would update", rather than just
  showing what would be required. A repo that already requires checks but
  yields none to sample (the latest PR's workflow runs aged out, a stale
  pre-CI PR bumped to the top by a comment) keeps its existing contexts
  instead of having the merge gate cleared; `--clear-stale-checks` drops
  them for a repo that genuinely retired its CI. A private repo on a plan
  without classic branch-protection access instead gets an equivalent branch
  **ruleset** where the plan allows one (Free does not for private repos: the
  API returns 403, and the repo is reported as plan-gated): required checks pinned
  to the Actions app, PR required, no force-push, no deletion, with the account
  owner (repo-admin role) as a bypass actor so direct pushes to the default
  branch still work — the deliberate difference from the public repos, whose
  classic protection has no bypass. A plan-gated repo with nothing to sample yet
  is still just reported, as is one that already has a branch ruleset without a
  checks rule (add the gate there by hand). Repos listed in
  `config/branch-protection-exclude.yaml` are skipped entirely — no classic
  protection, no ruleset; override per-run with `GH_BRANCH_PROTECTION_EXCLUDE`.
  To keep a repo's protection but not require one of its PR checks (e.g. a
  housekeeping job that posts a check without gating merges), list the check
  under that repo in `config/required-check-ignore.yaml` (a mapping of repo name
  to check names); it is dropped from the required set on every run.
  The closing summary also audits each repo's workflows and default branch
  (read-only, changes nothing): a release job not behind any gate job; a
  release gated only by `needs:` on the checks (no `ci-gate`, informational);
  a `ci-gate` that is not a required check; jobs in the `ci-gate` workflow
  that are neither covered by it nor downstream of it; and workflows whose
  latest run on the default branch failed (workflows whose file was deleted,
  and GitHub-managed ones such as CodeQL, are ignored). Reusable workflows that
  only run via `workflow_call` are not audited: their caller gates them. It
  costs a few extra API calls per repo.

  Public repos also have what they release frozen: the
  `repo-admin: release tags` ruleset (no tag can be moved or deleted, no
  bypass; new tags can still be created) and immutable releases, so the assets
  of a release published from then on can't be replaced. Major tags (`v4`,
  `v12`) stay movable. A workflow that attaches files must create the release
  as a draft and publish it after the upload. To delete a bad tag, disable the
  ruleset first. Excluding a repo later leaves both in place.

  Public repos listed in `config/release-tags.yaml` (`app_id`, `repos`) get two
  more rulesets that only that GitHub App bypasses: `repo-admin: tag creation`
  (nobody else creates a tag, admins included) and `repo-admin: major tags`
  (nobody else moves or deletes `v4`, `v12`). List a repo only once its release
  workflow uses the App, or its next release fails. Removing a repo from the
  file leaves its rulesets in place: disable them on GitHub.

  Repos listed in `config/release-bypass.yaml` (`app_id`, `repos`) get two
  rulesets in place of classic protection: `repo-admin: merge gate` (PR and
  required checks, bypassed by that GitHub App so it can push release commits)
  and `repo-admin: history` (no force-push or deletion, no bypass). Classic
  protection is removed only after both exist. Removing a repo from the file
  leaves its rulesets in place.

- **`environments sync [--dry-run]`** — creates the deployment environments in
  `config/environments.yaml` and sets which refs may deploy to each. Entries are
  `{name, repos, branches?, tags?, protected_branches?, reviewers?}`; with no
  branches, tags or protected_branches, any ref may deploy. `reviewers` lists the
  GitHub users of whom one must approve each deployment. Unlisted environments
  are left alone. A
  `secrets.enc.yaml` binding with `environment:` (a name or a list of names)
  puts a secret in those environments (`secrets sync`).

- **`security sync [--dry-run]`** — enables Dependabot vulnerability
  alerts (all repos, free) and disables Dependabot security updates (no
  Dependabot PRs), plus secret
  scanning, secret scanning push protection, private vulnerability
  reporting, and CodeQL code scanning default setup (public repos only —
  private repos need GitHub Advanced Security, a paid add-on this
  account's plan doesn't include; such repos are reported as unavailable,
  not failed, as are repos with no CodeQL-supported language).

- **`sync [--dry-run]`** — runs `merge sync`, `features sync`, `protection sync`,
  `security sync`, then `pages sync` in sequence, with `merge sync`'s
  squash-title step moved to just after `protection sync` so a repo that
  newly gets `semantic-pr` required is fully set up in one run. One command failing
  doesn't stop the others; the exit code is nonzero if any of them failed.

- **`pages sync [--dry-run] [--enable]`** — sets each repo's GitHub Pages custom
  domain from the repo → domain mapping in `config/pages-domains.yaml` (the
  same file the OpenTofu DNS config reads to generate the matching
  records), and points the repo's homepage URL at
  `https://<domain>` so the "website" link tracks the custom domain. Only
  repos listed in the mapping are touched —
  trailing repo names narrow that set further rather than expanding it, and
  error if given a repo not in the mapping. `https_enforced` is only ever
  turned on, and only once GitHub reports the domain's certificate as
  issued; a freshly-set domain needs a later rerun to pick that up once
  DNS/cert issuance catches up. A mapped repo without Pages is reported as
  failed unless `--enable` is given, which turns Pages on (GitHub Actions
  build) first; the repo still needs a workflow that deploys the site. The
  meta `sync` never passes `--enable`.

- **`pages disable REPO... [--dry-run]`** — deletes the GitHub Pages site
  (and with it the custom domain) of the named repos. Repos must already be
  removed from `config/pages-domains.yaml`, since `pages sync` would
  otherwise reinstate them; naming a mapped repo is an error.

- **`pages unset-url REPO... [--dry-run]`** — clears the named repos'
  homepage URL, which `pages sync` had pointed at the custom domain. Same
  unmapped-only rule as `pages disable`.

- **`pages status`** — read-only: lists every repo with GitHub Pages enabled
  and its current custom domain/HTTPS state and homepage URL, flagging any
  that aren't yet in `config/pages-domains.yaml`.

- **`pages config --domain <domain>`** — prints
  `config/pages-domains.yaml`-formatted entries to stdout: `<repo>.<domain>`
  per repo, dots in the repo name replaced with dashes (e.g.
  `AudioPilot.spoon` → `AudioPilot-spoon.<domain>`, since a raw dot would
  split the hostname into an extra DNS label). Given repo names, generates
  for exactly those with no API calls; with none, auto-discovers repos with
  Pages enabled but missing from `config/pages-domains.yaml` (the same set
  `pages status` flags) and suggests entries for those.

- **`secrets sync [--dry-run] [--secret name1,name2]`** — pushes GitHub
  Actions secrets to each target repo via GitHub's REST API, encrypting each
  value in-process with PyNaCl for the target repo's public key — the
  plaintext value is never written to disk or passed as a subprocess
  argument. Everything — secret name, target repos and values — lives in the
  sops-encrypted `config/secrets.enc.yaml`, shaped as

  ```yaml
  GIST_TOKEN:
    - repos: [config]
      value: <token>
  TAP_GITHUB_TOKEN:
    - repos: [hrd, jj-trim, netcheck, tmhi-cli]
      value: <token>
  ```

  One binding (`{repos, value}`) per distinct value, so a name that needs a
  different token in two repos is just two bindings; the common one-value
  case is a single-element list. Trailing repo names / `--skip` filter repo
  names *within* each binding, same as every other command; `--secret`
  narrows which secret names to sync (defaults to all). GitHub's API never
  returns a secret's existing value, so there's no unchanged/changed
  detection — `--dry-run` just reports which repos would receive each
  secret (it still decrypts, since the mapping is encrypted too). Decrypting
  requires `sops` on `PATH` with access to the shared age key.

- **`secrets edit`** — opens `config/secrets.enc.yaml` in `sops` for
  interactive editing (decrypts to `$EDITOR`, re-encrypts on save). When the
  file doesn't exist yet it's seeded with a one-entry example to fill in
  instead of hand-writing sops' metadata block. After editing, warns
  (doesn't fail) if a binding is malformed.

- **`variables sync`** / **`variables edit`** — like the two `secrets`
  commands, operating on `config/variables.yaml` + `config/variables.enc.yaml`
  and GitHub's Actions *variables* API (`lib.set_repo_variable`,
  PATCH-or-POST). A repo's variables aren't sensitive, so unlike secrets the
  variable-name → target-repo map stays in the clear in
  `config/variables.yaml`; only the values are sops-encrypted. `--variable`
  narrows which names to sync.

- **`config bootstrap REPO`** — first-run helper for a repo. Reads which
  `secrets.*` / `vars.*` its `.github/workflows/` reference (fetched from
  GitHub, so the list can't drift from the workflow file), binds `REPO` in
  `config/secrets.enc.yaml` (a new secret name gets a fresh binding with the
  prompted value; an existing one adds `REPO` to its first binding) and adds
  it to `config/variables.yaml`, prompting (hidden for secrets) for any
  value not already stored and writing it back through `sops`. Populating
  config and applying it stay separate — it finishes by printing the
  `secrets sync` / `variables sync` commands to run next. Replaces the old
  per-repo
  `setup-config.py` bootstrap scripts.

- **`activity`** — reports recent commit activity per repo, ranked by an
  exponential recency-decay score. See `activity.py`'s header comment.

Run a mutating command with `--dry-run` first and review the output before
applying; by default only changed/failed repos print live, with unchanged
ones counted in a summary line — pass `--verbose` to see every repo.

The account-activity digest (still-open/closed PRs and issues, releases)
used to live here as `digest.py`, wrapped by a local `digest-action/`
composite Action. It's now [`hugoh/digest-action`](https://github.com/hugoh/digest-action),
a standalone repo — GitHub Marketplace only publishes an Action from a
repository root, so it moved out, taking `repokit` ([published to
PyPI](https://pypi.org/project/hugoh-repokit/)) as its dependency instead of
reaching back into this repo.

## Tests

`mise run test` (all workspace packages), or `cd repo-admin && uv run pytest`.
