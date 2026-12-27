"""The real `_auth_token`, which conftest replaces for every other test."""

import pytest
from asyncgh.client import _auth_token as real_auth_token

from asyncgh import GhError


def test_a_missing_gh_is_reported(monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(GhError, match="gh not found"):
        real_auth_token()
