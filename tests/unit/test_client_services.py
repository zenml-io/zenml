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

from pytest_mock import MockerFixture

from zenml.client import Client
from zenml.models.v2.misc.service import ServiceType
from zenml.services import DeploymentServiceConfig, ServiceConfig


def test_create_service_forwards_pipeline_run_id(
    clean_client: Client, mocker: MockerFixture
) -> None:
    """Tests that the pipeline run ID is sent to the store.

    Args:
        clean_client: Client backed by an isolated SQLite database.
        mocker: Fixture for observing the store create request.
    """
    create_service = mocker.patch.object(
        type(clean_client.zen_store), "create_service"
    )
    pipeline_run_id = uuid4()

    clean_client.create_service(
        config=ServiceConfig(name="service"),
        service_type=ServiceType(
            type="model-serving", flavor="test", name="test"
        ),
        pipeline_run_id=pipeline_run_id,
    )

    service_request = create_service.call_args.args[-1]
    assert service_request.pipeline_run_id == pipeline_run_id


def test_create_service_forwards_model_deployer_id(
    clean_client: Client, mocker: MockerFixture
) -> None:
    """Tests that the model deployer ID is sent to the store.

    Args:
        clean_client: Client backed by an isolated SQLite database.
        mocker: Fixture for observing the store create request.
    """
    create_service = mocker.patch.object(
        type(clean_client.zen_store), "create_service"
    )
    model_deployer_id = uuid4()

    clean_client.create_service(
        config=ServiceConfig(
            name="service", model_deployer_id=model_deployer_id
        ),
        service_type=ServiceType(
            type="model-serving", flavor="test", name="test"
        ),
    )

    service_request = create_service.call_args.args[-1]
    assert service_request.model_deployer_id == model_deployer_id


def test_create_service_forwards_previous_service_id(
    clean_client: Client, mocker: MockerFixture
) -> None:
    """Tests that the previous service ID is sent to the store.

    Args:
        clean_client: Client backed by an isolated SQLite database.
        mocker: Fixture for observing the store create request.
    """
    create_service = mocker.patch.object(
        type(clean_client.zen_store), "create_service"
    )
    previous_service_id = uuid4()

    clean_client.create_service(
        config=ServiceConfig(name="service"),
        service_type=ServiceType(
            type="model-serving", flavor="test", name="test"
        ),
        previous_service_id=previous_service_id,
    )

    service_request = create_service.call_args.args[-1]
    assert service_request.previous_service_id == previous_service_id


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
