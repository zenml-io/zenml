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
"""Run the ZenML MCP server for the ZenML server you're logged in to."""

import asyncio
import logging
import os
import ssl
import sys
import time
from typing import TYPE_CHECKING, Dict, List, Optional, Union

import click
import requests
import urllib3

from zenml.analytics import source_context
from zenml.cli import utils as cli_utils
from zenml.cli.cli import cli
from zenml.cli.mcp_analytics import MCPAnalyticsSession
from zenml.client import Client
from zenml.config.global_config import GlobalConfiguration
from zenml.constants import (
    DEFAULT_PROJECT_NAME,
    ENV_ZENML_ACTIVE_PROJECT_ID,
    ENV_ZENML_DISABLE_CREDENTIALS_DISK_CACHING,
    ENV_ZENML_SERVER,
    ENV_ZENML_STORE_PREFIX,
)
from zenml.enums import AuthScheme, SourceContextTypes
from zenml.exceptions import AuthorizationException, CredentialsNotValid
from zenml.logger import ZenMLConsoleHandler
from zenml.zen_stores.rest_zen_store import RestZenStore

if TYPE_CHECKING:
    from zenml_mcp.client import ZenMLAuth

logger = logging.getLogger(__name__)


def _isolate_api_key_credentials() -> None:
    """Keep explicit MCP API keys in memory, separate from terminal logins.

    zenml-io/mcp-zenml#105: when `ZENML_STORE_API_KEY` is supplied in the MCP
    client's environment, disable disk credential caching before initializing
    the ZenML client so the MCP server neither reuses nor overwrites the
    terminal's saved `zenml login`.
    """
    if os.environ.get(f"{ENV_ZENML_STORE_PREFIX}API_KEY"):
        os.environ[ENV_ZENML_DISABLE_CREDENTIALS_DISK_CACHING] = "true"


@cli.command(
    "mcp",
    help="""Run the ZenML MCP server over stdio.

The server acts as you on the ZenML server you're logged in to, with the
login `zenml login` stored. Add it to an MCP client (Claude Desktop, Claude
Code, Cursor) as the command `zenml mcp`. It needs `pip install
'zenml[mcp]'`.
""",
)
@click.option(
    "--read-only",
    is_flag=True,
    help="Offer only the tools that change nothing.",
)
def mcp(read_only: bool) -> None:
    """Run the ZenML MCP server over stdio.

    Args:
        read_only: Offer only the tools that change nothing.
    """
    try:
        from zenml_mcp.client import ZenMLRestError
        from zenml_mcp.server import START_RETRY_DELAY_S
    except ImportError:
        cli_utils.error(
            "The ZenML MCP server needs the MCP extra: "
            "pip install 'zenml[mcp]'"
        )
    # stdout carries the MCP protocol, so ZenML's logs go to stderr.
    for handler in logging.getLogger().handlers:
        if isinstance(handler, ZenMLConsoleHandler):
            handler.setStream(sys.stderr)
    source_context.set(SourceContextTypes.MCP)
    _isolate_api_key_credentials()
    store = _connected_store(START_RETRY_DELAY_S)
    try:
        asyncio.run(_serve(store, read_only, _active_project()))
    except ZenMLRestError as error:
        cli_utils.error(error.message)


def _causes(error: BaseException) -> List[BaseException]:
    """An error and what it wraps, by cause or as its first argument.

    Requests wraps urllib3's error as its first argument, not as a cause.

    Args:
        error: The error.

    Returns:
        The error, then each error it wraps.
    """
    found: List[BaseException] = []
    seen: Optional[BaseException] = error
    while seen is not None and seen not in found:
        found.append(seen)
        wrapped = seen.args[0] if seen.args else None
        seen = seen.__cause__ or (
            wrapped if isinstance(wrapped, BaseException) else None
        )
    return found


def _no_answer(error: BaseException) -> bool:
    """Whether a request failed without an answer from the server.

    Args:
        error: The error.

    Returns:
        True when it couldn't connect or timed out.
    """
    return any(
        isinstance(
            cause,
            (requests.ConnectionError, requests.Timeout, ConnectionError),
        )
        and not isinstance(cause, requests.HTTPError)
        for cause in _causes(error)
    )


def _stalled(error: BaseException) -> bool:
    """Whether a request connected, then stalled reading the answer.

    The store already retried failed connections, so only a stall is worth
    one more try.

    Args:
        error: The error.

    Returns:
        True for a read that timed out or broke off.
    """
    return any(
        isinstance(
            cause,
            (
                requests.ReadTimeout,
                requests.exceptions.ChunkedEncodingError,
                urllib3.exceptions.ReadTimeoutError,
                urllib3.exceptions.ProtocolError,
            ),
        )
        for cause in _causes(error)
    )


def _connected_store(retry_delay: float) -> RestZenStore:
    """The REST store, retrying its first read once after a stall.

    zenml-io/mcp-zenml#96: the store's own retries cover connecting, not a
    stall while reading the first answer.

    Args:
        retry_delay: Seconds to wait before the retry.

    Returns:
        The REST store.

    Raises:
        RuntimeError: Never: every failure ends the command first.
    """
    for attempt in (1, 2):
        try:
            store = Client().zen_store
        except AuthorizationException:
            cli_utils.error(
                "Your ZenML login is missing or has expired. Run `zenml "
                "login` and start the MCP server again."
            )
        except Exception as error:
            if attempt == 1 and _stalled(error):
                logger.warning(
                    "Reaching the ZenML server failed; retrying once in "
                    "%.0f s.",
                    retry_delay,
                )
                time.sleep(retry_delay)
                continue
            # The message can quote the server's answer, so only the type
            # is shown.
            what = (
                "Couldn't reach the ZenML server"
                if _no_answer(error)
                else "Connecting to the ZenML server failed"
            )
            cli_utils.error(
                f"{what} ({type(error).__name__}). Check that it is running "
                "and that `zenml login` points at it, then start the MCP "
                "server again."
            )
        if not isinstance(store, RestZenStore):
            cli_utils.error(
                "The ZenML MCP server reads a ZenML server. Log in to one "
                "first: zenml login <server URL>"
            )
        return store
    raise RuntimeError("Unreachable: the second attempt always returns.")


def _active_project() -> Optional[str]:
    """The project the SDK selects, for calls that name none.

    It is read in the SDK's order, as configured and without a request: a
    lookup that failed could only end the start or switch every call to
    the caller's default project. A project ZenML can't find then fails
    each call that uses it with a typed error.

    - `ZENML_ACTIVE_PROJECT_ID`, as set; the SDK reads an empty one as
      unset, and a blank one ends the start.
    - In a ZenML server's environment, the project named `default`.
    - The repository's project, else the global configuration's. The store
      validated both when it connected.

    Returns:
        The project's ID or name, or None when no project is selected, to
        use the caller's default project on the server.
    """
    variable = os.environ.get(ENV_ZENML_ACTIVE_PROJECT_ID)
    if variable:
        if not variable.strip():
            cli_utils.error(
                f"{ENV_ZENML_ACTIVE_PROJECT_ID} is blank. Set it to a "
                "project's ID or name, or unset it, and start the MCP server "
                "again."
            )
        return variable.strip()
    if ENV_ZENML_SERVER in os.environ:
        return DEFAULT_PROJECT_NAME
    client = Client()
    if client.uses_local_configuration:
        # The repository's project is the one the store validated when it
        # connected; the SDK reads it without a request and raises when
        # the repository has none.
        try:
            return str(client.active_project.id)
        except RuntimeError:
            return None
    selected = GlobalConfiguration().active_project_id
    return None if selected is None else str(selected)


def _verify(store: RestZenStore) -> Union[bool, ssl.SSLContext]:
    """The TLS check the REST store's requests make, for httpx.

    Requests also trusts a CA bundle named by `REQUESTS_CA_BUNDLE` or
    `CURL_CA_BUNDLE` when no other is configured; httpx reads neither.

    Args:
        store: The REST store.

    Returns:
        False, or a context that trusts the CA bundle requests would use.
    """
    verify = store.session.verify
    # Requests reads them only for an HTTPS server.
    if verify is True and store.url.startswith("https://"):
        verify = (
            os.environ.get("REQUESTS_CA_BUNDLE")
            or os.environ.get("CURL_CA_BUNDLE")
            or True
        )
    if isinstance(verify, str):
        if os.path.isdir(verify):
            return ssl.create_default_context(capath=verify)
        return ssl.create_default_context(cafile=verify)
    return bool(verify)


async def _serve(
    store: RestZenStore, read_only: bool, project: Optional[str]
) -> None:
    """Serve over stdio until the client disconnects.

    Args:
        store: The REST store, with the stored login.
        read_only: Offer only the tools that change nothing.
        project: The project of a call that names none, or None for the
            caller's default project on the server.
    """
    import httpx

    from zenml_mcp.call import ZenMLCall
    from zenml_mcp.client import ZenMLRestClient
    from zenml_mcp.server import build_server, check_server

    async with httpx.AsyncClient(
        verify=_verify(store), timeout=httpx.Timeout(30.0, connect=10.0)
    ) as http:
        client = ZenMLRestClient(
            store.url,
            _login(store),
            http=http,
            cache_key=store.url,
            project=project,
        )
        await check_server(client)
        analytics = await asyncio.to_thread(
            MCPAnalyticsSession.from_store,
            store,
            read_only=read_only,
            project=project,
        )
        # The CLI points `sys.stdout` at stderr to keep logs out of piped
        # output. The MCP SDK serves the protocol from the real stdout and,
        # while it serves, points file descriptor 1 at stderr, so stray
        # output still misses the protocol.
        sys.stdout = sys.__stdout__
        analytics.record_server_started()
        try:
            server = (
                build_server(
                    ZenMLCall(client, read_only=read_only),
                    on_tool_call=analytics.record_tool_call,
                )
                if analytics.enabled
                else build_server(ZenMLCall(client, read_only=read_only))
            )
            await server.run_stdio_async()
        finally:
            analytics.close()


def _sign_in(
    store: RestZenStore, rejected: Optional[str], renew: bool
) -> Optional[str]:
    """A token from the stored login, as the REST store gets one.

    Args:
        store: The REST store.
        rejected: The token ZenML refused, when renewing.
        renew: Whether ZenML refused the last token.

    Returns:
        A token, or None for a server without authentication when there is
        no stored login.

    Raises:
        ZenMLAuthError: When there is no valid login.
        ZenMLUnavailable: When signing in fails otherwise.
    """
    from zenml_mcp.client import ZenMLAuthError, ZenMLUnavailable

    try:
        if not renew:
            return store.get_or_generate_api_token()
        # A newer login, from `zenml login` in another terminal, is used
        # before the stored one is dropped and signed in again.
        store.authenticate()
        token = store.get_or_generate_api_token()
        if token == rejected:
            store.authenticate(force=True)
            token = store.get_or_generate_api_token()
        return token
    except AuthorizationException as error:
        no_auth = store.server_info.auth_scheme == AuthScheme.NO_AUTH
        if isinstance(error, CredentialsNotValid) and not renew and no_auth:
            return None
        raise ZenMLAuthError(
            f"Your ZenML login is missing or has expired. Run `zenml login "
            f"{store.url}` and start the MCP server again."
        ) from None
    except Exception as error:
        # The store's message can quote the server's answer, so only the
        # error's type is passed on.
        raise ZenMLUnavailable(
            f"Signing in to ZenML failed ({type(error).__name__}). "
            "Try again shortly."
        ) from None


def _login(store: RestZenStore) -> "ZenMLAuth":
    """The stored login, as the MCP client's auth.

    Args:
        store: The REST store.

    Returns:
        An auth that signs in and renews as the REST store does.
    """
    from zenml_mcp.client import ZenMLAuth

    class StoredLogin(ZenMLAuth):
        """One sign-in at a time: requests rejected together renew once."""

        def __init__(self) -> None:
            super().__init__()
            self._lock = asyncio.Lock()
            self._current: Optional[str] = None
            self._known = False
            # The renewals in flight, by the token each replaces. Requests
            # rejected with that token share its outcome, a failure too;
            # once it ends, the next rejection renews again.
            self._renewing: Dict[Optional[str], "asyncio.Task[str]"] = {}

        async def token(self) -> Optional[str]:
            # Asked again each time, so an expired login shows; the store
            # keeps a valid token without a request.
            async with self._lock:
                self._current = await _owned(store, None, False)
                self._known = True
                return self._current

        async def renew(self, rejected: Optional[str]) -> str:
            renewal = self._renewing.get(rejected)
            if renewal is None:
                renewal = asyncio.ensure_future(self._renewed(rejected))
                # Its error is read even when every request waiting on it
                # was cancelled, so asyncio doesn't report it as unread.
                renewal.add_done_callback(_read_outcome)
                self._renewing[rejected] = renewal
            # A waiter's cancellation must not cancel the renewal that the
            # other rejected requests wait on.
            return await asyncio.shield(renewal)

        async def _renewed(self, rejected: Optional[str]) -> str:
            try:
                async with self._lock:
                    current = self._current
                    if (
                        self._known
                        and current is not None
                        and current != rejected
                    ):
                        # Another request renewed it while this one waited.
                        return current
                    self._known = False
                    token = await _owned(store, rejected, True)
                    if token is None:
                        raise RuntimeError("A renewed sign-in gave no token.")
                    self._current, self._known = token, True
                    return token
            finally:
                if self._renewing.get(rejected) is asyncio.current_task():
                    del self._renewing[rejected]

    return StoredLogin()


def _read_outcome(task: "asyncio.Task[str]") -> None:
    """Read a finished renewal's error, if any, so it never goes unread.

    Args:
        task: The finished renewal.
    """
    if not task.cancelled():
        task.exception()


async def _owned(
    store: RestZenStore, rejected: Optional[str], renew: bool
) -> Optional[str]:
    """Sign in on a worker thread, waiting for it even when cancelled.

    The caller holds the sign-in lock, so no second sign-in can start on
    the store while this one still runs, whatever happens to the caller.

    Args:
        store: The REST store.
        rejected: The token ZenML refused, when renewing.
        renew: Whether ZenML refused the last token.

    Returns:
        The sign-in's token.

    Raises:
        asyncio.CancelledError: When the caller was cancelled, once the
            sign-in ended.
    """
    import anyio

    work = asyncio.ensure_future(
        asyncio.to_thread(_sign_in, store, rejected, renew)
    )
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError:
        # anyio, which the MCP SDK runs on, delivers a cancellation again at
        # every wait; the shield holds it off until the sign-in ends.
        with anyio.CancelScope(shield=True):
            while not work.done():
                try:
                    await asyncio.wait([work])
                except asyncio.CancelledError:
                    continue
        if not work.cancelled():
            work.exception()
        raise
