#  Copyright (c) ZenML GmbH 2027. All Rights Reserved.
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
"""Unit tests for authorized OAuth2 device endpoints."""

from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from zenml.zen_server.routers import devices_endpoints as endpoints


def _auth_context(*, user_id, is_admin: bool):
    return SimpleNamespace(user=SimpleNamespace(id=user_id, is_admin=is_admin))


def test_list_authorized_devices_scopes_non_admin_only(monkeypatch) -> None:
    """Admins can list across users while non-admins are scoped to self."""
    store = Mock()
    store.list_authorized_devices.return_value = "page"
    monkeypatch.setattr(endpoints, "zen_store", lambda: store)

    admin_filter = Mock()
    res_admin = endpoints.list_authorized_devices.__wrapped__(
        filter_model=admin_filter,
        hydrate=False,
        auth_context=_auth_context(user_id=uuid4(), is_admin=True),
    )
    assert res_admin == "page"
    admin_filter.set_scope_user.assert_not_called()

    user_id = uuid4()
    user_filter = Mock()
    res_user = endpoints.list_authorized_devices.__wrapped__(
        filter_model=user_filter,
        hydrate=False,
        auth_context=_auth_context(user_id=user_id, is_admin=False),
    )
    assert res_user == "page"
    user_filter.set_scope_user.assert_called_once_with(user_id)


def test_admin_can_get_update_and_delete_other_users_device(
    monkeypatch,
) -> None:
    """Administrators can inspect, update, and remove another user's device."""
    owner_id = uuid4()
    admin_ctx = _auth_context(user_id=uuid4(), is_admin=True)
    device_id = uuid4()
    device = SimpleNamespace(id=device_id, user_id=owner_id)

    store = Mock()
    store.get_authorized_device.return_value = device
    store.update_authorized_device.return_value = "updated"
    monkeypatch.setattr(endpoints, "zen_store", lambda: store)

    fetched = endpoints.get_authorization_device.__wrapped__(
        device_id=device_id,
        user_code=None,
        hydrate=False,
        auth_context=admin_ctx,
    )
    assert fetched is device

    updated = endpoints.update_authorized_device.__wrapped__(
        device_id=device_id,
        update=Mock(),
        auth_context=admin_ctx,
    )
    assert updated == "updated"

    endpoints.delete_authorized_device.__wrapped__(
        device_id=device_id,
        auth_context=admin_ctx,
    )
    store.delete_authorized_device.assert_called_once_with(device_id=device_id)


def test_non_admin_cannot_access_or_delete_other_users_device(
    monkeypatch,
) -> None:
    """Regular users are blocked from viewing, updating, or deleting others' devices."""
    owner_id = uuid4()
    other_ctx = _auth_context(user_id=uuid4(), is_admin=False)
    device_id = uuid4()
    device = SimpleNamespace(id=device_id, user_id=owner_id)

    store = Mock()
    store.get_authorized_device.return_value = device
    monkeypatch.setattr(endpoints, "zen_store", lambda: store)

    with pytest.raises(KeyError):
        endpoints.get_authorization_device.__wrapped__(
            device_id=device_id,
            user_code=None,
            hydrate=False,
            auth_context=other_ctx,
        )

    with pytest.raises(KeyError):
        endpoints.update_authorized_device.__wrapped__(
            device_id=device_id,
            update=Mock(),
            auth_context=other_ctx,
        )

    with pytest.raises(KeyError):
        endpoints.delete_authorized_device.__wrapped__(
            device_id=device_id,
            auth_context=other_ctx,
        )

    store.update_authorized_device.assert_not_called()
    store.delete_authorized_device.assert_not_called()
