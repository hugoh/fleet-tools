"""GitHub REST + GraphQL transport: auth, the client, and the request /
pagination helpers every endpoint wrapper is built on.
"""

from __future__ import annotations

import asyncio
import os
import re
import subprocess
import time
from collections.abc import Callable, Generator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Self, override
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx2
import stamina
from hishel import AsyncSqliteStorage, CacheOptions
from hishel.httpx2 import AsyncCacheTransport

API_BASE = "https://api.github.com"

# Retry transport failures and transient statuses (429 + 5xx). `attempts` is
# total tries, so max_retries=3 means one call plus three retries. There is
# no wall-clock timeout: GitHub's Retry-After on a secondary rate limit is
# often a minute or more, and honouring it is the whole point.
DEFAULT_MAX_RETRIES = 3
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
RETRY_WAIT_INITIAL = 1.0
RETRY_WAIT_MAX = 60.0
RETRY_WAIT_JITTER = 1.0
# GitHub: on a secondary rate limit with no Retry-After, wait at least a
# minute -- the default backoff (seconds) just retries inside the penalty.
SECONDARY_RATE_LIMIT_WAIT = 60.0
# GitHub refuses more than 100 concurrent requests, shared with everything else
# the token is used for.
MAX_CONCURRENT_PAGES = 10


class GhError(RuntimeError):
    """A GitHub API call -- or a caller's worker function -- failed
    unexpectedly.

    status_code is set for HTTP errors raised by api_json(), so callers can
    branch on the real status code (e.g. 403 vs 404) instead of
    string-matching an error message. error_type is its GraphQL equivalent,
    set from GitHub's own `errors[].type` (e.g. "NOT_FOUND", "FORBIDDEN")
    when graphql() raises. Plain RuntimeError rather than a
    reconcilekit.ReconcileError subclass -- asyncgh has no dependency on
    reconcilekit, so it stays installable standalone; reconcilekit's own
    run_parallel(..., error_cls=) only requires type[Exception], so GhError
    still works there unchanged.
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        error_type: str | None = None,
    ):
        super().__init__(message)
        self.status_code = status_code
        self.error_type = error_type


class GhRateLimitError(GhError):
    """GitHub is rate limiting this token. An exhausted primary limit is raised
    at once, since its reset can be an hour away; a secondary limit is raised
    when it outlasts the retries. Raised, not returned, so a caller can't
    mistake the 403 for a plan or permission error.
    """


def _auth_token() -> str:
    """Reads the token `gh` already has -- keychain storage, SSO, and 2FA are
    already solved by `gh auth login`, so this reuses that instead of
    managing a separate credential.
    """
    try:
        result = subprocess.run(
            ["gh", "auth", "token"], capture_output=True, text=True, check=False
        )
    except FileNotFoundError as exc:
        raise GhError("gh not found on PATH: install it, or pass a token") from exc
    if result.returncode != 0:
        raise GhError(f"gh auth token failed: {result.stderr.strip()}")
    return result.stdout.strip()


def _default_max_retries() -> int:
    raw = os.environ.get("GH_MAX_RETRIES")
    if raw is None:
        return DEFAULT_MAX_RETRIES
    try:
        return int(raw)
    except ValueError as exc:
        raise GhError(f"GH_MAX_RETRIES must be an integer, got {raw!r}") from exc


def _is_secondary_rate_limit(response: httpx2.Response) -> bool:
    """GitHub signals a secondary rate limit with a 403 or 429 whose body
    says so -- a 403 is otherwise a real permission error, not transient.
    """
    return response.status_code in (403, 429) and (
        "secondary rate limit" in response.text.lower()
    )


def _is_primary_rate_limit(response: httpx2.Response) -> bool:
    return (
        response.status_code in (403, 429)
        and response.headers.get("x-ratelimit-remaining") == "0"
        and not _is_secondary_rate_limit(response)
    )


def _rate_limit_error(response: httpx2.Response) -> GhRateLimitError:
    if _is_secondary_rate_limit(response):
        return GhRateLimitError(
            error_message(response), status_code=response.status_code
        )
    message = "GitHub API rate limit exceeded"
    try:
        minutes = max(
            1, round((int(response.headers["x-ratelimit-reset"]) - time.time()) / 60)
        )
        message += f"; resets in {minutes} min"
    except (KeyError, ValueError):
        pass
    return GhRateLimitError(message, status_code=response.status_code)


def _is_retryable(response: httpx2.Response) -> bool:
    if _is_primary_rate_limit(response):
        return False
    return response.status_code in RETRY_STATUSES or _is_secondary_rate_limit(response)


def _should_retry_post(exc: BaseException) -> bool | float:
    """Like _should_retry, but never resends a POST that GitHub may have acted
    on: only one it turned down for a rate limit, or that never reached it.
    """
    if isinstance(exc, httpx2.HTTPStatusError):
        limited = exc.response.status_code == 429 or _is_secondary_rate_limit(
            exc.response
        )
        return limited and _should_retry(exc)
    return isinstance(exc, (httpx2.ConnectError, httpx2.ConnectTimeout))


def _should_retry(exc: BaseException) -> bool | float:
    """stamina backoff hook. A `Retry-After` header (GitHub sends one on
    secondary rate limits) sets the exact wait; a secondary rate limit
    without one waits SECONDARY_RATE_LIMIT_WAIT; otherwise transport errors
    and RETRY_STATUSES responses retry on stamina's default backoff, and
    everything else propagates.
    """
    response = getattr(exc, "response", None)
    if response is not None:
        header = response.headers.get("retry-after")
        if header:
            try:
                return float(header)
            except ValueError:
                pass
        if _is_secondary_rate_limit(response):
            return SECONDARY_RATE_LIMIT_WAIT
        return response.status_code in RETRY_STATUSES
    return isinstance(exc, httpx2.TransportError)


class _GraphQLRateLimited(Exception):
    """Internal marker: GraphQL answered 200 with errors[].type ==
    RATE_LIMITED, which the transport/5xx retry predicate never sees since
    it only looks at exceptions and HTTP status. Retried via this instead.
    """


class _GraphQLInvalidBody(Exception):
    """Internal marker: GraphQL answered 2xx with a body that isn't JSON
    (typically empty, from a gateway giving up on an expensive query).
    Transient, so retried on the default backoff.
    """


def _should_retry_graphql(exc: BaseException) -> bool | float:
    if isinstance(exc, _GraphQLRateLimited):
        return SECONDARY_RATE_LIMIT_WAIT
    if isinstance(exc, _GraphQLInvalidBody):
        return True
    return _should_retry(exc)


def _should_retry_mutation(exc: BaseException) -> bool | float:
    """_should_retry_post's rule, for a query that writes."""
    if isinstance(exc, _GraphQLRateLimited):
        return SECONDARY_RATE_LIMIT_WAIT
    return _should_retry_post(exc)


_MUTATION = re.compile(r"(^|\})\s*mutation\b", re.MULTILINE)


def _format_graphql_errors(errors: list[dict]) -> str:
    """Joins GraphQL `errors[]` into one message, appending each error's
    `path` (e.g. `r3.pullRequests.nodes.0.commits`) when present -- a
    partial-permission failure names only "Resource not accessible by
    personal access token" otherwise, with no hint which repo or field.
    """
    parts = []
    for error in errors:
        message = error.get("message", str(error))
        path = error.get("path")
        if path:
            message = f"{message} (at {'.'.join(str(segment) for segment in path)})"
        parts.append(message)
    return "; ".join(parts)


def _format_rest_error(error: object) -> str:
    """One entry of a REST `errors[]`: GitHub sends plain strings, objects with
    a `message`, and objects with only `resource`, `field` and `code`.
    """
    if not isinstance(error, dict):
        return str(error)
    if message := error.get("message"):
        return str(message)
    parts = [str(error[k]) for k in ("resource", "field", "code") if error.get(k)]
    return " ".join(parts) or str(error)


def error_message(response: httpx2.Response) -> str:
    """Extracts GitHub's own `message` field from an error response body, with
    the reasons in `errors`: a 422's message is often only "Validation Failed".
    Falls back to the raw response text if the body isn't JSON, or isn't
    a JSON object (e.g. a bare array or string, which `.get()` can't handle).
    """
    try:
        body = response.json()
    except ValueError:
        return response.text
    if not isinstance(body, dict):
        return response.text
    message = body.get("message", response.text)
    errors = body.get("errors")
    if not errors:
        return message
    if not isinstance(errors, list):
        errors = [errors]
    return f"{message}: {'; '.join(map(_format_rest_error, errors))}"


def raise_for_error(response: httpx2.Response) -> None:
    """Raises GhError, with GitHub's own message and the status code, unless
    the response is a success. Check any status that isn't an error for your
    endpoint first.
    """
    if not response.is_success:
        raise GhError(error_message(response), status_code=response.status_code)


def _default_cache_path() -> Path | None:
    """Where the shared default client keeps its HTTP cache, or None when
    ASYNCGH_NO_CACHE is set.
    """
    if os.environ.get("ASYNCGH_NO_CACHE"):
        return None
    base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    return base / "asyncgh" / "http.sqlite"


DEFAULT_CACHE_MAX_BYTES = 50 * 1024 * 1024
DEFAULT_CACHE_TTL_SECONDS = 7 * 24 * 3600


@dataclass(frozen=True)
class _CacheLimits:
    max_bytes: int
    ttl_seconds: float


def _cache_limits(max_bytes: int | None, ttl_seconds: float | None) -> _CacheLimits:
    """An explicit argument wins, then `ASYNCGH_CACHE_MAX_BYTES` /
    `ASYNCGH_CACHE_TTL_SECONDS`, then the default.
    """
    return _CacheLimits(
        max_bytes
        if max_bytes is not None
        else int(_env_number("ASYNCGH_CACHE_MAX_BYTES", DEFAULT_CACHE_MAX_BYTES, int)),
        ttl_seconds
        if ttl_seconds is not None
        else _env_number("ASYNCGH_CACHE_TTL_SECONDS", DEFAULT_CACHE_TTL_SECONDS, float),
    )


def _env_number(name: str, default: float, parse: Callable[[str], float]) -> float:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        return parse(raw)
    except ValueError as exc:
        raise GhError(f"{name} must be a number, got {raw!r}") from exc


def _cache_storage(path: Path, limits: _CacheLimits) -> AsyncSqliteStorage:
    """Bounded by size (least-recently-used entries evicted) and by age, since
    check-run URLs are keyed by commit sha and are never requested again.
    """
    return AsyncSqliteStorage(
        database_path=path,
        max_size=limits.max_bytes,
        default_ttl=limits.ttl_seconds,
    )


def _is_api_url(url: httpx2.URL) -> bool:
    return str(url).startswith(f"{API_BASE}/")


class _TokenAuth(httpx2.Auth):
    """Adds the bearer token to requests for GitHub's API and no other host."""

    def __init__(self, token: str) -> None:
        self._token = token

    @override
    def auth_flow(
        self, request: httpx2.Request
    ) -> Generator[httpx2.Request, httpx2.Response]:
        if _is_api_url(request.url):
            request.headers["Authorization"] = f"Bearer {self._token}"
        yield request


class _TokenTransport(httpx2.AsyncBaseTransport):
    """Adds the bearer token beneath the cache, so stored requests never
    carry it and the cache file holds no credential. Only for GitHub's API:
    a redirect to another host must not take the token with it.
    """

    def __init__(self, token: str, inner: httpx2.AsyncBaseTransport) -> None:
        self._token = token
        self._inner = inner

    @override
    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        if _is_api_url(request.url):
            request.headers["Authorization"] = f"Bearer {self._token}"
        return await self._inner.handle_async_request(request)

    @override
    async def aclose(self) -> None:
        await self._inner.aclose()


class GitHubClient:
    """One GitHub REST + GraphQL client: auth, connection, retry, and the
    request / pagination helpers every endpoint wrapper is built on.

    `token` defaults to the token `gh auth login` already holds, resolved
    lazily on the first request (so constructing a client never itself
    shells out). Pass an explicit token to talk to a second account, or to
    avoid the `gh` subprocess dependency entirely. `max_retries` defaults to
    `GH_MAX_RETRIES` (env, default 3); pass it explicitly to override
    per-instance rather than per-process.

    Also usable as an async context manager (`async with GitHubClient() as
    gh: ...`), which closes the underlying connection on exit.
    """

    def __init__(
        self,
        *,
        token: str | None = None,
        max_retries: int | None = None,
        cache_path: Path | None = None,
        cache_max_bytes: int | None = None,
        cache_ttl: float | None = None,
    ) -> None:
        self._token = token
        self._cache_path = cache_path
        self._cache_limits = _cache_limits(cache_max_bytes, cache_ttl)
        self._max_retries = (
            max_retries if max_retries is not None else _default_max_retries()
        )
        self._http: httpx2.AsyncClient | None = None
        self._lock = asyncio.Lock()
        self._viewer: str | None = None
        self._viewer_lock = asyncio.Lock()
        self._page_slots = asyncio.Semaphore(MAX_CONCURRENT_PAGES)

    async def _get_http(self) -> httpx2.AsyncClient:
        if self._http is None:
            async with self._lock:
                if self._http is None:
                    token = self._token if self._token is not None else _auth_token()
                    headers = {
                        "Accept": "application/vnd.github+json",
                        "X-GitHub-Api-Version": "2022-11-28",
                    }
                    if self._cache_path is None:
                        self._http = httpx2.AsyncClient(
                            headers=headers, timeout=30, auth=_TokenAuth(token)
                        )
                    else:
                        self._http = httpx2.AsyncClient(
                            headers={**headers, "Cache-Control": "no-cache"},
                            timeout=30,
                            transport=self._cache_transport(token),
                        )
        return self._http

    def _cache_transport(self, token: str) -> httpx2.AsyncBaseTransport:
        """A private HTTP cache that revalidates every GET (`no-cache`), so a
        stale answer is never served and an unchanged resource comes back as
        a 304, which GitHub doesn't count against the rate limit.
        """
        assert self._cache_path is not None
        self._cache_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        # Created or tightened before SQLite opens it: its -wal/-shm files copy
        # this mode, and the directory's own mode isn't ours to rely on.
        self._cache_path.touch(mode=0o600, exist_ok=True)
        self._cache_path.chmod(0o600)
        return AsyncCacheTransport(
            next_transport=_TokenTransport(token, httpx2.AsyncHTTPTransport()),
            storage=_cache_storage(self._cache_path, self._cache_limits),
            rfc=CacheOptions(shared=False),
        )

    async def viewer(self) -> str:
        """The login of the authenticated user (`GET /user`), cached for the
        life of this client -- it's the same account for as long as the
        client's token doesn't change, so repeated callers (e.g. fetch_repos
        on every invocation) share one request instead of each firing their
        own.
        """
        if self._viewer is None:
            async with self._viewer_lock:
                if self._viewer is None:
                    self._viewer = (await self.api_json("GET", "/user"))["login"]
        return self._viewer

    async def aclose(self) -> None:
        if self._http is not None:
            await self._http.aclose()
            self._http = None

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.aclose()

    async def _do_request(
        self, method: str, path: str, *, json: Any = None, params: dict | None = None
    ) -> httpx2.Response:
        """One bare HTTP call, no retry -- the shared primitive api_raw()
        and graphql() each wrap in their own single retry loop, rather than
        one calling the other and compounding two loops into one.
        """
        url = path if path.startswith("http") else f"{API_BASE}{path}"
        http = await self._get_http()
        try:
            return await http.request(
                method,
                url,
                json=json,
                params=params,
                # Following a redirected write could resend it as a GET.
                follow_redirects=method.upper() == "GET",
            )
        except httpx2.TransportError:
            raise
        except httpx2.HTTPError as exc:
            raise GhError(str(exc)) from exc

    async def api_raw(
        self, method: str, path: str, *, json: Any = None, params: dict | None = None
    ) -> httpx2.Response:
        """Makes one GitHub REST API call and returns the raw Response --
        callers decide what a given status means for their endpoint (e.g. a
        404 means "feature disabled" for vulnerability-alerts but "not
        found" everywhere else). Raises GhError only for genuine transport
        failures (DNS, timeout, connection reset); HTTP error statuses are
        returned, not raised.

        Transport errors and transient statuses (429, 5xx) are retried up to
        max_retries times, honouring `Retry-After`. A POST is only retried on
        a rate limit or a failed connection: after any other failure GitHub
        may already have created the resource.

        A GET follows redirects, as GitHub sends for a renamed repo. Any other
        method returns the redirect.

        An exhausted primary rate limit raises GhRateLimitError, as does a
        secondary one that outlasts the retries.
        """
        response = await self._send_with_retry(method, path, json=json, params=params)
        if _is_primary_rate_limit(response) or _is_secondary_rate_limit(response):
            raise _rate_limit_error(response)
        return response

    async def _send_with_retry(
        self, method: str, path: str, *, json: Any = None, params: dict | None = None
    ) -> httpx2.Response:
        try:
            async for attempt in stamina.retry_context(
                on=_should_retry_post if method.upper() == "POST" else _should_retry,
                attempts=self._max_retries + 1,
                timeout=None,
                wait_initial=RETRY_WAIT_INITIAL,
                wait_max=RETRY_WAIT_MAX,
                wait_jitter=RETRY_WAIT_JITTER,
            ):
                with attempt:
                    response = await self._do_request(
                        method, path, json=json, params=params
                    )
                    if _is_retryable(response):
                        response.raise_for_status()
                    return response
        except httpx2.HTTPStatusError as exc:
            return (
                exc.response
            )  # retryable status, retries spent -- let the caller judge
        except httpx2.TransportError as exc:
            raise GhError(str(exc)) from exc
        raise GhError("api_raw retry loop exited without a response")  # unreachable

    async def api_json(
        self, method: str, path: str, *, json: Any = None, params: dict | None = None
    ) -> dict:
        """Like api_raw, but raises GhError (with status_code and GitHub's
        own error message) on any non-2xx response, and returns the parsed
        JSON body -- or {} for a body-less response like 204 No Content --
        on success.
        """
        response = await self.api_raw(method, path, json=json, params=params)
        raise_for_error(response)
        return response.json() if response.content else {}

    async def graphql(self, query: str, variables: dict | None = None) -> dict:
        """Runs one GraphQL query and returns its `data` object.

        GraphQL always answers HTTP 200, even for query errors, so success
        lives in the body: `errors` present (with `data` null or partial)
        raises GhError with the joined messages and the first error's
        `type` as `error_type` -- callers have no partial-data story, so
        partial loss is worse than a loud failure. RATE_LIMITED errors
        retry (same backoff as api_raw) unless the primary limit is
        exhausted; either way the limit ends in GhRateLimitError. Other
        GraphQL errors (bad query, not found) are not transient and raise
        immediately. One retry loop covers
        transport errors, retryable HTTP statuses, and RATE_LIMITED
        together -- calling api_raw here (which retries on its own) would
        compound two retry loops into up to max_retries**2 real requests.

        A mutation is only retried when GitHub can't have run it: on a rate
        limit or a failed connection.
        """
        try:
            async for attempt in stamina.retry_context(
                on=_should_retry_mutation
                if _MUTATION.search(query)
                else _should_retry_graphql,
                attempts=self._max_retries + 1,
                timeout=None,
                wait_initial=RETRY_WAIT_INITIAL,
                wait_max=RETRY_WAIT_MAX,
                wait_jitter=RETRY_WAIT_JITTER,
            ):
                with attempt:
                    response = await self._do_request(
                        "POST",
                        "/graphql",
                        json={"query": query, "variables": variables or {}},
                    )
                    if _is_retryable(response):
                        response.raise_for_status()
                    if _is_primary_rate_limit(response):
                        raise _rate_limit_error(response)
                    if not response.is_success:
                        raise GhError(
                            error_message(response), status_code=response.status_code
                        )
                    try:
                        body = response.json()
                    except ValueError as exc:
                        raise _GraphQLInvalidBody(
                            "GraphQL response body is not valid JSON "
                            f"(status {response.status_code}, "
                            f"body: {response.text[:200]!r}): {exc}"
                        ) from exc
                    errors = body.get("errors")
                    if not errors:
                        return body["data"]
                    if any(error.get("type") == "RATE_LIMITED" for error in errors):
                        if response.headers.get("x-ratelimit-remaining") == "0":
                            raise _rate_limit_error(response)
                        raise _GraphQLRateLimited(_format_graphql_errors(errors))
                    raise GhError(
                        _format_graphql_errors(errors),
                        error_type=errors[0].get("type"),
                    )
        except _GraphQLRateLimited as exc:
            raise GhRateLimitError(str(exc)) from exc
        except _GraphQLInvalidBody as exc:
            raise GhError(str(exc)) from exc
        except httpx2.HTTPStatusError as exc:
            if _is_secondary_rate_limit(exc.response):
                raise _rate_limit_error(exc.response) from exc
            raise GhError(
                error_message(exc.response), status_code=exc.response.status_code
            ) from exc
        except httpx2.TransportError as exc:
            raise GhError(str(exc)) from exc
        raise GhError("graphql retry loop exited without a response")  # unreachable

    async def paginated(
        self,
        method: str,
        path: str,
        *,
        params: dict | None = None,
        key: str | None = None,
    ) -> list[dict]:
        """Concatenates every page's JSON array into one list.

        `key` names the array for endpoints that wrap it in an object, such as
        "items" for a search or "workflow_runs" for Actions runs. GitHub stops
        at 1000 results for a search or a filtered run listing. A search that
        GitHub reports as incomplete raises GhError.

        When the first response carries a `rel="last"` link the remaining
        pages are fetched concurrently, MAX_CONCURRENT_PAGES at a time for the
        whole client; otherwise `rel="next"` is followed
        one page at a time.
        """
        first = await self._page(method, path, params)
        items = _page_items(first, key)
        next_url = first.links.get("next", {}).get("url")
        last_url = first.links.get("last", {}).get("url")
        if next_url and last_url:
            urls = _page_urls(next_url, last_url)
            pages = await asyncio.gather(*(self._page(method, u, None) for u in urls))
            for page in pages:
                items.extend(_page_items(page, key))
            return items
        while next_url:
            response = await self._page(method, next_url, None)
            items.extend(_page_items(response, key))
            next_url = response.links.get("next", {}).get("url")
        return items

    async def _page(
        self, method: str, url: str, params: dict | None
    ) -> httpx2.Response:
        async with self._page_slots:
            response = await self.api_raw(method, url, params=params)
        raise_for_error(response)
        return response


def _page_items(response: httpx2.Response, key: str | None) -> list[dict]:
    body = response.json()
    if key is None:
        return list(body)
    if body.get("incomplete_results"):
        raise GhError("GitHub timed out the search: its results are incomplete")
    return list(body[key])


def _page_urls(next_url: str, last_url: str) -> list[str]:
    """The URLs of pages `next` through `last`, built from the `next` link."""
    parts = urlsplit(next_url)
    query = dict(parse_qsl(parts.query))
    first = int(query["page"])
    last = int(dict(parse_qsl(urlsplit(last_url).query))["page"])
    return [
        urlunsplit(parts._replace(query=urlencode({**query, "page": str(page)})))
        for page in range(first, last + 1)
    ]


_default_client: GitHubClient | None = None


def _get_default_client() -> GitHubClient:
    # One shared default GitHubClient rather than requiring every script to
    # construct one -- gh auth token only needs to be paid once per process,
    # and most callers only ever talk to one account.
    global _default_client
    if _default_client is None:
        _default_client = GitHubClient(cache_path=_default_cache_path())
    return _default_client


async def viewer() -> str:
    """The authenticated user's login, from one `GET /user` per process."""
    return await _get_default_client().viewer()


async def aclose_client() -> None:
    """Closes the default client and clears it, so the next request opens a
    fresh one. Callers should call this once at shutdown; `lib.run_cli` (in
    repo-admin) does this in a `finally` so it always runs. Only affects the
    module-level default client -- a GitHubClient constructed directly has
    its own `aclose()` / `async with`.
    """
    global _default_client
    if _default_client is not None:
        await _default_client.aclose()
        _default_client = None


async def api_raw(
    method: str, path: str, *, json: Any = None, params: dict | None = None
) -> httpx2.Response:
    return await _get_default_client().api_raw(method, path, json=json, params=params)


async def api_json(
    method: str, path: str, *, json: Any = None, params: dict | None = None
) -> dict:
    return await _get_default_client().api_json(method, path, json=json, params=params)


async def graphql(query: str, variables: dict | None = None) -> dict:
    return await _get_default_client().graphql(query, variables)


async def paginated(
    method: str, path: str, *, params: dict | None = None, key: str | None = None
) -> list[dict]:
    return await _get_default_client().paginated(method, path, params=params, key=key)
