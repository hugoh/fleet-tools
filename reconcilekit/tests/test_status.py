import pytest

from reconcilekit import (
    Status,
    classify_status,
    unavailable_suffix,
)


def test_classify_status_at_target_and_changed_is_ok():
    assert classify_status(at_target=True, changed=True) == Status.OK


def test_classify_status_at_target_and_unchanged_is_unchanged():
    assert classify_status(at_target=True, changed=False) == Status.UNCHANGED


def test_classify_status_not_at_target_and_changed_is_limited():
    assert classify_status(at_target=False, changed=True) == Status.LIMITED


def test_classify_status_not_at_target_and_unchanged_is_limited_unchanged():
    assert classify_status(at_target=False, changed=False) == Status.LIMITED_UNCHANGED


def test_unavailable_suffix_empty_when_nothing_gated():
    assert unavailable_suffix([]) == ""


def test_unavailable_suffix_lists_names():
    assert unavailable_suffix(["a", "b"]) == " (unavailable: a, b)"


@pytest.mark.parametrize("status", [Status.OK, Status.LIMITED, Status.FAILED])
def test_status_is_hashable_and_distinct(status):
    assert status in set(Status)
