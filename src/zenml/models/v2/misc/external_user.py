#  Copyright (c) ZenML GmbH 2022. All Rights Reserved.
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
"""Models representing users."""

from typing import Any, Dict, Optional
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    ValidatorFunctionWrapHandler,
    field_validator,
)

from zenml.logger import get_logger

logger = get_logger(__name__)


class ServerProIdentity(BaseModel):
    """The ZenML Pro organization and names of the workspace a server serves.

    A server deployed before its owner is known learns these from the ZenML
    Pro API at its first sign-in. All fields are required, so an identity is
    either complete or absent.
    """

    organization_id: UUID
    organization_name: str = Field(min_length=1)
    workspace_name: str = Field(min_length=1)


class ExternalUserModel(BaseModel):
    """External user model."""

    id: UUID
    username: str
    email: Optional[str] = None
    name: Optional[str] = None
    is_superuser: bool = False
    is_service_account: bool = False
    avatar_url: Optional[str] = None
    oidc_claims: Optional[Dict[str, Any]] = None
    # Older ZenML Pro APIs leave out the workspace the server serves.
    workspace: Optional[ServerProIdentity] = None

    model_config = ConfigDict(extra="ignore")

    @field_validator("workspace", mode="wrap")
    @classmethod
    def _ignore_incomplete_workspace(
        cls, value: Any, handler: ValidatorFunctionWrapHandler
    ) -> Optional[ServerProIdentity]:
        """Treat an incomplete workspace identity as a missing one.

        A server with a configured organization never needs the identity, so
        a malformed one must not refuse its users.

        Args:
            value: The workspace identity reported by the ZenML Pro API.
            handler: The default validation handler.

        Returns:
            The workspace identity, or None if it is incomplete.
        """
        try:
            identity: Optional[ServerProIdentity] = handler(value)
        except ValidationError as exc:
            logger.warning(
                "Ignoring incomplete workspace identity from the ZenML Pro "
                "API: %s",
                exc,
            )
            return None
        return identity
