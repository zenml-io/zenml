"""Tests for GCP service connector authentication."""

import json
from datetime import datetime, timedelta, timezone

import pytest
from google.oauth2.credentials import Credentials
from pytest_mock import MockerFixture

from zenml.exceptions import AuthorizationException
from zenml.integrations.gcp import GCP_RESOURCE_TYPE
from zenml.integrations.gcp.service_connectors.gcp_service_connector import (
    GCPOAuth2TokenConfig,
    GCPServiceConnector,
)
from zenml.models import ServiceConnectorRequest


@pytest.mark.parametrize(
    ("target_principal", "iam_status"),
    [
        (None, 200),
        ("runner@example.iam.gserviceaccount.com", 200),
        ("runner@example.iam.gserviceaccount.com", 403),
    ],
    ids=["direct-adc", "impersonated-adc", "impersonation-denied"],
)
def test_implicit_connector_client(
    target_principal: str | None,
    iam_status: int,
    mocker: MockerFixture,
) -> None:
    """Deliver credentials for the configured identity or reject the request.

    Args:
        target_principal: The service account to impersonate, if any.
        iam_status: The status returned by the IAM Credentials API.
        mocker: The pytest mock fixture.
    """
    configuration = {"project_id": "example"}
    if target_principal is not None:
        configuration["target_principal"] = target_principal
    request = ServiceConnectorRequest(
        name="gcp-implicit",
        connector_type="gcp",
        auth_method="implicit",
    )
    request.validate_and_configure_resources(
        connector_type=GCPServiceConnector.get_type(),
        resource_types=GCP_RESOURCE_TYPE,
        configuration=configuration,
    )
    connector = GCPServiceConnector.from_model(request)
    connector.allow_implicit_auth_methods = True
    mocker.patch(
        "google.auth.default",
        return_value=(Credentials(token="source-token"), "server-project"),
    )
    expiry = datetime.now(timezone.utc) + timedelta(hours=1)
    iam_request = mocker.patch(
        "google.auth.transport.requests.Request.__call__",
        return_value=mocker.Mock(
            status=iam_status,
            data=json.dumps(
                {
                    "accessToken": "target-token",
                    "expireTime": expiry.strftime("%Y-%m-%dT%H:%M:%SZ"),
                }
                if iam_status == 200
                else {"error": {"message": "Permission denied"}}
            ).encode(),
        ),
    )

    if iam_status == 403:
        with pytest.raises(
            AuthorizationException,
            match="Failed to impersonate service account",
        ):
            connector.get_connector_client()
    else:
        client = connector.get_connector_client()
        assert isinstance(client.config, GCPOAuth2TokenConfig)
        expected_token = "target-token" if target_principal else "source-token"
        assert client.config.token.get_secret_value() == expected_token

    if target_principal is None:
        iam_request.assert_not_called()
    else:
        iam_request.assert_called_once()
        assert iam_request.call_args.kwargs["url"].endswith(
            f"/serviceAccounts/{target_principal}:generateAccessToken"
        )
        assert iam_request.call_args.kwargs["headers"]["authorization"] == (
            "Bearer source-token"
        )
