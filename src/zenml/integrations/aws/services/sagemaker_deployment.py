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
    Set,
    Tuple,
    cast,
)
from uuid import UUID, uuid4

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
MAX_RESOURCE_NAME_LENGTH = 63
MAX_ENDPOINT_NAME_LENGTH = MAX_RESOURCE_NAME_LENGTH - UUID_SLICE_LENGTH - 1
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

    @property
    def endpoint_name(self) -> str:
        """Name of the SageMaker endpoint.

        Raises:
            RuntimeError: If the config has no model deployer ID.

        Returns:
            The endpoint name.
        """
        if not self.model_deployer_id:
            raise RuntimeError(
                "Service config is missing the model deployer ID."
            )

        suffix = str(self.model_deployer_id)[:UUID_SLICE_LENGTH]
        prefix = re.sub(r"[^a-zA-Z0-9-]", "-", self.service_name)
        prefix = prefix[: MAX_ENDPOINT_NAME_LENGTH - len(suffix) - 1]
        prefix = prefix.strip("-")
        return f"{prefix}-{suffix}" if prefix else suffix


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

    @property
    def endpoint_name(self) -> str:
        """Name of the SageMaker endpoint.

        Returns:
            The endpoint name.
        """
        return self.config.endpoint_name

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

    def provision(self) -> None:
        """Create a SageMaker model and endpoint config and create or update the endpoint.

        Raises:
            ValueError: If the service config has no image URI.
        """
        if not self.config.image_uri:
            raise ValueError("Service config is missing the image URI.")

        client = self.boto_session.client("sagemaker")
        resource_name = (
            f"{self.endpoint_name}-{uuid4().hex[:UUID_SLICE_LENGTH]}"
        )

        container: Dict[str, Any] = {
            "Image": self.config.image_uri,
            "Environment": self.config.environment,
        }
        if self.config.model_data_url:
            container["ModelDataUrl"] = self.config.model_data_url

        client.create_model(
            ModelName=resource_name,
            PrimaryContainer=container,
            ExecutionRoleArn=self.model_deployer.config.role,
        )
        client.create_endpoint_config(
            EndpointConfigName=resource_name,
            ProductionVariants=[
                {
                    "VariantName": VARIANT_NAME,
                    "ModelName": resource_name,
                    "InstanceType": self.config.instance_type,
                    "InitialInstanceCount": self.config.initial_instance_count,
                }
            ],
        )

        if self._call_unless_not_found(
            client.describe_endpoint, EndpointName=self.endpoint_name
        ):
            client.update_endpoint(
                EndpointName=self.endpoint_name,
                EndpointConfigName=resource_name,
            )
            logger.info(
                f"Requested update of SageMaker endpoint `{self.endpoint_name}`."
            )
        else:
            client.create_endpoint(
                EndpointName=self.endpoint_name,
                EndpointConfigName=resource_name,
            )
            logger.info(
                f"Requested creation of SageMaker endpoint `{self.endpoint_name}`."
            )

    def check_status(self) -> Tuple[ServiceState, str]:
        """Check the current operational state of the SageMaker endpoint.

        Returns:
            The operational state of the SageMaker endpoint and a message
            providing additional information about that state.
        """
        response = self._call_unless_not_found(
            self.boto_session.client("sagemaker").describe_endpoint,
            EndpointName=self.endpoint_name,
        )
        if response is None:
            return ServiceState.INACTIVE, "SageMaker endpoint not found."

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
        """
        self._call_unless_not_found(
            self.boto_session.client("sagemaker").delete_endpoint,
            EndpointName=self.endpoint_name,
        )

    def _list_resource_names(
        self, list_method: str, key: str, name_key: str
    ) -> List[str]:
        """List the names of the SageMaker resources of the endpoint.

        Args:
            list_method: Name of the SageMaker list method.
            key: Key of the resources in the list response.
            name_key: Key of the name in a resource.

        Returns:
            The resource names.
        """
        paginator = self.boto_session.client("sagemaker").get_paginator(
            list_method
        )
        prefix = f"{self.endpoint_name}-"
        return [
            resource[name_key]
            for page in paginator.paginate(NameContains=prefix)
            for resource in page[key]
            if resource[name_key].startswith(prefix)
        ]

    def delete_endpoint_configs_and_models(
        self, keep_active: bool = False
    ) -> None:
        """Delete the SageMaker endpoint configs and models of the endpoint.

        Args:
            keep_active: If True, keep the endpoint config and models that the
                endpoint uses. Nothing is deleted unless the endpoint is in
                service.
        """
        client = self.boto_session.client("sagemaker")
        active_endpoint_configs: Set[str] = set()
        active_models: Set[str] = set()
        if keep_active:
            endpoint = self._call_unless_not_found(
                client.describe_endpoint, EndpointName=self.endpoint_name
            )
            if not endpoint or endpoint["EndpointStatus"] != "InService":
                return

            active_endpoint_configs.add(endpoint["EndpointConfigName"])
            endpoint_config = client.describe_endpoint_config(
                EndpointConfigName=endpoint["EndpointConfigName"]
            )
            active_models.update(
                variant["ModelName"]
                for variant in endpoint_config["ProductionVariants"]
            )

        for endpoint_config_name in self._list_resource_names(
            "list_endpoint_configs", "EndpointConfigs", "EndpointConfigName"
        ):
            if endpoint_config_name not in active_endpoint_configs:
                self._call_unless_not_found(
                    client.delete_endpoint_config,
                    EndpointConfigName=endpoint_config_name,
                )

        for model_name in self._list_resource_names(
            "list_models", "Models", "ModelName"
        ):
            if model_name not in active_models:
                self._call_unless_not_found(
                    client.delete_model, ModelName=model_name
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
