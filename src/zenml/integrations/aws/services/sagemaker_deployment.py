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
"""Implementation of the SageMaker deployment service."""

import json
import re
import time
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Dict,
    Generator,
    List,
    Optional,
    Tuple,
)
from uuid import UUID

import boto3
from botocore.exceptions import ClientError
from pydantic import Field, PrivateAttr

from zenml.client import Client
from zenml.enums import ServiceState, StackComponentType
from zenml.logger import get_logger
from zenml.models.v2.misc.service import ServiceType
from zenml.services import ServiceStatus
from zenml.services.service import BaseDeploymentService, ServiceConfig
from zenml.stack import StackComponent

if TYPE_CHECKING:
    from zenml.integrations.aws.model_deployers import SagemakerModelDeployer

logger = get_logger(__name__)

UUID_SLICE_LENGTH = 8
MAX_ENDPOINT_NAME_LENGTH = 63
VARIANT_NAME = "AllTraffic"
LOG_POLL_INTERVAL = 5
ERROR_ENDPOINT_STATUSES = {"Failed", "OutOfService", "UpdateRollbackFailed"}


class SagemakerServiceConfig(ServiceConfig):
    """SageMaker service configuration.

    Attributes:
        image_uri: URI of the serving container image.
        model_data_url: S3 URI of the `model.tar.gz` archive.
        instance_type: Instance type of the endpoint instances.
        initial_instance_count: Number of endpoint instances.
        environment: Environment variables of the serving container.
        model_deployer_id: ID of the model deployer that manages the service.
    """

    image_uri: Optional[str] = None
    model_data_url: Optional[str] = None
    instance_type: str = "ml.m5.large"
    initial_instance_count: int = 1
    environment: Dict[str, str] = Field(default_factory=dict)
    model_deployer_id: Optional[UUID] = None


class SagemakerServiceStatus(ServiceStatus):
    """SageMaker service status."""


class SagemakerDeploymentService(BaseDeploymentService):
    """SageMaker endpoint deployment service.

    Attributes:
        SERVICE_TYPE: a service type descriptor with information describing
            the SageMaker deployment service class
        config: service configuration
    """

    SERVICE_TYPE = ServiceType(
        name="sagemaker-deployment",
        type="model-serving",
        flavor="sagemaker",
        description="SageMaker endpoint prediction service",
    )
    config: SagemakerServiceConfig
    status: SagemakerServiceStatus = Field(
        default_factory=lambda: SagemakerServiceStatus()
    )

    _model_deployer: Optional["SagemakerModelDeployer"] = PrivateAttr(None)
    _boto_session: Optional[boto3.Session] = PrivateAttr(None)

    def __init__(self, config: SagemakerServiceConfig, **attrs: Any):
        """Initialize the SageMaker deployment service.

        Args:
            config: service configuration
            attrs: additional attributes to set on the service
        """
        super().__init__(config=config, **attrs)

    @property
    def endpoint_name(self) -> str:
        """Name of the SageMaker endpoint, endpoint config and model.

        Returns:
            The endpoint name.
        """
        suffix = str(self.uuid)[:UUID_SLICE_LENGTH]
        prefix = re.sub(r"[^a-zA-Z0-9-]", "-", self.config.service_name)
        prefix = prefix[: MAX_ENDPOINT_NAME_LENGTH - len(suffix) - 1]
        prefix = prefix.strip("-")
        return f"{prefix}-{suffix}" if prefix else suffix

    @property
    def model_deployer(self) -> "SagemakerModelDeployer":
        """Model deployer that manages this service.

        Raises:
            RuntimeError: If the service config has no model deployer ID or
                the component is not a SageMaker model deployer.

        Returns:
            The model deployer.
        """
        from zenml.integrations.aws.model_deployers import (
            SagemakerModelDeployer,
        )

        if self._model_deployer is None:
            if not self.config.model_deployer_id:
                raise RuntimeError(
                    "Service config is missing the model deployer ID."
                )

            component_model = Client().get_stack_component(
                StackComponentType.MODEL_DEPLOYER,
                name_id_or_prefix=self.config.model_deployer_id,
            )
            model_deployer = StackComponent.from_model(component_model)
            if not isinstance(model_deployer, SagemakerModelDeployer):
                raise RuntimeError(
                    f"Model deployer `{self.config.model_deployer_id}` is "
                    "not a SageMaker model deployer."
                )
            self._model_deployer = model_deployer

        return self._model_deployer

    @property
    def boto_session(self) -> boto3.Session:
        """Authenticated boto3 session of the model deployer.

        Returns:
            The boto3 session.
        """
        if self._boto_session is None or (
            self.model_deployer.connector_has_expired()
        ):
            self._boto_session = self.model_deployer.get_boto_session()

        return self._boto_session

    @property
    def prediction_url(self) -> Optional[str]:
        """The prediction URI exposed by the prediction service.

        Returns:
            The prediction URI exposed by the prediction service, or None if
            the service is not yet ready.
        """
        if not self.is_running:
            return None

        runtime_url = self.boto_session.client(
            "sagemaker-runtime"
        ).meta.endpoint_url
        return f"{runtime_url}/endpoints/{self.endpoint_name}/invocations"

    @staticmethod
    def _is_not_found_error(error: ClientError) -> bool:
        """Check whether a SageMaker client error is caused by a missing resource.

        Args:
            error: The client error.

        Returns:
            Whether the resource does not exist.
        """
        details = error.response.get("Error", {})
        return details.get("Code") == "ValidationException" and (
            "Could not find" in details.get("Message", "")
        )

    def _resource_exists(
        self, describe: Callable[..., Any], **kwargs: Any
    ) -> bool:
        """Check whether a SageMaker resource exists.

        Args:
            describe: The SageMaker client describe method of the resource.
            **kwargs: Arguments of the describe method.

        Raises:
            ClientError: If the describe call fails for a different reason.

        Returns:
            Whether the resource exists.
        """
        try:
            describe(**kwargs)
        except ClientError as e:
            if self._is_not_found_error(e):
                return False
            raise

        return True

    def provision(self) -> None:
        """Create the SageMaker model, endpoint config and endpoint.

        Raises:
            ValueError: If the service config has no image URI.
        """
        if not self.config.image_uri:
            raise ValueError("Service config is missing the image URI.")

        client = self.boto_session.client("sagemaker")
        name = self.endpoint_name

        if not self._resource_exists(client.describe_model, ModelName=name):
            container: Dict[str, Any] = {
                "Image": self.config.image_uri,
                "Environment": self.config.environment,
            }
            if self.config.model_data_url:
                container["ModelDataUrl"] = self.config.model_data_url

            client.create_model(
                ModelName=name,
                PrimaryContainer=container,
                ExecutionRoleArn=self.model_deployer.config.role,
            )

        if not self._resource_exists(
            client.describe_endpoint_config, EndpointConfigName=name
        ):
            client.create_endpoint_config(
                EndpointConfigName=name,
                ProductionVariants=[
                    {
                        "VariantName": VARIANT_NAME,
                        "ModelName": name,
                        "InstanceType": self.config.instance_type,
                        "InitialInstanceCount": self.config.initial_instance_count,
                    }
                ],
            )

        if not self._resource_exists(
            client.describe_endpoint, EndpointName=name
        ):
            client.create_endpoint(EndpointName=name, EndpointConfigName=name)
            logger.info(f"Requested creation of SageMaker endpoint `{name}`.")

    def check_status(self) -> Tuple[ServiceState, str]:
        """Check the current operational state of the SageMaker endpoint.

        Raises:
            ClientError: If the endpoint status can not be fetched.

        Returns:
            The operational state of the SageMaker endpoint and a message
            providing additional information about that state.
        """
        try:
            response = self.boto_session.client("sagemaker").describe_endpoint(
                EndpointName=self.endpoint_name
            )
        except ClientError as e:
            if self._is_not_found_error(e):
                return ServiceState.INACTIVE, "SageMaker endpoint not found."
            raise

        status = response["EndpointStatus"]
        if status == "InService":
            return ServiceState.ACTIVE, ""
        if status == "Deleting":
            return ServiceState.PENDING_SHUTDOWN, ""
        if status in ERROR_ENDPOINT_STATUSES:
            return (
                ServiceState.ERROR,
                response.get("FailureReason", f"Endpoint status: {status}"),
            )
        return ServiceState.PENDING_STARTUP, ""

    def deprovision(self, force: bool = False) -> None:
        """Delete the SageMaker endpoint.

        Args:
            force: if True, the remote deployment instance will be
                forcefully deprovisioned.

        Raises:
            ClientError: If the endpoint deletion fails.
        """
        try:
            self.boto_session.client("sagemaker").delete_endpoint(
                EndpointName=self.endpoint_name
            )
        except ClientError as e:
            if not self._is_not_found_error(e):
                raise

    def delete_endpoint_config_and_model(self) -> None:
        """Delete the SageMaker endpoint config and model.

        Raises:
            ClientError: If a deletion fails.
        """
        client = self.boto_session.client("sagemaker")
        name = self.endpoint_name
        for delete, kwargs in (
            (client.delete_endpoint_config, {"EndpointConfigName": name}),
            (client.delete_model, {"ModelName": name}),
        ):
            try:
                delete(**kwargs)
            except ClientError as e:
                if not self._is_not_found_error(e):
                    raise

    def predict(
        self, data: Any, content_type: str = "application/json"
    ) -> Any:
        """Make a prediction using the service.

        Args:
            data: Request payload. Values other than `str` and `bytes` are
                serialized to JSON.
            content_type: Content type of the request payload.

        Raises:
            RuntimeError: If the service is not running.

        Returns:
            The decoded JSON response, or the raw response bytes for other
            content types.
        """
        if not self.is_running:
            raise RuntimeError("SageMaker endpoint is not running.")

        body = data if isinstance(data, (str, bytes)) else json.dumps(data)
        response = self.boto_session.client(
            "sagemaker-runtime"
        ).invoke_endpoint(
            EndpointName=self.endpoint_name,
            ContentType=content_type,
            Body=body,
        )
        payload = response["Body"].read()
        if response.get("ContentType", "").startswith("application/json"):
            return json.loads(payload)
        return payload

    def _read_log_events(
        self, logs_client: Any, start_time: int
    ) -> List[Dict[str, Any]]:
        """Read the CloudWatch log events of the endpoint.

        Args:
            logs_client: CloudWatch logs client.
            start_time: Timestamp in milliseconds of the oldest event to read.

        Raises:
            ClientError: If reading the log events fails.

        Returns:
            Log events sorted by timestamp.
        """
        events: List[Dict[str, Any]] = []
        paginator = logs_client.get_paginator("filter_log_events")
        try:
            for page in paginator.paginate(
                logGroupName=f"/aws/sagemaker/Endpoints/{self.endpoint_name}",
                startTime=start_time,
            ):
                events.extend(page["events"])
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") == (
                "ResourceNotFoundException"
            ):
                return []
            raise

        return sorted(events, key=lambda event: event["timestamp"])

    def get_logs(
        self, follow: bool = False, tail: Optional[int] = None
    ) -> Generator[str, bool, None]:
        """Retrieve the service logs.

        Args:
            follow: if True, the logs will be streamed as they are written
            tail: only retrieve the last NUM lines of log output.

        Yields:
            Log lines of the endpoint.
        """
        logs_client = self.boto_session.client("logs")
        events = self._read_log_events(logs_client, start_time=0)
        start_time = events[-1]["timestamp"] + 1 if events else 0
        if tail is not None:
            events = events[-tail:] if tail > 0 else []

        for event in events:
            yield event["message"]

        while follow:
            time.sleep(LOG_POLL_INTERVAL)
            for event in self._read_log_events(logs_client, start_time):
                start_time = event["timestamp"] + 1
                yield event["message"]
