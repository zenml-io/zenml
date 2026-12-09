"""Utils concerning anything concerning the cloud control plane backend."""

import time
from datetime import datetime, timedelta
from threading import RLock
from typing import Any, Dict, Optional

import requests
from pydantic import ValidationError
from requests.adapters import HTTPAdapter, Retry

from zenml.config.server_config import ServerProConfiguration
from zenml.constants import PRO_API_HEALTH_TIMEOUT
from zenml.exceptions import (
    AuthorizationException,
    IllegalOperationError,
    SubscriptionUpgradeRequiredError,
)
from zenml.logger import get_logger
from zenml.login.pro.workspace.models import WorkspaceRead
from zenml.models import ProWorkspaceIdentity
from zenml.utils.time_utils import utc_now
from zenml.zen_server.utils import (
    get_system_metrics,
    get_zenml_headers,
    server_config,
    zen_store,
)

logger = get_logger(__name__)

_cloud_connection: Optional["ZenMLCloudConnection"] = None


class ProAPICredentialsRefusedError(RuntimeError):
    """Raised when the ZenML Pro API refuses this server's client credentials."""


class ZenMLCloudConnection:
    """Class to use for communication between server and control plane."""

    def __init__(self) -> None:
        """Initialize the RBAC component."""
        self._config = ServerProConfiguration.get_server_config()
        self._session: Optional[requests.Session] = None
        self._token: Optional[str] = None
        self._token_expires_at: Optional[datetime] = None
        self._lock = RLock()

    def request(
        self,
        method: str,
        endpoint: str,
        params: Optional[Dict[str, Any]] = None,
        data: Any = None,
    ) -> requests.Response:
        """Send a request using the active session.

        Args:
            method: The HTTP method to use.
            endpoint: The endpoint to send the request to. This will be appended
                to the base URL.
            params: Parameters to include in the request.
            data: Data to include in the request.

        Raises:
            SubscriptionUpgradeRequiredError: If the current subscription tier
                is insufficient for the attempted operation.
            IllegalOperationError: If the request failed with a 403 status code.
            RuntimeError: If the request failed.

        Returns:
            The response.
        """
        url = self._config.api_url + endpoint

        logger.debug(
            "rbac.request.started",
            extra={
                "rbac_method": method,
                "rbac_endpoint": endpoint,
                **get_system_metrics(),
            },
        )
        start_time = time.time()

        status_code: Optional[int] = None
        try:
            response = self.session.request(
                method=method,
                url=url,
                params=params,
                json=data,
                timeout=self._config.http_timeout,
            )
            if response.status_code == 401:
                # Refresh the auth token and try again
                self._reset_login()
                response = self.session.request(
                    method=method,
                    url=url,
                    params=params,
                    json=data,
                    timeout=self._config.http_timeout,
                )

            status_code = response.status_code
            try:
                response.raise_for_status()
            except requests.HTTPError as e:
                if response.status_code == 402:
                    raise SubscriptionUpgradeRequiredError(response.json())
                elif response.status_code == 403:
                    raise IllegalOperationError(response.json())
                else:
                    raise RuntimeError(
                        f"Failed while trying to contact the central zenml pro "
                        f"service: {e}"
                    )
        finally:
            duration_ms = round((time.time() - start_time) * 1000, 2)
            logger.debug(
                "rbac.request.completed",
                extra={
                    "rbac_method": method,
                    "rbac_endpoint": endpoint,
                    "status_code": status_code,
                    "duration_ms": duration_ms,
                    **get_system_metrics(),
                },
            )

        return response

    def get(
        self, endpoint: str, params: Optional[Dict[str, Any]]
    ) -> requests.Response:
        """Send a GET request using the active session.

        Args:
            endpoint: The endpoint to send the request to. This will be appended
                to the base URL.
            params: Parameters to include in the request.

        Returns:
            The response.
        """
        return self.request(method="GET", endpoint=endpoint, params=params)

    def post(
        self,
        endpoint: str,
        params: Optional[Dict[str, Any]] = None,
        data: Any = None,
    ) -> requests.Response:
        """Send a POST request using the active session.

        Args:
            endpoint: The endpoint to send the request to. This will be appended
                to the base URL.
            params: Parameters to include in the request.
            data: Data to include in the request.

        Returns:
            The response.
        """
        return self.request(
            method="POST", endpoint=endpoint, params=params, data=data
        )

    def patch(
        self,
        endpoint: str,
        params: Optional[Dict[str, Any]] = None,
        data: Optional[Dict[str, Any]] = None,
    ) -> requests.Response:
        """Send a PATCH request using the active session.

        Args:
            endpoint: The endpoint to send the request to. This will be appended
                to the base URL.
            params: Parameters to include in the request.
            data: Data to include in the request.

        Returns:
            The response.
        """
        return self.request(
            method="PATCH", endpoint=endpoint, params=params, data=data
        )

    def delete(
        self,
        endpoint: str,
        params: Optional[Dict[str, Any]] = None,
        data: Optional[Dict[str, Any]] = None,
    ) -> requests.Response:
        """Send a DELETE request using the active session.

        Args:
            endpoint: The endpoint to send the request to. This will be appended
                to the base URL.
            params: Parameters to include in the request.
            data: Data to include in the request.

        Returns:
            The response.
        """
        return self.request(
            method="DELETE", endpoint=endpoint, params=params, data=data
        )

    @property
    def session(self) -> requests.Session:
        """Authenticate to the ZenML Pro Management Plane.

        Returns:
            A requests session with the authentication token.
        """
        with self._lock:
            if self._session is None:
                # Set up the session's connection pool size to match the server's
                # thread pool size. This allows the server to cache one connection
                # per thread, which means we can keep connections open for longer
                # and avoid the overhead of setting up a new connection for each
                # request.
                conn_pool_size = server_config().thread_pool_size

                self._session = requests.Session()
                # Add the ZenML specific headers
                self._session.headers.update(get_zenml_headers())

                retries = Retry(
                    connect=5,
                    read=8,
                    redirect=3,
                    status=10,
                    allowed_methods=[
                        "HEAD",
                        "GET",
                        "PUT",
                        "PATCH",
                        "POST",
                        "DELETE",
                        "OPTIONS",
                    ],
                    status_forcelist=[
                        408,  # Request Timeout
                        429,  # Too Many Requests
                        502,  # Bad Gateway
                        503,  # Service Unavailable
                        504,  # Gateway Timeout
                    ],
                    other=3,
                    backoff_factor=0.5,
                )

                self._session.mount(
                    "https://",
                    HTTPAdapter(
                        max_retries=retries,
                        # We only use one connection pool to be cached because we
                        # only communicate with one remote server (the control
                        # plane)
                        pool_connections=1,
                        pool_maxsize=conn_pool_size,
                    ),
                )

            # Login to the ZenML Pro Management Plane. Calling this will fetch
            # the active session token. It will also refresh the token if it is
            # going to expire soon or if it is already expired.
            access_token = self._fetch_auth_token(session=self._session)
            self._session.headers.update(
                {"Authorization": "Bearer " + access_token}
            )

            return self._session

    def _reset_login(self) -> None:
        """Force a new login to the ZenML Pro Management Plane."""
        with self._lock:
            self._token = None
            self._token_expires_at = None

    def _fetch_auth_token(self, session: requests.Session) -> str:
        """Fetch an auth token from the Cloud API.

        Args:
            session: The session to use to fetch the auth token.

        Returns:
            The auth token.

        Raises:
            ProAPICredentialsRefusedError: If the Cloud API refuses the
                server's client credentials.
            RuntimeError: If the auth token can't be fetched.
        """
        if (
            self._token is not None
            and self._token_expires_at is not None
            and utc_now() + timedelta(minutes=5) < self._token_expires_at
        ):
            # Already logged in and token is still valid
            return self._token

        # Get an auth token from the Cloud API
        login_url = f"{self._config.api_url}/auth/login"
        headers = {"content-type": "application/x-www-form-urlencoded"}
        # Add zenml specific headers to the request
        headers.update(get_zenml_headers())
        payload = {
            # The client ID is the external server ID
            "client_id": str(server_config().get_external_server_id()),
            "client_secret": self._config.oauth2_client_secret,
            "audience": self._config.oauth2_audience,
            "grant_type": "client_credentials",
        }

        try:
            response = session.post(
                login_url,
                headers=headers,
                data=payload,
                timeout=self._config.http_timeout,
            )
            response.raise_for_status()
        except Exception as e:
            if (
                isinstance(e, requests.HTTPError)
                and response.status_code == 401
            ):
                raise ProAPICredentialsRefusedError(
                    f"The Cloud API refused the server's client credentials: "
                    f"{e}"
                )
            raise RuntimeError(
                f"Error fetching auth token from the Cloud API: {e}"
            )

        json_response = response.json()
        access_token = json_response.get("access_token", "")
        expires_in = json_response.get("expires_in", 0)

        if (
            not access_token
            or not isinstance(access_token, str)
            or not expires_in
            or not isinstance(expires_in, int)
        ):
            raise RuntimeError(
                "Could not fetch auth token from the Cloud API."
            )

        self._token_expires_at = utc_now() + timedelta(seconds=expires_in)
        self._token = access_token

        assert self._token is not None
        return self._token


def cloud_connection() -> ZenMLCloudConnection:
    """Return the initialized cloud connection.

    Returns:
        The cloud connection.
    """
    global _cloud_connection
    if _cloud_connection is None:
        _cloud_connection = ZenMLCloudConnection()

    return _cloud_connection


def validate_pro_workspace_identity(
    reported: Optional[Any],
) -> ProWorkspaceIdentity:
    """Validate the workspace identity the ZenML Pro API reported.

    Every answer of the ZenML Pro API about this server must name this
    server's workspace.

    Args:
        reported: The workspace the ZenML Pro API reported, not yet
            validated, or None if it reported none.

    Returns:
        The identity of this server's workspace.

    Raises:
        AuthorizationException: If the reported workspace is missing, invalid
            or another one than this server's.
    """
    if reported is None:
        raise AuthorizationException(
            "The ZenML Pro API did not report a workspace."
        )

    try:
        identity = ProWorkspaceIdentity.model_validate(reported)
    except ValidationError as e:
        # Only where and how it failed is logged, never the values it carried.
        logger.error(
            "Invalid ZenML Pro workspace identity: "
            f"{[(error['loc'], error['type']) for error in e.errors()]}"
        )
        raise AuthorizationException(
            "The ZenML Pro API reported an invalid workspace identity."
        ) from None

    workspace_id = server_config().get_external_server_id()
    if identity.workspace_id != workspace_id:
        logger.error(
            f"The ZenML Pro API reported workspace {identity.workspace_id} "
            f"instead of this server's workspace {workspace_id}."
        )
        raise AuthorizationException(
            "The ZenML Pro API reported another workspace."
        )

    return identity


def send_pro_workspace_status_update() -> None:
    """Send a workspace status update to the Cloud API."""
    cloud_connection().patch("/workspace_status")


def learn_pro_identity_from_status_update() -> None:
    """Learn the ZenML Pro identity from a workspace status update.

    The Cloud API answers the update with the workspace and its organization.
    It refuses the credentials of a server whose workspace has no
    organization yet, and that server starts without one. Any other answer
    that is not this server's workspace fails the start.

    Raises:
        ProAPICredentialsRefusedError: If the Cloud API refuses the
            credentials of a server that knows its organization.
    """
    store = zen_store()
    try:
        response = cloud_connection().patch("/workspace_status")
    except ProAPICredentialsRefusedError as e:
        if store.get_pro_organization_id() is not None:
            raise
        logger.warning(
            f"Starting workspace {server_config().get_external_server_id()} "
            f"without a ZenML Pro organization: {e}"
        )
        return

    try:
        workspace = WorkspaceRead.model_validate(response.json())
    except ValueError:
        reported = None
    else:
        reported = {
            "workspace_id": workspace.id,
            "workspace_name": workspace.name,
            "organization_id": workspace.organization_id,
            "organization_name": workspace.organization_name,
        }
    store.learn_pro_identity(validate_pro_workspace_identity(reported))


def is_pro_api_reachable() -> bool:
    """Check that the ZenML Pro API answers its health check.

    The health check needs no credentials, so a server that does not know its
    organization yet can make it.

    Returns:
        Whether the ZenML Pro API answered that it is healthy, with a 2xx
        status and no redirect.
    """
    api_url = ServerProConfiguration.get_server_config().api_url
    try:
        response = requests.get(
            f"{api_url}/health",
            timeout=PRO_API_HEALTH_TIMEOUT,
            allow_redirects=False,
        )
    except requests.RequestException as e:
        logger.warning(f"The ZenML Pro API at {api_url} is not reachable: {e}")
        return False
    return 200 <= response.status_code < 300
