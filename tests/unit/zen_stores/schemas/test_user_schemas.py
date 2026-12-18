#  Copyright (c) ZenML GmbH 2026. All Rights Reserved.
#
#  Licensed under the Apache License, Version 2.0 (the "License");
#  you may not use this file except in compliance with the License.
#  You may obtain a copy of the License at:
#
#       http://www.apache.org/licenses/LICENSE-2.0
#
#  Unless required by applicable law or agreed to in writing, software
#  distributed under the License is distributed on an "AS IS" BASIS,
#  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express
#  or implied. See the License for the specific language governing
#  permissions and limitations under the License.
"""Tests for user schemas."""

from uuid import uuid4

import pytest

from zenml.zen_stores.schemas import UserSchema


@pytest.mark.parametrize("include_private", [True, False])
def test_default_project_is_only_included_as_private_information(
    include_private: bool,
) -> None:
    """Tests that the default project is hidden from other users."""
    default_project_id = uuid4()
    user = UserSchema(
        name="user",
        full_name="",
        active=True,
        is_service_account=False,
        is_admin=False,
        default_project_id=default_project_id,
    )

    model = user.to_model(include_private=include_private)

    assert model.default_project_id == (
        default_project_id if include_private else None
    )
