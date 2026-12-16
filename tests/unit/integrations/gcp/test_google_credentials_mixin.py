"""Server and client credential loading for Google stack components."""

from datetime import datetime, timezone
from uuid import uuid4

import pytest
from google.oauth2.credentials import Credentials
from pytest_mock import MockerFixture

from zenml.constants import (
    ENV_ZENML_SERVER,
    ENV_ZENML_SERVER_ALLOW_LOCAL_FILE_ACCESS,
)
from zenml.enums import StackComponentType
from zenml.exceptions import IllegalOperationError
from zenml.integrations.gcp.google_credentials_mixin import (
    GoogleCredentialsConfigMixin,
    GoogleCredentialsMixin,
)
from zenml.integrations.gcp.service_connectors import GCPServiceConnector


def _component(path: str | None) -> GoogleCredentialsMixin:
    """Build a component with no cached credentials.

    Args:
        path: Optional client-side credential file path.

    Returns:
        An unconnected Google component.
    """
    now = datetime.now(timezone.utc)
    return GoogleCredentialsMixin(
        name="fixture",
        id=uuid4(),
        type=StackComponentType.ORCHESTRATOR,
        flavor="vertex",
        user=uuid4(),
        created=now,
        updated=now,
        config=GoogleCredentialsConfigMixin(service_account_path=path),
    )


@pytest.mark.parametrize("allow_local", ["true", "false"])
def test_server_rejects_component_credential_path(
    monkeypatch: pytest.MonkeyPatch, mocker: MockerFixture, allow_local: str
) -> None:
    """Artifact store permissions never grant credential file access."""
    monkeypatch.setenv(ENV_ZENML_SERVER, "true")
    monkeypatch.setenv(ENV_ZENML_SERVER_ALLOW_LOCAL_FILE_ACCESS, allow_local)
    loader = mocker.patch("google.auth.load_credentials_from_file")
    default = mocker.patch("google.auth.default")
    with pytest.raises(
        IllegalOperationError, match="service_account_path"
    ) as error:
        _ = _component("private-fixture").gcp_project_id
    assert "private-fixture" not in str(error.value)
    loader.assert_not_called()
    default.assert_not_called()


def test_server_connector_precedence_and_default(
    mocker: MockerFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Server components use linked connectors first and allow deployment ADC."""
    monkeypatch.setenv(ENV_ZENML_SERVER, "true")
    loader = mocker.patch("google.auth.load_credentials_from_file")
    default = mocker.patch(
        "google.auth.default", return_value=(Credentials("dummy"), "adc")
    )
    assert _component(None).gcp_project_id == "adc"
    connector = mocker.Mock(spec=GCPServiceConnector)
    connector.connect.return_value = Credentials("dummy")
    connector.config = mocker.Mock(gcp_project_id="linked")
    mocker.patch.object(
        GoogleCredentialsMixin, "get_connector", return_value=connector
    )
    assert _component("unused").gcp_project_id == "linked"
    default.assert_called_once()
    loader.assert_not_called()


def test_client_file_loading(
    mocker: MockerFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Local file loading preserves the SDK's behavior."""
    monkeypatch.delenv(ENV_ZENML_SERVER, raising=False)
    loader = mocker.patch(
        "google.auth.load_credentials_from_file",
        return_value=(Credentials("dummy"), "client"),
    )
    assert _component("fixture.json").gcp_project_id == "client"
    loader.assert_called_once_with("fixture.json")
