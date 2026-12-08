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

import json
import os
import tarfile
from typing import Any, Dict, List
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from botocore.exceptions import ClientError

from zenml.enums import ServiceState, StackComponentType
from zenml.integrations.aws.flavors import (
    SagemakerModelDeployerConfig,
    SagemakerModelDeployerFlavor,
)
from zenml.integrations.aws.model_deployers import SagemakerModelDeployer
from zenml.integrations.aws.services import (
    SagemakerDeploymentService,
    SagemakerServiceConfig,
)
from zenml.integrations.aws.steps import sagemaker_packagers


def _not_found_error() -> ClientError:
    return ClientError(
        {
            "Error": {
                "Code": "ValidationException",
                "Message": "Could not find endpoint.",
            }
        },
        "Describe",
    )


def _model_deployer() -> SagemakerModelDeployer:
    return SagemakerModelDeployer(
        name="sagemaker",
        id=uuid4(),
        config=SagemakerModelDeployerConfig(
            role="arn:aws:iam::123456789012:role/sagemaker",
            bucket="bucket",
        ),
        flavor="sagemaker",
        type=StackComponentType.MODEL_DEPLOYER,
        user=uuid4(),
        created="2026-01-01T00:00:00",
        updated="2026-01-01T00:00:00",
    )


def _service(
    client: MagicMock, **config_kwargs: Any
) -> SagemakerDeploymentService:
    config = SagemakerServiceConfig(
        model_name="model",
        image_uri="image",
        model_deployer_id=uuid4(),
        **config_kwargs,
    )
    service = SagemakerDeploymentService(uuid=uuid4(), config=config)
    model_deployer = MagicMock()
    model_deployer.config.role = "role"
    model_deployer.get_boto_session.return_value.client.return_value = client
    service._model_deployer = model_deployer
    return service


def test_sagemaker_model_deployer_flavor_attributes():
    """Tests the basic attributes of the SageMaker model deployer flavor."""
    flavor = SagemakerModelDeployerFlavor()
    assert flavor.type == StackComponentType.MODEL_DEPLOYER
    assert flavor.name == "sagemaker"


def test_endpoint_name_is_valid_sagemaker_name():
    """Tests that endpoint names are sanitized and truncated."""
    service = _service(MagicMock(), name="my_model.v2" * 10)

    assert len(service.endpoint_name) <= 54
    assert service.endpoint_name.endswith(
        str(service.config.model_deployer_id)[:8]
    )
    assert all(c.isalnum() or c == "-" for c in service.endpoint_name)


def test_endpoint_name_is_shared_by_services_of_a_model():
    """Tests that services of the same model and deployer share an endpoint."""
    service = _service(MagicMock())
    other_service = SagemakerDeploymentService(
        uuid=uuid4(),
        config=service.config.model_copy(
            update={"model_data_url": "s3://bucket/other.tar.gz"}
        ),
    )

    assert other_service.endpoint_name == service.endpoint_name


@pytest.mark.parametrize(
    "endpoint_status,expected_state",
    [
        ("InService", ServiceState.ACTIVE),
        ("Creating", ServiceState.PENDING_STARTUP),
        ("Updating", ServiceState.PENDING_STARTUP),
        ("Deleting", ServiceState.PENDING_SHUTDOWN),
        ("Failed", ServiceState.ERROR),
        ("OutOfService", ServiceState.ERROR),
    ],
)
def test_check_status_maps_endpoint_status(endpoint_status, expected_state):
    """Tests the mapping of endpoint statuses to service states."""
    client = MagicMock()
    client.describe_endpoint.return_value = {"EndpointStatus": endpoint_status}

    state, _ = _service(client).check_status()

    assert state == expected_state


def test_check_status_missing_endpoint_is_inactive():
    """Tests that a missing endpoint maps to an inactive service."""
    client = MagicMock()
    client.describe_endpoint.side_effect = _not_found_error()

    state, _ = _service(client).check_status()

    assert state == ServiceState.INACTIVE


def test_provision_creates_endpoint():
    """Tests that provisioning creates the model, endpoint config and endpoint."""
    client = MagicMock()
    client.describe_endpoint.side_effect = _not_found_error()
    service = _service(
        client,
        model_data_url="s3://bucket/model.tar.gz",
        environment={"KEY": "VALUE"},
    )

    service.provision()

    resource_name = client.create_model.call_args.kwargs["ModelName"]
    assert resource_name.startswith(f"{service.endpoint_name}-")
    assert len(resource_name) <= 63
    client.create_model.assert_called_once_with(
        ModelName=resource_name,
        PrimaryContainer={
            "Image": "image",
            "Environment": {"KEY": "VALUE"},
            "ModelDataUrl": "s3://bucket/model.tar.gz",
        },
        ExecutionRoleArn="role",
    )
    client.create_endpoint_config.assert_called_once()
    client.create_endpoint.assert_called_once_with(
        EndpointName=service.endpoint_name, EndpointConfigName=resource_name
    )
    client.update_endpoint.assert_not_called()


def test_provision_updates_existing_endpoint():
    """Tests that provisioning updates an existing endpoint in place."""
    client = MagicMock()
    client.describe_endpoint.return_value = {"EndpointStatus": "InService"}
    service = _service(client)

    service.provision()

    client.create_endpoint.assert_not_called()
    client.update_endpoint.assert_called_once_with(
        EndpointName=service.endpoint_name,
        EndpointConfigName=client.create_endpoint_config.call_args.kwargs[
            "EndpointConfigName"
        ],
    )


def test_provision_without_image_fails():
    """Tests that provisioning requires an image URI."""
    service = _service(MagicMock())
    service.config.image_uri = None

    with pytest.raises(ValueError):
        service.provision()


def test_deprovision_ignores_missing_endpoint():
    """Tests that deprovisioning a missing endpoint succeeds."""
    client = MagicMock()
    client.delete_endpoint.side_effect = _not_found_error()

    _service(client).deprovision()


def _resource_client(endpoint_name: str) -> MagicMock:
    client = MagicMock()
    pages = {
        "list_endpoint_configs": [
            {
                "EndpointConfigs": [
                    {"EndpointConfigName": f"{endpoint_name}-old"},
                    {"EndpointConfigName": f"{endpoint_name}-new"},
                    {"EndpointConfigName": f"other-{endpoint_name}-new"},
                ]
            }
        ],
        "list_models": [
            {
                "Models": [
                    {"ModelName": f"{endpoint_name}-old"},
                    {"ModelName": f"{endpoint_name}-new"},
                ]
            }
        ],
    }
    client.get_paginator.side_effect = lambda method: MagicMock(
        paginate=MagicMock(return_value=pages[method])
    )
    return client


def test_delete_endpoint_configs_and_models_keeps_active():
    """Tests that only inactive endpoint configs and models are deleted."""
    client = MagicMock()
    service = _service(client)
    name = service.endpoint_name
    resource_client = _resource_client(name)
    resource_client.describe_endpoint.return_value = {
        "EndpointStatus": "InService",
        "EndpointConfigName": f"{name}-new",
    }
    resource_client.describe_endpoint_config.return_value = {
        "ProductionVariants": [{"ModelName": f"{name}-new"}]
    }
    service.model_deployer.get_boto_session.return_value.client.return_value = resource_client

    service.delete_endpoint_configs_and_models(keep_active=True)

    resource_client.delete_endpoint_config.assert_called_once_with(
        EndpointConfigName=f"{name}-old"
    )
    resource_client.delete_model.assert_called_once_with(
        ModelName=f"{name}-old"
    )


def test_delete_endpoint_configs_and_models_waits_for_endpoint():
    """Tests that nothing is deleted while the endpoint is updating."""
    service = _service(MagicMock())
    resource_client = _resource_client(service.endpoint_name)
    resource_client.describe_endpoint.return_value = {
        "EndpointStatus": "Updating"
    }
    service.model_deployer.get_boto_session.return_value.client.return_value = resource_client

    service.delete_endpoint_configs_and_models(keep_active=True)

    resource_client.delete_endpoint_config.assert_not_called()
    resource_client.delete_model.assert_not_called()


def test_delete_endpoint_configs_and_models_deletes_all():
    """Tests that all endpoint configs and models of the endpoint are deleted."""
    service = _service(MagicMock())
    resource_client = _resource_client(service.endpoint_name)
    service.model_deployer.get_boto_session.return_value.client.return_value = resource_client

    service.delete_endpoint_configs_and_models()

    assert resource_client.delete_endpoint_config.call_count == 2
    assert resource_client.delete_model.call_count == 2


def test_get_logs_tail():
    """Tests that only the last log lines are returned."""
    client = MagicMock()
    events: List[Dict[str, Any]] = [
        {"timestamp": timestamp, "message": f"line {timestamp}"}
        for timestamp in (3, 1, 2)
    ]
    client.get_paginator.return_value.paginate.return_value = [
        {"events": events}
    ]

    logs = list(_service(client).get_logs(tail=2))

    assert logs == ["line 2", "line 3"]


def _existing_service(
    model_deployer: SagemakerModelDeployer,
    model_name: str = "model",
    **config_kwargs: Any,
) -> SagemakerDeploymentService:
    return SagemakerDeploymentService(
        uuid=uuid4(),
        config=SagemakerServiceConfig(
            model_name=model_name,
            image_uri="image",
            model_deployer_id=model_deployer.id,
            **config_kwargs,
        ),
    )


def test_deploy_model_replaces_services_of_the_endpoint():
    """Tests that a deployment replaces the services of the same endpoint."""
    model_deployer = _model_deployer()
    config = SagemakerServiceConfig(
        model_name="model", image_uri="image", model_data_url="s3://new"
    )
    existing_service = _existing_service(
        model_deployer, model_data_url="s3://old"
    )
    other_service = _existing_service(model_deployer, model_name="other")
    new_service = _existing_service(model_deployer)

    with (
        patch.object(
            SagemakerModelDeployer,
            "find_model_server",
            return_value=[existing_service, other_service],
        ),
        patch.object(
            SagemakerModelDeployer,
            "perform_deploy_model",
            return_value=new_service,
        ) as perform_deploy_model,
        patch(
            "zenml.integrations.aws.model_deployers.sagemaker_model_deployer.Client"
        ) as client,
        patch(
            "zenml.integrations.aws.model_deployers.sagemaker_model_deployer.get_model_version_id_if_exists",
            return_value=None,
        ),
    ):
        service = model_deployer.deploy_model(
            config, service_type=SagemakerDeploymentService.SERVICE_TYPE
        )

    deployed_config = perform_deploy_model.call_args.kwargs["config"]
    assert deployed_config.model_deployer_id == model_deployer.id
    assert config.model_deployer_id is None
    assert service is new_service
    client.return_value.delete_service.assert_called_once_with(
        existing_service.uuid
    )


def test_deploy_model_returns_service_with_same_config():
    """Tests that a deployment with an unchanged config is a no-op."""
    model_deployer = _model_deployer()
    existing_service = _existing_service(model_deployer)
    config = SagemakerServiceConfig(model_name="model", image_uri="image")

    with (
        patch.object(
            SagemakerModelDeployer,
            "find_model_server",
            return_value=[existing_service],
        ),
        patch.object(
            SagemakerModelDeployer, "perform_deploy_model"
        ) as perform_deploy_model,
    ):
        service = model_deployer.deploy_model(
            config, service_type=SagemakerDeploymentService.SERVICE_TYPE
        )

    assert service is existing_service
    perform_deploy_model.assert_not_called()


def test_deploy_model_links_service_to_pipeline_run():
    """Tests that a deployment inside a step links the current run."""
    model_deployer = _model_deployer()
    config = SagemakerServiceConfig(model_name="model", image_uri="image")
    step_context = MagicMock()

    with (
        patch.object(
            SagemakerModelDeployer, "find_model_server", return_value=[]
        ),
        patch.object(
            SagemakerModelDeployer,
            "perform_deploy_model",
            return_value=_existing_service(model_deployer),
        ),
        patch(
            "zenml.integrations.aws.model_deployers.sagemaker_model_deployer.Client"
        ) as client,
        patch(
            "zenml.integrations.aws.model_deployers.sagemaker_model_deployer.get_model_version_id_if_exists",
            return_value=None,
        ),
        patch(
            "zenml.steps.step_context.StepContext.get",
            return_value=step_context,
        ),
    ):
        model_deployer.deploy_model(
            config, service_type=SagemakerDeploymentService.SERVICE_TYPE
        )

    create_service = client.return_value.create_service
    assert (
        create_service.call_args.kwargs["pipeline_run_id"]
        == step_context.pipeline_run.id
    )


def test_upload_model_archive_layout(tmp_path):
    """Tests that the archive contains the directory contents at its root."""
    (tmp_path / "model.joblib").write_text("model")
    (tmp_path / "code").mkdir()
    (tmp_path / "code" / "inference.py").write_text("script")
    model_deployer = _model_deployer()
    archive_members: List[str] = []

    def _upload_data(path: str, key_prefix: str) -> str:
        with tarfile.open(path, "r:gz") as tar:
            archive_members.extend(tar.getnames())
        return f"s3://bucket/{key_prefix}/{os.path.basename(path)}"

    with (
        patch.object(SagemakerModelDeployer, "get_boto_session"),
        patch("sagemaker.session.Session") as session,
    ):
        session.return_value.upload_data.side_effect = _upload_data
        model_data_url = model_deployer.upload_model_archive(str(tmp_path))

    assert model_data_url.startswith("s3://bucket/zenml-sagemaker-models/")
    assert model_data_url.endswith("/model.tar.gz")
    assert sorted(archive_members) == [
        "code",
        "code/inference.py",
        "model.joblib",
    ]


def test_sklearn_packager_step_archive_contents():
    """Tests the archive contents of the scikit-learn packager step."""
    from sklearn.linear_model import LinearRegression

    model_deployer = MagicMock()
    archive_files: List[str] = []

    def _upload_model_archive(directory: str) -> str:
        for root, _, files in os.walk(directory):
            archive_files.extend(
                os.path.relpath(os.path.join(root, f), directory)
                for f in files
            )
        return "s3://bucket/model.tar.gz"

    model_deployer.upload_model_archive.side_effect = _upload_model_archive

    with (
        patch.object(
            SagemakerModelDeployer,
            "get_active_model_deployer",
            return_value=model_deployer,
        ),
        patch.object(
            sagemaker_packagers,
            "get_image_uri",
            return_value="image",
        ),
    ):
        model_data_url, image_uri, environment = (
            sagemaker_packagers.sagemaker_sklearn_packager_step.entrypoint(
                LinearRegression()
            )
        )

    assert model_data_url == "s3://bucket/model.tar.gz"
    assert image_uri == "image"
    assert environment == {
        "SAGEMAKER_PROGRAM": "inference.py",
        "SAGEMAKER_SUBMIT_DIRECTORY": "/opt/ml/model/code",
    }
    assert sorted(archive_files) == [
        os.path.join("code", "inference.py"),
        "model.joblib",
    ]


def test_get_image_uri_matches_framework_version():
    """Tests that the image matches the framework version."""
    sklearn_image_uri = sagemaker_packagers.get_image_uri(
        framework="sklearn", framework_version="1.2.2", region="us-east-1"
    )
    xgboost_image_uri = sagemaker_packagers.get_image_uri(
        framework="xgboost", framework_version="1.7.6", region="us-east-1"
    )

    assert sklearn_image_uri.endswith("/sagemaker-scikit-learn:1.2-1-cpu-py3")
    assert xgboost_image_uri.endswith("/sagemaker-xgboost:1.7-1")


def test_get_image_uri_unsupported_version():
    """Tests that an unsupported framework version fails."""
    with pytest.raises(RuntimeError):
        sagemaker_packagers.get_image_uri(
            framework="sklearn", framework_version="0.1.0", region="us-east-1"
        )


def _package_xgboost_model(model: Any) -> List[Any]:
    """Package an XGBoost model and predict with its inference script."""
    import importlib.util

    model_deployer = MagicMock()
    predictions: List[Any] = []

    def _upload_model_archive(directory: str) -> str:
        spec = importlib.util.spec_from_file_location(
            "inference", os.path.join(directory, "code", "inference.py")
        )
        assert spec and spec.loader
        inference = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(inference)

        loaded_model = inference.model_fn(directory)
        data = inference.input_fn("[[5.1, 3.5, 1.4, 0.2]]", "application/json")
        prediction = inference.predict_fn(data, loaded_model)
        predictions.append(json.loads(inference.output_fn(prediction, None)))
        return "s3://bucket/model.tar.gz"

    model_deployer.upload_model_archive.side_effect = _upload_model_archive

    with (
        patch.object(
            SagemakerModelDeployer,
            "get_active_model_deployer",
            return_value=model_deployer,
        ),
        patch.object(
            sagemaker_packagers, "get_image_uri", return_value="image"
        ),
    ):
        model_data_url, image_uri, environment = (
            sagemaker_packagers.sagemaker_xgboost_packager_step.entrypoint(
                model
            )
        )

    assert model_data_url == "s3://bucket/model.tar.gz"
    assert image_uri == "image"
    assert environment == {
        "SAGEMAKER_PROGRAM": "inference.py",
        "SAGEMAKER_SUBMIT_DIRECTORY": "/opt/ml/model/code",
    }
    return predictions


def test_xgboost_packager_step_sklearn_estimator():
    """Tests that a packaged XGBoost estimator predicts class labels."""
    xgboost = pytest.importorskip("xgboost")
    from sklearn.datasets import load_iris

    X, y = load_iris(return_X_y=True)
    model = xgboost.XGBClassifier(n_estimators=2).fit(X, y)

    assert _package_xgboost_model(model) == [[0]]


def test_xgboost_packager_step_booster():
    """Tests that a packaged XGBoost booster predicts probabilities."""
    xgboost = pytest.importorskip("xgboost")
    from sklearn.datasets import load_iris

    X, y = load_iris(return_X_y=True)
    booster = xgboost.train(
        {"objective": "multi:softprob", "num_class": 3},
        xgboost.DMatrix(X, label=y),
        num_boost_round=2,
    )

    predictions = _package_xgboost_model(booster)

    assert len(predictions[0]) == 1
    assert len(predictions[0][0]) == 3


def test_xgboost_packager_step_unsupported_model():
    """Tests that a non-XGBoost model fails."""
    pytest.importorskip("xgboost")

    with pytest.raises(TypeError):
        sagemaker_packagers.sagemaker_xgboost_packager_step.entrypoint(
            object()
        )
