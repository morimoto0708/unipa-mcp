from dataclasses import FrozenInstanceError
from datetime import timedelta

import pytest
from support import FakeClock, MemoryStateStore

from notices_mcp import models
from notices_mcp.models import (
    AlertCode,
    Deadline,
    ErrorCode,
    Failure,
    HourlyLimitReached,
    NoticesError,
    StateStore,
)


def test_error_codes_match_the_design() -> None:
    assert {code.value for code in ErrorCode} == {
        "invalid_arguments",
        "unknown_id",
        "cursor_expired",
        "portal_unavailable",
        "portal_session_failed",
        "login_stopped",
        "hourly_limit",
        "not_completed",
        "no_longer_posted",
        "identity_mismatch",
        "identity_unconfirmed",
        "unread_protected",
        "unread_not_restored",
        "internal_error",
        "attachment_failed",
        "attachment_changed",
        "attachment_too_large_to_relay",
        "response_too_large",
    }
    assert {code.value for code in AlertCode} == {
        "login_stopped",
        "archive_capacity",
        "archive_write_failed",
        "survey_reminder",
    }


def test_every_expected_exception_has_an_error_code() -> None:
    found = [
        value
        for value in vars(models).values()
        if isinstance(value, type) and issubclass(value, NoticesError) and value is not NoticesError
    ]
    assert found
    assert all(isinstance(error.code, ErrorCode) for error in found)


def test_values_cannot_be_changed() -> None:
    failure = Failure(id="n-1", code=ErrorCode.NOT_COMPLETED, message="later", retry=True)
    with pytest.raises(FrozenInstanceError):
        failure.retry = False  # pyright: ignore[reportAttributeAccessIssue]


def test_deadline_counts_down_and_reaches_zero() -> None:
    clock = FakeClock()
    deadline = Deadline.after(60, clock)
    clock.elapsed = 45
    assert deadline.remaining(clock) == 15
    clock.elapsed = 100
    assert deadline.remaining(clock) == 0


def test_hourly_limit_says_when_access_returns() -> None:
    at = FakeClock().now()
    assert HourlyLimitReached(at).available_at == at


def test_state_store_contract() -> None:
    store: StateStore = MemoryStateStore()
    now = FakeClock().now()
    store.set("key", "value")
    store.log_request(now)
    assert store.get("key") == "value"
    assert store.requests_since(now - timedelta(hours=1)) == [now]
    assert store.requests_since(now) == []
    store.set("key", None)
    assert store.get("key") is None
