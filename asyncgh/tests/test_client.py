import asyncio
import json

import httpx
import httpx2
import pytest
import respx
from asyncgh.client import GitHubClient, _should_retry

from asyncgh import (
    API_BASE,
    GhError,
    api_json,
    api_raw,
    client,
    error_message,
    graphql,
    paginated,
    raise_for_error,
)


@pytest.fixture(autouse=True)
def _instant_backoff(monkeypatch):
    monkeypatch.setattr(client, "RETRY_WAIT_INITIAL", 0.0)
    monkeypatch.setattr(client, "RETRY_WAIT_MAX", 0.0)
    monkeypatch.setattr(client, "RETRY_WAIT_JITTER", 0.0)
    monkeypatch.setattr(client, "SECONDARY_RATE_LIMIT_WAIT", 0.0)


def _rate_limited_response(message="rate limited"):
    return httpx.Response(
        200,
        json={"data": None, "errors": [{"type": "RATE_LIMITED", "message": message}]},
    )


async def test_error_message_prefers_json_message_field(httpx2_mock: respx.Router):
    httpx2_mock.get(f"{API_BASE}/x").mock(
        return_value=httpx.Response(404, json={"message": "not found"})
    )
    response = await api_raw("GET", "/x")
    assert error_message(response) == "not found"


@pytest.mark.parametrize(
    ("errors", "expected"),
    [
        (["Actor must be installed"], "Validation Failed: Actor must be installed"),
        (
            [{"resource": "Label", "field": "name", "code": "already_exists"}],
            "Validation Failed: Label name already_exists",
        ),
        (
            [{"resource": "Ruleset", "code": "custom", "message": "bad app"}, "two"],
            "Validation Failed: bad app; two",
        ),
        ([{"reason": "odd"}], "Validation Failed: {'reason': 'odd'}"),
        ("just text", "Validation Failed: just text"),
        ([], "Validation Failed"),
        (None, "Validation Failed"),
    ],
)
def test_error_message_includes_githubs_reasons(errors: object, expected: str):
    body = {"message": "Validation Failed", "errors": errors}
    assert error_message(httpx2.Response(422, json=body)) == expected


async def test_error_message_falls_back_to_raw_text_for_non_json_body(
    httpx2_mock: respx.Router,
):
    httpx2_mock.get(f"{API_BASE}/x").mock(
        return_value=httpx.Response(
            500, text="plain text error", headers={"Content-Type": "text/plain"}
        )
    )
    response = await api_raw("GET", "/x")
    assert error_message(response) == "plain text error"


async def test_error_message_falls_back_to_raw_text_for_non_object_json_body(
    httpx2_mock: respx.Router,
):
    httpx2_mock.get(f"{API_BASE}/x").mock(
        return_value=httpx.Response(500, json=["not", "an", "object"])
    )
    response = await api_raw("GET", "/x")
    assert error_message(response) == response.text


async def test_api_json_returns_parsed_body_on_success(httpx2_mock: respx.Router):
    httpx2_mock.get(f"{API_BASE}/repos/hugoh/gh-workflows").mock(
        return_value=httpx.Response(200, json={"name": "gh-workflows"})
    )
    assert await api_json("GET", "/repos/hugoh/gh-workflows") == {
        "name": "gh-workflows"
    }


async def test_api_json_raises_gh_error_with_status_code_on_failure(
    httpx2_mock: respx.Router,
):
    httpx2_mock.get(f"{API_BASE}/repos/hugoh/nope").mock(
        return_value=httpx.Response(404, json={"message": "Not Found"})
    )
    with pytest.raises(GhError) as exc_info:
        await api_json("GET", "/repos/hugoh/nope")
    assert exc_info.value.status_code == 404
    assert "Not Found" in str(exc_info.value)


async def test_api_json_handles_empty_204_response(httpx2_mock: respx.Router):
    httpx2_mock.put(f"{API_BASE}/repos/hugoh/gh-workflows/vulnerability-alerts").mock(
        return_value=httpx.Response(204)
    )
    assert await api_json("PUT", "/repos/hugoh/gh-workflows/vulnerability-alerts") == {}


async def test_api_raw_does_not_raise_on_http_error_status(
    httpx2_mock: respx.Router,
):
    httpx2_mock.get(
        f"{API_BASE}/repos/hugoh/private-repo/private-vulnerability-reporting"
    ).mock(return_value=httpx.Response(404))
    response = await api_raw(
        "GET", "/repos/hugoh/private-repo/private-vulnerability-reporting"
    )
    assert response.status_code == 404


async def test_api_raw_retries_transport_error_then_succeeds(
    httpx2_mock: respx.Router,
):
    route = httpx2_mock.get(f"{API_BASE}/x").mock(
        side_effect=[httpx2.ConnectError("boom"), httpx.Response(200, json={})]
    )
    response = await api_raw("GET", "/x")
    assert response.status_code == 200
    assert route.call_count == 2


async def test_api_raw_raises_gh_error_after_exhausting_transport_retries(
    httpx2_mock: respx.Router,
):
    route = httpx2_mock.get(f"{API_BASE}/x").mock(
        side_effect=httpx2.ConnectError("boom")
    )
    with pytest.raises(GhError, match="boom"):
        await api_raw("GET", "/x")
    assert route.call_count == client.DEFAULT_MAX_RETRIES + 1


async def test_api_raw_retries_retryable_status_then_returns_success(
    httpx2_mock: respx.Router,
):
    route = httpx2_mock.get(f"{API_BASE}/x").mock(
        side_effect=[httpx.Response(503), httpx.Response(200, json={})]
    )
    response = await api_raw("GET", "/x")
    assert response.status_code == 200
    assert route.call_count == 2


async def test_api_raw_returns_last_response_when_retries_exhausted(
    httpx2_mock: respx.Router,
):
    route = httpx2_mock.get(f"{API_BASE}/x").mock(return_value=httpx.Response(503))
    response = await api_raw("GET", "/x")
    assert response.status_code == 503
    assert route.call_count == client.DEFAULT_MAX_RETRIES + 1


async def test_api_raw_retries_secondary_rate_limit_403(
    httpx2_mock: respx.Router,
):
    route = httpx2_mock.get(f"{API_BASE}/x").mock(
        side_effect=[
            httpx.Response(403, json=_SECONDARY_LIMIT_BODY),
            httpx.Response(200, json={}),
        ]
    )
    response = await api_raw("GET", "/x")
    assert response.status_code == 200
    assert route.call_count == 2


async def test_graphql_retries_secondary_rate_limit_403(httpx2_mock: respx.Router):
    route = httpx2_mock.post(f"{API_BASE}/graphql").mock(
        side_effect=[
            httpx.Response(403, json=_SECONDARY_LIMIT_BODY),
            httpx.Response(200, json={"data": {"ok": True}}),
        ]
    )
    assert await graphql("query { ok }") == {"ok": True}
    assert route.call_count == 2


async def test_api_raw_does_not_retry_non_retryable_status(
    httpx2_mock: respx.Router,
):
    route = httpx2_mock.get(f"{API_BASE}/x").mock(return_value=httpx.Response(404))
    await api_raw("GET", "/x")
    assert route.call_count == 1


async def test_api_raw_does_not_retry_non_transport_request_error(
    httpx2_mock: respx.Router,
):
    route = httpx2_mock.get(f"{API_BASE}/x").mock(
        side_effect=httpx2.DecodingError("bad body")
    )
    with pytest.raises(GhError, match="bad body"):
        await api_raw("GET", "/x")
    assert route.call_count == 1


async def test_max_retries_zero_disables_retrying(
    httpx2_mock: respx.Router, monkeypatch
):
    monkeypatch.setattr(client, "_default_max_retries", lambda: 0)
    route = httpx2_mock.get(f"{API_BASE}/x").mock(return_value=httpx.Response(503))
    await api_raw("GET", "/x")
    assert route.call_count == 1


def test_default_max_retries_reads_env_var(monkeypatch):
    monkeypatch.setenv("GH_MAX_RETRIES", "7")
    assert client._default_max_retries() == 7


def test_default_max_retries_falls_back_when_unset(monkeypatch):
    monkeypatch.delenv("GH_MAX_RETRIES", raising=False)
    assert client._default_max_retries() == client.DEFAULT_MAX_RETRIES


def test_default_max_retries_raises_gh_error_on_malformed_value(monkeypatch):
    monkeypatch.setenv("GH_MAX_RETRIES", "not-a-number")
    with pytest.raises(GhError, match="GH_MAX_RETRIES"):
        client._default_max_retries()


_SECONDARY_LIMIT_BODY = {
    "message": "You have exceeded a secondary rate limit. Please wait a few minutes."
}


def _status_error(
    status: int, *, body: dict | None = None, headers: dict | None = None
) -> httpx2.HTTPStatusError:
    request = httpx2.Request("GET", f"{API_BASE}/x")
    response = httpx2.Response(status, headers=headers, json=body, request=request)
    return httpx2.HTTPStatusError(str(status), request=request, response=response)


def test_should_retry_reads_retry_after_header_as_exact_wait():
    assert _should_retry(_status_error(429, headers={"Retry-After": "42"})) == 42.0


@pytest.mark.parametrize("status", [403, 429])
def test_should_retry_waits_secondary_limit_floor_without_retry_after(
    monkeypatch, status
):
    monkeypatch.setattr(client, "SECONDARY_RATE_LIMIT_WAIT", 60.0)
    assert _should_retry(_status_error(status, body=_SECONDARY_LIMIT_BODY)) == 60.0


def test_should_retry_graphql_waits_secondary_limit_floor_on_rate_limited(
    monkeypatch,
):
    monkeypatch.setattr(client, "SECONDARY_RATE_LIMIT_WAIT", 60.0)
    assert client._should_retry_graphql(client._GraphQLRateLimited("x")) == 60.0


def test_should_retry_false_for_permission_403():
    assert _should_retry(_status_error(403, body={"message": "Forbidden"})) is False


def test_should_retry_true_for_5xx_without_retry_after():
    assert _should_retry(_status_error(503)) is True


def test_should_retry_false_for_4xx():
    assert _should_retry(_status_error(404)) is False


def test_should_retry_true_for_transport_error():
    assert _should_retry(httpx2.ConnectError("boom")) is True


def test_should_retry_false_for_other_exception():
    assert _should_retry(ValueError("nope")) is False


async def test_graphql_posts_query_and_variables_and_returns_data(
    httpx2_mock: respx.Router,
):
    route = httpx2_mock.post(f"{API_BASE}/graphql").mock(
        return_value=httpx.Response(200, json={"data": {"viewer": {"login": "hugoh"}}})
    )
    data = await graphql("query { viewer { login } }", {"x": 1})
    assert data == {"viewer": {"login": "hugoh"}}
    body = json.loads(route.calls[0].request.content)
    assert body == {"query": "query { viewer { login } }", "variables": {"x": 1}}


async def test_graphql_raises_gh_error_when_errors_present_and_data_null(
    httpx2_mock: respx.Router,
):
    httpx2_mock.post(f"{API_BASE}/graphql").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": None,
                "errors": [{"type": "NOT_FOUND", "message": "Could not resolve"}],
            },
        )
    )
    with pytest.raises(GhError, match="Could not resolve") as exc_info:
        await graphql("query { nope }")
    assert exc_info.value.error_type == "NOT_FOUND"


async def test_graphql_raises_gh_error_when_errors_present_alongside_partial_data(
    httpx2_mock: respx.Router,
):
    httpx2_mock.post(f"{API_BASE}/graphql").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": {"r0": {"name": "a"}, "r1": None},
                "errors": [{"message": "r1 not found"}],
            },
        )
    )
    with pytest.raises(GhError, match="r1 not found"):
        await graphql("query { r0 r1 }")


async def test_graphql_error_message_includes_the_error_path(
    httpx2_mock: respx.Router,
):
    httpx2_mock.post(f"{API_BASE}/graphql").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": {"r3": None},
                "errors": [
                    {
                        "type": "FORBIDDEN",
                        "message": "Resource not accessible by personal access token",
                        "path": ["r3", "pullRequests", "nodes", 0, "commits"],
                    }
                ],
            },
        )
    )
    with pytest.raises(
        GhError,
        match=r"personal access token \(at r3\.pullRequests\.nodes\.0\.commits\)",
    ) as exc_info:
        await graphql("query { r3 { pullRequests { nodes { commits } } } }")
    assert exc_info.value.error_type == "FORBIDDEN"


async def test_graphql_retries_on_transport_error(httpx2_mock: respx.Router):
    route = httpx2_mock.post(f"{API_BASE}/graphql").mock(
        side_effect=[
            httpx2.ConnectError("boom"),
            httpx.Response(200, json={"data": {"ok": True}}),
        ]
    )
    data = await graphql("query { ok }")
    assert data == {"ok": True}
    assert route.call_count == 2


async def test_graphql_retries_retryable_status_then_succeeds(
    httpx2_mock: respx.Router,
):
    route = httpx2_mock.post(f"{API_BASE}/graphql").mock(
        side_effect=[
            httpx.Response(503),
            httpx.Response(200, json={"data": {"ok": True}}),
        ]
    )
    data = await graphql("query { ok }")
    assert data == {"ok": True}
    assert route.call_count == 2


async def test_graphql_raises_gh_error_when_retryable_status_exhausted(
    httpx2_mock: respx.Router,
):
    route = httpx2_mock.post(f"{API_BASE}/graphql").mock(
        return_value=httpx.Response(503)
    )
    with pytest.raises(GhError):
        await graphql("query { ok }")
    assert route.call_count == client.DEFAULT_MAX_RETRIES + 1


async def test_graphql_retries_rate_limited_error_then_succeeds(
    httpx2_mock: respx.Router,
):
    route = httpx2_mock.post(f"{API_BASE}/graphql").mock(
        side_effect=[
            _rate_limited_response(),
            httpx.Response(200, json={"data": {"ok": True}}),
        ]
    )
    data = await graphql("query { ok }")
    assert data == {"ok": True}
    assert route.call_count == 2


async def test_graphql_raises_gh_error_after_exhausting_rate_limited_retries(
    httpx2_mock: respx.Router,
):
    route = httpx2_mock.post(f"{API_BASE}/graphql").mock(
        return_value=_rate_limited_response()
    )
    with pytest.raises(GhError, match="rate limited"):
        await graphql("query { ok }")
    assert route.call_count == client.DEFAULT_MAX_RETRIES + 1


async def test_graphql_total_requests_bounded_by_single_retry_budget(
    httpx2_mock: respx.Router, monkeypatch
):
    # Regression test: graphql() used to wrap a whole api_raw() call (which
    # retries transport errors on its own) in a second, outer retry loop for
    # RATE_LIMITED -- worst case (max_retries+1)**2 real requests for one
    # logical call. A transport error followed by a rate-limited response,
    # both within one graphql() call, exercises exactly the path that would
    # have hit both loops under the old nested design; the single unified
    # loop here still resolves it within max_retries+1 total attempts.
    monkeypatch.setattr(client, "_default_max_retries", lambda: 3)
    route = httpx2_mock.post(f"{API_BASE}/graphql").mock(
        side_effect=[
            httpx2.ConnectError("boom"),
            _rate_limited_response(),
            httpx.Response(200, json={"data": {"ok": True}}),
        ]
    )
    data = await graphql("query { ok }")
    assert data == {"ok": True}
    assert route.call_count == 3


# ---------------------------------------------------------------------------
# GitHubClient -- explicit instances, independent of the module-level default
# ---------------------------------------------------------------------------


async def test_github_client_is_independent_of_the_default_client(
    httpx2_mock: respx.Router,
):
    httpx2_mock.get(f"{API_BASE}/x").mock(
        return_value=httpx.Response(200, json={"n": 1})
    )
    gh = GitHubClient(token="explicit-token")
    response = await gh.api_raw("GET", "/x")
    assert response.json() == {"n": 1}
    assert (
        httpx2_mock.calls[0].request.headers["authorization"] == "Bearer explicit-token"
    )
    await gh.aclose()


async def test_two_github_clients_use_different_tokens(httpx2_mock: respx.Router):
    httpx2_mock.get(f"{API_BASE}/x").mock(return_value=httpx.Response(200, json={}))
    gh_a = GitHubClient(token="token-a")
    gh_b = GitHubClient(token="token-b")
    await gh_a.api_raw("GET", "/x")
    await gh_b.api_raw("GET", "/x")
    tokens = {call.request.headers["authorization"] for call in httpx2_mock.calls}
    assert tokens == {"Bearer token-a", "Bearer token-b"}
    await gh_a.aclose()
    await gh_b.aclose()


async def test_github_client_max_retries_overrides_the_default(
    httpx2_mock: respx.Router,
):
    route = httpx2_mock.get(f"{API_BASE}/x").mock(return_value=httpx.Response(503))
    gh = GitHubClient(max_retries=1)
    await gh.api_raw("GET", "/x")
    assert route.call_count == 2  # 1 retry + the initial attempt
    await gh.aclose()


async def test_viewer_caches_the_authenticated_login_across_calls(
    httpx2_mock: respx.Router,
):
    route = httpx2_mock.get(f"{API_BASE}/user").mock(
        return_value=httpx.Response(200, json={"login": "hugoh"})
    )
    gh = GitHubClient(token="t")
    assert await gh.viewer() == "hugoh"
    assert await gh.viewer() == "hugoh"
    assert route.call_count == 1
    await gh.aclose()


async def test_viewer_concurrent_callers_share_one_request(
    httpx2_mock: respx.Router,
):
    # The mocked transport normally resolves without ever suspending, so
    # concurrent callers would run to completion one at a time regardless of
    # locking and never actually race. Force a real suspension point inside
    # the request so the second caller's check-then-await genuinely
    # interleaves with the first's, the way it would over a real network
    # call.
    async def delayed_response(request):
        await asyncio.sleep(0)
        return httpx.Response(200, json={"login": "hugoh"})

    route = httpx2_mock.get(f"{API_BASE}/user").mock(side_effect=delayed_response)
    gh = GitHubClient(token="t")
    results = await asyncio.gather(*(gh.viewer() for _ in range(5)))
    assert results == ["hugoh"] * 5
    assert route.call_count == 1
    await gh.aclose()


async def test_github_client_as_context_manager_closes_on_exit(
    httpx2_mock: respx.Router,
):
    httpx2_mock.get(f"{API_BASE}/x").mock(return_value=httpx.Response(200, json={}))
    async with GitHubClient(token="t") as gh:
        await gh.api_raw("GET", "/x")
        http = gh._http
        assert http is not None
    assert http.is_closed


async def test_graphql_retries_undecodable_success_body_then_succeeds(
    httpx2_mock: respx.Router,
):
    route = httpx2_mock.post(f"{API_BASE}/graphql").mock(
        side_effect=[
            httpx.Response(200, content=b""),
            httpx.Response(200, json={"data": {"ok": True}}),
        ]
    )
    data = await graphql("query { ok }")
    assert data == {"ok": True}
    assert route.call_count == 2


async def test_graphql_raises_gh_error_when_success_body_stays_undecodable(
    httpx2_mock: respx.Router,
):
    route = httpx2_mock.post(f"{API_BASE}/graphql").mock(
        return_value=httpx.Response(200, content=b"")
    )
    with pytest.raises(GhError, match="not valid JSON"):
        await graphql("query { ok }")
    assert route.call_count == client.DEFAULT_MAX_RETRIES + 1


async def test_graphql_invalid_body_error_includes_status_and_body_prefix(
    httpx2_mock: respx.Router,
):
    httpx2_mock.post(f"{API_BASE}/graphql").mock(
        return_value=httpx.Response(200, content=b"<html>" + b"x" * 500)
    )
    with pytest.raises(GhError) as excinfo:
        await graphql("query { ok }")
    message = str(excinfo.value)
    assert "status 200" in message
    assert "<html>xxx" in message
    assert "x" * 300 not in message


async def test_api_raw_raises_rate_limit_error_when_primary_limit_exhausted(
    httpx2_mock: respx.Router, monkeypatch
):
    monkeypatch.setattr(client.time, "time", lambda: 1_000_000.0)
    route = httpx2_mock.get(f"{API_BASE}/x").mock(
        return_value=httpx.Response(
            403,
            json={"message": "API rate limit exceeded for user ID 1."},
            headers={
                "x-ratelimit-remaining": "0",
                "x-ratelimit-reset": str(1_000_000 + 1800),
            },
        )
    )
    with pytest.raises(client.GhRateLimitError) as excinfo:
        await api_raw("GET", "/x")
    assert str(excinfo.value) == "GitHub API rate limit exceeded; resets in 30 min"
    assert excinfo.value.status_code == 403
    assert route.call_count == 1


_EXHAUSTED = {"x-ratelimit-remaining": "0"}


async def test_an_exhausted_primary_limit_sent_as_429_is_not_retried(
    httpx2_mock: respx.Router,
):
    route = httpx2_mock.get(f"{API_BASE}/x").mock(
        return_value=httpx.Response(
            429, json={"message": "API rate limit exceeded"}, headers=_EXHAUSTED
        )
    )
    with pytest.raises(client.GhRateLimitError):
        await api_raw("GET", "/x")
    assert route.call_count == 1


async def test_api_raw_raises_when_a_secondary_limit_outlasts_the_retries(
    httpx2_mock: respx.Router,
):
    route = httpx2_mock.get(f"{API_BASE}/x").mock(
        return_value=httpx.Response(403, json=_SECONDARY_LIMIT_BODY)
    )
    with pytest.raises(client.GhRateLimitError, match="secondary rate limit") as exc:
        await api_raw("GET", "/x")
    assert exc.value.status_code == 403
    assert route.call_count == client.DEFAULT_MAX_RETRIES + 1


@pytest.mark.parametrize(
    ("response", "calls"),
    [
        (httpx.Response(403, json={"message": "limit"}, headers=_EXHAUSTED), 1),
        (
            httpx.Response(
                200, json={"errors": [{"type": "RATE_LIMITED"}]}, headers=_EXHAUSTED
            ),
            1,
        ),
        (httpx.Response(200, json={"errors": [{"type": "RATE_LIMITED"}]}), 4),
        (
            httpx.Response(403, json={"message": "You hit a secondary rate limit"}),
            4,
        ),
    ],
)
async def test_graphql_raises_rate_limit_error(
    httpx2_mock: respx.Router, response, calls
):
    route = httpx2_mock.post(f"{API_BASE}/graphql").mock(return_value=response)
    with pytest.raises(client.GhRateLimitError):
        await graphql("query { ok }")
    assert route.call_count == calls


async def test_api_raw_returns_plain_403_without_exhausted_limit(
    httpx2_mock: respx.Router,
):
    httpx2_mock.get(f"{API_BASE}/x").mock(
        return_value=httpx.Response(
            403,
            json={"message": "Upgrade to GitHub Pro"},
            headers={"x-ratelimit-remaining": "4000"},
        )
    )
    response = await api_raw("GET", "/x")
    assert response.status_code == 403


async def test_module_viewer_shares_one_user_request(httpx2_mock: respx.Router):
    route = httpx2_mock.get(f"{API_BASE}/user").mock(
        return_value=httpx.Response(200, json={"login": "hugoh"})
    )
    assert await client.viewer() == "hugoh"
    assert await client.viewer() == "hugoh"
    assert route.call_count == 1


def test_raise_for_error_carries_githubs_message_and_status():
    with pytest.raises(GhError, match="nope") as excinfo:
        raise_for_error(httpx2.Response(403, json={"message": "nope"}))
    assert excinfo.value.status_code == 403


def test_raise_for_error_accepts_a_success():
    raise_for_error(httpx2.Response(204))


@pytest.mark.parametrize("cached", [False, True])
async def test_get_follows_a_renamed_repo_with_the_token(
    httpx2_mock: respx.Router, tmp_path, cached
):
    httpx2_mock.get(f"{API_BASE}/repos/x/old").mock(
        return_value=httpx.Response(
            301, headers={"Location": f"{API_BASE}/repositories/1"}
        )
    )
    renamed = httpx2_mock.get(f"{API_BASE}/repositories/1").mock(
        return_value=httpx.Response(200, json={"full_name": "x/new"})
    )
    async with GitHubClient(cache_path=tmp_path / "c" if cached else None) as gh:
        assert await gh.api_json("GET", "/repos/x/old") == {"full_name": "x/new"}
    assert renamed.calls[0].request.headers["authorization"] == "Bearer fake-token"


@pytest.mark.parametrize("cached", [False, True])
async def test_a_redirect_to_another_host_does_not_get_the_token(
    httpx2_mock: respx.Router, tmp_path, cached
):
    httpx2_mock.get(f"{API_BASE}/x").mock(
        return_value=httpx.Response(302, headers={"Location": "https://other.test/x"})
    )
    other = httpx2_mock.get("https://other.test/x").mock(
        return_value=httpx.Response(200, json={})
    )
    async with GitHubClient(cache_path=tmp_path / "c" if cached else None) as gh:
        await gh.api_json("GET", "/x")
    assert "authorization" not in other.calls[0].request.headers


async def test_a_write_is_not_redirected(httpx2_mock: respx.Router):
    httpx2_mock.post(f"{API_BASE}/repos/x/old/labels").mock(
        return_value=httpx.Response(
            301, headers={"Location": f"{API_BASE}/repositories/1/labels"}
        )
    )
    response = await api_raw("POST", "/repos/x/old/labels", json={})
    assert response.status_code == 301


@pytest.mark.parametrize("last", [True, False])
async def test_paginated_reads_the_array_under_key_from_every_page(
    httpx2_mock: respx.Router, last
):
    def page(request):
        number = int(request.url.params.get("page", "1"))
        link = f'<{API_BASE}/x?page={number + 1}>; rel="next"'
        if last:
            link += f', <{API_BASE}/x?page=3>; rel="last"'
        return httpx.Response(
            200,
            json={"total_count": 3, "things": [{"id": number}]},
            headers={"Link": link} if number < 3 else {},
        )

    httpx2_mock.get(url__startswith=f"{API_BASE}/x").mock(side_effect=page)
    assert await paginated("GET", "/x", key="things") == [
        {"id": 1},
        {"id": 2},
        {"id": 3},
    ]


async def test_paginated_refuses_an_incomplete_search(httpx2_mock: respx.Router):
    httpx2_mock.get(f"{API_BASE}/search/repositories").mock(
        return_value=httpx.Response(200, json={"incomplete_results": True, "items": []})
    )
    with pytest.raises(GhError, match="incomplete"):
        await paginated("GET", "/search/repositories", key="items")


async def test_a_url_on_another_host_does_not_get_the_token(
    httpx2_mock: respx.Router, tmp_path
):
    other = httpx2_mock.get("https://other.test/x").mock(
        return_value=httpx.Response(200, json={})
    )
    for cache_path in (None, tmp_path / "c"):
        async with GitHubClient(cache_path=cache_path) as gh:
            await gh.api_json("GET", "https://other.test/x")
    assert other.call_count == 2
    assert all("authorization" not in c.request.headers for c in other.calls)


@pytest.mark.parametrize(
    ("failure", "calls"),
    [
        (httpx.Response(502), 1),
        (httpx2.ReadTimeout("slow"), 1),
        (httpx2.ConnectError("down"), 4),
        (httpx.Response(429), 4),
    ],
)
async def test_a_post_is_only_resent_when_github_cannot_have_acted_on_it(
    httpx2_mock: respx.Router, failure, calls
):
    route = httpx2_mock.post(f"{API_BASE}/x")
    if isinstance(failure, Exception):
        route.mock(side_effect=failure)
        with pytest.raises(GhError):
            await api_raw("POST", "/x")
    else:
        route.mock(return_value=failure)
        await api_raw("POST", "/x")
    assert route.call_count == calls


@pytest.mark.parametrize(
    "query",
    [
        "mutation { addStar { id } }",
        "# star it\n  mutation Star($id: ID!) { addStar(id: $id) { id } }",
        "fragment F on Repo { id } mutation { addStar { ...F } }",
    ],
)
@pytest.mark.parametrize(
    "failure",
    [httpx.Response(502), httpx.Response(200, content=b""), httpx2.ReadTimeout("slow")],
    ids=["502", "no body", "timeout"],
)
async def test_graphql_never_resends_a_mutation_github_may_have_run(
    httpx2_mock: respx.Router, query, failure
):
    route = httpx2_mock.post(f"{API_BASE}/graphql").mock(side_effect=[failure] * 4)
    with pytest.raises(GhError):
        await graphql(query)
    assert route.call_count == 1


@pytest.mark.parametrize(
    "refusal",
    [
        httpx.Response(403, json=_SECONDARY_LIMIT_BODY),
        httpx.Response(200, json={"errors": [{"type": "RATE_LIMITED"}]}),
        httpx2.ConnectError("no route"),
    ],
    ids=["secondary limit", "RATE_LIMITED", "not connected"],
)
async def test_graphql_resends_a_mutation_github_did_not_run(
    httpx2_mock: respx.Router, refusal
):
    httpx2_mock.post(f"{API_BASE}/graphql").mock(
        side_effect=[refusal, httpx.Response(200, json={"data": {"ok": True}})]
    )
    assert await graphql("mutation { ok }") == {"ok": True}


async def test_paginated_limits_how_many_pages_are_fetched_at_once(monkeypatch):
    running = peak = 0

    async def slow_page(self, method, path, **kwargs):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0)
        running -= 1
        links = f'<{API_BASE}/x?page=2>; rel="next", <{API_BASE}/x?page=50>; rel="last"'
        return httpx2.Response(200, json=[{"path": path}], headers={"link": links})

    monkeypatch.setattr(GitHubClient, "api_raw", slow_page)
    gh = GitHubClient(token="t")
    lists = await asyncio.gather(gh.paginated("GET", "/x"), gh.paginated("GET", "/y"))
    assert [len(items) for items in lists] == [50, 50]
    assert peak == client.MAX_CONCURRENT_PAGES
