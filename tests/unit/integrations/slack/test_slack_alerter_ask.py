"""Tests for `SlackAlerter.ask()` rate-limit handling."""

from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from slack_sdk.errors import SlackApiError

from zenml.integrations.slack.alerters.slack_alerter import SlackAlerter

MODULE = "zenml.integrations.slack.alerters.slack_alerter"


def _rate_limited_error(header: str = "Retry-After") -> SlackApiError:
    response = MagicMock()
    response.status_code = 429
    response.headers = {header: "2"}
    response.get.return_value = "ratelimited"
    return SlackApiError("ratelimited", response)


def _run_ask(
    history_side_effect: list[dict[str, Any] | SlackApiError],
    *,
    timeout: int = 600,
    poll_duration: int = 0,
) -> tuple[bool, MagicMock, MagicMock]:
    alerter = MagicMock()
    alerter._get_approve_msg_options.return_value = ["approve"]
    alerter._get_disapprove_msg_options.return_value = ["reject"]
    alerter._get_timeout_duration.return_value = timeout
    client = MagicMock()
    client.chat_postMessage.return_value = {"ok": True, "ts": "1.0"}
    now = 0.0
    history = iter(history_side_effect)

    def poll(**_kwargs: Any) -> dict[str, Any]:
        nonlocal now
        now += poll_duration
        item = next(history)
        if isinstance(item, Exception):
            raise item
        return item

    def sleep(seconds: float) -> None:
        nonlocal now
        now += seconds

    client.conversations_history.side_effect = poll
    with (
        patch(f"{MODULE}.WebClient", return_value=client),
        patch(f"{MODULE}.time") as clock,
    ):
        clock.time.side_effect = clock.monotonic.side_effect = lambda: now
        clock.sleep.side_effect = sleep
        result = SlackAlerter.ask(alerter, "Deploy?")
    return result, client, clock.sleep


@pytest.mark.parametrize("header", ["Retry-After", "RETRY-AFTER"])
def test_ask_waits_out_rate_limit_and_returns_approval(header: str) -> None:
    """A 429 while polling is waited out instead of denying approval."""
    approval = {"messages": [{"ts": "2.0", "user": "U1", "text": "approve"}]}
    result, client, sleep = _run_ask([_rate_limited_error(header), approval])

    assert result is True
    assert client.conversations_history.call_count == 2
    sleep.assert_any_call(2)


def test_ask_still_fails_on_non_rate_limit_slack_error() -> None:
    """Other Slack API errors still make `ask()` return False."""
    response = MagicMock()
    response.status_code = 403
    response.get.return_value = "missing_scope"
    error = SlackApiError("missing_scope", response)

    result, client, _ = _run_ask([error])

    assert result is False
    assert client.conversations_history.call_count == 1


def test_ask_caps_rate_limit_wait_at_timeout() -> None:
    """A 429 near the deadline only sleeps for the remaining budget."""
    result, client, sleep = _run_ask(
        [_rate_limited_error()], timeout=5, poll_duration=4
    )

    assert result is False
    sleep.assert_called_once_with(1)
    client.conversations_history.assert_called_once()
