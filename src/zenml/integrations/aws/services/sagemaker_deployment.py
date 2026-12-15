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
    cast,
)

import boto3
from botocore.exceptions import ClientError
from pydantic import Field, PrivateAttr

from zenml.client import Client
from zenml.enums import ServiceState, StackComponentType
from zenml.logger import get_logger
from zenml.models.v2.misc.service import ServiceType
from zenml.services import ServiceStatus
from zenml.services.service import (
    BaseDeploymentService,
    DeploymentServiceConfig,
)
from zenml.services.service_endpoint import (
    BaseServiceEndpoint,
    ServiceEndpointConfig,
    ServiceEndpointStatus,
)
from zenml.stack import StackComponent

if TYPE_CHECKING:
    from zenml.integrations.aws.model_deployers import SagemakerModelDeployer

logger = get_logger(__name__)

UUID_SLICE_LENGTH = 8
MAX_RESOURCE_NAME_LENGTH = 63
MAX_ENDPOINT_NAME_LENGTH = MAX_RESOURCE_NAME_LENGTH - UUID_SLICE_LENGTH - 1
VARIANT_NAME = "AllTraffic"
LOG_POLL_INTERVAL = 5
SERVING_ENDPOINT_STATUSES = {
    "InService",
    "Updating",
    "SystemUpdating",
    "RollingBack",
}
ERROR_ENDPOINT_STATUSES = {"Failed", "OutOfService", "UpdateRollbackFailed"}


class SagemakerServiceConfig(DeploymentServiceConfig):
    """SageMaker service configuration.

    Attributes:
        image_uri: URI of the serving container image.
        model_data_url: S3 URI of the `model.tar.gz` archive.
        instance_type: Instance type of the endpoint instances. Defaults to
            the setting of the model deployer.
        initial_instance_count: Number of endpoint instances. Defaults to the
            setting of the model deployer.
        environment: Environment variables of the serving container.
    """

    image_uri: Optional[str] = None
    model_data_url: Optional[str] = None
    instance_type: Optional[str] = None
    initial_instance_count: Optional[int] = None
    environment: Dict[str, str] = Field(default_factory=dict)

    @property
    def endpoint_name(self) -> str:
        """Name of the SageMaker endpoint.

        Returns:
            The endpoint name.
        """
        name = re.sub(r"[^a-zA-Z0-9-]", "-", self.service_name)
        return name[:MAX_ENDPOINT_NAME_LENGTH].strip("-")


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

    def __init__(self, config: SagemakerServiceConfig, **attrs: Any):
        """Initialize the SageMaker deployment service.

        Args:
            config: service configuration
            attrs: additional attributes to set on the service
        """
        super().__init__(config=config, **attrs)

    @staticmethod
    def create_endpoint(endpoint_name: str) -> BaseServiceEndpoint:
        """Create the service endpoint of a SageMaker endpoint.

        Args:
            endpoint_name: Name of the SageMaker endpoint.

        Returns:
            The service endpoint.
        """
        return BaseServiceEndpoint(
            admin_state=ServiceState.ACTIVE,
            config=ServiceEndpointConfig(name=endpoint_name),
            status=ServiceEndpointStatus(),
        )

    @property
    def endpoint_name(self) -> str:
        """Name of the SageMaker endpoint.

        Returns:
            The endpoint name.
        """
        if self.endpoint:
            return self.endpoint.config.name
        return self.config.endpoint_name

    @property
    def resource_name(self) -> str:
        """Name of the SageMaker model and endpoint config of the service.

        Returns:
            The resource name.
        """
        return (
            f"{self.config.endpoint_name}-{str(self.uuid)[:UUID_SLICE_LENGTH]}"
        )

    @property
    def model_deployer(self) -> "SagemakerModelDeployer":
        """Model deployer that manages this service.

        Returns:
            The model deployer.
        """
        from zenml.integrations.aws.model_deployers import (
            SagemakerModelDeployer,
        )

        if self._model_deployer is None:
            client = Client()
            model_deployer_id = client.get_service(self.uuid).model_deployer_id
            if model_deployer_id:
                model_deployer = StackComponent.from_model(
                    client.get_stack_component(
                        StackComponentType.MODEL_DEPLOYER,
                        name_id_or_prefix=model_deployer_id,
                    )
                )
            else:
                model_deployer = (
                    SagemakerModelDeployer.get_active_model_deployer()
                )
            self._model_deployer = cast(SagemakerModelDeployer, model_deployer)

        return self._model_deployer

    @property
    def boto_session(self) -> boto3.Session:
        """Authenticated boto3 session of the model deployer.

        Returns:
            The boto3 session.
        """
        return self.model_deployer.get_boto_session()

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
    def _call_unless_not_found(
        call: Callable[..., Any], **kwargs: Any
    ) -> Optional[Dict[str, Any]]:
        """Call a SageMaker client method unless the resource does not exist.

        Args:
            call: The SageMaker client method.
            **kwargs: Arguments of the method.

        Raises:
            ClientError: If the call fails for a reason other than a missing
                resource.

        Returns:
            The response, or None if the resource does not exist.
        """
        try:
            return cast(Dict[str, Any], call(**kwargs))
        except ClientError as e:
            details = e.response.get("Error", {})
            if details.get("Code") == "ValidationException" and (
                "Could not find" in details.get("Message", "")
            ):
                return None
            raise

    def _describe_endpoint(self) -> Optional[Dict[str, Any]]:
        """Describe the SageMaker endpoint.

        Returns:
            The endpoint description, or None if the endpoint does not exist.
        """
        return self._call_unless_not_found(
            self.boto_session.client("sagemaker").describe_endpoint,
            EndpointName=self.endpoint_name,
        )

    def _serves_endpoint(self, endpoint: Dict[str, Any]) -> bool:
        """Check whether the endpoint uses or is switching to the endpoint config of the service.

        Args:
            endpoint: The endpoint description.

        Returns:
            Whether the endpoint uses or is switching to the endpoint config
            of the service.
        """
        return self.resource_name in {
            endpoint["EndpointConfigName"],
            endpoint.get("PendingDeploymentSummary", {}).get(
                "EndpointConfigName"
            ),
        }

    def provision(self) -> None:
        """Create the SageMaker model and endpoint config of the service and switch the endpoint to them.

        Raises:
            ValueError: If the service config has no image URI.
        """
        if not self.config.image_uri:
            raise ValueError("Service config is missing the image URI.")

        client = self.boto_session.client("sagemaker")
        container: Dict[str, Any] = {
            "Image": self.config.image_uri,
            "Environment": self.config.environment,
        }
        if self.config.model_data_url:
            container["ModelDataUrl"] = self.config.model_data_url

        if not self._call_unless_not_found(
            client.describe_model, ModelName=self.resource_name
        ):
            client.create_model(
                ModelName=self.resource_name,
                PrimaryContainer=container,
                ExecutionRoleArn=self.model_deployer.config.role,
            )
        if not self._call_unless_not_found(
            client.describe_endpoint_config,
            EndpointConfigName=self.resource_name,
        ):
            client.create_endpoint_config(
                EndpointConfigName=self.resource_name,
                ProductionVariants=[
                    {
                        "VariantName": VARIANT_NAME,
                        "ModelName": self.resource_name,
                        "InstanceType": self.config.instance_type,
                        "InitialInstanceCount": self.config.initial_instance_count,
                    }
                ],
            )

        endpoint = self._describe_endpoint()
        if endpoint is None:
            client.create_endpoint(
                EndpointName=self.endpoint_name,
                EndpointConfigName=self.resource_name,
            )
            logger.info(
                f"Requested creation of SageMaker endpoint `{self.endpoint_name}`."
            )
        elif not self._serves_endpoint(endpoint):
            client.update_endpoint(
                EndpointName=self.endpoint_name,
                EndpointConfigName=self.resource_name,
            )
            logger.info(
                f"Requested update of SageMaker endpoint `{self.endpoint_name}`."
            )

    def check_status(self) -> Tuple[ServiceState, str]:
        """Check the current operational state of the SageMaker endpoint.

        Returns:
            The operational state of the SageMaker endpoint and a message
            providing additional information about that state.
        """
        endpoint = self._describe_endpoint()
        if endpoint is None:
            return ServiceState.INACTIVE, "SageMaker endpoint not found."

        pending_endpoint_config_name = endpoint.get(
            "PendingDeploymentSummary", {}
        ).get("EndpointConfigName")
        if pending_endpoint_config_name == self.resource_name:
            return ServiceState.PENDING_STARTUP, ""
        if endpoint["EndpointConfigName"] != self.resource_name:
            return (
                ServiceState.INACTIVE,
                f"SageMaker endpoint uses the endpoint config "
                f"`{endpoint['EndpointConfigName']}`.",
            )
        if pending_endpoint_config_name:
            return ServiceState.ACTIVE, ""

        status = endpoint["EndpointStatus"]
        if status in SERVING_ENDPOINT_STATUSES:
            return ServiceState.ACTIVE, ""
        if status == "Deleting":
            return ServiceState.PENDING_SHUTDOWN, ""
        if status in ERROR_ENDPOINT_STATUSES:
            return (
                ServiceState.ERROR,
                endpoint.get("FailureReason", f"Endpoint status: {status}"),
            )
        return ServiceState.PENDING_STARTUP, ""

    def deprovision(self, force: bool = False) -> None:
        """Delete the SageMaker endpoint if it uses the endpoint config of the service.

        Args:
            force: if True, the remote deployment instance will be
                forcefully deprovisioned.
        """
        endpoint = self._describe_endpoint()
        if endpoint and self._serves_endpoint(endpoint):
            self._call_unless_not_found(
                self.boto_session.client("sagemaker").delete_endpoint,
                EndpointName=self.endpoint_name,
            )

    def delete_resources(self) -> None:
        """Delete the SageMaker model and endpoint config of the service."""
        client = self.boto_session.client("sagemaker")
        self._call_unless_not_found(
            client.delete_endpoint_config,
            EndpointConfigName=self.resource_name,
        )
        self._call_unless_not_found(
            client.delete_model, ModelName=self.resource_name
        )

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
