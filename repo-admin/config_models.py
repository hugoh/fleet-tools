"""The shape of each file in config/. A key or value that isn't expected is an
error: a typo would otherwise silently leave a repo unmanaged or an environment
open.
"""

from __future__ import annotations

from typing import Annotated, Self

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationError,
    model_validator,
)

from asyncgh import GhError


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


def _or_empty(empty: type) -> BeforeValidator:
    """Reads a key left blank in the YAML as an empty value."""
    return BeforeValidator(lambda value: empty() if value is None else value)


Names = Annotated[list[str], _or_empty(list)]


class ReleaseBypass(_Model):
    app_id: int | None = None
    repos: Names = []

    @model_validator(mode="after")
    def _app_for_repos(self) -> Self:
        if self.repos and self.app_id is None:
            raise ValueError("app_id is required")
        return self


class Environment(_Model):
    name: str
    repos: list[str]
    branches: list[str] = []
    tags: list[str] = []
    protected_branches: bool = False
    reviewers: list[str] = []

    @model_validator(mode="after")
    def _one_policy(self) -> Self:
        if self.protected_branches and {"branches", "tags"} & self.model_fields_set:
            raise ValueError("protected_branches excludes branches and tags")
        return self


class Features(_Model):
    issues: bool = False
    wiki: bool = False
    projects: bool = False
    discussions: bool = False


class Variable(_Model):
    repos: Names = []


class SecretBinding(_Model):
    repos: Names = []
    value: Annotated[str, _or_empty(str)] = ""
    environment: str | Annotated[list[str], Field(min_length=1)] | None = None


NAMES = TypeAdapter(Names)
CHECKS_BY_REPO = TypeAdapter(dict[str, Names])
RELEASE_BYPASS = TypeAdapter(ReleaseBypass)
ENVIRONMENTS = TypeAdapter(list[Environment])
PAGES_DOMAINS = TypeAdapter(dict[str, str])
FEATURES = TypeAdapter(dict[str, Annotated[Features, _or_empty(dict)]])
VARIABLES = TypeAdapter(dict[str, Annotated[Variable, _or_empty(dict)]])
VARIABLE_VALUES = TypeAdapter(dict[str, str])
SECRETS = TypeAdapter(dict[str, list[Annotated[SecretBinding, _or_empty(dict)]]])


def parse[T](source: str, adapter: TypeAdapter[T], raw: object) -> T:
    """Validates `raw`. The error says where the mistake is but never quotes the
    value, which may be a secret.
    """
    try:
        return adapter.validate_python(raw, strict=True)
    except ValidationError as exc:
        errors = exc.errors(include_input=False, include_context=False)
        details = "; ".join(
            ": ".join(filter(None, (".".join(map(str, e["loc"])), e["msg"])))
            for e in errors
        )
    raise GhError(f"{source}: {details}")
