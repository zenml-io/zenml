#  Copyright (c) ZenML GmbH 2026. All Rights Reserved.
#
#  Licensed under the Apache License, Version 2.0 (the "License");
#  you may not use this file except in compliance with the License.
#  You may obtain a copy of the License at:
#
#       https://www.apache.org/licenses/LICENSE-2.0
#
#  Unless required by applicable law or agreed to in writing, software
#  distributed under the License is distributed on an "AS IS" BASIS,
#  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express
#  or implied. See the License for the specific language governing
#  permissions and limitations under the License.
"""Tests for the warm start of a ZenML Pro server."""

import os
import subprocess
import sys
from itertools import repeat
from types import SimpleNamespace
from typing import Iterable, Iterator, Union
from unittest.mock import MagicMock
from uuid import uuid4

import click
import pytest
import requests
from pydantic import ValidationError
from uvicorn.main import main as uvicorn_main

from zenml.zen_server import warm_start
from zenml.zen_server.warm_start import WorkspaceIdentity


def test_loading_server_code_reads_no_settings() -> None:
    """A new read of the settings while loading would keep the wrong values."""
    code = (
        "import sys\n"
        "from zenml.config.server_config import (\n"
        "    ServerConfiguration, ServerProConfiguration\n"
        ")\n"
        "from zenml.zen_server.warm_start import load_server_code\n"
        "def refuse(cls):\n"
        "    raise RuntimeError(f'{cls.__name__} was read')\n"
        "for config_class in (ServerConfiguration, ServerProConfiguration):\n"
        "    config_class.get_server_config = classmethod(refuse)\n"
        "load_server_code()\n"
        "assert 'zenml.zen_server.zen_server_api' not in sys.modules\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr


def test_identity_refuses_a_claim_without_an_organization() -> None:
    """A server must never finish starting without a customer."""
    with pytest.raises(ValidationError):
        WorkspaceIdentity.model_validate({"claimed": True})


def test_waiting_ends_with_the_customers_identity_in_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A slot waits for its claim and starts with the customer's values."""
    organization_id = uuid4()
    answers = iter(
        [
            WorkspaceIdentity(claimed=False),
            WorkspaceIdentity(
                claimed=True,
                organization_id=organization_id,
                organization_name="customer",
                workspace_name="workspace",
            ),
        ]
    )
    monkeypatch.setattr(
        warm_start,
        "_ProApi",
        lambda: SimpleNamespace(identity=lambda: next(answers)),
    )
    for variable in (
        warm_start.ORGANIZATION_ID_ENV,
        warm_start.ORGANIZATION_NAME_ENV,
        warm_start.WORKSPACE_NAME_ENV,
    ):
        monkeypatch.setenv(variable, "")
    loaded = MagicMock()

    warm_start.wait_for_identity(
        0, on_unclaimed=loaded, ask_interval_seconds=0
    )

    loaded.assert_called_once()
    assert os.environ[warm_start.ORGANIZATION_ID_ENV] == str(organization_id)
    assert os.environ[warm_start.ORGANIZATION_NAME_ENV] == "customer"
    assert os.environ[warm_start.WORKSPACE_NAME_ENV] == "workspace"


def test_ready_report_survives_a_long_api_outage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only this report opens the workspace, so an outage must not end it."""
    outage_seconds = 3600
    now = [0.0]
    sleeps = []
    reported_at = []

    def sleep(seconds: float) -> None:
        now[0] += seconds
        sleeps.append(seconds)

    def report_ready() -> None:
        if now[0] < 5:
            raise KeyError("access_token")
        if now[0] < outage_seconds:
            raise requests.ConnectionError("API is down")
        reported_at.append(now[0])

    monkeypatch.setattr(
        warm_start,
        "time",
        SimpleNamespace(time=lambda: now[0], sleep=sleep),
    )
    monkeypatch.setattr(warm_start, "_is_serving", lambda port: True)

    warm_start._report_when_serving(
        port=1, api=SimpleNamespace(report_ready=report_ready)
    )

    assert len(reported_at) == 1
    assert sleeps[0] == warm_start.ASK_INTERVAL_SECONDS
    assert max(sleeps) == warm_start.RETRY_MAX_INTERVAL_SECONDS


def test_a_slot_that_loses_the_api_stops_answering_ready(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A slot that can't hear its claim must not be handed to a signup."""
    servers = []

    class RecordedServer(warm_start._WaitingServer):
        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs)
            servers.append(self)

    ready_at_each_ask = []
    answers = iter(
        [
            WorkspaceIdentity(claimed=False),
            requests.ConnectionError("API is down"),
            WorkspaceIdentity(claimed=False),
            WorkspaceIdentity(claimed=True, organization_id=uuid4()),
        ]
    )

    def identity() -> WorkspaceIdentity:
        ready_at_each_ask.append(servers[0].answer_ready)
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(warm_start, "_WaitingServer", RecordedServer)
    monkeypatch.setattr(
        warm_start, "_ProApi", lambda: SimpleNamespace(identity=identity)
    )
    monkeypatch.setenv(warm_start.ORGANIZATION_ID_ENV, "")

    warm_start.wait_for_identity(0, ask_interval_seconds=0)

    assert ready_at_each_ask == [False, True, False, True]


def test_failed_identity_asks_back_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed ask may log in again, and the API limits logins per IP."""
    sleeps: list[float] = []
    failures = iter([requests.ConnectionError("API is down")] * 7)

    def identity() -> WorkspaceIdentity:
        for failure in failures:
            raise failure
        return WorkspaceIdentity(claimed=False)

    monkeypatch.setattr(
        warm_start, "time", SimpleNamespace(sleep=sleeps.append)
    )

    warm_start._ask_until_answered(
        SimpleNamespace(identity=identity),
        warm_start.ASK_INTERVAL_SECONDS,
        SimpleNamespace(answer_ready=True),
    )

    assert sleeps == [2, 4, 8, 16, 32, 60, 60]


def _set_pro_api_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for variable in (
        "ZENML_SERVER_PRO_API_URL",
        "ZENML_SERVER_PRO_WORKSPACE_ID",
        "ZENML_SERVER_PRO_OAUTH2_CLIENT_SECRET",
        "ZENML_SERVER_PRO_OAUTH2_AUDIENCE",
    ):
        monkeypatch.setenv(variable, "value")


@pytest.mark.parametrize(
    ("expires_in", "min_leeway", "max_leeway"),
    [(3600, 60, 300), (60, 6, 15)],
)
def test_token_renewals_spread_before_expiry(
    monkeypatch: pytest.MonkeyPatch,
    expires_in: int,
    min_leeway: float,
    max_leeway: float,
) -> None:
    """Slots started together must not all log in again at the same moment."""
    _set_pro_api_environment(monkeypatch)
    monkeypatch.setattr(
        warm_start, "time", SimpleNamespace(monotonic=lambda: 0.0)
    )
    login = SimpleNamespace(
        raise_for_status=lambda: None,
        json=lambda: {"access_token": "token", "expires_in": expires_in},
    )
    api = warm_start._ProApi()
    api._session = SimpleNamespace(post=lambda *args, **kwargs: login)

    leeways = set()
    for _ in range(100):
        api._token = None
        api._authorization()
        leeways.add(expires_in - api._token_expires_at)

    assert min_leeway <= min(leeways)
    assert max(leeways) <= max_leeway
    assert len(leeways) > 1


@pytest.mark.parametrize(
    "arguments",
    [
        ["app", "--port", "8080"],
        ["app", "--port=8080"],
        ["--port", "8000", "app", "--port", "8080"],
        ["--port=8000", "app", "--port=8080"],
    ],
)
def test_port_is_the_one_uvicorn_binds(arguments: list[str]) -> None:
    """The waiting server must hold the same port uvicorn will take."""
    context = uvicorn_main.make_context("uvicorn", list(arguments))

    assert warm_start._parse_port(arguments) == context.params["port"] == 8080


@pytest.mark.parametrize(
    "arguments",
    [
        ["app", "--port"],
        ["app", "--port="],
        ["app", "-p", "8080"],
        ["app", "-p=8080"],
    ],
)
def test_port_uvicorn_rejects_is_refused(arguments: list[str]) -> None:
    """Holding a port uvicorn won't start on would hide the failure."""
    with pytest.raises(click.UsageError):
        uvicorn_main.make_context("uvicorn", list(arguments))
    with pytest.raises(ValueError, match="Missing --port argument."):
        warm_start._parse_port(arguments)


@pytest.mark.parametrize("arguments", [[], ["app", "--host", "127.0.0.1"]])
def test_missing_port_is_refused(arguments: list[str]) -> None:
    """Starting without a port must fail clearly, not pick one."""
    with pytest.raises(ValueError, match="Missing --port argument."):
        warm_start._parse_port(arguments)


def _response(status_code: int) -> requests.Response:
    response = requests.Response()
    response.status_code = status_code
    response._content = b'{"access_token": "token", "expires_in": 3600}'
    return response


@pytest.mark.parametrize(
    ("logins", "readies", "reported", "expected_sleeps"),
    [
        ([404, 200], [200], True, [2]),
        ([200], [404], False, []),
        (
            [200],
            [500, 429, requests.ConnectionError("API is down"), 200],
            True,
            [2, 4, 8],
        ),
        (repeat(200), repeat(401), False, [2, 4, 8, 16]),
        (repeat(401), [], False, [2, 4, 8, 16]),
        (
            [200] * 6,
            [401, 401, 500, *[401] * 8, 200],
            True,
            [2, 4, 8, 16, 32, 60],
        ),
    ],
    ids=[
        "login-404-retries",
        "ready-404-stops",
        "transient-errors-retry",
        "ready-401-stops",
        "login-401-stops",
        "other-error-resets-401-count",
    ],
)
def test_ready_report_stops_only_when_the_workspace_is_gone(
    monkeypatch: pytest.MonkeyPatch,
    logins: Iterable[Union[int, Exception]],
    readies: Iterable[Union[int, Exception]],
    reported: bool,
    expected_sleeps: list[float],
) -> None:
    """A deleted workspace can never open, but an API error can pass."""
    sleeps: list[float] = []
    ready_statuses = []
    login_answers = iter(logins)
    ready_answers = iter(readies)

    def answer(answers: Iterator[Union[int, Exception]]) -> requests.Response:
        item = next(answers)
        if isinstance(item, Exception):
            raise item
        return _response(item)

    def ready(*args: object, **kwargs: object) -> requests.Response:
        response = answer(ready_answers)
        ready_statuses.append(response.status_code)
        return response

    _set_pro_api_environment(monkeypatch)
    monkeypatch.setattr(
        warm_start,
        "time",
        SimpleNamespace(monotonic=lambda: 0.0, sleep=sleeps.append),
    )
    monkeypatch.setattr(warm_start, "_is_serving", lambda port: True)
    api = warm_start._ProApi()
    api._session = SimpleNamespace(
        post=lambda *args, **kwargs: answer(login_answers), request=ready
    )

    warm_start._report_when_serving(port=1, api=api)

    assert (200 in ready_statuses) == reported
    assert sleeps == expected_sleeps
