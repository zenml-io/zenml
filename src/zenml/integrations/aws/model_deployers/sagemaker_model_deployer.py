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
from typing import ClassVar, Dict, Optional, Type, cast
from uuid import UUID, uuid4

import boto3

from zenml.analytics.enums import AnalyticsEvent
from zenml.analytics.utils import track_handler
from zenml.client import Client
from zenml.integrations.aws.flavors.sagemaker_model_deployer_flavor import (
    SagemakerModelDeployerConfig,
    SagemakerModelDeployerFlavor,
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

    def deploy_model(
        self,
        config: ServiceConfig,
        service_type: ServiceType,
        replace: bool = False,
        continuous_deployment_mode: bool = False,
        timeout: int = DEFAULT_DEPLOYMENT_START_STOP_TIMEOUT,
    ) -> BaseService:
        """Deploy a model.

        Args:
            config: SageMaker service configuration.
            service_type: The type of the service to deploy.
            replace: If True, replace existing model server instances that
                serve the same model.
            continuous_deployment_mode: If True, replace existing model server
                instances that serve the same model regardless of the
                configuration.
            timeout: The maximum time in seconds to wait for the model server
                to start serving the model.

        Returns:
            The deployment Service object.
        """
        config = cast(SagemakerServiceConfig, config).model_copy(
            update={"model_deployer_id": self.id}
        )
        return super().deploy_model(
            config=config,
            service_type=service_type,
            replace=replace,
            continuous_deployment_mode=continuous_deployment_mode,
            timeout=timeout,
        )

    def perform_deploy_model(
        self,
        id: UUID,
        config: ServiceConfig,
        timeout: int = DEFAULT_DEPLOYMENT_START_STOP_TIMEOUT,
    ) -> BaseService:
        """Create a new SageMaker deployment service.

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
        """Start a model server.

        Args:
            service: The service to start.
            timeout: Timeout in seconds to wait for the service to start.

        Returns:
            The started service.
        """
        service.start(timeout=timeout)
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
        service.delete_endpoint_config_and_model()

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
