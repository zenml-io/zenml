"""Expiration handling of GCP service connector clients.

The GCE/GKE metadata server keeps serving a cached access token until only
4-5 minutes are left on it, so the connector must accept such tokens and
must not tell clients to renew them before the metadata server has a new one.
"""

import datetime
from types import SimpleNamespace
from typing import Any, Callable, List, Optional

import pytest
from google.auth import compute_engine
from google.auth.credentials import Credentials
from google.cloud.container_v1.types import Cluster as GKECluster
from google.cloud.container_v1.types import ListClustersResponse
from google.oauth2 import credentials as oauth2_credentials

from zenml.constants import KUBERNETES_CLUSTER_RESOURCE_TYPE
from zenml.exceptions import AuthorizationException
from zenml.integrations.gcp import GCP_RESOURCE_TYPE
from zenml.integrations.gcp.service_connectors import gcp_service_connector
from zenml.integrations.gcp.service_connectors.gcp_service_connector import (
    GCP_METADATA_SERVER_EXPIRES_SKEW_TOLERANCE,
    GCPAuthenticationMethods,
    GCPBaseProjectIDConfig,
    GCPOAuth2TokenConfig,
    GCPServiceConnector,
)
from zenml.integrations.kubernetes.service_connectors.kubernetes_service_connector import (
    KubernetesServiceConnector,
)
from zenml.service_connectors.service_connector import ServiceConnector
from zenml.utils.time_utils import to_utc_timezone, utc_now

PROJECT_ID = "my-project"
CLUSTER_NAME = "my-cluster"


def _expires_in(seconds: int) -> datetime.datetime:
    return utc_now() + datetime.timedelta(seconds=seconds)


def _metadata_server_credentials() -> compute_engine.Credentials:
    credentials = compute_engine.Credentials()
    credentials.token = "metadata-server-token"
    # Less than the default skew tolerance of 5 minutes, but more than the
    # metadata server's refresh margin, so the metadata server still serves it.
    credentials.expiry = _expires_in(280)
    return credentials


@pytest.fixture
def serve_session(
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[[Credentials], None]:
    """Stub out GCP and Kubernetes API calls made by the connector.

    Args:
        monkeypatch: The pytest monkeypatch fixture.

    Returns:
        A function that makes the connector use the given credentials as its
        GCP session.
    """

    def _no_verify(self: ServiceConnector, **kwargs: Any) -> List[str]:
        return []

    clusters = ListClustersResponse(
        clusters=[GKECluster(name=CLUSTER_NAME, endpoint="10.0.0.1")]
    )
    monkeypatch.setattr(GCPServiceConnector, "_verify", _no_verify)
    monkeypatch.setattr(KubernetesServiceConnector, "_verify", _no_verify)
    monkeypatch.setattr(
        gcp_service_connector.container_v1,
        "ClusterManagerClient",
        lambda credentials: SimpleNamespace(
            list_clusters=lambda parent: clusters
        ),
    )

    def serve(credentials: Credentials) -> None:
        monkeypatch.setattr(
            GCPServiceConnector,
            "get_session",
            lambda self, *args, **kwargs: (
                credentials,
                to_utc_timezone(credentials.expiry),
            ),
        )

    return serve


def _implicit_connector(
    expires_skew_tolerance: Optional[int] = None,
) -> GCPServiceConnector:
    return GCPServiceConnector(
        name="gcp-implicit",
        auth_method=GCPAuthenticationMethods.IMPLICIT,
        config=GCPBaseProjectIDConfig(project_id=PROJECT_ID),
        expires_skew_tolerance=expires_skew_tolerance,
    )


@pytest.mark.parametrize(
    "resource_type,resource_id",
    [
        (GCP_RESOURCE_TYPE, PROJECT_ID),
        (KUBERNETES_CLUSTER_RESOURCE_TYPE, CLUSTER_NAME),
    ],
)
def test_metadata_server_token_close_to_expiry_is_served(
    serve_session: Callable[[Credentials], None],
    resource_type: str,
    resource_id: str,
) -> None:
    """A metadata server token with under 5 minutes left is still served."""
    serve_session(_metadata_server_credentials())

    client = _implicit_connector().get_connector_client(
        resource_type=resource_type, resource_id=resource_id
    )

    assert (
        client.expires_skew_tolerance
        == GCP_METADATA_SERVER_EXPIRES_SKEW_TOLERANCE
    )
    assert not client.has_expired()


def test_configured_skew_tolerance_applies_to_metadata_server_tokens(
    serve_session: Callable[[Credentials], None],
) -> None:
    """A skew tolerance set on the connector overrides the lower default."""
    serve_session(_metadata_server_credentials())

    with pytest.raises(AuthorizationException):
        _implicit_connector(expires_skew_tolerance=300).get_connector_client(
            resource_type=GCP_RESOURCE_TYPE, resource_id=PROJECT_ID
        )

    client = _implicit_connector(
        expires_skew_tolerance=60
    ).get_connector_client(
        resource_type=GCP_RESOURCE_TYPE, resource_id=PROJECT_ID
    )
    assert client.expires_skew_tolerance == 60


def test_other_credentials_keep_the_default_skew_tolerance(
    serve_session: Callable[[Credentials], None],
) -> None:
    """Credentials minted on demand are still held to the default tolerance."""
    serve_session(
        oauth2_credentials.Credentials(
            token="oauth2-token", expiry=_expires_in(280)
        )
    )

    with pytest.raises(AuthorizationException):
        _implicit_connector().get_connector_client(
            resource_type=GCP_RESOURCE_TYPE, resource_id=PROJECT_ID
        )


def test_oauth2_token_used_inside_google_auth_refresh_margin() -> None:
    """An unexpired token is used even when google-auth considers it stale."""
    # google-auth treats tokens as invalid 3m45s before they expire.
    client = GCPServiceConnector(
        name="gcp-client",
        auth_method=GCPAuthenticationMethods.OAUTH2_TOKEN,
        resource_type=GCP_RESOURCE_TYPE,
        resource_id=PROJECT_ID,
        config=GCPOAuth2TokenConfig(project_id=PROJECT_ID, token="token"),
        expires_at=_expires_in(200),
        expires_skew_tolerance=GCP_METADATA_SERVER_EXPIRES_SKEW_TOLERANCE,
    )

    credentials = client.connect()

    assert credentials.token == "token"
