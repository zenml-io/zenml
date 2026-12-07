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
"""SageMaker model packaging pipeline steps."""

import os
import tempfile
from typing import Any, Dict, Tuple, cast

from typing_extensions import Annotated

from zenml import step
from zenml.client import Client
from zenml.integrations.aws.model_deployers.sagemaker_model_deployer import (
    SagemakerModelDeployer,
)

INFERENCE_SCRIPT_ENVIRONMENT = {
    "SAGEMAKER_PROGRAM": "inference.py",
    "SAGEMAKER_SUBMIT_DIRECTORY": "/opt/ml/model/code",
}
SKLEARN_MODEL_FILENAME = "model.joblib"
SKLEARN_INFERENCE_SCRIPT = f"""import os

import joblib


def model_fn(model_dir):
    return joblib.load(os.path.join(model_dir, "{SKLEARN_MODEL_FILENAME}"))
"""
XGBOOST_MODEL_FILENAME = "xgboost-model.json"
XGBOOST_INFERENCE_SCRIPT = f"""import json
import os

import numpy
import xgboost


def model_fn(model_dir):
    model = xgboost.{{model_class}}()
    model.load_model(os.path.join(model_dir, "{XGBOOST_MODEL_FILENAME}"))
    return model


def input_fn(request_body, content_type):
    return numpy.array(json.loads(request_body))


def predict_fn(data, model):
    if isinstance(model, xgboost.Booster):
        data = xgboost.DMatrix(data)
    return model.predict(data)


def output_fn(prediction, accept):
    return json.dumps(prediction.tolist())
"""


def get_image_uri(framework: str, framework_version: str, region: str) -> str:
    """Get the SageMaker inference image matching a framework version.

    Args:
        framework: Name of the framework.
        framework_version: Version of the framework.
        region: AWS region of the image.

    Raises:
        RuntimeError: If no image exists for the framework version.

    Returns:
        The image URI.
    """
    from sagemaker import image_uris

    major_minor_version = ".".join(framework_version.split(".")[:2])
    framework_config = image_uris.config_for_framework(framework)  # type: ignore[no-untyped-call,unused-ignore]
    versions = framework_config["inference"]["versions"]
    matching_versions = [
        version
        for version in versions
        if version == major_minor_version
        or version.startswith(f"{major_minor_version}-")
    ]
    if not matching_versions:
        raise RuntimeError(
            f"No SageMaker {framework} image exists for {framework} "
            f"{framework_version}. Available versions: "
            f"{', '.join(versions)}."
        )

    return cast(
        str,
        image_uris.retrieve(
            framework,
            region=region,
            version=max(matching_versions),
            image_scope="inference",
        ),
    )


def _upload_model_with_inference_script(
    model_deployer: SagemakerModelDeployer,
    directory: str,
    inference_script: str,
) -> str:
    """Add an inference script to a model directory and upload it.

    Args:
        model_deployer: Model deployer that uploads the archive.
        directory: Directory containing the model files.
        inference_script: Source of the inference script.

    Returns:
        S3 URI of the model archive.
    """
    os.makedirs(os.path.join(directory, "code"))
    with open(os.path.join(directory, "code", "inference.py"), "w") as f:
        f.write(inference_script)

    return model_deployer.upload_model_archive(directory)


@step
def sagemaker_sklearn_packager_step(
    model: Any,
) -> Tuple[
    Annotated[str, "model_data_url"],
    Annotated[str, "image_uri"],
    Annotated[Dict[str, str], "environment"],
]:
    """Package a scikit-learn model for the SageMaker scikit-learn image.

    Args:
        model: The scikit-learn model.

    Returns:
        S3 URI of the model archive, URI of the serving image and
        environment variables of the serving container.
    """
    import joblib  # type: ignore[import-untyped,unused-ignore]
    import sklearn

    model_deployer = cast(
        SagemakerModelDeployer,
        SagemakerModelDeployer.get_active_model_deployer(),
    )

    with tempfile.TemporaryDirectory() as directory:
        joblib.dump(model, os.path.join(directory, SKLEARN_MODEL_FILENAME))
        model_data_url = _upload_model_with_inference_script(
            model_deployer=model_deployer,
            directory=directory,
            inference_script=SKLEARN_INFERENCE_SCRIPT,
        )

    image_uri = get_image_uri(
        framework="sklearn",
        framework_version=sklearn.__version__,
        region=model_deployer.get_boto_session().region_name,
    )
    return model_data_url, image_uri, dict(INFERENCE_SCRIPT_ENVIRONMENT)


@step
def sagemaker_xgboost_packager_step(
    model: Any,
) -> Tuple[
    Annotated[str, "model_data_url"],
    Annotated[str, "image_uri"],
    Annotated[Dict[str, str], "environment"],
]:
    """Package an XGBoost model for the SageMaker XGBoost image.

    Args:
        model: The XGBoost booster or scikit-learn estimator.

    Raises:
        TypeError: If the model is not an XGBoost model.

    Returns:
        S3 URI of the model archive, URI of the serving image and
        environment variables of the serving container.
    """
    import xgboost

    model_class = type(model).__name__
    if getattr(xgboost, model_class, None) is not type(model):
        raise TypeError(f"Unsupported XGBoost model type `{type(model)}`.")

    model_deployer = cast(
        SagemakerModelDeployer,
        SagemakerModelDeployer.get_active_model_deployer(),
    )

    with tempfile.TemporaryDirectory() as directory:
        model.save_model(os.path.join(directory, XGBOOST_MODEL_FILENAME))
        model_data_url = _upload_model_with_inference_script(
            model_deployer=model_deployer,
            directory=directory,
            inference_script=XGBOOST_INFERENCE_SCRIPT.format(
                model_class=model_class
            ),
        )

    image_uri = get_image_uri(
        framework="xgboost",
        framework_version=xgboost.__version__,
        region=model_deployer.get_boto_session().region_name,
    )
    return model_data_url, image_uri, dict(INFERENCE_SCRIPT_ENVIRONMENT)


@step
def sagemaker_mlflow_packager_step(
    model_name: str,
    model_version: str,
) -> Tuple[
    Annotated[str, "model_data_url"],
    Annotated[str, "image_uri"],
    Annotated[Dict[str, str], "environment"],
]:
    """Package a model of the MLflow model registry for the MLflow pyfunc image.

    Args:
        model_name: Name of the registered model.
        model_version: Version of the registered model.

    Raises:
        RuntimeError: If the active stack has no MLflow model registry.

    Returns:
        S3 URI of the model archive, URI of the serving image and
        environment variables of the serving container.
    """
    import mlflow
    from mlflow.artifacts import download_artifacts
    from mlflow.environment_variables import MLFLOW_DEPLOYMENT_FLAVOR_NAME
    from mlflow.models.container import SERVING_ENVIRONMENT
    from mlflow.sagemaker import (
        DEFAULT_IMAGE_NAME,
        SAGEMAKER_SERVING_ENVIRONMENT,
    )

    from zenml.integrations.mlflow.model_registries import (
        MLFlowModelRegistry,
    )

    model_deployer = cast(
        SagemakerModelDeployer,
        SagemakerModelDeployer.get_active_model_deployer(),
    )
    model_registry = Client().active_stack.model_registry
    if not isinstance(model_registry, MLFlowModelRegistry):
        raise RuntimeError("The active stack has no MLflow model registry.")

    registry_model_version = model_registry.get_model_version(
        name=model_name, version=model_version
    )
    model_registry.configure_mlflow()

    with tempfile.TemporaryDirectory() as directory:
        model_directory = download_artifacts(
            artifact_uri=registry_model_version.model_source_uri,
            dst_path=directory,
        )
        model_data_url = model_deployer.upload_model_archive(model_directory)

    repository = (
        model_deployer.get_boto_session()
        .client("ecr")
        .describe_repositories(repositoryNames=[DEFAULT_IMAGE_NAME])[
            "repositories"
        ][0]
    )
    image_uri = f"{repository['repositoryUri']}:{mlflow.version.VERSION}"
    environment = {
        MLFLOW_DEPLOYMENT_FLAVOR_NAME.name: "python_function",
        SERVING_ENVIRONMENT: SAGEMAKER_SERVING_ENVIRONMENT,
    }
    return model_data_url, image_uri, environment
