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
"""Amazon SageMaker model deployer flavor."""

from typing import TYPE_CHECKING, Optional, Type

from pydantic import Field

from zenml.config.base_settings import BaseSettings
from zenml.integrations.aws import (
    AWS_RESOURCE_TYPE,
    AWS_SAGEMAKER_MODEL_DEPLOYER_FLAVOR,
)
from zenml.model_deployers.base_model_deployer import (
    BaseModelDeployerConfig,
    BaseModelDeployerFlavor,
)
from zenml.models import ServiceConnectorRequirements

if TYPE_CHECKING:
    from zenml.integrations.aws.model_deployers import SagemakerModelDeployer


class SagemakerModelDeployerSettings(BaseSettings):
    """Settings for the SageMaker model deployer."""

    instance_type: str = Field(
        "ml.m5.large",
        description="Instance type of the endpoint instances used for "
        "deployments that do not set an instance type. "
        "Example: 'ml.m5.xlarge'",
    )
    initial_instance_count: int = Field(
        1,
        description="Number of endpoint instances used for deployments that "
        "do not set an instance count.",
    )


class SagemakerModelDeployerConfig(
    BaseModelDeployerConfig, SagemakerModelDeployerSettings
):
    """Config for the SageMaker model deployer."""

    role: str = Field(
        ...,
        description="The IAM role ARN that SageMaker assumes to pull the "
        "serving image and model data and to run the endpoint instances.",
    )
    bucket: Optional[str] = Field(
        None,
        description="Name of the S3 bucket used to store packaged model "
        "archives. If not provided, a default bucket will be created based "
        "on the format: 'sagemaker-{region}-{aws-account-id}'.",
    )

    @property
    def is_remote(self) -> bool:
        """Checks if this stack component is running remotely.

        This designation is used to determine if the stack component can be
        used with a local ZenML database or if it requires a remote ZenML
        server.

        Returns:
            True if this config is for a remote component, False otherwise.
        """
        return True


class SagemakerModelDeployerFlavor(BaseModelDeployerFlavor):
    """Flavor for the SageMaker model deployer."""

    @property
    def name(self) -> str:
        """Name of the flavor.

        Returns:
            The name of the flavor.
        """
        return AWS_SAGEMAKER_MODEL_DEPLOYER_FLAVOR

    @property
    def display_name(self) -> str:
        """Display name of the flavor.

        Returns:
            The display name of the flavor.
        """
        return "SageMaker"

    @property
    def service_connector_requirements(
        self,
    ) -> Optional[ServiceConnectorRequirements]:
        """Service connector resource requirements for service connectors.

        Specifies resource requirements that are used to filter the available
        service connector types that are compatible with this flavor.

        Returns:
            Requirements for compatible service connectors, if a service
            connector is required for this flavor.
        """
        return ServiceConnectorRequirements(resource_type=AWS_RESOURCE_TYPE)

    @property
    def docs_url(self) -> Optional[str]:
        """A url to point at docs explaining this flavor.

        Returns:
            A flavor docs url.
        """
        return self.generate_default_docs_url()

    @property
    def sdk_docs_url(self) -> Optional[str]:
        """A url to point at SDK docs explaining this flavor.

        Returns:
            A flavor SDK docs url.
        """
        return self.generate_default_sdk_docs_url()

    @property
    def logo_url(self) -> str:
        """A url to represent the flavor in the dashboard.

        Returns:
            The flavor logo.
        """
        return "https://public-flavor-logos.s3.eu-central-1.amazonaws.com/step_operator/sagemaker.png"

    @property
    def config_class(self) -> Type[SagemakerModelDeployerConfig]:
        """Returns SagemakerModelDeployerConfig config class.

        Returns:
            The config class.
        """
        return SagemakerModelDeployerConfig

    @property
    def implementation_class(self) -> Type["SagemakerModelDeployer"]:
        """Implementation class.

        Returns:
            The implementation class.
        """
        from zenml.integrations.aws.model_deployers import (
            SagemakerModelDeployer,
        )

        return SagemakerModelDeployer
