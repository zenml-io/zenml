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
from types import SimpleNamespace
from typing import Any, Dict, List, Tuple
from unittest.mock import MagicMock, patch
from uuid import UUID, uuid4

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
from zenml.integrations.aws.steps import (
    sagemaker_deployer,
    sagemaker_packagers,
)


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


def _model_deployer(**config_kwargs: Any) -> SagemakerModelDeployer:
    return SagemakerModelDeployer(
        name="sagemaker",
        id=uuid4(),
        config=SagemakerModelDeployerConfig(
            role="arn:aws:iam::123456789012:role/sagemaker",
            bucket="bucket",
            **config_kwargs,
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


def test_service_uses_stored_model_deployer():
    """Tests that a service uses the model deployer that deployed it."""
    service = SagemakerDeploymentService(
        uuid=uuid4(), config=SagemakerServiceConfig(model_name="model")
    )
    model_deployer = _model_deployer()

    with (
        patch(
            "zenml.integrations.aws.services.sagemaker_deployment.Client"
        ) as client,
        patch(
            "zenml.integrations.aws.services.sagemaker_deployment.StackComponent.from_model",
            return_value=model_deployer,
        ),
        patch.object(
            SagemakerModelDeployer, "get_active_model_deployer"
        ) as get_active_model_deployer,
    ):
        client.return_value.get_service.return_value.model_deployer_id = (
            model_deployer.id
        )
        assert service.model_deployer is model_deployer

    get_component = client.return_value.get_stack_component
    assert (
        get_component.call_args.kwargs["name_id_or_prefix"]
        == model_deployer.id
    )
    get_active_model_deployer.assert_not_called()


def test_service_without_stored_model_deployer_uses_active_stack():
    """Tests that a service falls back to the active model deployer."""
    service = SagemakerDeploymentService(
        uuid=uuid4(), config=SagemakerServiceConfig(model_name="model")
    )
    model_deployer = _model_deployer()

    with (
        patch(
            "zenml.integrations.aws.services.sagemaker_deployment.Client"
        ) as client,
        patch.object(
            SagemakerModelDeployer,
            "get_active_model_deployer",
            return_value=model_deployer,
        ),
    ):
        client.return_value.get_service.return_value.model_deployer_id = None
        assert service.model_deployer is model_deployer


def test_resource_name_is_unique_per_service():
    """Tests that each service of an endpoint owns its resources."""
    service = _service(MagicMock())
    other_service = SagemakerDeploymentService(
        uuid=uuid4(), config=service.config
    )

    assert service.resource_name.startswith(f"{service.endpoint_name}-")
    assert len(service.resource_name) <= 63
    assert service.resource_name != other_service.resource_name


@pytest.mark.parametrize(
    "endpoint_status,expected_state",
    [
        ("InService", ServiceState.ACTIVE),
        ("Creating", ServiceState.PENDING_STARTUP),
        ("Updating", ServiceState.ACTIVE),
        ("SystemUpdating", ServiceState.ACTIVE),
        ("RollingBack", ServiceState.ACTIVE),
        ("Deleting", ServiceState.PENDING_SHUTDOWN),
        ("Failed", ServiceState.ERROR),
        ("OutOfService", ServiceState.ERROR),
    ],
)
def test_check_status_maps_endpoint_status(endpoint_status, expected_state):
    """Tests the mapping of endpoint statuses to service states."""
    client = MagicMock()
    service = _service(client)
    client.describe_endpoint.return_value = {
        "EndpointStatus": endpoint_status,
        "EndpointConfigName": service.resource_name,
    }

    state, _ = service.check_status()

    assert state == expected_state


def test_check_status_missing_endpoint_is_inactive():
    """Tests that a missing endpoint maps to an inactive service."""
    client = MagicMock()
    client.describe_endpoint.side_effect = _not_found_error()

    state, _ = _service(client).check_status()

    assert state == ServiceState.INACTIVE


def test_check_status_endpoint_of_other_service_is_inactive():
    """Tests that a service is inactive while the endpoint uses another service."""
    client = MagicMock()
    client.describe_endpoint.return_value = {
        "EndpointStatus": "InService",
        "EndpointConfigName": "other",
    }

    state, _ = _service(client).check_status()

    assert state == ServiceState.INACTIVE


def test_check_status_while_endpoint_switches_to_service():
    """Tests that a service is starting while the endpoint switches to it."""
    client = MagicMock()
    service = _service(client)
    client.describe_endpoint.return_value = {
        "EndpointStatus": "Updating",
        "EndpointConfigName": "other",
        "PendingDeploymentSummary": {
            "EndpointConfigName": service.resource_name
        },
    }

    state, _ = service.check_status()

    assert state == ServiceState.PENDING_STARTUP


def test_check_status_while_endpoint_switches_away():
    """Tests that a service is active until the endpoint switches away from it."""
    client = MagicMock()
    service = _service(client)
    client.describe_endpoint.return_value = {
        "EndpointStatus": "Updating",
        "EndpointConfigName": service.resource_name,
        "PendingDeploymentSummary": {"EndpointConfigName": "other"},
    }

    state, _ = service.check_status()

    assert state == ServiceState.ACTIVE


def test_provision_creates_endpoint():
    """Tests that provisioning creates the model, endpoint config and endpoint."""
    client = MagicMock()
    client.describe_model.side_effect = _not_found_error()
    client.describe_endpoint_config.side_effect = _not_found_error()
    client.describe_endpoint.side_effect = _not_found_error()
    service = _service(
        client,
        model_data_url="s3://bucket/model.tar.gz",
        environment={"KEY": "VALUE"},
    )

    service.provision()

    client.create_model.assert_called_once_with(
        ModelName=service.resource_name,
        PrimaryContainer={
            "Image": "image",
            "Environment": {"KEY": "VALUE"},
            "ModelDataUrl": "s3://bucket/model.tar.gz",
        },
        ExecutionRoleArn="role",
    )
    client.create_endpoint_config.assert_called_once()
    client.create_endpoint.assert_called_once_with(
        EndpointName=service.endpoint_name,
        EndpointConfigName=service.resource_name,
    )
    client.update_endpoint.assert_not_called()


def test_provision_switches_endpoint_to_existing_resources():
    """Tests that provisioning switches the endpoint to the existing resources of the service."""
    client = MagicMock()
    client.describe_endpoint.return_value = {
        "EndpointStatus": "InService",
        "EndpointConfigName": "other",
    }
    service = _service(client)

    service.provision()

    client.create_model.assert_not_called()
    client.create_endpoint_config.assert_not_called()
    client.create_endpoint.assert_not_called()
    client.update_endpoint.assert_called_once_with(
        EndpointName=service.endpoint_name,
        EndpointConfigName=service.resource_name,
    )


def test_provision_keeps_endpoint_of_service():
    """Tests that provisioning does not update an endpoint that uses the service."""
    client = MagicMock()
    service = _service(client)
    client.describe_endpoint.return_value = {
        "EndpointStatus": "InService",
        "EndpointConfigName": service.resource_name,
    }

    service.provision()

    client.create_endpoint.assert_not_called()
    client.update_endpoint.assert_not_called()


def test_provision_without_image_fails():
    """Tests that provisioning requires an image URI."""
    service = _service(MagicMock())
    service.config.image_uri = None

    with pytest.raises(ValueError):
        service.provision()


def test_deprovision_ignores_missing_endpoint():
    """Tests that deprovisioning a missing endpoint succeeds."""
    client = MagicMock()
    client.describe_endpoint.side_effect = _not_found_error()

    _service(client).deprovision()

    client.delete_endpoint.assert_not_called()


def test_deprovision_deletes_endpoint_of_service():
    """Tests that deprovisioning deletes an endpoint that uses the service."""
    client = MagicMock()
    service = _service(client)
    client.describe_endpoint.return_value = {
        "EndpointStatus": "InService",
        "EndpointConfigName": service.resource_name,
    }

    service.deprovision()

    client.delete_endpoint.assert_called_once_with(
        EndpointName=service.endpoint_name
    )


def test_deprovision_keeps_endpoint_of_other_service():
    """Tests that deprovisioning keeps an endpoint that uses another service."""
    client = MagicMock()
    client.describe_endpoint.return_value = {
        "EndpointStatus": "InService",
        "EndpointConfigName": "other",
    }

    _service(client).deprovision()

    client.delete_endpoint.assert_not_called()


def test_delete_resources():
    """Tests that only the model and endpoint config of the service are deleted."""
    client = MagicMock()
    service = _service(client)

    service.delete_resources()

    client.delete_endpoint_config.assert_called_once_with(
        EndpointConfigName=service.resource_name
    )
    client.delete_model.assert_called_once_with(
        ModelName=service.resource_name
    )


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
            **{
                "model_name": model_name,
                "image_uri": "image",
                "instance_type": "ml.m5.large",
                "initial_instance_count": 1,
                **config_kwargs,
            }
        ),
    )


def _perform_deploy_model(
    model_deployer: SagemakerModelDeployer, **kwargs: Any
) -> SagemakerDeploymentService:
    with (
        patch.object(SagemakerDeploymentService, "start"),
        patch(
            "zenml.integrations.aws.model_deployers.sagemaker_model_deployer.Client"
        ),
    ):
        return model_deployer.perform_deploy_model(
            id=uuid4(),
            config=SagemakerServiceConfig(
                model_name="model", image_uri="image"
            ),
            **kwargs,
        )


def test_perform_deploy_model_uses_endpoint_of_service():
    """Tests that a deployment uses a SageMaker endpoint of its own."""
    service = _perform_deploy_model(_model_deployer())

    assert service.endpoint_name == service.resource_name


def _shared_endpoint_name(
    project_id: UUID,
    pipeline_name: str = "pipeline",
    pipeline_step_name: str = "step",
    model_name: str = "model",
) -> str:
    with (
        patch.object(SagemakerDeploymentService, "start"),
        patch(
            "zenml.integrations.aws.model_deployers.sagemaker_model_deployer.Client"
        ) as client,
    ):
        client.return_value.active_project.id = project_id
        service = _model_deployer().perform_deploy_model(
            id=uuid4(),
            config=SagemakerServiceConfig(
                model_name=model_name,
                image_uri="image",
                pipeline_name=pipeline_name,
                pipeline_step_name=pipeline_step_name,
            ),
            continuous_deployment_mode=True,
        )
    return service.endpoint_name


def test_perform_deploy_model_continuous_mode_uses_shared_endpoint():
    """Tests that only deployments of the same step and model share an endpoint."""
    project_id = uuid4()
    endpoint_name = _shared_endpoint_name(project_id)

    assert _shared_endpoint_name(project_id) == endpoint_name
    assert len(_shared_endpoint_name(project_id, model_name="m" * 100)) <= 63
    assert (
        len(
            {
                endpoint_name,
                _shared_endpoint_name(uuid4()),
                _shared_endpoint_name(project_id, pipeline_name="other"),
                _shared_endpoint_name(project_id, pipeline_step_name="other"),
                _shared_endpoint_name(project_id, model_name="other"),
            }
        )
        == 5
    )


def test_endpoint_name_is_restored_from_service_endpoint():
    """Tests that the SageMaker endpoint name survives serialization."""
    service = _perform_deploy_model(_model_deployer())

    restored_service = SagemakerDeploymentService.from_dict(
        service.model_dump()
    )

    assert restored_service.endpoint_name == service.endpoint_name


def test_perform_deploy_model_failure_deletes_service_resources():
    """Tests that a failed deployment deletes the SageMaker resources."""
    model_deployer = _model_deployer()

    with (
        patch.object(
            SagemakerDeploymentService,
            "start",
            side_effect=RuntimeError("failed"),
        ),
        patch.object(
            SagemakerModelDeployer, "perform_delete_model"
        ) as perform_delete_model,
        patch(
            "zenml.integrations.aws.model_deployers.sagemaker_model_deployer.Client"
        ),
        pytest.raises(RuntimeError),
    ):
        model_deployer.perform_deploy_model(
            id=uuid4(),
            config=SagemakerServiceConfig(
                model_name="model", image_uri="image"
            ),
        )

    perform_delete_model.assert_called_once()


def test_prepare_replacement_returns_running_service():
    """Tests that a continuous deployment replaces the running service."""
    model_deployer = _model_deployer()
    stopped_service = MagicMock(is_running=False)
    running_service = MagicMock(is_running=True)

    assert (
        model_deployer.prepare_replacement([stopped_service, running_service])
        == running_service.uuid
    )
    assert model_deployer.prepare_replacement([stopped_service]) is None


@pytest.mark.parametrize(
    "new_service_running,same_endpoint,endpoint_deleted",
    [
        (True, True, False),
        (True, False, True),
        (False, True, False),
        (False, False, False),
    ],
)
def test_finish_replacement_deletes_old_endpoint(
    new_service_running, same_endpoint, endpoint_deleted
):
    """Tests that only old endpoints are deleted once the new service runs."""
    sagemaker_client = MagicMock()
    service = _service(sagemaker_client)
    switched = new_service_running and same_endpoint
    endpoint = {
        "EndpointStatus": "InService",
        "EndpointConfigName": "new" if switched else service.resource_name,
    }
    sagemaker_client.describe_endpoint.side_effect = lambda **_: (
        {**endpoint, "EndpointStatus": "Deleting"}
        if sagemaker_client.delete_endpoint.called
        else endpoint
    )
    new_service = MagicMock(
        is_running=new_service_running,
        endpoint_name=service.endpoint_name if same_endpoint else "new",
    )

    with (
        patch.object(
            SagemakerModelDeployer,
            "find_model_server",
            return_value=[new_service, service],
        ),
        patch.object(SagemakerDeploymentService, "poll_service_status"),
        patch(
            "zenml.integrations.aws.model_deployers.sagemaker_model_deployer.Client"
        ) as client,
    ):
        _model_deployer().finish_replacement([service])

    assert sagemaker_client.delete_endpoint.called == endpoint_deleted
    client.return_value.update_service.assert_called_once()
    client.return_value.delete_service.assert_not_called()


def test_deactivate_other_services():
    """Tests that the other services of the endpoint are marked as inactive."""
    model_deployer = _model_deployer()
    service = _existing_service(model_deployer)
    other_service = _existing_service(
        model_deployer, model_data_url="s3://old"
    )
    other_service.admin_state = ServiceState.ACTIVE

    with (
        patch.object(
            SagemakerModelDeployer,
            "find_model_server",
            return_value=[service, other_service],
        ),
        patch.object(SagemakerDeploymentService, "update_status"),
        patch(
            "zenml.integrations.aws.model_deployers.sagemaker_model_deployer.Client"
        ) as client,
    ):
        model_deployer._deactivate_other_services(service)

    assert other_service.admin_state == ServiceState.INACTIVE
    update_service = client.return_value.update_service
    update_service.assert_called_once()
    assert update_service.call_args.kwargs["id"] == other_service.uuid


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
        (
            model_data_url,
            image_uri,
            environment,
            input_schema,
            output_schema,
        ) = sagemaker_packagers.sagemaker_sklearn_packager_step.entrypoint(
            LinearRegression().fit([[1.0, 2.0], [3.0, 4.0]], [1.0, 2.0])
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
    assert input_schema == {
        "type": "array",
        "items": {
            "type": "array",
            "items": {"type": "number"},
            "minItems": 2,
            "maxItems": 2,
        },
    }
    assert output_schema == {"type": "array"}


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


def _package_xgboost_model(model: Any) -> Tuple[List[Any], Dict[str, Any]]:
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
        (
            model_data_url,
            image_uri,
            environment,
            input_schema,
            output_schema,
        ) = sagemaker_packagers.sagemaker_xgboost_packager_step.entrypoint(
            model
        )

    assert model_data_url == "s3://bucket/model.tar.gz"
    assert image_uri == "image"
    assert environment == {
        "SAGEMAKER_PROGRAM": "inference.py",
        "SAGEMAKER_SUBMIT_DIRECTORY": "/opt/ml/model/code",
    }
    assert output_schema == {"type": "array"}
    return predictions, input_schema


def test_xgboost_packager_step_sklearn_estimator():
    """Tests that a packaged XGBoost estimator predicts class labels."""
    xgboost = pytest.importorskip("xgboost")
    from sklearn.datasets import load_iris

    X, y = load_iris(return_X_y=True)
    model = xgboost.XGBClassifier(n_estimators=2).fit(X, y)

    predictions, input_schema = _package_xgboost_model(model)

    assert predictions == [[0]]
    assert input_schema["items"]["maxItems"] == 4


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

    predictions, input_schema = _package_xgboost_model(booster)

    assert input_schema["items"]["maxItems"] == 4
    assert len(predictions[0]) == 1
    assert len(predictions[0][0]) == 3


def test_xgboost_packager_step_unsupported_model():
    """Tests that a non-XGBoost model fails."""
    pytest.importorskip("xgboost")

    with pytest.raises(TypeError):
        sagemaker_packagers.sagemaker_xgboost_packager_step.entrypoint(
            object()
        )


def test_model_deployer_step_links_model_artifact():
    """Tests that the deployer step links the model artifact."""
    model_deployer = MagicMock()
    artifact_version_id = uuid4()

    with (
        patch.object(
            SagemakerModelDeployer,
            "get_active_model_deployer",
            return_value=model_deployer,
        ),
        patch.object(sagemaker_deployer, "get_step_context"),
    ):
        sagemaker_deployer.sagemaker_model_deployer_step.entrypoint(
            service_config=SagemakerServiceConfig(model_name="model"),
            artifact_version_id=artifact_version_id,
            model_data_url="s3://bucket/model.tar.gz",
            image_uri="image",
        )

    assert (
        model_deployer.deploy_model.call_args.kwargs["artifact_version_id"]
        == artifact_version_id
    )


def test_model_deployer_step_sets_schemas():
    """Tests that the deployer step sets the input and output schemas."""
    model_deployer = MagicMock()
    input_schema = {"type": "array"}
    output_schema = {"type": "array", "items": {"type": "number"}}

    with (
        patch.object(
            SagemakerModelDeployer,
            "get_active_model_deployer",
            return_value=model_deployer,
        ),
        patch.object(sagemaker_deployer, "get_step_context"),
    ):
        sagemaker_deployer.sagemaker_model_deployer_step.entrypoint(
            service_config=SagemakerServiceConfig(model_name="model"),
            model_data_url="s3://bucket/model.tar.gz",
            image_uri="image",
            input_schema=input_schema,
            output_schema=output_schema,
        )

    deployed_config = model_deployer.deploy_model.call_args.args[0]
    assert deployed_config.input_schema == input_schema
    assert deployed_config.output_schema == output_schema


def test_model_deployer_step_passes_continuous_deployment_mode():
    """Tests that the deployer step passes the continuous deployment mode."""
    model_deployer = MagicMock()

    with (
        patch.object(
            SagemakerModelDeployer,
            "get_active_model_deployer",
            return_value=model_deployer,
        ),
        patch.object(sagemaker_deployer, "get_step_context"),
    ):
        sagemaker_deployer.sagemaker_model_deployer_step.entrypoint(
            service_config=SagemakerServiceConfig(model_name="model"),
            continuous_deployment_mode=True,
        )

    assert model_deployer.deploy_model.call_args.kwargs[
        "continuous_deployment_mode"
    ]


def _step_deployed_config(
    model_deployer: SagemakerModelDeployer, config: SagemakerServiceConfig
) -> SagemakerServiceConfig:
    deployer = MagicMock()
    deployer.get_deployment_settings.return_value = model_deployer.config

    with (
        patch.object(
            SagemakerModelDeployer,
            "get_active_model_deployer",
            return_value=deployer,
        ),
        patch.object(sagemaker_deployer, "get_step_context"),
    ):
        sagemaker_deployer.sagemaker_model_deployer_step.entrypoint(
            service_config=config
        )

    return deployer.deploy_model.call_args.args[0]


def test_model_deployer_step_uses_deployer_instance_defaults():
    """Tests that unset instance settings default to the deployer config."""
    deployed_config = _step_deployed_config(
        _model_deployer(
            instance_type="ml.t2.medium", initial_instance_count=2
        ),
        SagemakerServiceConfig(model_name="model", image_uri="image"),
    )

    assert deployed_config.instance_type == "ml.t2.medium"
    assert deployed_config.initial_instance_count == 2


def test_model_deployer_step_keeps_service_instance_settings():
    """Tests that instance settings of the service config take precedence."""
    deployed_config = _step_deployed_config(
        _model_deployer(instance_type="ml.t2.medium"),
        SagemakerServiceConfig(
            model_name="model",
            image_uri="image",
            instance_type="ml.m5.xlarge",
            initial_instance_count=3,
        ),
    )

    assert deployed_config.instance_type == "ml.m5.xlarge"
    assert deployed_config.initial_instance_count == 3


def test_get_mlflow_input_schema():
    """Tests the input schema of an MLflow column-based signature."""
    from mlflow.types import ColSpec, DataType, Schema

    schema = Schema(
        [
            ColSpec(DataType.double, "x"),
            ColSpec(DataType.string, "y", required=False),
        ]
    )

    assert sagemaker_packagers.get_mlflow_input_schema(schema) == {
        "type": "object",
        "properties": {
            "dataframe_records": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "x": {"type": "number"},
                        "y": {"type": "string"},
                    },
                    "required": ["x"],
                },
            }
        },
        "required": ["dataframe_records"],
    }


def test_get_mlflow_input_schema_old_mlflow_versions():
    """Tests the required columns for MLflow columns without `required`."""
    schema = MagicMock(
        inputs=[
            SimpleNamespace(name="x", type=None),
            SimpleNamespace(name="y", type=None, optional=False),
            SimpleNamespace(name="z", type=None, optional=True),
        ]
    )

    input_schema = sagemaker_packagers.get_mlflow_input_schema(schema)

    records = input_schema["properties"]["dataframe_records"]
    assert records["items"]["required"] == ["x", "y"]
