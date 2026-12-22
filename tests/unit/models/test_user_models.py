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


from datetime import datetime, timezone
from uuid import uuid4

import pytest
from pydantic import ValidationError

from zenml.constants import STR_FIELD_MAX_LENGTH
from zenml.models import (
    ServiceAccountResponse,
    ServiceAccountResponseBody,
    ServiceAccountResponseMetadata,
    UserRequest,
    UserResponseMetadata,
)

UUID_BASE_STRING = "00000000-0000-0000-0000-000000000000"


def test_user_request_model_fails_with_long_password():
    """Test that the user request model fails with long passwords."""
    long_password = "a" * (STR_FIELD_MAX_LENGTH + 1)
    with pytest.raises(ValidationError):
        UserRequest(password=long_password, is_admin=False)


def test_user_request_model_fails_with_long_activation_token():
    """Test that the user request model fails with long activation tokens."""
    long_token = "a" * (STR_FIELD_MAX_LENGTH + 1)
    with pytest.raises(ValidationError):
        UserRequest(activation_token=long_token, is_admin=False)


def test_service_account_to_user_model_preserves_user_fields():
    """Test converting a service account response to a user response."""
    now = datetime.now(timezone.utc)
    account_id = uuid4()
    external_user_id = uuid4()
    service_account = ServiceAccountResponse(
        id=account_id,
        name="ci-bot",
        body=ServiceAccountResponseBody(
            created=now,
            updated=now,
            full_name="CI Bot",
            active=True,
            avatar_url="https://example.com/avatar.png",
        ),
        metadata=ServiceAccountResponseMetadata(
            description="Automated service account",
            external_user_id=external_user_id,
        ),
    )

    user = service_account.to_user_model()

    assert user.id == account_id
    assert user.name == "ci-bot"
    assert user.full_name == "CI Bot"
    assert user.active is True
    assert user.is_service_account is True
    assert user.email_opted_in is False
    assert user.is_admin is False
    assert user.avatar_url == "https://example.com/avatar.png"
    assert user.created == now
    assert user.updated == now
    assert isinstance(user.metadata, UserResponseMetadata)
    assert user.external_user_id == external_user_id
    assert not hasattr(user.metadata, "description")
    assert "description" not in user.metadata.model_dump()
