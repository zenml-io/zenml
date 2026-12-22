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

import hashlib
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
    UUID_SLICE_LENGTH,
    SagemakerDeploymentService,
    SagemakerServiceConfig,
)
from zenml.logger import get_logger
from zenml.model_deployers import BaseModelDeployer
from zenml.model_deployers.base_model_deployer import (
    DEFAULT_DEPLOYMENT_START_STOP_TIMEOUT,
    BaseModelDeployerFlavor,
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

    def get_deployment_settings(self) -> SagemakerModelDeployerSettings:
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

    @staticmethod
    def _get_shared_endpoint_name(config: SagemakerServiceConfig) -> str:
        """Get the name of the SageMaker endpoint shared by a pipeline step.

        Args:
            config: SageMaker service configuration.

        Returns:
            The endpoint name.
        """
        hash_ = hashlib.md5()  # nosec
        for value in (
            str(Client().active_project.id),
            config.pipeline_name,
            config.pipeline_step_name,
        ):
            hash_.update(f"{value}\n".encode())

        suffix = hash_.hexdigest()[:UUID_SLICE_LENGTH]
        return f"{config.endpoint_name}-{suffix}"

    def prepare_replacement(
        self, services: List[BaseService]
    ) -> Optional[UUID]:
        """Get the running model server that the new one replaces.

        Args:
            services: Existing model servers of the same pipeline, step and
                model.

        Returns:
            The ID of the running model server.
        """
        return next(
            (service.uuid for service in services if service.is_running),
            None,
        )

    def finish_replacement(self, services: List[BaseService]) -> None:
        """Delete the old endpoints once the new model server is running.

        Args:
            services: Existing model servers of the same pipeline, step and
                model.
        """
        config = services[0].config
        new_service = cast(
            SagemakerDeploymentService,
            self.find_model_server(
                pipeline_name=config.pipeline_name,
                pipeline_step_name=config.pipeline_step_name,
                service_type=SagemakerDeploymentService.SERVICE_TYPE,
            )[0],
        )
        is_running = new_service.is_running

        client = Client()
        for service in cast(List[SagemakerDeploymentService], services):
            if (
                is_running
                and service.endpoint_name != new_service.endpoint_name
            ):
                self.perform_stop_model(service)
            else:
                service.update_status()

            client.update_service(
                id=service.uuid,
                admin_state=service.admin_state,
                status=service.status.model_dump(),
            )

    def perform_deploy_model(
        self,
        id: UUID,
        config: ServiceConfig,
        timeout: int = DEFAULT_DEPLOYMENT_START_STOP_TIMEOUT,
        continuous_deployment_mode: bool = False,
    ) -> BaseService:
        """Create a SageMaker deployment service.

        Args:
            id: The UUID of the service.
            config: SageMaker service configuration.
            timeout: The timeout in seconds to wait for the SageMaker endpoint
                to be provisioned and successfully started. If set to 0, the
                method will return immediately after the endpoint creation
                was requested.
            continuous_deployment_mode: Whether to deploy to the SageMaker
                endpoint shared by the services of the model instead of a
                SageMaker endpoint of the service.

        Raises:
            Exception: If the deployment fails.

        Returns:
            The SageMaker deployment service.
        """
        with track_handler(AnalyticsEvent.MODEL_DEPLOYED) as analytics_handler:
            config = cast(SagemakerServiceConfig, config)
            service = SagemakerDeploymentService(uuid=id, config=config)
            service.endpoint = SagemakerDeploymentService.create_endpoint(
                self._get_shared_endpoint_name(config)
                if continuous_deployment_mode
                else service.resource_name
            )
            logger.info(
                f"Creating a new SageMaker endpoint service: {service}"
            )
            try:
                service.start(timeout=timeout)
            except Exception:
                self.perform_delete_model(service, timeout=timeout)
                raise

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
    def get_model_server_info(  # ty: ignore[incompatible-method-override]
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
