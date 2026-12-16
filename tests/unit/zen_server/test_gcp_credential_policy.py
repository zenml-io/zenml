"""Credential validation through the server and its deployment-owned store."""

import json
from typing import Any

import pytest
from fastapi import FastAPI
from google.oauth2.credentials import Credentials
from httpx import ASGITransport, AsyncClient
from pytest_mock import MockerFixture

from zenml.client import Client
from zenml.constants import ENV_ZENML_SERVER
from zenml.integrations.gcp import GCP_RESOURCE_TYPE
from zenml.models import ServiceConnectorRequest, ServiceConnectorUpdate
from zenml.zen_server.auth import authorize
from zenml.zen_server.routers import service_connectors_endpoints


@pytest.fixture
def file_connector() -> ServiceConnectorRequest:
    """Return a synthetic connector valid only in the local SDK."""
    return ServiceConnectorRequest.model_validate(
        {
            "name": "fixture",
            "connector_type": "gcp",
            "auth_method": "external-account",
            "configuration": {
                "project_id": "test",
                "external_account_json": json.dumps(
                    {
                        "client_secret": "synthetic-input-secret",
                        "type": "external_account",
                        "subject_token_type": "urn:ietf:params:oauth:token-type:jwt",
                        "audience": "fixture",
                        "credential_source": {"file": "fixture.txt"},
                        "token_url": "https://sts.googleapis.com/v1/token",
                    }
                ),
            },
        }
    )


@pytest.mark.parametrize("saved_on_server", [False, True])
@pytest.mark.parametrize("generate_temporary_tokens", [False, True])
def test_server_stores_unverified_configurations_but_rejects_use(
    clean_client: Client,
    file_connector: ServiceConnectorRequest,
    monkeypatch: pytest.MonkeyPatch,
    mocker: MockerFixture,
    saved_on_server: bool,
    generate_temporary_tokens: bool,
) -> None:
    """Creation and updates stay schema-only, including unsafe stored credentials."""
    active_user = clean_client.active_user
    mocker.patch(
        "zenml.zen_server.auth.get_auth_context",
        return_value=mocker.Mock(user=active_user),
        create=True,
    )
    if saved_on_server:
        monkeypatch.setenv(ENV_ZENML_SERVER, "true")
    else:
        monkeypatch.delenv(ENV_ZENML_SERVER, raising=False)
    sdk = mocker.patch("google.auth.identity_pool.Credentials.from_info")
    outbound = mocker.patch("requests.Session.request")
    file_connector.configuration["generate_temporary_tokens"] = (
        generate_temporary_tokens
    )
    store = clean_client.zen_store
    saved = store.create_service_connector(
        file_connector.model_copy(deep=True)
    )
    monkeypatch.setenv(ENV_ZENML_SERVER, "true")
    monkeypatch.setenv("ZENML_ENABLE_IMPLICIT_AUTH_METHODS", "true")
    assert store.get_service_connector(saved.id).name == saved.name
    updated = store.update_service_connector(
        saved.id,
        ServiceConnectorUpdate(configuration=file_connector.configuration),
    )
    assert updated.id == saved.id
    with pytest.raises(
        ValueError, match="Unsupported Google credential source"
    ):
        store.verify_service_connector(saved.id)
    with pytest.raises(
        ValueError, match="Unsupported Google credential source"
    ):
        store.get_service_connector_client(
            saved.id, resource_type=GCP_RESOURCE_TYPE
        )
    sdk.assert_not_called()
    outbound.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
async def test_server_rejects_untrusted_source_before_io(
    clean_client: Client,
    file_connector: ServiceConnectorRequest,
    mocker: MockerFixture,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify an inert config against the actual connector endpoint and SQL store."""

    async def execute(
        func: Any, deduplicate: Any, *args: Any, **kwargs: Any
    ) -> Any:
        return func(*args, **kwargs)

    async def authorize_fixture() -> None:
        pass

    monkeypatch.setenv(ENV_ZENML_SERVER, "true")
    monkeypatch.setenv("ZENML_ENABLE_IMPLICIT_AUTH_METHODS", "true")
    monkeypatch.setenv(
        "ZENML_SERVER_JWT_SECRET_KEY", "synthetic-signing-secret"
    )
    monkeypatch.setenv(
        "ZENML_SERVER_PRO_OAUTH2_CLIENT_SECRET", "synthetic-oauth-secret"
    )
    mocker.patch.object(
        service_connectors_endpoints,
        "zen_store",
        return_value=clean_client.zen_store,
    )
    mocker.patch.object(
        service_connectors_endpoints, "verify_permission_for_model"
    )
    mocker.patch(
        "zenml.zen_server.utils.request_manager",
        return_value=mocker.Mock(execute=execute),
        create=True,
    )
    outbound = mocker.patch("requests.Session.request")
    sdk = mocker.patch("google.auth.identity_pool.Credentials.from_info")
    app = FastAPI()
    app.include_router(service_connectors_endpoints.router)
    app.dependency_overrides[authorize] = authorize_fixture
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/api/v1/service_connectors/verify",
            json=file_connector.model_dump(mode="json"),
        )
    assert response.status_code == 400
    assert "Unsupported Google credential source" in response.text
    for secret in (
        "synthetic-input-secret",
        "synthetic-signing-secret",
        "synthetic-oauth-secret",
    ):
        assert secret not in response.text
        assert secret not in caplog.text
    outbound.assert_not_called()
    sdk.assert_not_called()


def test_deployment_secrets_store_bootstrap(
    clean_client: Client,
    mocker: MockerFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Deployment-owned ADC works even when workspace implicit auth is disabled."""
    pytest.importorskip("google.cloud.secretmanager")
    from zenml.zen_stores.secrets_stores.gcp_secrets_store import (
        GCPSecretsStore,
        GCPSecretsStoreConfiguration,
    )

    monkeypatch.setenv(ENV_ZENML_SERVER, "true")
    monkeypatch.delenv("ZENML_ENABLE_IMPLICIT_AUTH_METHODS", raising=False)
    mocker.patch(
        "google.auth.default",
        return_value=(Credentials("fixture-token"), "example"),
    )
    sdk = mocker.patch(
        "zenml.zen_stores.secrets_stores.gcp_secrets_store.SecretManagerServiceClient"
    )
    store = GCPSecretsStore(
        zen_store=clean_client.zen_store,
        config=GCPSecretsStoreConfiguration(
            auth_method="implicit", auth_config={"project_id": "example"}
        ),
    )
    assert store.client is sdk.return_value
    sdk.assert_called_once()
