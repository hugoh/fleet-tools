import copy
import json as jsonlib

import httpx2
from asyncgh.client import GitHubClient
from lib import Repo

REPO = Repo(name="repo", default_branch="main", is_private=False, is_fork=False)
PRIVATE_REPO = Repo(name="repo", default_branch="main", is_private=True, is_fork=False)


class _FakeResponse:
    content = b"{}"

    def __init__(self, status_code):
        self.status_code = status_code
        self.is_success = status_code < 400

    def json(self):
        return {}


class _FakeResponseWithJson(_FakeResponse):
    def __init__(self, status_code, body):
        super().__init__(status_code)
        self._body = body

    def json(self):
        return self._body


def patch_api(monkeypatch, fake_api_raw):
    """Has every module's requests answered by `fake_api_raw(method, path, **kw)`."""

    async def api_raw(self, method, path, **kwargs):
        return await fake_api_raw(method, path, **kwargs)

    monkeypatch.setattr(GitHubClient, "api_raw", api_raw)


class FakeGitHub:
    """Answers GETs under `/repos/hugoh/repo` from `state` (path -> JSON), or 404,
    and records the writes. A PATCH answers with the updated object, but for the
    fields in `ignored`. `refused` maps a write's path to the status it gets.
    """

    def __init__(self, monkeypatch, state=None, *, refused=None, ignored=()):
        self.state = copy.deepcopy(state or {})
        self.refused = refused or {}
        self.ignored = ignored
        self.reads = []
        self.writes = []
        patch_api(monkeypatch, self._answer)

    async def _answer(self, method, path, *, json=None, params=None):
        path = path.removeprefix("/repos/hugoh/repo")
        if method == "GET":
            self.reads.append(path)
            if path not in self.state:
                return httpx2.Response(404, json={"message": "Not Found"})
            body = self.state[path]
            if isinstance(body, int):
                return httpx2.Response(body, json={"message": "no"})
            return httpx2.Response(200, content=jsonlib.dumps(body).encode())
        self.writes.append((method, path, json))
        if path in self.refused:
            return httpx2.Response(self.refused[path], json={"message": "refused"})
        if method == "PATCH" and isinstance(self.state.get(path), dict):
            kept = {k: v for k, v in (json or {}).items() if k not in self.ignored}
            return httpx2.Response(200, json=self.state[path] | kept)
        return httpx2.Response(204)
