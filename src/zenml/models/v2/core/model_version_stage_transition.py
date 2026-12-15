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
"""Models representing model version stage transitions."""

from typing import Optional
from uuid import UUID

from pydantic import ConfigDict, Field

from zenml.constants import STR_FIELD_MAX_LENGTH
from zenml.models.v2.base.filter import StringFilterOption, UUIDFilterOption
from zenml.models.v2.base.scoped import (
    ProjectScopedFilter,
    ProjectScopedResponse,
    ProjectScopedResponseBody,
    ProjectScopedResponseMetadata,
    ProjectScopedResponseResources,
)

# ------------------ Response Model ------------------


class ModelVersionStageTransitionResponseBody(ProjectScopedResponseBody):
    """Response body for model version stage transitions."""

    model_id: UUID = Field(
        title="The ID of the model.",
    )
    model_version_id: UUID = Field(
        title="The ID of the model version that changed stage.",
    )
    from_stage: Optional[str] = Field(
        default=None,
        title="The stage of the model version before the transition.",
        max_length=STR_FIELD_MAX_LENGTH,
    )
    to_stage: Optional[str] = Field(
        default=None,
        title="The stage of the model version after the transition.",
        max_length=STR_FIELD_MAX_LENGTH,
    )
    replaced_model_version_id: Optional[UUID] = Field(
        default=None,
        title="The ID of the model version that was in the target stage "
        "before the transition.",
    )

    model_config = ConfigDict(protected_namespaces=())


class ModelVersionStageTransitionResponseMetadata(
    ProjectScopedResponseMetadata
):
    """Response metadata for model version stage transitions."""


class ModelVersionStageTransitionResponseResources(
    ProjectScopedResponseResources
):
    """Class for all resource models associated with the model version stage transition entity."""


class ModelVersionStageTransitionResponse(
    ProjectScopedResponse[
        ModelVersionStageTransitionResponseBody,
        ModelVersionStageTransitionResponseMetadata,
        ModelVersionStageTransitionResponseResources,
    ]
):
    """Response model for model version stage transitions."""

    model_config = ConfigDict(protected_namespaces=())

    def get_hydrated_version(self) -> "ModelVersionStageTransitionResponse":
        """Get the hydrated version of this model version stage transition.

        Returns:
            an instance of the same entity with the metadata field attached.
        """
        return self

    # Body and metadata properties

    @property
    def model_id(self) -> UUID:
        """The `model_id` property.

        Returns:
            the value of the property.
        """
        return self.get_body().model_id

    @property
    def model_version_id(self) -> UUID:
        """The `model_version_id` property.

        Returns:
            the value of the property.
        """
        return self.get_body().model_version_id

    @property
    def from_stage(self) -> Optional[str]:
        """The `from_stage` property.

        Returns:
            the value of the property.
        """
        return self.get_body().from_stage

    @property
    def to_stage(self) -> Optional[str]:
        """The `to_stage` property.

        Returns:
            the value of the property.
        """
        return self.get_body().to_stage

    @property
    def replaced_model_version_id(self) -> Optional[UUID]:
        """The `replaced_model_version_id` property.

        Returns:
            the value of the property.
        """
        return self.get_body().replaced_model_version_id


# ------------------ Filter Model ------------------


class ModelVersionStageTransitionFilter(ProjectScopedFilter):
    """Model to enable advanced filtering of model version stage transitions."""

    model_id: UUIDFilterOption = Field(
        default=None,
        description="Model of this stage transition",
        union_mode="left_to_right",
    )
    model_version_id: UUIDFilterOption = Field(
        default=None,
        description="Model version of this stage transition",
        union_mode="left_to_right",
    )
    from_stage: StringFilterOption = Field(
        default=None,
        description="Stage before this stage transition",
    )
    to_stage: StringFilterOption = Field(
        default=None,
        description="Stage after this stage transition",
    )
    replaced_model_version_id: UUIDFilterOption = Field(
        default=None,
        description="Model version replaced by this stage transition",
        union_mode="left_to_right",
    )

    model_config = ConfigDict(protected_namespaces=())
