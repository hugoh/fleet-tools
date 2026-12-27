# fleet-tools

The toolkit behind hugoh's repo fleet: the `repo-admin` CLI that bulk-applies
account-wide repo settings, the scaffold templates it renders new repos from,
and the three Python packages that sit underneath it — published to PyPI so
other repos ([`hugoh/digest-action`](https://github.com/hugoh/digest-action))
can share them.

The reusable GitHub Actions and workflows those repos call in CI live
separately, in [`hugoh/gh-workflows`](https://github.com/hugoh/gh-workflows).

## Contents

- [`repo-admin/`](repo-admin/README.md) — bulk repo settings + activity CLI,
  and [`repo-admin/templates/`](repo-admin/templates/README.md), the scaffold
  sources for new fleet repos
- [`asyncgh/`](asyncgh/README.md) — async GitHub REST/GraphQL transport
  ([PyPI](https://pypi.org/project/asyncgh/))
- [`reconcilekit/`](reconcilekit/README.md) — stateless fetch-diff-apply
  reconcile kernel ([PyPI](https://pypi.org/project/reconcilekit/))
- [`repokit/`](repokit/README.md) — repo listing/filtering + CLI plumbing,
  published as
  [`hugoh-repokit`](https://pypi.org/project/hugoh-repokit/)
- [`docs/repo-setup.md`](docs/repo-setup.md) — what every fleet repo is
  expected to have, and how to scaffold one

## Layout

A single `uv` workspace (`repo-admin`, `asyncgh`, `reconcilekit`, `repokit`).
`mise.toml` and `hk.pkl` are the fleet's **canonical** toolchain and lint
config — `repo scaffold` reads the tool versions straight out of them, so
there is one source of truth and no template drift.

## Usage

```text
uv sync
./repo-admin.sh sync              # merge + protection + security, fleet-wide
./repo-admin.sh repo scaffold ../new-repo --release --tests python
```

See [`repo-admin/README.md`](repo-admin/README.md) for the full command set and
[`docs/repo-setup.md`](docs/repo-setup.md) for the scaffold workflow.

## Releases

- `asyncgh`, `reconcilekit`, `hugoh-repokit` — no PR. Every push to `main` runs
  `cog bump --auto` (cocogitto, monorepo mode via `cog.toml`): each package
  whose files changed since its last tag gets a new `<pkg>-vX.Y.Z` tag from its
  Conventional Commits, plus a GitHub release. The version lives only in the
  tag — `hatch-vcs` derives it at build time — so nothing lands back on `main`.
  The same `ci.yml` run then builds each tagged package and publishes it to
  PyPI via trusted publishing (environment `pypi-<pkg>`). If the
  release or a publish fails, use "Re-run failed jobs" on that run: it creates
  the GitHub releases that are missing and skips what PyPI already has.
- To cut a pre-release, run `ci.yml` by hand on any branch with `prerelease` set
  to a new tag such as `asyncgh-v2.2.0-rc.1`. The `pypi-<pkg>` environment has to
  allow that branch to deploy.
- The PR title becomes the commit that `cog` reads, and its type applies to
  every package the PR touches: keep a PR to one package unless they all need the
  same bump. `fix` and `perf` bump the patch, `feat` the minor; any other type
  releases nothing. A breaking `!` bumps the major from `1.0.0` on.
- On a `0.x` package, `!` counts for nothing: `fix!` is a patch, `feat!` a minor,
  and `refactor!` or `build!` releases nothing. Reach `1.0.0` deliberately with
  `cog bump --package <pkg> --version 1.0.0`, then push the tag and run `ci.yml`
  by hand on `main` with `tag` set to it.
- `repo-admin` — not published; run it from a checkout.
