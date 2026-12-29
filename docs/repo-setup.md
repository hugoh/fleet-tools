# New-repo setup

What every repo in the fleet is expected to have. Most of it is applied in
bulk by [`repo-admin`](../repo-admin/README.md); the rest is a handful of
files that get scaffolded once and then maintained by Renovate.

## Applied by `repo-admin` (account-wide, no per-repo work)

Run from `fleet-tools/`:

```text
./repo-admin.sh sync            # everything below, and more
./repo-admin.sh pages sync      # only for repos in config/pages-domains.yaml
```

- **`merge sync`** — auto-merge, delete-branch-on-merge, PR-branch auto-update.
- **`protection sync`** — require status checks + a PR (0 approvals, no direct
  pushes) before merging. Requires every `*-gate` job and `semantic-pr`, read
  from the workflows on the default branch: put a job that must pass in a gate's
  `needs:`. Public repos use classic branch protection. Private repos on the
  Free plan get neither classic protection nor rulesets, so nothing is enforced
  on them.
- **`security sync`** — Dependabot alerts (all repos; security-update PRs are
  turned off) + (public repos) secret scanning, private vulnerability
  reporting, CodeQL default setup.
- **`watch sync`** — subscribes you to each repo, so GitHub notifies you of new
  issues and PRs. GitHub no longer watches new repos automatically.

## Per-repo files (scaffold once, Renovate maintains)

| File | Purpose | Notes |
|---|---|---|
| `.github/workflows/ci.yml` | lint / conventional-commit check, the `ci-gate` job and (with `--release`) tag + GitHub release | `hk` is a thin caller of `hugoh/gh-workflows/.github/workflows/hk.yml` (main inputs: `pre-hk`, `apt-packages`, `fetch-depth`); `ci-gate` aggregates every job that must pass with [`re-actors/alls-green`](https://github.com/re-actors/alls-green); `release` is a thin caller of `hugoh/gh-workflows/.github/workflows/release.yml` (`hugoh/cog-bump` + `gh release create`) that `needs: ci-gate`; with `--pypi`, also `build-pypi` and `publish-pypi` jobs (trusted publishing, see below); **omit the release job** if the repo isn't released |
| `.renovaterc.json` | dependency updates | `{"extends": ["github>hugoh/renovate-config"]}` — nothing else unless the repo needs an override |
| `hk.pkl` | lint ruleset | amends `jdx/hk`, imports `hugoh/hk-config` |
| `mise.toml` | toolchain | repo-specific tools; `hk` line is Renovate-managed via hk-config's preset |
| `cog.toml` | release tooling | not needed for a single-package repo — the reusable `release.yml` runs `hugoh/cog-bump`, which carries the canonical fleet `cog.toml`. A **monorepo** (like `fleet-tools` itself) keeps its own `cog.toml` with a `[monorepo.packages]` table and passes it via `cog-bump`'s `config:` input; see `fleet-tools`'s in-repo `ci.yml`. |

### How Renovate keeps a scaffolded repo current

Once the repo exists with `.renovaterc.json` → `github>hugoh/renovate-config`:

| What | Manager | Cadence |
|---|---|---|
| `mise.toml` tool versions | Renovate `mise` manager (built-in) | weekly, grouped; majors monthly |
| `jdx/hk` + `hugoh/hk-config` in `hk.pkl`, `hk` line in `mise.toml` | `hk-config`'s regex managers (inherited via the preset) | weekly, one PR for both, after a 7-day soak |
| `uses:` pins in the workflow files | Renovate `github-actions` manager | weekly, in the same group; majors monthly |
| `hugoh/*` pins (`gh-workflows`, `cog-bump`, ...) | same, but dedicated `renovate-config` rules | weekly (Wednesday before 5am), automerged |

So a scaffolded repo is self-maintaining from day one. Structural changes to
the templates don't propagate — a re-scaffold (`--force` on the affected
files) or a hand-patch handles those; they're rare by design.

### How the templates themselves stay current

`templates/` carries **no version numbers**. `repo scaffold` reads the tool
versions out of `fleet-tools`'s own `mise.toml` and `hk.pkl` at render time —
those are the fleet's canonical toolchain, which Renovate already keeps
current here. One source of truth, no template drift, no custom managers.
The workflow templates reference `hugoh/gh-workflows` at a ref `repo scaffold`
resolves to the latest release; third-party actions in them (`actions/checkout`
etc.) are floating-major seeds that the scaffold's `pinact run` step pins in
the new repo before first commit.

### Standard `ci.yml`

One workflow holds lint, the gate and the release, so release can wait on the
gate. `ci-gate` is the single required status check; `release` (and anything
after it) is downstream of it and is not listed in its `needs`.

```yaml
name: ci
on:
  push: { branches: [main] }
  pull_request:
  workflow_dispatch:       # only for released repos
    inputs:
      version: { type: string, default: "" }      # e.g. 2.0.0-rc.1
      dry_run: { type: boolean, default: false }
permissions: {}
concurrency:
  group: ci-caller-${{ github.event.pull_request.number || github.ref }}
  cancel-in-progress: ${{ github.event_name == 'pull_request' }}
jobs:
  hk:
    uses: hugoh/gh-workflows/.github/workflows/hk.yml@<pinned-sha>
    permissions: { contents: read, packages: read, statuses: write }
    # with:
    #   pre-hk: bun install --frozen-lockfile   # only where a build must run first
    #   apt-packages: libreadline-dev
  ci-gate:
    if: always()
    needs: [hk]            # every job that must pass, nothing downstream
    timeout-minutes: 2
    runs-on: ubuntu-latest
    permissions: {}
    steps:
      - uses: re-actors/alls-green@<pinned-sha>
        with:
          jobs: ${{ toJSON(needs) }}
          # allowed-skips: <jobs that may legitimately skip on a PR>
  release:                 # only for released repos
    needs: ci-gate
    if: github.event_name != 'pull_request'
    uses: hugoh/gh-workflows/.github/workflows/release.yml@<pinned-sha>
    # All three are required, even when no files are attached.
    permissions: { contents: write, id-token: write, attestations: write }
    with:
      version: ${{ inputs.version || '' }}
      dry-run: ${{ inputs.dry_run || false }}
```

`protection sync` requires `ci-gate` instead of the jobs it lists (including
the `hk / lint` check of a caller job), so adding a new CI job means adding it
to `ci-gate`'s `needs`, not adding a required check by name.

A private repo has no `ci-gate`: it bills a minute per run, and the Free plan
can't require it. `release` and `pages` list the checks in their own `needs`. If
one of those checks can be skipped, as with a path filter, give the job an `if`
that starts with `!cancelled()` and tests each `needs.<job>.result`. Without it,
GitHub skips the job too.

To cut a pre-release, run the workflow by hand on any branch with a `version`
such as `2.0.0-rc.1`. Stable versions can only come from the default branch.

## Do NOT

- In a public repo, add a release (or publish/deploy) job that doesn't
  `needs: ci-gate`, or add
  a CI job without listing it in `ci-gate`'s `needs`. An unlisted job is
  silently ungated.
- Put `ci-gate` behind a `uses:` (reusable workflow): its check name must stay
  the bare `ci-gate`.
- Add `renovate/**` to any `push:` trigger. Renovate opens a PR for every update
  and CI already runs on it; a `renovate/**` push trigger just double-builds.
- Leave a repo without a required status check. Renovate uses GitHub's
  auto-merge (`platformAutomerge` is on by default), which merges as soon as
  nothing required is pending.
- Hand-write a workflow from scratch. Run `repo scaffold` (below), or for a
  bespoke case use the `setup` + `hk-check` composite actions and keep the
  standardized `on:` / `concurrency:` / `permissions:` header.

## Scaffolding a new repo

```text
cd fleet-tools
./repo-admin.sh repo scaffold ../my-new-repo --private --release --tests python
/project-setup                       # from the new repo: jj policy + CLAUDE.md
# review, jj commit
gh repo create hugoh/my-new-repo --private --source ../my-new-repo --push
./repo-admin.sh sync my-new-repo     # settings, and watch it
```

Flags: `--private` (fewer Actions minutes: no `ci-gate`, as the Free plan can't
require a check there, so `release` and `pages` need the checks directly; without
those two, the push of a merged PR isn't checked again; Renovate
batches updates twice a month and rebases only on conflict), `--release`,
`--pypi` (implies `--release`; PyPI publish job +
`package-check`), `--pypi-publish-ref`, `--alls-green-ref`,
`--pages` (builds with the repo's `mise run pages-build` task, deploys after
`ci-gate`), `--action`
(Marketplace/action repo — adds `action.yml` + major-tag move),
`--tests {none,python}`, `--shell`, `--apt-packages`,
`--pre-hk`, `--default-branch`. `--dry-run` to preview. Templates live in
[`../repo-admin/templates/`](../repo-admin/templates/).

### Publishing to PyPI

`--pypi` adds two jobs to `ci.yml`, run after the tag is cut: `build-pypi`
builds the package with read-only access, and `publish-pypi` uploads the result
with only `id-token: write`, in the `pypi` environment (`skip-existing` makes a
re-run safe), so build dependencies never see the publishing token. It also adds
a `package-check` mise task that hk runs in CI: it builds the
sdist and wheel, runs `twine check --strict` and installs the wheel in a clean
env. One-time manual setup, before the first release:

1. On PyPI, add a (pending) trusted publisher for the repo, workflow
   `ci.yml` (the file holding the publish job: PyPI matches the workflow
   filename, so a repo migrated from a separate `release.yml` must update its
   trusted publisher), environment `pypi`.
2. In the GitHub repo, create the environment `pypi`, ideally with required
   reviewers.

An ongoing `repo-admin files sync` (reconcile existing repos against the
templates, like `pages sync`) is still planned; for now a re-scaffold with
`--force` on the drifted files does the job.
