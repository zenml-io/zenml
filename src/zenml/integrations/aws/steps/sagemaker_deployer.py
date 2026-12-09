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
"""Implementation of the SageMaker model deployer pipeline step."""

from typing import Any, Dict, Optional, cast
from uuid import UUID

from zenml import get_step_context, step
from zenml.integrations.aws.model_deployers.sagemaker_model_deployer import (
    SagemakerModelDeployer,
)
from zenml.integrations.aws.services.sagemaker_deployment import (
    SagemakerDeploymentService,
    SagemakerServiceConfig,
)
from zenml.logger import get_logger
from zenml.model_deployers.base_model_deployer import (
    DEFAULT_DEPLOYMENT_START_STOP_TIMEOUT,
)

logger = get_logger(__name__)


@step(enable_cache=False)
def sagemaker_model_deployer_step(
    service_config: SagemakerServiceConfig,
    artifact_version_id: Optional[UUID] = None,
    model_data_url: Optional[str] = None,
    image_uri: Optional[str] = None,
    environment: Optional[Dict[str, str]] = None,
    input_schema: Optional[Dict[str, Any]] = None,
    output_schema: Optional[Dict[str, Any]] = None,
    deploy_decision: bool = True,
    continuous_deployment_mode: bool = False,
    timeout: int = DEFAULT_DEPLOYMENT_START_STOP_TIMEOUT,
) -> SagemakerDeploymentService:
    """SageMaker model deployer pipeline step.

    Args:
        service_config: SageMaker deployment service configuration.
        artifact_version_id: ID of the model artifact version to link to the
            deployment.
        model_data_url: S3 URI of the model archive. Overrides the value of
            the service configuration.
        image_uri: URI of the serving image. Overrides the value of the
            service configuration.
        environment: Environment variables of the serving container. Merged
            into the environment of the service configuration.
        input_schema: JSON schema of the request body. Overrides the value of
            the service configuration.
        output_schema: JSON schema of the response body. Overrides the value
            of the service configuration.
        deploy_decision: whether to deploy the model or not
        continuous_deployment_mode: Whether to deploy to the SageMaker
            endpoint shared by the services of the model and stop the services
            it replaces.
        timeout: the timeout in seconds to wait for the deployment to start

    Returns:
        SageMaker deployment service
    """
    model_deployer = cast(
        SagemakerModelDeployer,
        SagemakerModelDeployer.get_active_model_deployer(),
    )

    context = get_step_context()
    pipeline_name = context.pipeline.name
    step_name = context.step_run.name

    settings = model_deployer.get_deployment_settings()
    update: Dict[str, Any] = {
        "pipeline_name": pipeline_name,
        "pipeline_step_name": step_name,
        "instance_type": service_config.instance_type
        or settings.instance_type,
        "initial_instance_count": service_config.initial_instance_count
        or settings.initial_instance_count,
    }
    if model_data_url:
        update["model_data_url"] = model_data_url
    if image_uri:
        update["image_uri"] = image_uri
    if environment:
        update["environment"] = {
            **service_config.environment,
            **environment,
        }
    if input_schema:
        update["input_schema"] = input_schema
    if output_schema:
        update["output_schema"] = output_schema
    service_config = service_config.model_copy(update=update)

    if not deploy_decision and (
        existing_services := model_deployer.find_model_server(
            config=service_config.model_dump()
        )
    ):
        logger.info(
            f"Skipping model deployment because the model quality does not "
            f"meet the criteria. Reusing last model server deployed by step "
            f"'{step_name}' and pipeline '{pipeline_name}' for model "
            f"'{service_config.model_name}'..."
        )
        service = cast(SagemakerDeploymentService, existing_services[0])
        if not service.is_running:
            service.start(timeout=timeout)
        return service

    service = cast(
        SagemakerDeploymentService,
        model_deployer.deploy_model(
            service_config,
            replace=True,
            continuous_deployment_mode=continuous_deployment_mode,
            timeout=timeout,
            artifact_version_id=artifact_version_id,
            service_type=SagemakerDeploymentService.SERVICE_TYPE,
        ),
    )

    logger.info(
        f"SageMaker deployment service started and reachable at:\n"
        f"    {service.prediction_url}\n"
    )

    return service
