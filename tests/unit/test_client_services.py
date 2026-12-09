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
"""Tests for SDK service creation."""

from uuid import uuid4

import pytest
from pytest_mock import MockerFixture

from zenml.client import Client
from zenml.models.v2.misc.service import ServiceType
from zenml.services import DeploymentServiceConfig, ServiceConfig


@pytest.mark.parametrize(
    "field, in_config",
    [
        ("pipeline_run_id", False),
        ("model_deployer_id", True),
        ("previous_service_id", False),
    ],
)
def test_create_service_forwards_ids(
    clean_client: Client,
    mocker: MockerFixture,
    field: str,
    in_config: bool,
) -> None:
    """Tests that service IDs are sent to the store.

    Args:
        clean_client: Client backed by an isolated SQLite database.
        mocker: Fixture for observing the store create request.
        field: Service request field to check.
        in_config: Whether the ID is set on the service config.
    """
    create_service = mocker.patch.object(
        type(clean_client.zen_store), "create_service"
    )
    resource_id = uuid4()
    config_kwargs = {field: resource_id} if in_config else {}
    call_kwargs = {} if in_config else {field: resource_id}

    clean_client.create_service(
        config=ServiceConfig(name="service", **config_kwargs),
        service_type=ServiceType(
            type="model-serving", flavor="test", name="test"
        ),
        **call_kwargs,
    )

    service_request = create_service.call_args.args[-1]
    assert getattr(service_request, field) == resource_id


def test_create_service_stores_deployment_schemas(
    clean_client: Client,
) -> None:
    """Tests that deployment input and output schemas are stored.

    Args:
        clean_client: Client backed by an isolated SQLite database.
    """
    input_schema = {"type": "object", "properties": {"x": {"type": "number"}}}
    output_schema = {"type": "integer"}

    service = clean_client.create_service(
        config=DeploymentServiceConfig(
            name="service",
            input_schema=input_schema,
            output_schema=output_schema,
        ),
        service_type=ServiceType(
            type="model-serving", flavor="test", name="test"
        ),
    )

    config = clean_client.get_service(service.id).config
    assert config["input_schema"] == input_schema
    assert config["output_schema"] == output_schema
