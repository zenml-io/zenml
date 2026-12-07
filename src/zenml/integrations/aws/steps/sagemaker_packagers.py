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

SKLEARN_MODEL_FILENAME = "model.joblib"
SKLEARN_ENVIRONMENT = {
    "SAGEMAKER_PROGRAM": "inference.py",
    "SAGEMAKER_SUBMIT_DIRECTORY": "/opt/ml/model/code",
}
SKLEARN_INFERENCE_SCRIPT = f"""import os

import joblib


def model_fn(model_dir):
    return joblib.load(os.path.join(model_dir, "{SKLEARN_MODEL_FILENAME}"))
"""


def get_sklearn_image_uri(region: str) -> str:
    """Get the SageMaker scikit-learn inference image matching the installed scikit-learn.

    Args:
        region: AWS region of the image.

    Raises:
        RuntimeError: If no image exists for the installed scikit-learn version.

    Returns:
        The image URI.
    """
    import sklearn
    from sagemaker import image_uris

    installed_version = ".".join(sklearn.__version__.split(".")[:2])
    framework_config = image_uris.config_for_framework("sklearn")  # type: ignore[no-untyped-call,unused-ignore]
    versions = framework_config["inference"]["versions"]
    matching_versions = [
        version
        for version in versions
        if version == installed_version
        or version.startswith(f"{installed_version}-")
    ]
    if not matching_versions:
        raise RuntimeError(
            f"No SageMaker scikit-learn image exists for scikit-learn "
            f"{sklearn.__version__}. Available versions: "
            f"{', '.join(versions)}."
        )

    return cast(
        str,
        image_uris.retrieve(
            "sklearn",
            region=region,
            version=max(matching_versions),
            image_scope="inference",
        ),
    )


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

    model_deployer = cast(
        SagemakerModelDeployer,
        SagemakerModelDeployer.get_active_model_deployer(),
    )

    with tempfile.TemporaryDirectory() as directory:
        joblib.dump(model, os.path.join(directory, SKLEARN_MODEL_FILENAME))
        os.makedirs(os.path.join(directory, "code"))
        with open(os.path.join(directory, "code", "inference.py"), "w") as f:
            f.write(SKLEARN_INFERENCE_SCRIPT)

        model_data_url = model_deployer.upload_model_archive(directory)

    image_uri = get_sklearn_image_uri(
        region=model_deployer.get_boto_session().region_name
    )
    return model_data_url, image_uri, dict(SKLEARN_ENVIRONMENT)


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
