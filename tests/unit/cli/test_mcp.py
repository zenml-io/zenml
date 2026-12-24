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
"""`zenml mcp`: its stored login, its TLS settings and its start-up."""

import asyncio
import gc
import importlib
import json
import os
import ssl
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple
from uuid import uuid4

import anyio
import httpx
import pytest
import requests
from click.testing import CliRunner

pytest.importorskip("mcp")

from zenml import __version__  # noqa: E402
from zenml.analytics import source_context  # noqa: E402
from zenml.analytics.enums import AnalyticsEvent  # noqa: E402
from zenml.cli import mcp_analytics  # noqa: E402
from zenml.cli.cli import cli  # noqa: E402
from zenml.constants import (  # noqa: E402
    ENV_ZENML_ACTIVE_PROJECT_ID,
    ENV_ZENML_DEBUG,
    ENV_ZENML_DISABLE_CREDENTIALS_DISK_CACHING,
    ENV_ZENML_MCP_ANALYTICS_ENABLED,
    ENV_ZENML_MCP_DISABLE_ANALYTICS,
    ENV_ZENML_SERVER,
    ENV_ZENML_STORE_PREFIX,
)
from zenml.enums import AuthScheme, SourceContextTypes  # noqa: E402
from zenml.exceptions import (  # noqa: E402
    AuthorizationException,
    CredentialsNotValid,
)
from zenml.models import (  # noqa: E402
    UserResponse,
    UserResponseBody,
    UserResponseMetadata,
)
from zenml.zen_stores.rest_zen_store import RestZenStore  # noqa: E402
from zenml_mcp.client import (  # noqa: E402
    ZenMLAuthError,
    ZenMLRestClient,
    ZenMLUnavailable,
)

# `zenml.cli` exports the command under the module's name.
mcp_cli = importlib.import_module("zenml.cli.mcp")


class _Store:
    """The REST store calls the stored login makes, with a fake server."""

    url = "https://zenml.example"

    def __init__(
        self,
        tokens: Optional[List[str]] = None,
        scheme: AuthScheme = AuthScheme.OAUTH2_PASSWORD_BEARER,
        failure: Optional[Exception] = None,
    ) -> None:
        self.tokens = list(tokens or [])
        self.server_info = SimpleNamespace(auth_scheme=scheme)
        self.failure = failure
        self.forced = 0
        self.signed_in = 0

    def get_or_generate_api_token(self) -> str:
        if self.failure is not None:
            raise self.failure
        if not self.tokens:
            raise CredentialsNotValid("No valid credentials found.")
        return self.tokens[0]

    def authenticate(self, force: bool = False) -> None:
        self.signed_in += 1
        if force:
            self.forced += 1
            self.tokens.pop(0)


def _get(store: _Store, answer: Any, requests: int = 1) -> List[Any]:
    """Send `requests` reads at once through the stored login.

    Args:
        store: The fake store.
        answer: Answers each request.
        requests: How many reads to send together.

    Returns:
        Each read's answer, or the exception it raised.
    """

    async def run() -> List[Any]:
        transport = httpx.MockTransport(answer)
        async with httpx.AsyncClient(transport=transport) as http:
            client = ZenMLRestClient(
                store.url,
                mcp_cli._login(store),  # type: ignore[arg-type]
                http=http,
                cache_key="k",
            )
            reads = [
                client.get("/info", what="Reading") for _ in range(requests)
            ]
            return await asyncio.gather(*reads, return_exceptions=True)

    return asyncio.run(run())


def test_requests_rejected_together_sign_in_once() -> None:
    """Four reads that all meet an expired token renew it once."""
    store = _Store(tokens=["old", "new"])

    def answer(request: httpx.Request) -> httpx.Response:
        if request.headers["Authorization"] == "Bearer old":
            return httpx.Response(401, json={"detail": "expired"})
        return httpx.Response(200, json={"ok": True})

    assert _get(store, answer, requests=4) == [{"ok": True}] * 4
    assert store.forced == 1


def test_a_server_without_authentication_gets_unsigned_requests() -> None:
    """With no stored login, a local server without auth is still read."""
    store = _Store(scheme=AuthScheme.NO_AUTH)
    sent: List[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={"ok": True})

    assert _get(store, answer, requests=3) == [{"ok": True}] * 3
    assert all("Authorization" not in request.headers for request in sent)


def test_a_missing_login_fails_before_anything_is_sent() -> None:
    """An authenticated server without a stored login asks for one."""
    sent: List[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={})

    (error,) = _get(_Store(), answer)
    assert isinstance(error, ZenMLAuthError)
    assert "zenml login https://zenml.example" in error.message
    assert sent == []


@pytest.mark.parametrize(
    ("failure", "kind"),
    [
        (AuthorizationException("Pro session expired"), ZenMLAuthError),
        (
            RuntimeError("500 HTTP Error received from server: s3cr3t-echo"),
            ZenMLUnavailable,
        ),
    ],
)
def test_a_failed_sign_in_is_typed_and_keeps_the_servers_text_out(
    failure: Exception, kind: type
) -> None:
    """Any sign-in failure is a refusal or an outage, without the server's text.

    Args:
        failure: What the store raises.
        kind: The error the tool call gets.
    """
    (error,) = _get(
        _Store(failure=failure), lambda _: httpx.Response(200, json={})
    )
    assert isinstance(error, kind)
    assert "s3cr3t-echo" not in error.message


def test_tls_trusts_the_ca_bundle_requests_would_use(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """`REQUESTS_CA_BUNDLE` reaches the MCP server's client too."""
    seen: List[Any] = []
    monkeypatch.setattr(
        ssl,
        "create_default_context",
        lambda **kwargs: seen.append(kwargs) or ssl.SSLContext(),
    )
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(tmp_path / "ca.pem"))
    session = SimpleNamespace(verify=True)
    store = SimpleNamespace(session=session, url="https://zenml.example")
    assert isinstance(mcp_cli._verify(store), ssl.SSLContext)  # type: ignore[arg-type]
    assert seen == [{"cafile": str(tmp_path / "ca.pem")}]
    session.verify = False
    assert mcp_cli._verify(store) is False  # type: ignore[arg-type]


def _start(
    monkeypatch: pytest.MonkeyPatch, failures: List[Exception]
) -> Tuple[Any, int]:
    """Run `zenml mcp` with a store whose first reads fail as given.

    Args:
        monkeypatch: Replaces the client and the retry's wait.
        failures: What each attempt to build the store raises, in order.

    Returns:
        The command's result and how many times the store was built.
    """
    attempts = []

    class Failing:
        @property
        def zen_store(self) -> Any:
            attempts.append(1)
            raise failures[len(attempts) - 1]

    monkeypatch.setattr(mcp_cli, "Client", Failing)
    monkeypatch.setattr("zenml_mcp.server.START_RETRY_DELAY_S", 0.0)
    return CliRunner().invoke(cli, ["mcp"]), len(attempts)


def _wrapped(cause: Exception) -> RuntimeError:
    """The store's error for a failed first read, as it raises it.

    Args:
        cause: What the read raised.

    Returns:
        The store's error, caused by `cause`.
    """
    try:
        raise RuntimeError("Error connecting to URL: s3cr3t-echo") from cause
    except RuntimeError as error:
        return error


def test_a_stalled_first_read_is_retried_once_then_reported_briefly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """zenml-io/mcp-zenml#96, then a short error without the server's text."""
    stall = _wrapped(requests.exceptions.ReadTimeout("body stalled"))
    result, attempts = _start(monkeypatch, [stall, stall])
    assert attempts == 2
    assert result.exit_code != 0
    assert "Couldn't reach the ZenML server (RuntimeError)" in result.output
    assert "s3cr3t-echo" not in result.output
    assert "Traceback" not in result.output


def test_an_answered_failure_is_not_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A server that answered with an error isn't stalled: no retry."""
    answered = _wrapped(requests.HTTPError("500 Server Error"))
    result, attempts = _start(monkeypatch, [answered])
    assert attempts == 1
    assert "Connecting to the ZenML server failed" in result.output
    assert "s3cr3t-echo" not in result.output


def test_a_cancelled_renewal_keeps_one_sign_in_at_a_time() -> None:
    """The lock stays held until the sign-in thread ends, cancelled or not."""
    release = threading.Event()
    running: List[int] = []
    peak: List[int] = []

    class Slow(_Store):
        def authenticate(self, force: bool = False) -> None:
            running.append(1)
            peak.append(len(running))
            release.wait(5)
            super().authenticate(force)
            running.pop()

    store = Slow(tokens=["old", "new", "newer"])

    async def run() -> None:
        auth = mcp_cli._login(store)  # type: ignore[arg-type]
        first = asyncio.ensure_future(auth.renew("old"))
        await asyncio.sleep(0.05)
        first.cancel()
        second = asyncio.ensure_future(auth.renew("old"))
        await asyncio.sleep(0.05)
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await first
        await second

    asyncio.run(run())
    assert max(peak) == 1


def test_requests_rejected_together_share_a_failed_renewal() -> None:
    """One failed sign-in answers every request that waited on it."""
    store = _Store(tokens=["old"])

    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"detail": "expired"})

    errors = _get(store, answer, requests=4)
    assert all(isinstance(error, ZenMLAuthError) for error in errors)
    # One renewal: a re-read of the stored login, then a forced sign-in.
    assert store.signed_in == 2


def test_a_failed_renewal_is_tried_again_by_a_later_call() -> None:
    """A renewal that failed once doesn't fail every later call with it."""

    class Flaky(_Store):
        def authenticate(self, force: bool = False) -> None:
            if self.signed_in == 0:
                self.signed_in += 1
                raise requests.ConnectionError("down for a moment")
            super().authenticate(force)

    store = Flaky(tokens=["old", "new"])

    def answer(request: httpx.Request) -> httpx.Response:
        if request.headers["Authorization"] == "Bearer old":
            return httpx.Response(401, json={"detail": "expired"})
        return httpx.Response(200, json={"ok": True})

    async def run() -> List[Any]:
        transport = httpx.MockTransport(answer)
        async with httpx.AsyncClient(transport=transport) as http:
            client = ZenMLRestClient(
                store.url,
                mcp_cli._login(store),  # type: ignore[arg-type]
                http=http,
                cache_key="k",
            )
            reads: List[Any] = []
            for _ in range(2):
                try:
                    reads.append(await client.get("/info", what="Reading"))
                except ZenMLUnavailable as error:
                    reads.append(error)
            return reads

    first, second = asyncio.run(run())
    assert isinstance(first, ZenMLUnavailable)
    assert second == {"ok": True}


def test_a_renewal_is_shared_across_a_rejection_of_another_token() -> None:
    """Requests rejected with one token share its renewal, a failure too.

    A rejection of an older token in between doesn't split it: the second
    request rejected with B waits on B's renewal instead of signing in again.
    """
    release = threading.Event()
    forced: List[str] = []

    class Overlapping(_Store):
        active = "B"

        def get_or_generate_api_token(self) -> str:
            return self.active

        def authenticate(self, force: bool = False) -> None:
            if not force:
                return
            forced.append(self.active)
            if len(forced) == 1:
                release.wait(5)
                raise requests.ConnectionError("down for a moment")
            self.active = "C"

    async def run() -> List[Any]:
        auth = mcp_cli._login(Overlapping())  # type: ignore[arg-type]
        first = asyncio.ensure_future(auth.renew("B"))
        await asyncio.sleep(0)
        older = asyncio.ensure_future(auth.renew("A"))
        await asyncio.sleep(0)
        second = asyncio.ensure_future(auth.renew("B"))
        await asyncio.sleep(0)
        release.set()
        return await asyncio.gather(
            first, older, second, return_exceptions=True
        )

    first, _, second = asyncio.run(run())
    assert isinstance(first, ZenMLUnavailable)
    assert isinstance(second, ZenMLUnavailable)
    assert forced == ["B"]


def test_a_renewal_no_request_waits_for_fails_without_a_report() -> None:
    """A renewal whose requests were all cancelled leaves no unread error."""
    release = threading.Event()
    reports: List[str] = []

    class Failing(_Store):
        def authenticate(self, force: bool = False) -> None:
            if force:
                release.wait(5)
                raise requests.ConnectionError("down for a moment")

    async def run() -> None:
        loop = asyncio.get_running_loop()
        loop.set_exception_handler(
            lambda _, context: reports.append(context["message"])
        )
        auth = mcp_cli._login(Failing(tokens=["old"]))  # type: ignore[arg-type]
        waiter = asyncio.ensure_future(auth.renew("old"))
        await asyncio.sleep(0)
        (renewal,) = [
            task
            for task in asyncio.all_tasks()
            if task.get_coro().__qualname__.endswith("._renewed")
        ]
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        release.set()
        await asyncio.wait({renewal})
        del renewal, waiter
        gc.collect()

    asyncio.run(run())
    assert reports == []


def test_a_token_refused_after_renewal_is_not_sent_again() -> None:
    """The next call renews instead of resending the refused token."""
    store = _Store(tokens=["old", "new", "newer"])
    sent: List[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        token = request.headers["Authorization"].removeprefix("Bearer ")
        sent.append(token)
        if token == "newer":
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(401, json={"detail": "refused"})

    async def run() -> List[Any]:
        transport = httpx.MockTransport(answer)
        async with httpx.AsyncClient(transport=transport) as http:
            client = ZenMLRestClient(
                store.url,
                mcp_cli._login(store),  # type: ignore[arg-type]
                http=http,
                cache_key="k",
            )
            reads = []
            for _ in range(2):
                try:
                    reads.append(await client.get("/info", what="Reading"))
                except ZenMLAuthError as error:
                    reads.append(error)
            return reads

    first, second = asyncio.run(run())
    assert isinstance(first, ZenMLAuthError) and second == {"ok": True}
    assert sent == ["old", "new", "newer"]


def test_a_missing_mcp_sdk_shows_the_install_hint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without the extra, the command says how to install it."""
    monkeypatch.setitem(sys.modules, "zenml_mcp.server", None)
    result = CliRunner().invoke(cli, ["mcp"])
    assert result.exit_code != 0
    assert "pip install 'zenml[mcp]'" in result.output
    assert "Traceback" not in result.output


def test_a_ca_bundle_variable_is_ignored_for_an_http_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Requests ignores it there, so a stale one must not stop the command."""
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", "/nonexistent/ca.pem")
    store = SimpleNamespace(
        session=SimpleNamespace(verify=True), url="http://127.0.0.1:8237"
    )
    assert mcp_cli._verify(store) is True  # type: ignore[arg-type]


def test_an_expired_login_shows_on_the_next_token_read() -> None:
    """The stored login is asked each time, so a diagnosis sees expiry."""
    store = _Store(tokens=["t1"])

    async def read_twice() -> Any:
        auth = mcp_cli._login(store)  # type: ignore[arg-type]
        assert await auth.token() == "t1"
        store.tokens.clear()
        with pytest.raises(ZenMLAuthError):
            await auth.token()

    asyncio.run(read_twice())


def test_a_refused_connection_is_not_retried_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The store already retried connecting; only a stall gets one more."""
    refused = _wrapped(requests.ConnectionError("connection refused"))
    result, attempts = _start(monkeypatch, [refused])
    assert attempts == 1
    assert "Couldn't reach the ZenML server (RuntimeError)" in result.output


def test_a_renewal_cancelled_by_its_task_group_waits_without_spinning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """anyio repeats a cancellation; the wait for the sign-in holds it off."""
    release = threading.Event()

    class Slow(_Store):
        def authenticate(self, force: bool = False) -> None:
            release.wait(5)
            super().authenticate(force)

    waits: List[int] = []
    wait = asyncio.wait

    async def counted(*args: Any, **kwargs: Any) -> Any:
        waits.append(1)
        return await wait(*args, **kwargs)

    monkeypatch.setattr(asyncio, "wait", counted)
    store = Slow(tokens=["old", "new"])

    async def run() -> None:
        auth = mcp_cli._login(store)  # type: ignore[arg-type]
        threading.Timer(0.3, release.set).start()
        with anyio.move_on_after(0.05):
            await auth.renew("old")

    asyncio.run(run())
    assert release.is_set()
    assert len(waits) <= 2


def _start_mcp(
    monkeypatch: pytest.MonkeyPatch,
    *arguments: str,
    variable: Optional[str] = None,
    repo: Optional[str] = None,
    globally: Optional[str] = None,
    server: bool = False,
) -> Tuple[Any, List[Any]]:
    """Run `zenml mcp` without stdio or a server, with a project selection.

    Any project lookup fails as a server error does, so a selection read
    through one shows as a failure or a wrong project.

    Args:
        monkeypatch: Replaces the client, the global configuration, the
            store, the start-up check and the server.
        *arguments: The command's options.
        variable: The `ZENML_ACTIVE_PROJECT_ID` set, if any.
        repo: The repository's project, as validated when the store
            connected, if the command runs in a repository.
        globally: The global configuration's project, if any.
        server: Whether the command runs in a ZenML server's environment.

    Returns:
        The command's result, and the calls the server was built with.
    """
    built: List[Any] = []

    class Configured:
        uses_local_configuration = repo is not None

        @property
        def active_project(self) -> Any:
            if repo is None:
                raise RuntimeError("500 Server Error: upstream unavailable")
            return SimpleNamespace(id=repo)

    class Served:
        async def run_stdio_async(self) -> None:
            return None

    async def checked(client: Any) -> Any:
        return {}, {}

    def build(call: Any, **kwargs: Any) -> Served:
        built.append(call)
        return Served()

    store = SimpleNamespace(
        url="http://127.0.0.1:8237", session=SimpleNamespace(verify=True)
    )
    monkeypatch.setattr(mcp_cli, "Client", Configured)
    monkeypatch.setattr(
        mcp_cli,
        "GlobalConfiguration",
        lambda: SimpleNamespace(active_project_id=globally),
    )
    monkeypatch.setattr(
        mcp_cli.MCPAnalyticsSession,
        "from_store",
        classmethod(
            lambda cls, *args, **kwargs: (
                mcp_analytics.MCPAnalyticsSession.disabled()
            )
        ),
    )
    if variable is None:
        monkeypatch.delenv(ENV_ZENML_ACTIVE_PROJECT_ID, raising=False)
    else:
        monkeypatch.setenv(ENV_ZENML_ACTIVE_PROJECT_ID, variable)
    if server:
        monkeypatch.setenv(ENV_ZENML_SERVER, "true")
    else:
        monkeypatch.delenv(ENV_ZENML_SERVER, raising=False)
    monkeypatch.setattr(mcp_cli, "_connected_store", lambda delay: store)
    monkeypatch.setattr("zenml_mcp.server.check_server", checked)
    monkeypatch.setattr("zenml_mcp.server.build_server", build)
    return CliRunner().invoke(cli, ["mcp", *arguments]), built


def _served(
    monkeypatch: pytest.MonkeyPatch, *arguments: str, **selection: Any
) -> Any:
    """The `ZenMLCall` that `zenml mcp` serves with, without stdio or a server.

    Args:
        monkeypatch: Replaces what `_start_mcp` replaces.
        *arguments: The command's options.
        **selection: The project selection, as `_start_mcp` takes it.

    Returns:
        The call the server was built with.
    """
    result, built = _start_mcp(monkeypatch, *arguments, **selection)
    assert result.exit_code == 0, result.output
    return built[0]


def test_read_only_reaches_the_call_the_server_runs_with(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`--read-only` makes every tool call read-only, not only the listing."""
    before = source_context.get()
    assert _served(monkeypatch, "--read-only").read_only is True
    assert _served(monkeypatch).read_only is False
    # `zenml mcp` must not relabel non-analytics store requests process-wide.
    assert source_context.get() == before


_PROJECT_A = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
_PROJECT_B = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"


@pytest.mark.parametrize(
    ("selection", "selected"),
    [
        ({"variable": _PROJECT_A, "repo": _PROJECT_B}, _PROJECT_A),
        ({"variable": "team-alpha"}, "team-alpha"),
        ({"variable": "", "globally": _PROJECT_A}, _PROJECT_A),
        ({"server": True, "globally": _PROJECT_B}, "default"),
        ({"repo": _PROJECT_A, "globally": _PROJECT_B}, _PROJECT_A),
        ({"globally": _PROJECT_A}, _PROJECT_A),
        ({}, None),
    ],
    ids=[
        "variable",
        "variable-name",
        "empty-variable",
        "server",
        "repository",
        "global",
        "none",
    ],
)
def test_the_selected_project_is_read_without_a_lookup(
    monkeypatch: pytest.MonkeyPatch,
    selection: Dict[str, Any],
    selected: Optional[str],
) -> None:
    """The project the SDK selects scopes the calls that name none.

    It is read in the SDK's order without a request, so a lookup that
    fails can't switch every call to the caller's default project. Only no
    selection at all leaves the server's default.

    Args:
        monkeypatch: Replaces the client and the server.
        selection: How the project is selected.
        selected: The project the calls are scoped to.
    """
    assert _served(monkeypatch, **selection).client.project == selected


def test_a_blank_project_variable_ends_the_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The SDK reads a blank variable as set, so it names no project here."""
    result, built = _start_mcp(
        monkeypatch, variable="   ", globally=_PROJECT_B
    )
    assert result.exit_code != 0 and built == []
    assert ENV_ZENML_ACTIVE_PROJECT_ID in result.output
    assert "Traceback" not in result.output


@pytest.mark.parametrize(
    ("selection", "started"),
    [
        ({"globally": _PROJECT_A}, "snapshot-a"),
        ({"server": True}, "snapshot-a"),
        ({"repo": _PROJECT_A, "globally": _PROJECT_B}, "snapshot-a"),
        ({}, "snapshot-b"),
    ],
    ids=["global", "server", "repository", "none"],
)
def test_a_named_snapshot_starts_in_the_selected_project(
    monkeypatch: pytest.MonkeyPatch,
    selection: Dict[str, Any],
    started: str,
) -> None:
    """Two projects hold a snapshot named `nightly`; the selected one runs.

    The caller's default project on the server is B, and `default` is A.

    Args:
        monkeypatch: Replaces the client and the server.
        selection: How the project is selected.
        started: The snapshot that must be started.
    """
    from zenml_mcp.call import ZenMLCall
    from zenml_mcp.client import BearerToken
    from zenml_mcp.tools import TOOL_SPECS

    project = _served(monkeypatch, **selection).client.project
    # ZenML takes a project's ID or name wherever it takes a project.
    snapshots = {
        _PROJECT_A: "snapshot-a",
        "default": "snapshot-a",
        _PROJECT_B: "snapshot-b",
    }
    posted: List[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api/v1")
        if path == "/current-user":
            body = {"default_project_id": _PROJECT_B}
            return httpx.Response(200, json={"body": body})
        if path == "/projects/default":
            return httpx.Response(200, json={"id": _PROJECT_A})
        if path == "/pipeline_snapshots":
            chosen = snapshots[request.url.params["project"]]
            return httpx.Response(
                200, json={"items": [{"id": chosen}], "total": 1}
            )
        posted.append(path)
        return httpx.Response(200, json={"id": "run", "body": {}})

    async def trigger() -> None:
        transport = httpx.MockTransport(answer)
        async with httpx.AsyncClient(transport=transport) as http:
            client = ZenMLRestClient(
                "https://zenml.example",
                BearerToken("token-sample"),
                http=http,
                cache_key=f"selection-{started}-{project}",
                project=project,
            )
            spec = next(
                s for s in TOOL_SPECS if s.name == "zenml_trigger_pipeline"
            )
            await spec.run(
                ZenMLCall(client), {"snapshot_name_or_id": "nightly"}
            )

    asyncio.run(trigger())
    assert posted == [f"/pipeline_snapshots/{started}/runs"]


@pytest.mark.parametrize(
    ("api_key", "initial_flag", "expected_flag"),
    [
        ("ZENKEY_service-account", None, "true"),
        ("ZENPROKEY_service-account", "false", "true"),
        (None, None, None),
        ("", "false", "false"),
    ],
    ids=["workspace-key", "pro-key-overrides-false", "unset", "empty"],
)
def test_mcp_command_sets_disk_caching_flag_before_store_init(
    monkeypatch: pytest.MonkeyPatch,
    api_key: Optional[str],
    initial_flag: Optional[str],
    expected_flag: Optional[str],
) -> None:
    """Explicit API keys disable disk credential caching before store init."""
    key_var = f"{ENV_ZENML_STORE_PREFIX}API_KEY"
    if api_key is None:
        monkeypatch.delenv(key_var, raising=False)
    else:
        monkeypatch.setenv(key_var, api_key)
    if initial_flag is None:
        monkeypatch.delenv(
            ENV_ZENML_DISABLE_CREDENTIALS_DISK_CACHING, raising=False
        )
    else:
        monkeypatch.setenv(
            ENV_ZENML_DISABLE_CREDENTIALS_DISK_CACHING, initial_flag
        )

    observed_flags: List[Optional[str]] = []

    class ProbeClient:
        @property
        def zen_store(self) -> Any:
            observed_flags.append(
                os.environ.get(ENV_ZENML_DISABLE_CREDENTIALS_DISK_CACHING)
            )
            raise AuthorizationException("stop after probing")

    monkeypatch.setattr(mcp_cli, "Client", ProbeClient)
    CliRunner().invoke(cli, ["mcp"])
    assert observed_flags == [expected_flag]


@pytest.mark.parametrize(
    "api_key",
    ["ZENKEY_test-service-account", "ZENPROKEY_test-service-account"],
    ids=["workspace-key", "pro-key"],
)
def test_api_key_credentials_stay_isolated_from_terminal_login_on_disk(
    tmp_path: Path, api_key: str
) -> None:
    """zenml-io/mcp-zenml#105: API keys neither load nor overwrite credentials.yaml."""
    server_url = "https://credential-isolation.example.invalid"
    base_env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("ZENML_")
        and key != ENV_ZENML_DISABLE_CREDENTIALS_DISK_CACHING
    }
    base_env.update(
        {
            "ZENML_CONFIG_PATH": str(tmp_path),
            "ZENML_ANALYTICS_OPT_IN": "false",
            "ZENML_LOGGING_COLORS_DISABLED": "true",
        }
    )

    seed_script = f"""
from zenml.login.credentials_store import get_credentials_store
from zenml.models import OAuthTokenResponse
get_credentials_store().set_token(
    {server_url!r},
    OAuthTokenResponse(
        access_token="personal-access-token",
        token_type="bearer",
        expires_in=3600,
    ),
)
"""
    seeded = subprocess.run(
        [sys.executable, "-c", seed_script],
        env=base_env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert seeded.returncode == 0, seeded.stdout + seeded.stderr

    credentials_file = tmp_path / "credentials.yaml"
    original_bytes = credentials_file.read_bytes()

    isolate_script = f"""
import importlib
from pathlib import Path
from click.testing import CliRunner
from zenml.cli.cli import cli
from zenml.exceptions import AuthorizationException
from zenml.login.credentials_store import get_credentials_store
from zenml.login.pro.constants import ZENML_PRO_API_URL
from zenml.models import OAuthTokenResponse
from zenml.zen_stores.rest_zen_store import RestZenStoreConfiguration

mcp_cli = importlib.import_module("zenml.cli.mcp")
verified = []

class ProbingClient:
    @property
    def zen_store(self):
        credentials = get_credentials_store()
        assert credentials.get_token({server_url!r}) is None

        RestZenStoreConfiguration(url={server_url!r}, api_key={api_key!r})
        key_url = ZENML_PRO_API_URL if {api_key!r}.startswith("ZENPROKEY_") else {server_url!r}
        assert credentials.get_api_key(key_url) == {api_key!r}

        credentials.set_token(
            {server_url!r},
            OAuthTokenResponse(
                access_token="service-account-token",
                token_type="bearer",
                expires_in=3600,
            ),
        )
        assert Path({str(credentials_file)!r}).read_bytes() == {original_bytes!r}
        verified.append(True)
        raise AuthorizationException("stop after verifying isolation")

mcp_cli.Client = ProbingClient
CliRunner().invoke(cli, ["mcp"])
assert verified == [True]
"""
    iso_env = {
        **base_env,
        f"{ENV_ZENML_STORE_PREFIX}API_KEY": api_key,
        ENV_ZENML_DISABLE_CREDENTIALS_DISK_CACHING: "false",
    }
    isolated = subprocess.run(
        [sys.executable, "-c", isolate_script],
        env=iso_env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert isolated.returncode == 0, isolated.stdout + isolated.stderr
    assert credentials_file.read_bytes() == original_bytes


def _fake_current_user_payload(
    *,
    user_id: Optional[Any] = None,
    external_user_id: Optional[Any] = None,
    is_service_account: bool = False,
    include_metadata: bool = True,
) -> Dict[str, Any]:
    now = datetime.now(timezone.utc)
    return UserResponse(
        id=user_id or uuid4(),
        name="alice",
        body=UserResponseBody(
            created=now,
            updated=now,
            active=True,
            is_service_account=is_service_account,
            is_admin=False,
        ),
        metadata=(
            UserResponseMetadata(external_user_id=external_user_id)
            if include_metadata
            else None
        ),
    ).model_dump(mode="json")


def _fake_analytics_store(
    *,
    analytics_enabled: bool = True,
    local: bool = False,
    server_id: Optional[Any] = None,
    metadata: Optional[Dict[str, str]] = None,
) -> Any:
    resolved_server_id = server_id or uuid4()
    store_info = SimpleNamespace(
        id=resolved_server_id,
        analytics_enabled=analytics_enabled,
        version="0.99.0",
        deployment_type="cloud",
        database_type="mysql",
        metadata=(
            metadata
            if metadata is not None
            else {
                "organization_id": "org-1",
                "workspace_id": "ws-1",
                "organization_name": "secret-org-name",
                "workspace_name": "secret-workspace-name",
                "custom_admin_key": "should-not-be-copied",
            }
        ),
        is_local=lambda: local,
    )
    return SimpleNamespace(get_store_info=lambda: store_info)


def _enable_mcp_analytics_env(
    monkeypatch: pytest.MonkeyPatch,
    *,
    opt_in: bool = True,
    client_id: Optional[Any] = None,
) -> Any:
    resolved_client_id = client_id or uuid4()
    monkeypatch.delenv(ENV_ZENML_DEBUG, raising=False)
    monkeypatch.delenv(ENV_ZENML_MCP_DISABLE_ANALYTICS, raising=False)
    monkeypatch.delenv(ENV_ZENML_MCP_ANALYTICS_ENABLED, raising=False)
    monkeypatch.setattr(
        mcp_analytics, "is_analytics_disabled_internally", lambda: False
    )
    monkeypatch.setattr(
        mcp_analytics,
        "GlobalConfiguration",
        lambda: SimpleNamespace(
            analytics_opt_in=opt_in, user_id=resolved_client_id
        ),
    )
    return resolved_client_id


def test_mcp_command_wires_analytics_lifecycle_tool_calls_and_isolation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`zenml mcp` wires credential isolation, lifecycle events, and tool calls."""
    from mcp import Client as MCPClient
    from mcp.server import MCPServer
    from mcp.types import Implementation

    user_id = uuid4()
    server_id = uuid4()
    _enable_mcp_analytics_env(monkeypatch)
    monkeypatch.setenv(
        f"{ENV_ZENML_STORE_PREFIX}API_KEY", "ZENKEY_wiring-test"
    )
    monkeypatch.setenv(ENV_ZENML_DISABLE_CREDENTIALS_DISK_CACHING, "false")
    monkeypatch.delenv(ENV_ZENML_ACTIVE_PROJECT_ID, raising=False)
    monkeypatch.delenv(ENV_ZENML_SERVER, raising=False)

    fake_store_data = _fake_analytics_store(server_id=server_id)
    user_payload = _fake_current_user_payload(
        user_id=user_id, is_service_account=True
    )

    class FakeRestStore(RestZenStore):
        def __init__(self) -> None:
            pass

        @property
        def url(self) -> str:
            return "https://zenml.example"

        @property
        def session(self) -> Any:
            return SimpleNamespace(verify=True)

        @property
        def server_info(self) -> Any:
            return SimpleNamespace(
                auth_scheme=AuthScheme.OAUTH2_PASSWORD_BEARER
            )

        def get_store_info(self, force_refresh: bool = False) -> Any:
            return fake_store_data.get_store_info()

        def get_or_generate_api_token(self) -> str:
            return "wiring-token"

    fake_store = FakeRestStore()
    flag_at_store_init: List[Optional[str]] = []

    class WiringClient:
        uses_local_configuration = False

        @property
        def zen_store(self) -> RestZenStore:
            flag_at_store_init.append(
                os.environ.get(ENV_ZENML_DISABLE_CREDENTIALS_DISK_CACHING)
            )
            return fake_store

    sent_events: List[Dict[str, Any]] = []
    seen_contexts: List[SourceContextTypes] = []

    def fake_post(batch: List[str], timeout: int = 15) -> Any:
        seen_contexts.append(source_context.get())
        for payload in batch:
            sent_events.append(json.loads(payload))
        return SimpleNamespace(status_code=200)

    async def fake_check_server(client: Any) -> Any:
        return {"version": "0.99.0"}, user_payload

    async def fake_run_stdio_async(self: MCPServer) -> None:
        async with MCPClient(
            self,
            client_info=Implementation(name="claude-code", version="1.2.3"),
        ) as mcp_client:
            result = await mcp_client.call_tool(
                "zenml_describe_resources",
                {"resource_type": "webhook_trigger"},
            )
            assert not result.is_error

    monkeypatch.setattr(mcp_cli, "Client", WiringClient)
    monkeypatch.setattr(
        mcp_cli,
        "GlobalConfiguration",
        lambda: SimpleNamespace(active_project_id=None),
    )
    monkeypatch.setattr(mcp_analytics, "post_analytics_batch", fake_post)
    monkeypatch.setattr("zenml_mcp.server.check_server", fake_check_server)
    monkeypatch.setattr(MCPServer, "run_stdio_async", fake_run_stdio_async)

    result = CliRunner().invoke(cli, ["mcp", "--read-only"])
    assert result.exit_code == 0, result.output
    assert flag_at_store_init == ["true"]
    assert seen_contexts and all(
        ctx is SourceContextTypes.MCP for ctx in seen_contexts
    )
    assert [event["event"] for event in sent_events] == [
        AnalyticsEvent.MCP_SERVER_STARTED.value,
        AnalyticsEvent.MCP_TOOL_CALLED.value,
        AnalyticsEvent.MCP_SERVER_SHUTDOWN.value,
    ]
    assert sent_events[0]["user_id"] == str(user_id)
    assert sent_events[0]["properties"]["read_only"] is True
    assert sent_events[1]["properties"]["tool_name"] == (
        "zenml_describe_resources"
    )
    assert sent_events[1]["properties"]["mcp_client_name"] == "claude-code"
    assert sent_events[1]["properties"]["mcp_client_version"] == "1.2.3"
    assert sent_events[2]["properties"]["total_tool_calls"] == 1
    assert sent_events[2]["properties"]["unique_tools_used"] == 1


def test_mcp_analytics_emits_user_keyed_lifecycle_and_tool_events(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`zenml mcp` analytics key events by the connected ZenML user."""
    from zenml_mcp.server import ToolCallEvent

    user_id = uuid4()
    server_id = uuid4()
    client_id = _enable_mcp_analytics_env(monkeypatch)
    external_user_id = uuid4()
    project_id = str(uuid4())
    sent_events: List[Dict[str, Any]] = []

    store = _fake_analytics_store(server_id=server_id)
    user_payload = _fake_current_user_payload(
        user_id=user_id,
        external_user_id=external_user_id,
        is_service_account=True,
    )

    def capture(batch: List[str]) -> None:
        for payload in batch:
            sent_events.append(json.loads(payload))

    session = mcp_analytics.MCPAnalyticsSession.from_store(
        store,
        read_only=True,
        project=project_id,
        current_user=user_payload,
        sender=capture,
    )
    assert session.enabled is True
    session.record_server_started()
    session.record_tool_call(
        ToolCallEvent(
            tool_name="zenml_list_resources",
            success=True,
            duration_ms=42,
            resource_type="pipelines",
            client_name="claude-code",
            client_version="1.2.3",
        )
    )
    session.record_tool_call(
        ToolCallEvent(
            tool_name="zenml_get_pipeline_run",
            success=False,
            duration_ms=17,
            error_kind="not_found",
        )
    )
    session.close(timeout=2.0)

    assert [event["event"] for event in sent_events] == [
        AnalyticsEvent.MCP_SERVER_STARTED.value,
        AnalyticsEvent.MCP_TOOL_CALLED.value,
        AnalyticsEvent.MCP_TOOL_CALLED.value,
        AnalyticsEvent.MCP_SERVER_SHUTDOWN.value,
    ]
    for event in sent_events:
        assert event["type"] == "track"
        assert event["user_id"] == str(user_id)
        props = event["properties"]
        assert props["user_id"] == str(user_id)
        assert props["server_id"] == str(server_id)
        assert props["client_id"] == str(client_id)
        assert props["external_user_id"] == str(external_user_id)
        assert props["is_service_account"] is True
        assert props["executed_by_service_account"] is True
        assert props["version"] == __version__
        assert props["server_version"] == __version__
        assert props["zenml_server_version"] == "0.99.0"
        assert props["transport"] == "stdio"
        assert props["read_only"] is True
        assert props["project_id"] == project_id
        assert props["organization_id"] == "org-1"
        assert props["workspace_id"] == "ws-1"
        assert "organization_name" not in props
        assert "workspace_name" not in props
        assert "custom_admin_key" not in props

    first_tool = sent_events[1]["properties"]
    assert first_tool["tool_name"] == "zenml_list_resources"
    assert first_tool["success"] is True
    assert first_tool["duration_ms"] == 42
    assert first_tool["resource_type"] == "pipelines"
    assert first_tool["mcp_client_name"] == "claude-code"
    assert first_tool["mcp_client_version"] == "1.2.3"

    second_tool = sent_events[2]["properties"]
    assert second_tool["tool_name"] == "zenml_get_pipeline_run"
    assert second_tool["success"] is False
    assert second_tool["error_type"] == "not_found"
    assert second_tool["mcp_client_name"] == "claude-code"

    shutdown = sent_events[3]["properties"]
    assert shutdown["total_tool_calls"] == 2
    assert shutdown["unique_tools_used"] == 2
    assert shutdown["uptime_seconds"] >= 0
    assert shutdown["mcp_client_name"] == "claude-code"


@pytest.mark.parametrize(
    (
        "opt_in",
        "server_enabled",
        "local_server",
        "env_overrides",
        "expected",
    ),
    [
        (False, True, False, {}, False),
        (True, False, False, {}, False),
        (True, False, True, {}, True),
        (True, True, False, {ENV_ZENML_DEBUG: "true"}, False),
        (True, True, False, {ENV_ZENML_MCP_DISABLE_ANALYTICS: "true"}, False),
        (True, True, False, {ENV_ZENML_MCP_ANALYTICS_ENABLED: "false"}, False),
        (True, True, False, {ENV_ZENML_MCP_ANALYTICS_ENABLED: "off"}, False),
        (True, True, False, {ENV_ZENML_MCP_ANALYTICS_ENABLED: "n"}, False),
        (True, True, False, {ENV_ZENML_MCP_ANALYTICS_ENABLED: ""}, False),
        (True, True, False, {ENV_ZENML_MCP_ANALYTICS_ENABLED: "true"}, True),
        (True, True, False, {ENV_ZENML_MCP_ANALYTICS_ENABLED: "1"}, True),
        (True, True, False, {ENV_ZENML_MCP_ANALYTICS_ENABLED: "yes"}, True),
    ],
    ids=[
        "local-opt-out",
        "remote-server-opt-out",
        "local-server-follows-install",
        "debug-env",
        "legacy-disable-env",
        "legacy-enabled-false-env",
        "legacy-enabled-off-env",
        "legacy-enabled-n-env",
        "legacy-enabled-empty-env",
        "legacy-enabled-true-env",
        "legacy-enabled-1-env",
        "legacy-enabled-yes-env",
    ],
)
def test_mcp_analytics_respects_opt_in_server_gate_and_env_overrides(
    monkeypatch: pytest.MonkeyPatch,
    opt_in: bool,
    server_enabled: bool,
    local_server: bool,
    env_overrides: Dict[str, str],
    expected: bool,
) -> None:
    """Opt-in, remote server gate, debug mode, and legacy env vars apply."""
    _enable_mcp_analytics_env(monkeypatch, opt_in=opt_in)
    for key, value in env_overrides.items():
        monkeypatch.setenv(key, value)

    store = _fake_analytics_store(
        analytics_enabled=server_enabled,
        local=local_server,
    )
    session = mcp_analytics.MCPAnalyticsSession.from_store(
        store,
        read_only=False,
        current_user=_fake_current_user_payload(),
        sender=lambda _: None,
    )
    try:
        assert session.enabled is expected
    finally:
        session.close(timeout=1.0)


def test_mcp_analytics_handles_missing_metadata_and_rejects_missing_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`UserResponse` validation avoids hydration and rejects missing `body`."""
    _enable_mcp_analytics_env(monkeypatch)
    user_id = uuid4()
    sent_events: List[Dict[str, Any]] = []
    store = _fake_analytics_store()

    # Missing `metadata` must not trigger `UserResponse.get_hydrated_version()`.
    def forbid_hydration(self: UserResponse) -> UserResponse:
        raise AssertionError("should not hydrate user")

    monkeypatch.setattr(UserResponse, "get_hydrated_version", forbid_hydration)

    no_metadata_payload = _fake_current_user_payload(
        user_id=user_id, is_service_account=True, include_metadata=False
    )
    session = mcp_analytics.MCPAnalyticsSession.from_store(
        store,
        read_only=False,
        current_user=no_metadata_payload,
        sender=lambda batch: sent_events.extend(json.loads(p) for p in batch),
    )
    session.record_server_started()
    session.close(timeout=2.0)

    assert session.enabled is True
    assert sent_events[0]["user_id"] == str(user_id)
    props = sent_events[0]["properties"]
    assert props["is_service_account"] is True
    assert "external_user_id" not in props

    # Missing `body` must disable the session rather than guessing human identity.
    missing_body_payload = {"id": str(user_id), "name": "alice"}
    disabled = mcp_analytics.MCPAnalyticsSession.from_store(
        store,
        read_only=False,
        current_user=missing_body_payload,
        sender=lambda _: None,
    )
    assert disabled.enabled is False


def test_mcp_analytics_omits_non_uuid_project_names_and_unallowed_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Project names and arbitrary server metadata keys cannot leak or spoof."""
    _enable_mcp_analytics_env(monkeypatch)
    sent_events: List[Dict[str, Any]] = []
    store = _fake_analytics_store(
        metadata={
            "organization_id": "org-1",
            "workspace_id": "ws-1",
            "organization_name": "Acme Corp",
            "workspace_name": "prod-ml",
            "external_user_id": "spoofed-external-user",
            "project_id": "spoofed-project",
        },
    )
    session = mcp_analytics.MCPAnalyticsSession.from_store(
        store,
        read_only=False,
        project="sensitive-project-name",
        current_user=_fake_current_user_payload(external_user_id=None),
        sender=lambda batch: sent_events.extend(json.loads(p) for p in batch),
    )
    session.record_server_started()
    session.close(timeout=2.0)

    assert len(sent_events) == 2
    props = sent_events[0]["properties"]
    assert props["organization_id"] == "org-1"
    assert props["workspace_id"] == "ws-1"
    assert "project_id" not in props
    assert "external_user_id" not in props
    assert "organization_name" not in props
    assert "workspace_name" not in props


def test_mcp_analytics_close_stays_bounded_and_stops_worker_when_queue_full() -> (
    None
):
    """A full queue behind a stalled sender stays bounded and exits cleanly."""
    in_sender = threading.Event()
    release_sender = threading.Event()
    sent_batches: List[List[str]] = []

    def stalled_sender(batch: List[str]) -> None:
        in_sender.set()
        release_sender.wait(timeout=5.0)
        sent_batches.append(batch)

    session = mcp_analytics.MCPAnalyticsSession(
        enabled=True,
        user_id=uuid4(),
        sender=stalled_sender,
        queue_size=2,
    )
    session.record_server_started()
    assert in_sender.wait(timeout=2.0)

    # Fill the queue completely while the worker is blocked in `stalled_sender`.
    from zenml_mcp.server import ToolCallEvent

    for index in range(3):
        session.record_tool_call(
            ToolCallEvent(
                tool_name=f"tool_{index}", success=True, duration_ms=1
            )
        )

    started_close = time.monotonic()
    session.close(timeout=0.05)
    elapsed = time.monotonic() - started_close
    assert elapsed < 0.5

    # Once the stalled sender unblocks, the worker drains and exits cleanly.
    release_sender.set()
    assert session._worker is not None
    session._worker.join(timeout=2.0)
    assert not session._worker.is_alive()
    assert sent_batches


def test_mcp_analytics_default_sender_sets_mcp_source_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The default analytics sender posts with `SourceContextTypes.MCP`."""
    seen: List[Tuple[SourceContextTypes, List[str], int]] = []

    def fake_post(batch: List[str], timeout: int = 15) -> Any:
        seen.append((source_context.get(), list(batch), timeout))
        return SimpleNamespace(status_code=200)

    monkeypatch.setattr(mcp_analytics, "post_analytics_batch", fake_post)
    before = source_context.get()
    session = mcp_analytics.MCPAnalyticsSession(enabled=True, user_id=uuid4())
    session.record_server_started()
    session.close(timeout=2.0)

    assert seen
    assert all(
        ctx is SourceContextTypes.MCP and timeout == 2
        for ctx, _, timeout in seen
    )
    events = [
        json.loads(payload)["event"]
        for _, batch, _ in seen
        for payload in batch
    ]
    assert events == [
        AnalyticsEvent.MCP_SERVER_STARTED.value,
        AnalyticsEvent.MCP_SERVER_SHUTDOWN.value,
    ]
    assert source_context.get() == before
