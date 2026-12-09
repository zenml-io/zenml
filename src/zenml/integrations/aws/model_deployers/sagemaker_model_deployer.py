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
"""Implementation of the SageMaker model deployer."""

import os
import tarfile
import tempfile
from typing import ClassVar, Dict, List, Optional, Type, cast
from uuid import UUID, uuid4

import boto3

from zenml.analytics.enums import AnalyticsEvent
from zenml.analytics.utils import track_handler
from zenml.client import Client
from zenml.config.base_settings import BaseSettings
from zenml.enums import ServiceState
from zenml.integrations.aws.flavors.sagemaker_model_deployer_flavor import (
    SagemakerModelDeployerConfig,
    SagemakerModelDeployerFlavor,
    SagemakerModelDeployerSettings,
)
from zenml.integrations.aws.services.sagemaker_deployment import (
    SagemakerDeploymentService,
    SagemakerServiceConfig,
)
from zenml.logger import get_logger
from zenml.model_deployers import BaseModelDeployer
from zenml.model_deployers.base_model_deployer import (
    DEFAULT_DEPLOYMENT_START_STOP_TIMEOUT,
    BaseModelDeployerFlavor,
    get_model_version_id_if_exists,
    get_pipeline_run_id_if_in_step,
)
from zenml.models.v2.misc.service import ServiceType
from zenml.services import BaseService, ServiceConfig

logger = get_logger(__name__)

MODEL_ARCHIVE_PREFIX = "zenml-sagemaker-models"


class SagemakerModelDeployer(BaseModelDeployer):
    """SageMaker endpoint model deployer."""

    NAME: ClassVar[str] = "SageMaker"
    FLAVOR: ClassVar[Type[BaseModelDeployerFlavor]] = (
        SagemakerModelDeployerFlavor
    )

    _boto_session: Optional[boto3.Session] = None

    @property
    def config(self) -> SagemakerModelDeployerConfig:
        """Returns the `SagemakerModelDeployerConfig` config.

        Returns:
            The configuration.
        """
        return cast(SagemakerModelDeployerConfig, self._config)

    @property
    def settings_class(self) -> Optional[Type["BaseSettings"]]:
        """Settings class for the SageMaker model deployer.

        Returns:
            The settings class.
        """
        return SagemakerModelDeployerSettings

    def _get_deployment_settings(self) -> SagemakerModelDeployerSettings:
        """Get the settings of the current step or the model deployer config.

        Returns:
            The deployment settings.
        """
        from zenml.steps.step_context import StepContext

        if step_context := StepContext.get():
            return cast(
                SagemakerModelDeployerSettings,
                self.get_settings(step_context.step_run),
            )
        return self.config

    def get_boto_session(self) -> boto3.Session:
        """Get an authenticated boto3 session.

        Raises:
            RuntimeError: If the connector returns the wrong type for the
                session.

        Returns:
            The boto3 session.
        """
        if self._boto_session is not None and not self.connector_has_expired():
            return self._boto_session

        if connector := self.get_connector():
            boto_session = connector.connect()
            if not isinstance(boto_session, boto3.Session):
                raise RuntimeError(
                    f"Expected to receive a `boto3.Session` object from the "
                    f"linked connector, but got type `{type(boto_session)}`."
                )
        else:
            boto_session = boto3.Session()

        self._boto_session = boto_session
        return boto_session

    def upload_model_archive(self, directory: str) -> str:
        """Package a directory as `model.tar.gz` and upload it to S3.

        Args:
            directory: Local directory whose contents form the archive root.

        Returns:
            S3 URI of the uploaded archive.
        """
        from sagemaker.session import Session

        session = Session(
            boto_session=self.get_boto_session(),
            default_bucket=self.config.bucket,
        )

        with tempfile.TemporaryDirectory() as temp_dir:
            archive_path = os.path.join(temp_dir, "model.tar.gz")
            with tarfile.open(archive_path, "w:gz") as tar:
                for name in os.listdir(directory):
                    tar.add(os.path.join(directory, name), arcname=name)

            model_data_url = cast(
                str,
                session.upload_data(  # type: ignore[no-untyped-call,unused-ignore]
                    archive_path,
                    key_prefix=f"{MODEL_ARCHIVE_PREFIX}/{uuid4()}",
                ),
            )

        logger.info(f"Uploaded model archive to `{model_data_url}`.")
        return model_data_url

    def _find_endpoint_services(
        self, endpoint_name: str, service_type: ServiceType
    ) -> List[SagemakerDeploymentService]:
        """Find the services of a SageMaker endpoint.

        Args:
            endpoint_name: Name of the SageMaker endpoint.
            service_type: The type of the services.

        Returns:
            The services of the endpoint.
        """
        return [
            service
            for service in self.find_model_server(service_type=service_type)
            if isinstance(service, SagemakerDeploymentService)
            and service.endpoint_name == endpoint_name
        ]

    def _deactivate_other_services(
        self, service: SagemakerDeploymentService
    ) -> None:
        """Mark the other services of the endpoint of a service as inactive.

        Args:
            service: The service that the endpoint uses.
        """
        client = Client()
        for other_service in self._find_endpoint_services(
            service.endpoint_name, service.SERVICE_TYPE
        ):
            if other_service.uuid == service.uuid:
                continue

            other_service.admin_state = ServiceState.INACTIVE
            other_service.update_status()
            client.update_service(
                id=other_service.uuid,
                admin_state=other_service.admin_state,
                status=other_service.status.model_dump(),
            )

    def _delete_other_services(
        self, service: SagemakerDeploymentService, timeout: int
    ) -> None:
        """Delete the other services of the endpoint of a service.

        Args:
            service: The service that the endpoint uses.
            timeout: Timeout in seconds to wait for the services to stop.
        """
        client = Client()
        for other_service in self._find_endpoint_services(
            service.endpoint_name, service.SERVICE_TYPE
        ):
            if other_service.uuid == service.uuid:
                continue

            self.perform_delete_model(other_service, timeout)
            client.delete_service(other_service.uuid)

    def deploy_model(
        self,
        config: ServiceConfig,
        service_type: ServiceType,
        replace: bool = False,
        continuous_deployment_mode: bool = False,
        timeout: int = DEFAULT_DEPLOYMENT_START_STOP_TIMEOUT,
        artifact_version_id: Optional[UUID] = None,
    ) -> BaseService:
        """Deploy a model by switching its SageMaker endpoint to a new or an existing service.

        Args:
            config: SageMaker service configuration.
            service_type: The type of the service to deploy.
            replace: Unused, the endpoint always switches to the deployed
                service.
            continuous_deployment_mode: Whether to always deploy a new
                service and delete the other services of the endpoint.
            timeout: The maximum time in seconds to wait for the model server
                to start serving the model.
            artifact_version_id: The ID of the artifact version that the
                service serves.

        Raises:
            RuntimeError: If the deployment fails.

        Returns:
            The deployment Service object.
        """
        config = cast(SagemakerServiceConfig, config)
        settings = self._get_deployment_settings()
        config = config.model_copy(
            update={
                "instance_type": config.instance_type
                or settings.instance_type,
                "initial_instance_count": config.initial_instance_count
                or settings.initial_instance_count,
            }
        )
        client = Client()
        previous_service_id = None
        for existing_service in self._find_endpoint_services(
            config.endpoint_name, service_type
        ):
            if existing_service.admin_state == ServiceState.ACTIVE:
                previous_service_id = existing_service.uuid

            if (
                not continuous_deployment_mode
                and existing_service.config.model_dump(exclude={"name"})
                == config.model_dump(exclude={"name"})
            ):
                logger.info(
                    f"Existing model server found for {config.model_name} "
                    f"with the exact same configuration. Switching the "
                    f"endpoint to the existing service named "
                    f"{existing_service.config.service_name}."
                )
                service = self.perform_start_model(existing_service, timeout)
                client.update_service(
                    id=service.uuid,
                    admin_state=service.admin_state,
                    status=service.status.model_dump(),
                )
                return service

        service_response = client.create_service(
            config=config,
            service_type=service_type,
            model_version_id=get_model_version_id_if_exists(
                config.model_name, config.model_version
            ),
            pipeline_run_id=get_pipeline_run_id_if_in_step(),
            artifact_version_id=artifact_version_id,
            model_deployer_id=self.id,
            previous_service_id=previous_service_id,
        )
        try:
            service = self.perform_deploy_model(
                id=service_response.id, config=config, timeout=timeout
            )
        except Exception as e:
            self.perform_delete_model(
                SagemakerDeploymentService(
                    uuid=service_response.id, config=config
                ),
                timeout=timeout,
            )
            client.delete_service(service_response.id)
            raise RuntimeError(
                f"Failed to deploy model server for {config.model_name}: {e}"
            ) from e

        client.update_service(
            id=service.uuid,
            name=service.config.service_name,
            service_source=service.model_dump().get("type"),
            admin_state=service.admin_state,
            status=service.status.model_dump(),
            endpoint=service.endpoint.model_dump()
            if service.endpoint
            else None,
            prediction_url=service.get_prediction_url(),
            health_check_url=service.get_healthcheck_url(),
        )
        service = cast(SagemakerDeploymentService, service)
        if continuous_deployment_mode:
            self._delete_other_services(service, timeout)
        else:
            self._deactivate_other_services(service)
        return service

    def perform_deploy_model(
        self,
        id: UUID,
        config: ServiceConfig,
        timeout: int = DEFAULT_DEPLOYMENT_START_STOP_TIMEOUT,
    ) -> BaseService:
        """Create a SageMaker deployment service.

        Args:
            id: The UUID of the service.
            config: SageMaker service configuration.
            timeout: The timeout in seconds to wait for the SageMaker endpoint
                to be provisioned and successfully started. If set to 0, the
                method will return immediately after the endpoint creation
                was requested.

        Returns:
            The SageMaker deployment service.
        """
        with track_handler(AnalyticsEvent.MODEL_DEPLOYED) as analytics_handler:
            config = cast(SagemakerServiceConfig, config)
            service = SagemakerDeploymentService(uuid=id, config=config)
            logger.info(
                f"Creating a new SageMaker endpoint service: {service}"
            )
            service.start(timeout=timeout)

            stack = Client().active_stack
            analytics_handler.metadata = {
                "store_type": Client().zen_store.type.value,
                **stack.component_flavor_metadata,
            }

        return service

    def perform_stop_model(
        self,
        service: BaseService,
        timeout: int = DEFAULT_DEPLOYMENT_START_STOP_TIMEOUT,
        force: bool = False,
    ) -> BaseService:
        """Stop a model server.

        Args:
            service: The service to stop.
            timeout: Timeout in seconds to wait for the service to stop.
            force: If True, force the service to stop.

        Returns:
            The stopped service.
        """
        service.stop(timeout=timeout, force=force)
        return service

    def perform_start_model(
        self,
        service: BaseService,
        timeout: int = DEFAULT_DEPLOYMENT_START_STOP_TIMEOUT,
    ) -> BaseService:
        """Start a model server by switching its SageMaker endpoint to it.

        Args:
            service: The service to start.
            timeout: Timeout in seconds to wait for the service to start.

        Returns:
            The started service.
        """
        service = cast(SagemakerDeploymentService, service)
        service.start(timeout=timeout)
        self._deactivate_other_services(service)
        return service

    def perform_delete_model(
        self,
        service: BaseService,
        timeout: int = DEFAULT_DEPLOYMENT_START_STOP_TIMEOUT,
        force: bool = False,
    ) -> None:
        """Delete a model server and its SageMaker model and endpoint config.

        Args:
            service: The service to delete.
            timeout: Timeout in seconds to wait for the service to stop.
            force: If True, force the service to stop.
        """
        service = cast(SagemakerDeploymentService, service)
        service.stop(timeout=timeout, force=force)
        service.delete_resources()

    @staticmethod
    def get_model_server_info(  # type: ignore[override]
        service_instance: "SagemakerDeploymentService",
    ) -> Dict[str, Optional[str]]:
        """Return implementation specific information that might be relevant to the user.

        Args:
            service_instance: Instance of a SagemakerDeploymentService

        Returns:
            Model server information.
        """
        return {
            "ENDPOINT_NAME": service_instance.endpoint_name,
            "PREDICTION_URL": service_instance.get_prediction_url(),
        }
