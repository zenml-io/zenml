"""Tests for GCP service connector authentication."""

import base64
import json
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from google.oauth2.credentials import Credentials
from pydantic import SecretStr
from pytest_mock import MockerFixture

from zenml.constants import ENV_ZENML_SERVER
from zenml.exceptions import AuthorizationException
from zenml.integrations.gcp import GCP_RESOURCE_TYPE
from zenml.integrations.gcp.service_connectors.credential_validation import (
    validate_google_credentials,
)
from zenml.integrations.gcp.service_connectors.gcp_service_connector import (
    GCPExternalAccountConfig,
    GCPOAuth2TokenConfig,
    GCPServiceAccountConfig,
    GCPServiceConnector,
    GCPUserAccountConfig,
)
from zenml.models import ServiceConnectorRequest, ServiceConnectorUpdate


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
            match="Could not fetch GCP OAuth2 token",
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


@pytest.fixture
def federation() -> dict[str, Any]:
    """Return a synthetic Azure workload identity configuration."""
    return {
        "type": "external_account",
        "audience": "//iam.googleapis.com/projects/123/locations/global/workloadIdentityPools/pool/providers/provider",
        "token_url": "https://sts.googleapis.com/v1/token",
        "subject_token_type": "urn:ietf:params:oauth:token-type:jwt",
        "service_account_impersonation_url": "https://iamcredentials.googleapis.com/v1/projects/-/serviceAccounts/runner@example.iam.gserviceaccount.com:generateAccessToken",
        "credential_source": {
            "url": "http://169.254.169.254/metadata/identity/oauth2/token?api-version=2018-02-01&resource=api%3A%2F%2Fexample",
            "headers": {"Metadata": "True"},
            "format": {
                "type": "json",
                "subject_token_field_name": "access_token",
            },
        },
    }


def test_aws_optional_endpoints(
    monkeypatch: pytest.MonkeyPatch, federation: dict[str, Any]
) -> None:
    """AWS credentials supplied by the environment need no metadata URLs."""
    monkeypatch.setenv(ENV_ZENML_SERVER, "true")
    federation["subject_token_type"] = (
        "urn:ietf:params:aws:token-type:aws4_request"
    )
    federation["credential_source"] = {"environment_id": "aws1"}
    assert (
        validate_google_credentials(json.dumps(federation), "external_account")
        == federation
    )

    for field in (
        "region_url",
        "url",
        "regional_cred_verification_url",
        "imdsv2_session_token_url",
    ):
        for value in (None, "https://other.invalid/"):
            federation["credential_source"] = {
                "environment_id": "aws1",
                field: value,
            }
            with pytest.raises(ValueError, match="credential source"):
                validate_google_credentials(
                    json.dumps(federation), "external_account"
                )


@pytest.mark.parametrize(
    "query", ["", "?api-version=2018-02-01", "?resource=example"]
)
def test_optional_azure_fields(
    monkeypatch: pytest.MonkeyPatch, federation: dict[str, Any], query: str
) -> None:
    """Leave missing Azure parameters to the SDK without adding defaults."""
    monkeypatch.setenv(ENV_ZENML_SERVER, "true")
    source = federation["credential_source"]
    source["url"] = (
        "http://169.254.169.254/metadata/identity/oauth2/token" + query
    )
    del source["headers"]
    assert (
        validate_google_credentials(json.dumps(federation), "external_account")
        == federation
    )
    source["headers"] = {}
    assert (
        validate_google_credentials(json.dumps(federation), "external_account")
        == federation
    )


@pytest.mark.parametrize(
    "headers", [None, {"Metadata": None}, {"Metadata": "false"}]
)
def test_invalid_azure_headers(
    monkeypatch: pytest.MonkeyPatch,
    federation: dict[str, Any],
    headers: dict[str, Any] | None,
) -> None:
    """Omission does not allow null or invalid metadata headers."""
    monkeypatch.setenv(ENV_ZENML_SERVER, "true")
    federation["credential_source"]["headers"] = headers
    with pytest.raises(ValueError, match="credential source"):
        validate_google_credentials(json.dumps(federation), "external_account")


def test_numeric_impersonation_without_audience(
    monkeypatch: pytest.MonkeyPatch, federation: dict[str, Any]
) -> None:
    """Allow a numeric service account ID and leave audience presence to Google."""
    monkeypatch.setenv(ENV_ZENML_SERVER, "true")
    del federation["audience"]
    federation["service_account_impersonation_url"] = (
        "https://iamcredentials.googleapis.com/v1/projects/-/serviceAccounts/"
        "123456789012345678901:generateAccessToken"
    )
    assert (
        validate_google_credentials(json.dumps(federation), "external_account")
        == federation
    )


@pytest.mark.parametrize("encoding", ["json", "base64", "dict"])
@pytest.mark.parametrize("provider", ["aws", "azure"])
def test_provider_federation(
    monkeypatch: pytest.MonkeyPatch,
    mocker: MockerFixture,
    federation: dict[str, Any],
    encoding: str,
    provider: str,
) -> None:
    """Provider-generated credentials still reach the SDK and issue short-lived tokens."""
    monkeypatch.setenv(ENV_ZENML_SERVER, "true")
    if provider == "aws":
        federation["subject_token_type"] = (
            "urn:ietf:params:aws:token-type:aws4_request"
        )
        federation["token_url"] = (
            "https://sts.us-central1.rep.googleapis.com/v1/token"
        )
        federation["credential_source"] = {
            "environment_id": "aws1",
            "region_url": "http://169.254.169.254/latest/meta-data/placement/availability-zone",
            "url": "http://169.254.169.254/latest/meta-data/iam/security-credentials",
            "imdsv2_session_token_url": "http://169.254.169.254/latest/api/token",
            "regional_cred_verification_url": "https://sts.{region}.amazonaws.com?Action=GetCallerIdentity&Version=2011-06-15",
        }

    value: Any = federation
    if encoding != "dict":
        value = json.dumps(value)
    if encoding == "base64":
        value = base64.b64encode(value.encode()).decode()
    if encoding == "dict":
        # Dictionary normalization belongs to the authentication config model.
        config = GCPExternalAccountConfig(
            project_id="example", external_account_json=value
        )
        value = config.external_account_json.get_secret_value()
    request = ServiceConnectorRequest(
        name="test", connector_type="gcp", auth_method="external-account"
    )
    assert (
        validate_google_credentials(json.dumps(federation), "external_account")
        == federation
    )
    request.validate_and_configure_resources(
        connector_type=GCPServiceConnector.get_type(),
        resource_types=GCP_RESOURCE_TYPE,
        configuration={
            "project_id": "example",
            "external_account_json": value,
        },
    )
    assert "external_account_json" in request.configuration.secrets
    connector = GCPServiceConnector.from_model(request)
    connector.allow_implicit_auth_methods = True
    outbound = mocker.patch(
        "requests.Session.request", side_effect=AssertionError
    )
    sdk_module = "aws" if provider == "aws" else "identity_pool"
    mocker.patch(
        "google.auth.external_account.Credentials.get_project_id",
        return_value="example",
    )
    refresh = mocker.patch(
        f"google.auth.{sdk_module}.Credentials.refresh", autospec=True
    )

    def supply_token(credentials: Any, request: Any) -> None:
        credentials.token = "temporary"
        credentials.expiry = datetime.now(timezone.utc).replace(
            tzinfo=None
        ) + timedelta(hours=1)

    refresh.side_effect = supply_token
    client = connector.get_connector_client()
    assert isinstance(client.config, GCPOAuth2TokenConfig)
    assert client.config.token.get_secret_value() == "temporary"
    refresh.assert_called_once()
    outbound.assert_not_called()
    if provider == "aws":
        federation["credential_source"]["region_url"] = (
            "https://other.invalid/"
        )
    else:
        federation["credential_source"]["headers"]["Other"] = "unexpected"
    assert isinstance(connector.config, GCPExternalAccountConfig)
    connector.config.external_account_json = SecretStr(json.dumps(federation))
    with pytest.raises(ValueError, match="credential source"):
        connector.get_connector_client()
    refresh.assert_called_once()


@pytest.mark.parametrize(
    "source",
    [{"file": "fixture.txt"}, {"url": "https://example.invalid/oidc"}],
)
def test_client_federation_sources(
    monkeypatch: pytest.MonkeyPatch,
    federation: dict[str, Any],
    source: dict[str, str],
) -> None:
    """Local identity pool configurations still accept file or URL sources."""
    monkeypatch.delenv(ENV_ZENML_SERVER, raising=False)
    federation["credential_source"] = source
    federation["token_url"] = "https://example.invalid/token"
    config = GCPExternalAccountConfig.model_validate(
        {
            "external_account_json": federation,
            "project_id": "example",
        }
    )
    assert (
        json.loads(config.external_account_json.get_secret_value())
        == federation
    )
    assert (
        validate_google_credentials(
            config.external_account_json.get_secret_value(), "external_account"
        )
        == federation
    )


@pytest.mark.parametrize(
    "overrides",
    [
        {"token_url": "https://other.invalid/token"},
        {"token_info_url": "https://other.invalid/info"},
        {"service_account_impersonation_url": "https://other.invalid/iam"},
        {
            "service_account_impersonation_url": "https://iamcredentials.googleapis.com/v1/projects/-/serviceAccounts/123abc:generateAccessToken"
        },
        {"universe_domain": "other.invalid"},
        {"credential_source": {"file": "fixture.txt"}},
        {"credential_source": {"executable": {"command": "unused"}}},
        {"credential_source": {"url": "https://other.invalid/token"}},
        {"credential_source": {"certificate": {}}},
        {"credential_source": {"environment_id": "aws1"}},
        {"subject_token_type": "urn:ietf:params:aws:token-type:aws4_request"},
        {"token_info_url": None},
        {"service_account_impersonation_url": None},
        {"token_url": "https://sts.googleapis.com/v1/token\n"},
        {"token_url": ["https://sts.googleapis.com/v1/token"]},
        {"audience": 123},
        {"audience": None},
        {"audience": ""},
        {"universe_domain": None},
        {"unknown_option": "fixture"},
    ],
)
def test_unverified_federation_saved_but_rejected_on_use(
    federation: dict[str, Any],
    overrides: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    mocker: MockerFixture,
) -> None:
    """Schema-valid inputs may be stored, but authentication rejects unsafe sources."""
    monkeypatch.setenv(ENV_ZENML_SERVER, "true")
    monkeypatch.setenv("ZENML_ENABLE_IMPLICIT_AUTH_METHODS", "true")
    loader = mocker.patch("google.auth.identity_pool.Credentials.from_info")
    session = mocker.patch("requests.Session.request")
    fixture = json.dumps(
        {"client_secret": "fixture-secret", **federation, **overrides}
    )
    configuration = {"external_account_json": fixture, "project_id": "example"}
    request = ServiceConnectorRequest(
        name="test", connector_type="gcp", auth_method="external-account"
    )
    for model in (
        request,
        ServiceConnectorUpdate(auth_method="external-account"),
    ):
        model.validate_and_configure_resources(
            connector_type=GCPServiceConnector.get_type(),
            resource_types=GCP_RESOURCE_TYPE,
            configuration=configuration,
        )
        assert model.configuration.plain["external_account_json"] == fixture
    persisted_connector = GCPServiceConnector.from_model(request)
    with pytest.raises(ValueError) as error:
        persisted_connector.get_connector_client()
    assert "fixture-secret" not in str(error.value)
    # Represent credentials loaded before the server applied its current policy.
    config = GCPExternalAccountConfig.model_validate(
        {
            "external_account_json": json.dumps(federation),
            "project_id": "example",
            "generate_temporary_tokens": False,
        }
    )
    config.external_account_json = SecretStr(fixture)
    connector = GCPServiceConnector(
        auth_method="external-account",
        config=config,
        resource_type=GCP_RESOURCE_TYPE,
    )
    with pytest.raises(ValueError):
        connector.get_connector_client()
    loader.assert_not_called()
    session.assert_not_called()


@pytest.mark.parametrize(
    "query",
    [
        "api-version=2018-02-01&resource=",
        "api-version=2018-02-01&resource=one&resource=two",
        "api-version=2018-02-01&api-version=2018-02-01&resource=one",
        "api-version=invalid&resource=one",
        "api-version=2018-02-01&resource=one&extra=value",
    ],
)
def test_azure_metadata_query_policy(
    federation: dict[str, Any],
    query: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reject blank, repeated, and unsupported Azure query parameters."""
    monkeypatch.setenv(ENV_ZENML_SERVER, "true")
    federation["credential_source"]["url"] = (
        "http://169.254.169.254/metadata/identity/oauth2/token?" + query
    )
    with pytest.raises(ValueError, match="credential source"):
        validate_google_credentials(json.dumps(federation), "external_account")


@pytest.mark.parametrize("account", ["service_account", "authorized_user"])
def test_oauth_endpoint_validation(
    account: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Accept standard credentials and reject alternate exchange destinations."""
    data = {
        "type": account,
        "client_id": "test",
        "token_uri": "https://oauth2.googleapis.com/token",
    }
    if account == "service_account":
        data.update(
            dict.fromkeys(
                [
                    "project_id",
                    "private_key_id",
                    "private_key",
                    "client_email",
                    "auth_uri",
                    "auth_provider_x509_cert_url",
                    "client_x509_cert_url",
                ],
                "fixture",
            )
        )
        config_class = GCPServiceAccountConfig
        field = "service_account_json"
    else:
        data.update(refresh_token="fixture", client_secret="fixture")
        config_class = GCPUserAccountConfig
        field = "user_account_json"
    monkeypatch.setenv(ENV_ZENML_SERVER, "true")
    validate_google_credentials(json.dumps(data), account)
    data["token_uri"] = "https://other.invalid/token"
    config = config_class.model_validate(
        {field: data, "project_id": "example"}
    )
    connector = GCPServiceConnector(
        config=config,
        auth_method="service-account"
        if account == "service_account"
        else "user-account",
        resource_type=GCP_RESOURCE_TYPE,
    )
    with pytest.raises(ValueError, match="token URI"):
        connector.get_connector_client()
