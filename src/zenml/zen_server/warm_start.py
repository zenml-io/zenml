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
"""Start a ZenML Pro process that gets its identity from the ZenML Pro API.

A warm workspace has no customer yet, so it must not hold an organization or a
workspace name. Its process loads its code, then waits before it reads any
settings. The ZenML Pro API supplies the values when a customer claims the
workspace, and the process finishes starting. The same path runs on every later
restart, which then doesn't wait.
"""

import importlib
import os
import random
import signal
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import FrameType
from typing import Any, Callable, Dict, Optional, Sequence
from uuid import UUID

import requests
from pydantic import BaseModel, model_validator

from zenml.logger import get_logger

ORGANIZATION_ID_ENV = "ZENML_SERVER_PRO_ORGANIZATION_ID"
ORGANIZATION_NAME_ENV = "ZENML_SERVER_PRO_ORGANIZATION_NAME"
WORKSPACE_NAME_ENV = "ZENML_SERVER_PRO_WORKSPACE_NAME"
ASK_INTERVAL_SECONDS = 2.0
# Only the server decides when a workspace opens, so workers can ask less often.
WORKER_ASK_INTERVAL_SECONDS = 10.0
HTTP_TIMEOUT_SECONDS = 10
SERVING_CHECK_INTERVAL_SECONDS = 0.25
RETRY_MAX_INTERVAL_SECONDS = 60.0
# The API answers 401 for a deleted workspace even after a fresh login, so
# rejected credentials stop the ready report after this many attempts in a row.
MAX_UNAUTHORIZED_READY_ATTEMPTS = 5
MAX_WAITING_THREADS = 32
# What `zenml.zen_server.zen_server_api` imports, except its routers: they
# import `zenml.zen_server.auth`, which reads the server settings when
# imported.
SERVER_MODULES = (
    "zenml.zen_server.cloud_utils",
    "zenml.zen_server.exceptions",
    "zenml.zen_server.middleware",
    "zenml.zen_server.otel",
    "zenml.zen_server.secure_headers",
    "zenml.zen_server.utils",
)

logger = get_logger(__name__)


class WorkspaceIdentity(BaseModel):
    """What the ZenML Pro API says about the workspace of this process."""

    claimed: bool
    organization_id: Optional[UUID] = None
    organization_name: Optional[str] = None
    workspace_name: Optional[str] = None

    @model_validator(mode="after")
    def _claimed_has_organization(self) -> "WorkspaceIdentity":
        """Refuse a claimed workspace that names no organization.

        Returns:
            The validated identity.

        Raises:
            ValueError: If the workspace is claimed but has no organization.
        """
        if self.claimed and self.organization_id is None:
            raise ValueError("A claimed workspace must have an organization.")
        return self


class _WorkspaceGoneError(Exception):
    """The ZenML Pro API doesn't know the workspace of this process."""


class _ProApi:
    """The calls this process makes before its settings exist."""

    def __init__(self) -> None:
        """Read the connection details, which never depend on the customer."""
        self._url = os.environ["ZENML_SERVER_PRO_API_URL"].rstrip("/")
        self._workspace_id = os.environ["ZENML_SERVER_PRO_WORKSPACE_ID"]
        self._secret = os.environ["ZENML_SERVER_PRO_OAUTH2_CLIENT_SECRET"]
        self._audience = os.environ["ZENML_SERVER_PRO_OAUTH2_AUDIENCE"]
        self._session = requests.Session()
        self._token: Optional[str] = None
        self._token_expires_at = 0.0

    def _authorization(self) -> Dict[str, str]:
        """Log in when needed, so that repeated calls reuse one token.

        Returns:
            The authorization header.
        """
        if self._token is None or time.monotonic() >= self._token_expires_at:
            response = self._session.post(
                f"{self._url}/auth/login",
                data={
                    "client_id": self._workspace_id,
                    "client_secret": self._secret,
                    "audience": self._audience,
                    "grant_type": "client_credentials",
                },
                timeout=HTTP_TIMEOUT_SECONDS,
            )
            response.raise_for_status()
            token = response.json()
            self._token = token["access_token"]
            expires_in = float(token["expires_in"])
            # Renew at a random time before expiry, so that slots started
            # together don't all log in again at once.
            min_leeway = min(60.0, expires_in * 0.1)
            max_leeway = max(min_leeway, min(300.0, expires_in * 0.25))
            leeway = random.uniform(min_leeway, max_leeway)
            self._token_expires_at = time.monotonic() + expires_in - leeway
        return {"Authorization": f"Bearer {self._token}"}

    def _send(self, method: str, path: str) -> requests.Response:
        """Send a request, logging in again if the token was rejected.

        Args:
            method: The HTTP method.
            path: The path under this workspace.

        Returns:
            The response, which may be an error.
        """
        url = f"{self._url}/workspaces/{self._workspace_id}/{path}"
        response = self._session.request(
            method,
            url,
            headers=self._authorization(),
            timeout=HTTP_TIMEOUT_SECONDS,
        )
        if response.status_code == 401:
            self._token = None
            response = self._session.request(
                method,
                url,
                headers=self._authorization(),
                timeout=HTTP_TIMEOUT_SECONDS,
            )
        return response

    def _request(self, method: str, path: str) -> requests.Response:
        """Send a request and fail on an error response.

        Args:
            method: The HTTP method.
            path: The path under this workspace.

        Returns:
            The successful response.
        """
        response = self._send(method, path)
        response.raise_for_status()
        return response

    def identity(self) -> WorkspaceIdentity:
        """Ask who this workspace belongs to.

        Returns:
            The identity of this workspace.
        """
        return WorkspaceIdentity.model_validate(
            self._request("GET", "identity").json()
        )

    def report_ready(self) -> None:
        """Tell the ZenML Pro API that this server is taking requests.

        Raises:
            _WorkspaceGoneError: If the API doesn't know this workspace.
        """
        response = self._send("POST", "ready")
        if response.status_code == 404:
            raise _WorkspaceGoneError()
        response.raise_for_status()


class _WaitingServer(ThreadingHTTPServer):
    """Holds the port until the real server can take it."""

    daemon_threads = True
    answer_ready = False

    def process_request(self, request: Any, client_address: Any) -> None:
        """Drop connections beyond a limit, because anyone can reach this port.

        Args:
            request: The connection.
            client_address: The address of the client.
        """
        # A coarse bound: it counts every thread in the process, and only
        # the handler threads grow while the server waits.
        if threading.active_count() > MAX_WAITING_THREADS:
            self.shutdown_request(request)
            return
        super().process_request(request, client_address)


class _WaitingHandler(BaseHTTPRequestHandler):
    """Answers health checks and nothing else while the server isn't up."""

    server_version = "ZenML"
    sys_version = ""
    timeout = 5

    def do_GET(self) -> None:
        """Answer a health or readiness check, and refuse anything else.

        Raises:
            RuntimeError: If the handler isn't served by a waiting server.
        """
        if not isinstance(self.server, _WaitingServer):
            raise RuntimeError("The handler needs a waiting server.")
        path = self.path.split("?", 1)[0]
        healthy = path == "/health" or (
            path == "/ready" and self.server.answer_ready
        )
        self.send_response(200 if healthy else 503)
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_HEAD = do_GET

    def log_message(self, format: str, *args: Any) -> None:
        """Keep health checks out of the logs.

        Args:
            format: The message format.
            *args: The message arguments.
        """


def _exit_on_signal(signum: int, frame: Optional[FrameType]) -> None:
    """Stop waiting when Kubernetes stops the container.

    A process that is PID 1 ignores signals it has no handler for, so without
    this the container would only stop when it gets killed.

    Args:
        signum: The signal number.
        frame: The current stack frame.
    """
    sys.exit(0)


def _ask_until_answered(
    api: _ProApi, ask_interval_seconds: float, server: "_WaitingServer"
) -> WorkspaceIdentity:
    """Ask for the identity until the ZenML Pro API gives a usable answer.

    While the API can't be reached, the server doesn't answer readiness
    checks, so a slot that couldn't hear its claim is never claimed.

    Args:
        api: The API connection.
        ask_interval_seconds: How long to wait after the first failed ask. The
            wait doubles after each further failure, because a failed ask may
            log in again, and the API limits logins per IP.
        server: The server answering health checks meanwhile.

    Returns:
        The identity of this workspace.
    """
    retry_interval = ask_interval_seconds
    while True:
        try:
            return api.identity()
        # A login reply without a usable token raises KeyError or TypeError.
        except (
            requests.RequestException,
            ValueError,
            KeyError,
            TypeError,
        ) as e:
            logger.warning("Could not get the workspace identity: %r", e)
            server.answer_ready = False
            time.sleep(retry_interval)
            retry_interval = min(
                retry_interval * 2, RETRY_MAX_INTERVAL_SECONDS
            )


def wait_for_identity(
    port: int,
    on_unclaimed: Optional[Callable[[], None]] = None,
    ask_interval_seconds: float = WORKER_ASK_INTERVAL_SECONDS,
) -> Optional[_ProApi]:
    """Put the identity of a claimed workspace into the environment.

    Does nothing if the environment already has an organization, which is how
    every workspace that wasn't created as a warm workspace is configured.

    Args:
        port: The port that health checks arrive on.
        on_unclaimed: Work to do once, if the workspace is still unclaimed.
        ask_interval_seconds: How long to wait between asks while unclaimed.

    Returns:
        The API connection it asked with, or None if it didn't ask.
    """
    if os.environ.get(ORGANIZATION_ID_ENV):
        return None

    previous_handler = signal.signal(signal.SIGTERM, _exit_on_signal)
    server = _WaitingServer(("0.0.0.0", port), _WaitingHandler)  # nosec
    threading.Thread(target=server.serve_forever, daemon=True).start()
    api = _ProApi()

    identity = _ask_until_answered(api, ask_interval_seconds, server)
    if not identity.claimed:
        if on_unclaimed:
            on_unclaimed()
        # This lets Helm finish building a warm workspace, so a slot that can't
        # load its code never counts as warm. A claimed workspace that can't
        # reach the API stays out of rotation.
        server.answer_ready = True
        while not identity.claimed:
            time.sleep(ask_interval_seconds)
            identity = _ask_until_answered(api, ask_interval_seconds, server)
            server.answer_ready = True

    os.environ[ORGANIZATION_ID_ENV] = str(identity.organization_id)
    if identity.organization_name:
        os.environ[ORGANIZATION_NAME_ENV] = identity.organization_name
    if identity.workspace_name:
        os.environ[WORKSPACE_NAME_ENV] = identity.workspace_name

    server.shutdown()
    server.server_close()
    signal.signal(signal.SIGTERM, previous_handler)
    return api


def load_server_code() -> None:
    """Do the slow part of starting a server that needs no settings.

    It must not read the server settings: the process would keep them before
    they hold the customer's values.
    """
    for module_name in SERVER_MODULES:
        importlib.import_module(module_name)

    from zenml.service_connectors.service_connector_registry import (
        service_connector_registry,
    )

    service_connector_registry.register_builtin_service_connectors()


def _is_serving(port: int) -> bool:
    """Check whether this server is taking requests.

    Args:
        port: The port of the server.

    Returns:
        Whether the server answered its readiness check.
    """
    try:
        return requests.get(
            f"http://127.0.0.1:{port}/ready", timeout=HTTP_TIMEOUT_SECONDS
        ).ok
    except requests.RequestException:
        return False


def _report_when_serving(port: int, api: _ProApi) -> None:
    """Tell the ZenML Pro API once this server is taking requests.

    The browser opens the workspace on this report, so it waits for the port.
    Doing it during server startup would be too early. Nothing else can open
    the workspace, so this doesn't give up while the process lives, unless the
    API says the workspace no longer exists or keeps rejecting its credentials.

    Args:
        port: The port of the server.
        api: The API connection to report on.
    """
    while not _is_serving(port):
        time.sleep(SERVING_CHECK_INTERVAL_SECONDS)

    retry_interval = ASK_INTERVAL_SECONDS
    unauthorized_attempts = 0
    while True:
        try:
            api.report_ready()
            return
        except _WorkspaceGoneError:
            logger.warning(
                "Not reporting the server as ready: the workspace was deleted."
            )
            return
        except Exception as e:
            logger.warning("Could not report the server as ready: %s", e)
            unauthorized = (
                isinstance(e, requests.HTTPError)
                and e.response is not None
                and e.response.status_code == 401
            )
            unauthorized_attempts = (
                unauthorized_attempts + 1 if unauthorized else 0
            )
            if unauthorized_attempts >= MAX_UNAUTHORIZED_READY_ATTEMPTS:
                logger.warning(
                    "Not reporting the server as ready: the workspace "
                    "credentials were rejected %d times in a row.",
                    unauthorized_attempts,
                )
                return
        time.sleep(retry_interval)
        retry_interval = min(retry_interval * 2, RETRY_MAX_INTERVAL_SECONDS)


def _parse_port(arguments: Sequence[str]) -> int:
    """Find the port in the `uvicorn` arguments.

    Like `uvicorn`, the last `--port` wins.

    Args:
        arguments: The command line arguments.

    Returns:
        The port.

    Raises:
        ValueError: If no port is given.
    """
    port = None
    for index, argument in enumerate(arguments):
        flag, equals, value = argument.partition("=")
        if flag != "--port":
            continue
        if not equals and index + 1 < len(arguments):
            value = arguments[index + 1]
        if not value:
            raise ValueError("Missing --port argument.")
        port = int(value)
    if port is None:
        raise ValueError("Missing --port argument.")
    return port


def main() -> None:
    """Start a server in the same way as `uvicorn` would, once it has an identity."""
    arguments = sys.argv[1:]
    port = _parse_port(arguments)

    api = wait_for_identity(
        port,
        on_unclaimed=load_server_code,
        ask_interval_seconds=ASK_INTERVAL_SECONDS,
    )

    threading.Thread(
        target=_report_when_serving,
        args=(port, api or _ProApi()),
        daemon=True,
    ).start()

    from uvicorn.main import main as uvicorn_main

    sys.argv = ["uvicorn", *arguments]
    uvicorn_main()


if __name__ == "__main__":
    main()
