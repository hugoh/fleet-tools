"""Reports recent commit activity per repo, ranked by an exponential
recency-decay score -- answers "what am I currently working on" better than
a flat commit count, since a repo touched yesterday should outrank one with
the same total spread evenly over a year.

Usage: activity.py [--window-months 12] [--half-life-days 30] [--limit 20]
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import lib
from lib import (
    DEFAULT_JOBS,
    GhError,
    Repo,
    default_owner,
    list_repos,
    paginated,
)
from rich.table import Table

_MONTH_DAYS = 30
_PERIODS = (1, 6, 12)


def _parse_dt(value: str) -> datetime:
    return datetime.fromisoformat(value)


async def _fetch_repo_commit_dates(
    owner: str, name: str, author: str, since: datetime
) -> list[datetime]:
    params = {"author": author, "since": since.isoformat(), "per_page": "100"}
    try:
        commits = await paginated(
            "GET", f"/repos/{owner}/{name}/commits", params=params
        )
    except GhError as exc:
        if exc.status_code == 409:  # the repo has no commits at all
            return []
        raise
    return [_parse_dt(commit["commit"]["author"]["date"]) for commit in commits]


async def fetch_commit_dates(
    owner: str,
    repos: list[Repo],
    author: str,
    since: datetime,
) -> dict[str, list[datetime]]:
    """Fetches every repo's commit dates concurrently, DEFAULT_JOBS at a time."""
    sem = asyncio.Semaphore(DEFAULT_JOBS)
    with lib.progress_bar() as progress:
        task = progress.add_task("Fetching commits...", total=len(repos))

        async def run_one(repo: Repo) -> tuple[str, list[datetime]]:
            async with sem:
                result = await _fetch_repo_commit_dates(owner, repo.name, author, since)
            progress.advance(task)
            return repo.name, result

        results = await asyncio.gather(*(run_one(repo) for repo in repos))
    return dict(results)


def decay_score(dates: list[datetime], now: datetime, half_life_days: float) -> float:
    """Σ 0.5 ** (age_days / half_life) -- a commit today contributes 1.0, one
    half-life ago 0.5, two half-lives ago 0.25, etc. Rewards recent activity
    without the artificial cliff a fixed bucket-weight scheme would create at
    a bucket boundary.
    """
    total = 0.0
    for dt in dates:
        age_days = (now - dt).total_seconds() / 86400
        total += 0.5 ** (age_days / half_life_days)
    return total


def bucket_counts(dates: list[datetime], now: datetime) -> tuple[int, int, int]:
    """Plain commit counts within the last 1/6/12 months, for display
    alongside the decay score.
    """
    timestamps = [dt.timestamp() for dt in dates]
    now_ts = now.timestamp()
    commits_1mo, commits_6mo, commits_12mo = (
        sum(1 for ts in timestamps if ts >= now_ts - months * _MONTH_DAYS * 86400)
        for months in _PERIODS
    )
    return commits_1mo, commits_6mo, commits_12mo


def build_rows(
    repos: list[Repo],
    commit_dates: dict[str, list[datetime]],
    now: datetime,
    half_life_days: float,
) -> list[dict]:
    rows = []
    for repo in repos:
        dates = commit_dates.get(repo.name, [])
        if not dates:
            continue
        commits_1mo, commits_6mo, commits_12mo = bucket_counts(dates, now)
        rows.append(
            {
                "repo": repo.name,
                "score": decay_score(dates, now, half_life_days),
                "commits_1mo": commits_1mo,
                "commits_6mo": commits_6mo,
                "commits_12mo": commits_12mo,
                "private": repo.is_private,
            }
        )
    rows.sort(key=lambda row: row["score"], reverse=True)
    return rows


def render_table(
    title: str, rows: list[dict], limit: int, *, window_months: int
) -> Table:
    """Leaves out the periods longer than the window: their counts would only
    cover the window.
    """
    periods = [months for months in _PERIODS if months <= window_months]
    table = Table(title=title)
    table.add_column("REPO")
    table.add_column("SCORE", justify="right")
    for months in periods:
        table.add_column(f"{months}MO", justify="right")
    table.add_column("PRIVATE")
    for row in rows[:limit] if limit else rows:
        table.add_row(
            row["repo"],
            f"{row['score']:.2f}",
            *(str(row[f"commits_{months}mo"]) for months in periods),
            str(row["private"]).lower(),
        )
    return table


def _above_zero[N: (int, float)](parse: Callable[[str], N]) -> Callable[[str], N]:
    def number(text: str) -> N:
        value = parse(text)
        if not value > 0:
            raise argparse.ArgumentTypeError(f"must be above 0, got {text}")
        return value

    return number


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "-w",
        "--window-months",
        type=_above_zero(int),
        default=12,
        help="how far back to fetch commits, in months (default 12)",
    )
    parser.add_argument(
        "-H",
        "--half-life-days",
        type=_above_zero(float),
        default=30,
        help="decay half-life for the ranking score, in days (default 30)",
    )
    parser.add_argument(
        "-l",
        "--limit",
        type=int,
        default=20,
        help="max repos to show per table, 0 for unlimited (default 20)",
    )


async def run(args: argparse.Namespace) -> int:
    """Entry point shared by this script's own CLI and repo_admin.py's
    `activity` subcommand -- both just need an args namespace with
    window_months/half_life_days/limit.
    """
    now = datetime.now(UTC)
    since = now - timedelta(days=args.window_months * _MONTH_DAYS)

    author = await lib.viewer()
    owner = await default_owner()
    all_repos = await list_repos(owner)
    public_repos = [repo for repo in all_repos if not repo.is_private]
    commit_dates = await fetch_commit_dates(owner, all_repos, author, since)

    all_rows = build_rows(all_repos, commit_dates, now, args.half_life_days)
    public_rows = build_rows(public_repos, commit_dates, now, args.half_life_days)

    for title, rows in (
        ("All repos (private + public)", all_rows),
        ("Public repos only", public_rows),
    ):
        lib.console.print(
            render_table(title, rows, args.limit, window_months=args.window_months)
        )
    lib.console.print(
        f"window={args.window_months}mo, half-life={args.half_life_days}d, "
        f"as of {now.strftime('%Y-%m-%d')}",
        style="dim",
    )
    return 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    add_arguments(parser)
    args = parser.parse_args(argv)
    return lib.run_cli(run, args)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
