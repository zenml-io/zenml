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
"""Tests for the REST ZenML store."""

from uuid import uuid4

import pytest
from pytest_mock import MockerFixture

from zenml.constants import ARTIFACT_VERSIONS, TRIGGERS, WEBHOOKS
from zenml.enums import ExecutionStatus, TriggerRunConcurrency
from zenml.models import WebhookTriggerUpdate
from zenml.zen_stores.rest_zen_store import (
    RestZenStore,
    RestZenStoreConfiguration,
)

SERVER_URL = "https://server.example"
SERVER_URL_WITH_SLASH = f"{SERVER_URL}/"


def test_get_run_status_reads_status_endpoint(mocker: MockerFixture) -> None:
    """The status endpoint returns a JSON string."""
    store = mocker.Mock()
    run_id = uuid4()
    store.get.return_value = "running"

    assert (
        RestZenStore.get_run_status(store, run_id) is ExecutionStatus.RUNNING
    )
    store.get.assert_called_once_with(f"/runs/{run_id}/status")


def test_rest_store_url_is_normalized_before_moving_credentials(
    mocker: MockerFixture,
) -> None:
    """Tests that REST store API tokens use the normalized server URL."""
    credentials_store = mocker.Mock()
    mocker.patch(
        "zenml.zen_stores.rest_zen_store.get_credentials_store",
        return_value=credentials_store,
    )

    config = RestZenStoreConfiguration(
        url=SERVER_URL_WITH_SLASH,
        api_token="test-api-token",
    )

    assert config.url == SERVER_URL
    credentials_store.set_bare_token.assert_called_once_with(
        SERVER_URL, "test-api-token"
    )


def test_delete_artifact_version_can_request_server_side_data_deletion(
    mocker: MockerFixture,
) -> None:
    """Tests forwarding artifact data deletion to the server."""
    store = mocker.Mock()
    artifact_version_id = uuid4()

    RestZenStore.delete_artifact_version_server_side(
        store,
        artifact_version_id=artifact_version_id,
        delete_from_artifact_store=True,
    )

    store._delete_resource.assert_called_once_with(
        resource_id=artifact_version_id,
        route=ARTIFACT_VERSIONS,
        params={
            "delete_metadata": True,
            "delete_from_artifact_store": True,
        },
    )


def test_delete_artifact_version_can_preserve_metadata(
    mocker: MockerFixture,
) -> None:
    """Tests requesting data deletion without metadata deletion."""
    store = mocker.Mock()
    artifact_version_id = uuid4()

    RestZenStore.delete_artifact_version_server_side(
        store,
        artifact_version_id=artifact_version_id,
        delete_metadata=False,
        delete_from_artifact_store=True,
    )

    store._delete_resource.assert_called_once_with(
        resource_id=artifact_version_id,
        route=ARTIFACT_VERSIONS,
        params={
            "delete_metadata": False,
            "delete_from_artifact_store": True,
        },
    )


def test_webhook_trigger_updates_use_full_serialization(
    mocker: MockerFixture,
) -> None:
    """Tests that webhook trigger PUT requests include the complete model."""
    store = mocker.Mock()
    trigger_id = uuid4()
    trigger_update = WebhookTriggerUpdate(
        name="webhook-trigger",
        active=True,
        concurrency=TriggerRunConcurrency.SKIP,
        configuration={"target_events": []},
    )
    store.put.return_value = {}

    with pytest.raises(ValueError, match="Bad response"):
        RestZenStore.update_trigger(
            store,
            trigger_id=trigger_id,
            trigger_update=trigger_update,
        )

    store.put.assert_called_once_with(
        f"{TRIGGERS}/{trigger_id}",
        body=trigger_update,
        params=None,
        exclude_unset=False,
    )


def test_get_raw_webhook_event_uses_delivery_query_parameter(
    mocker: MockerFixture,
) -> None:
    """Provider delivery IDs are not interpolated into URL path segments."""
    store = mocker.Mock()
    webhook_id = uuid4()
    store.get.return_value = {"body": {"message": "hello"}}

    result = RestZenStore.get_raw_webhook_event(
        store,
        webhook_id=webhook_id,
        delivery_id="provider/id:with,characters",
    )

    assert result == {"body": {"message": "hello"}}
    store.get.assert_called_once_with(
        f"{WEBHOOKS}/{webhook_id}/events/raw",
        params={"delivery_id": "provider/id:with,characters"},
    )


def test_explicit_request_key_survives_public_rest_transport(mocker):
    """Durable intent headers coexist with normal SDK request headers."""
    from types import MethodType

    from pydantic import BaseModel

    class Payload(BaseModel):
        name: str = "managed-model"

    store = mocker.Mock()
    store.url = SERVER_URL
    store.config.verify_ssl = True
    store.config.http_timeout = 30
    store._last_authenticated = None
    store._request = MethodType(RestZenStore._request, store)
    store.session.request.return_value.status_code = 202
    RestZenStore.post(
        store,
        "/managed-model-services",
        Payload(),
        headers={"idempotency-key": "stable-pipeline-intent"},
    )
    headers = store.session.request.call_args.kwargs["headers"]
    assert headers["Idempotency-Key"] == "stable-pipeline-intent"
    assert "X-Request-ID" in headers
