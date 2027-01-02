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
"""Unit tests for ZenML server authentication helpers."""

from datetime import datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from zenml.client import Client
from zenml.config.server_config import ServerConfiguration
from zenml.constants import (
    ENV_ZENML_SERVER,
    ENV_ZENML_SERVER_AUTH_SCHEME,
    LINUX_GID_CLAIM_KEY,
    LINUX_UID_CLAIM_KEY,
    ZENML_API_KEY_PREFIX,
    ZENML_PRO_API_KEY_PREFIX,
)
from zenml.enums import AuthScheme
from zenml.exceptions import CredentialsNotValid, IllegalOperationError
from zenml.models import APIKeyInternalResponse, UserResponse, UserUpdate
from zenml.models.v2.core.api_key import APIKeyResponseMetadata
from zenml.models.v2.core.user import UserResponseMetadata
from zenml.zen_server import auth


class _ApiKey:
    def __init__(self, *, external_user_id=None):
        self.id = uuid4()
        self.name = "test-key"
        self.active = True
        self.service_account = SimpleNamespace(
            active=True,
            external_user_id=external_user_id,
            name="test-service-account",
        )
        self.verified_keys = []

    def verify_key(self, key: str) -> bool:
        self.verified_keys.append(key)
        return key == "valid"

    def is_token_generation_valid(self, token_generation):
        return True


class _ZenStore:
    def __init__(self, api_key: _ApiKey):
        self.api_key = api_key
        self.updated_api_key_ids = []

    def get_internal_api_key(self, api_key_id):
        assert api_key_id == self.api_key.id
        return self.api_key

    def update_internal_api_key(self, api_key_id, _):
        self.updated_api_key_ids.append(api_key_id)


def _api_key_model(
    *,
    key_generation: int,
    last_rotated: datetime,
    retain_period_minutes: int,
    service_account=None,
) -> APIKeyInternalResponse:
    return APIKeyInternalResponse.model_construct(
        id=uuid4(),
        name="test-key",
        key_generation=key_generation,
        body=SimpleNamespace(active=True, service_account=service_account),
        metadata=APIKeyResponseMetadata(
            description="",
            retain_period_minutes=retain_period_minutes,
            last_login=None,
            last_rotated=last_rotated,
        ),
    )


def _user_model(
    *,
    password_changed_at=None,
    is_service_account: bool = False,
    external_user_id=None,
    user_metadata=None,
) -> UserResponse:
    return UserResponse.model_construct(
        id=uuid4(),
        name="test-user",
        body=SimpleNamespace(
            active=True, is_service_account=is_service_account
        ),
        metadata=UserResponseMetadata(
            password_changed_at=password_changed_at,
            email=None,
            external_user_id=external_user_id,
            user_metadata=user_metadata or {},
        ),
    )


def test_fetch_and_verify_api_key_rejects_empty_key(monkeypatch):
    """Ensure empty client-supplied API key secrets are still verified."""
    api_key = _ApiKey()
    monkeypatch.setattr(auth, "zen_store", lambda: _ZenStore(api_key))

    with pytest.raises(CredentialsNotValid):
        auth._fetch_and_verify_api_key(api_key_id=api_key.id, key_to_verify="")

    assert api_key.verified_keys == [""]


def test_fetch_and_verify_api_key_allows_internal_skip(monkeypatch):
    """Ensure the internal JWT re-auth path can still skip key verification."""
    api_key = _ApiKey()
    store = _ZenStore(api_key)
    monkeypatch.setattr(auth, "zen_store", lambda: store)

    auth._fetch_and_verify_api_key(api_key_id=api_key.id, key_to_verify=None)

    assert api_key.verified_keys == []
    assert store.updated_api_key_ids == [api_key.id]


def test_fetch_and_verify_api_key_allows_adopted_service_account(monkeypatch):
    """Ensure adopted service accounts retain their existing API keys."""
    api_key = _ApiKey(external_user_id=uuid4())
    store = _ZenStore(api_key)
    warnings = []
    monkeypatch.setattr(auth, "zen_store", lambda: store)
    monkeypatch.setattr(
        auth.logger, "warning", lambda message: warnings.append(message)
    )

    result = auth._fetch_and_verify_api_key(
        api_key_id=api_key.id, key_to_verify="valid"
    )

    assert result is api_key
    assert api_key.verified_keys == ["valid"]
    assert store.updated_api_key_ids == [api_key.id]
    assert warnings == [
        "Authentication warning: using an API key associated with an external "
        "service account to authenticate to the ZenML server"
    ]


def test_authenticate_api_key_keeps_pro_api_key_flow(monkeypatch):
    """Ensure ZenML Pro API keys continue through external authentication."""
    user = _user_model()
    auth_context = auth.AuthContext(user=user)
    authenticated_tokens = []

    def authenticate_external_user(external_access_token):
        authenticated_tokens.append(external_access_token)
        return auth_context

    monkeypatch.setattr(
        auth, "authenticate_external_user", authenticate_external_user
    )

    token = f"{ZENML_PRO_API_KEY_PREFIX}test-token"

    assert auth.authenticate_api_key(api_key=token) is auth_context
    assert authenticated_tokens == [token]


def test_authenticate_api_key_allows_local_keys_for_external_auth(
    monkeypatch,
):
    """Ensure existing local service account API keys remain usable."""
    user = _user_model(is_service_account=True)
    service_account = SimpleNamespace(to_user_model=lambda: user)
    api_key = _api_key_model(
        key_generation=1,
        last_rotated=datetime.utcnow(),
        retain_period_minutes=0,
        service_account=service_account,
    )
    fetch_calls = []

    monkeypatch.setattr(
        auth,
        "server_config",
        lambda: SimpleNamespace(
            auth_scheme=AuthScheme.EXTERNAL, is_pro_server=False
        ),
    )
    monkeypatch.setattr(
        auth.APIKey,
        "decode_api_key",
        lambda _: SimpleNamespace(id=api_key.id, key="valid"),
    )
    monkeypatch.setattr(
        auth,
        "_fetch_and_verify_api_key",
        lambda **kwargs: fetch_calls.append(kwargs) or api_key,
    )

    auth_context = auth.authenticate_api_key(
        api_key=f"{ZENML_API_KEY_PREFIX}test-token"
    )

    assert auth_context.user is user
    assert auth_context.api_key is api_key
    assert fetch_calls == [
        {"api_key_id": api_key.id, "key_to_verify": "valid"}
    ]


@pytest.mark.parametrize(
    ("external_claims", "expected_claims"),
    [
        (
            {
                LINUX_UID_CLAIM_KEY: 1001,
                LINUX_GID_CLAIM_KEY: "1002",
                "department": "engineering",
            },
            {
                LINUX_UID_CLAIM_KEY: 1001,
                LINUX_GID_CLAIM_KEY: "1002",
                "department": "engineering",
            },
        ),
        ({}, {}),
        (None, None),
    ],
)
def test_external_authentication_synchronizes_oidc_claims(
    monkeypatch,
    external_claims,
    expected_claims,
):
    """External auth synchronizes claims separately from user metadata."""
    external_user_id = uuid4()
    existing_user = _user_model(
        external_user_id=external_user_id,
        user_metadata={
            "local": "value",
            LINUX_UID_CLAIM_KEY: 42,
            LINUX_GID_CLAIM_KEY: 43,
        },
    )
    updates = []

    class Store:
        def list_users(self, _):
            return SimpleNamespace(items=[existing_user])

        def update_user(self, user_id, user_update):
            assert user_id == existing_user.id
            updates.append(user_update)
            return existing_user

        def get_user(self, user_name_or_id, include_private):
            assert user_name_or_id == existing_user.id
            assert include_private
            return existing_user

    class Response:
        status_code = 200

        @staticmethod
        def json():
            payload = {
                "id": str(external_user_id),
                "username": "test-user",
                "email": "test@example.com",
            }
            if external_claims is not None:
                payload["oidc_claims"] = external_claims
            return payload

    monkeypatch.setattr(auth, "zen_store", lambda: Store())
    monkeypatch.setattr(
        auth,
        "server_config",
        lambda: SimpleNamespace(
            external_user_info_url="https://example.com/authorize",
            get_external_server_id=lambda: uuid4(),
            is_pro_server=False,
        ),
    )
    monkeypatch.setattr(
        auth.requests, "get", lambda *args, **kwargs: Response()
    )

    auth.authenticate_external_user("external-token")

    assert len(updates) == 1
    assert updates[0].oidc_claims == expected_claims
    assert "oidc_claims" in updates[0].model_fields_set
    assert updates[0].user_metadata is None


def test_external_authentication_demotes_the_only_workspace_admin(
    clean_client: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An external role change takes effect even for the last local admin."""
    store = clean_client.zen_store
    admin = clean_client.active_user
    monkeypatch.setenv(ENV_ZENML_SERVER, "true")
    monkeypatch.setenv(ENV_ZENML_SERVER_AUTH_SCHEME, AuthScheme.EXTERNAL.value)
    monkeypatch.setenv(
        "ZENML_SERVER_EXTERNAL_LOGIN_URL", "https://example.com"
    )
    monkeypatch.setenv(
        "ZENML_SERVER_EXTERNAL_USER_INFO_URL", "https://example.com/authorize"
    )
    config = ServerConfiguration.get_server_config()
    monkeypatch.setattr(auth, "server_config", lambda: config)
    monkeypatch.setattr(auth, "zen_store", lambda: store)

    payload = {
        "id": str(uuid4()),
        "username": admin.name,
        "email": "admin@example.com",
        "is_superuser": True,
    }
    response = SimpleNamespace(status_code=200, json=lambda: payload)
    monkeypatch.setattr(auth.requests, "get", lambda *args, **kwargs: response)

    initial_user = auth.authenticate_external_user("external-token").user
    assert initial_user.id == admin.id
    assert initial_user.is_admin

    payload["is_superuser"] = False
    updated_user = auth.authenticate_external_user("external-token").user

    assert updated_user.id == admin.id
    assert updated_user.is_admin is False
    assert store.get_user(admin.id).is_admin is False


def test_standalone_server_protects_the_only_workspace_admin(
    clean_client: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Locally managed accounts still require at least one admin."""
    store = clean_client.zen_store
    admin = clean_client.active_user
    monkeypatch.setenv(ENV_ZENML_SERVER, "true")
    monkeypatch.setenv(
        ENV_ZENML_SERVER_AUTH_SCHEME, AuthScheme.OAUTH2_PASSWORD_BEARER.value
    )

    with pytest.raises(IllegalOperationError, match="only admin account"):
        store.update_user(admin.id, UserUpdate(is_admin=False))

    assert store.get_user(admin.id).is_admin


def test_authenticate_credentials_allows_local_service_account_token_for_external_auth(
    monkeypatch,
):
    """Ensure server-issued JWTs work for local service accounts."""
    user = _user_model(is_service_account=True)
    decoded_token = auth.JWTToken(
        user_id=user.id,
        issued_at=datetime.utcnow(),
    )

    class Store:
        def get_user(self, user_name_or_id, include_private):
            assert user_name_or_id == user.id
            assert include_private
            return user

    monkeypatch.setattr(auth, "zen_store", lambda: Store())
    monkeypatch.setattr(
        auth,
        "server_config",
        lambda: SimpleNamespace(
            auth_scheme=AuthScheme.EXTERNAL, is_pro_server=False
        ),
    )
    monkeypatch.setattr(
        auth.JWTToken, "decode_token", lambda token: decoded_token
    )

    auth_context = auth.authenticate_credentials(access_token="access-token")

    assert auth_context.user is user
    assert auth_context.api_key is None


def test_authenticate_credentials_rejects_local_user_token_for_external_auth(
    monkeypatch,
):
    """Ensure external auth still rejects JWTs for local user accounts."""
    user = _user_model()
    decoded_token = auth.JWTToken(
        user_id=user.id,
        issued_at=datetime.utcnow(),
    )

    class Store:
        def get_user(self, user_name_or_id, include_private):
            assert user_name_or_id == user.id
            assert include_private
            return user

    monkeypatch.setattr(auth, "zen_store", lambda: Store())
    monkeypatch.setattr(
        auth,
        "server_config",
        lambda: SimpleNamespace(
            auth_scheme=AuthScheme.EXTERNAL, is_pro_server=False
        ),
    )
    monkeypatch.setattr(
        auth.JWTToken, "decode_token", lambda token: decoded_token
    )

    with pytest.raises(CredentialsNotValid):
        auth.authenticate_credentials(access_token="access-token")


def test_authenticate_credentials_allows_local_service_account_api_key_token_for_external_auth(
    monkeypatch,
):
    """Ensure API key-issued JWTs remain usable for local service accounts."""
    user = _user_model(is_service_account=True)
    api_key = _api_key_model(
        key_generation=1,
        last_rotated=datetime.utcnow(),
        retain_period_minutes=0,
    )
    decoded_token = auth.JWTToken(
        user_id=user.id,
        issued_at=datetime.utcnow(),
        api_key_id=api_key.id,
    )
    fetch_calls = []

    class Store:
        def get_user(self, user_name_or_id, include_private):
            assert user_name_or_id == user.id
            assert include_private
            return user

    monkeypatch.setattr(auth, "zen_store", lambda: Store())
    monkeypatch.setattr(
        auth,
        "server_config",
        lambda: SimpleNamespace(
            auth_scheme=AuthScheme.EXTERNAL, is_pro_server=False
        ),
    )
    monkeypatch.setattr(
        auth.JWTToken, "decode_token", lambda token: decoded_token
    )
    monkeypatch.setattr(
        auth,
        "_fetch_and_verify_api_key",
        lambda *args, **kwargs: fetch_calls.append((args, kwargs)) or api_key,
    )

    auth_context = auth.authenticate_credentials(access_token="access-token")

    assert auth_context.user is user
    assert auth_context.api_key is api_key
    assert fetch_calls == [
        ((api_key.id,), {"token_generation": None}),
    ]


def test_authenticate_credentials_allows_token_for_existing_deployment(
    monkeypatch,
):
    """Ensure deployment-scoped tokens work while the deployment exists."""
    user = _user_model()
    deployment_id = uuid4()
    decoded_token = auth.JWTToken(
        user_id=user.id,
        issued_at=datetime.utcnow(),
        deployment_id=deployment_id,
    )
    deployment_calls = []

    class Store:
        def get_user(self, user_name_or_id, include_private):
            assert user_name_or_id == user.id
            assert include_private
            return user

        def get_deployment(self, requested_id, hydrate):
            deployment_calls.append((requested_id, hydrate))
            return SimpleNamespace(id=deployment_id)

    monkeypatch.setattr(auth, "zen_store", lambda: Store())
    monkeypatch.setattr(
        auth,
        "server_config",
        lambda: SimpleNamespace(
            auth_scheme=AuthScheme.OAUTH2_PASSWORD_BEARER,
            memcache_max_capacity=100,
            memcache_default_expiry=60,
            is_pro_server=False,
        ),
    )
    monkeypatch.setattr(
        auth.JWTToken, "decode_token", lambda token: decoded_token
    )

    auth_context = auth.authenticate_credentials(access_token="access-token")

    assert auth_context.access_token is decoded_token
    assert deployment_calls == [(deployment_id, False)]


def test_authenticate_credentials_rejects_token_for_missing_deployment(
    monkeypatch,
):
    """Ensure deployment-scoped tokens expire when deployment is deleted."""
    user = _user_model()
    deployment_id = uuid4()
    decoded_token = auth.JWTToken(
        user_id=user.id,
        issued_at=datetime.utcnow(),
        deployment_id=deployment_id,
    )

    class Store:
        def get_user(self, user_name_or_id, include_private):
            assert user_name_or_id == user.id
            assert include_private
            return user

        def get_deployment(self, requested_id, hydrate):
            assert requested_id == deployment_id
            assert not hydrate
            raise KeyError(deployment_id)

    monkeypatch.setattr(auth, "zen_store", lambda: Store())
    monkeypatch.setattr(
        auth,
        "server_config",
        lambda: SimpleNamespace(
            auth_scheme=AuthScheme.OAUTH2_PASSWORD_BEARER,
            memcache_max_capacity=100,
            memcache_default_expiry=60,
            is_pro_server=False,
        ),
    )
    monkeypatch.setattr(
        auth.JWTToken, "decode_token", lambda token: decoded_token
    )

    with pytest.raises(
        CredentialsNotValid,
        match=f"deployment {deployment_id} does not exist",
    ):
        auth.authenticate_credentials(access_token="access-token")


def test_api_key_token_generation_allows_legacy_tokens():
    """Ensure JWTs without a generation claim remain valid."""
    api_key = _api_key_model(
        key_generation=2,
        last_rotated=datetime.utcnow(),
        retain_period_minutes=5,
    )

    assert api_key.is_token_generation_valid(token_generation=None)


def test_api_key_token_generation_allows_current_generation():
    """Ensure JWTs issued for the current API key generation are valid."""
    api_key = _api_key_model(
        key_generation=2,
        last_rotated=datetime.utcnow(),
        retain_period_minutes=5,
    )

    assert api_key.is_token_generation_valid(token_generation=2)


def test_api_key_token_generation_allows_retained_previous_generation():
    """Ensure the previous API key generation follows the retain period."""
    api_key = _api_key_model(
        key_generation=2,
        last_rotated=datetime.utcnow(),
        retain_period_minutes=5,
    )

    assert api_key.is_token_generation_valid(token_generation=1)


def test_api_key_token_generation_rejects_expired_previous_generation():
    """Ensure previous-generation JWTs expire with the retain period."""
    api_key = _api_key_model(
        key_generation=2,
        last_rotated=datetime.utcnow() - timedelta(minutes=6),
        retain_period_minutes=5,
    )

    assert not api_key.is_token_generation_valid(token_generation=1)


def test_api_key_token_generation_rejects_older_generation():
    """Ensure only the immediately previous API key generation is retained."""
    api_key = _api_key_model(
        key_generation=3,
        last_rotated=datetime.utcnow(),
        retain_period_minutes=5,
    )

    assert not api_key.is_token_generation_valid(token_generation=1)


def test_password_change_check_allows_legacy_tokens():
    """Ensure JWTs without an issued-at claim remain valid."""
    user = _user_model(password_changed_at=datetime.utcnow())

    assert user.is_token_issued_after_password_change(issued_at=None)


def test_password_change_check_rejects_stale_user_tokens():
    """Ensure user JWTs issued before a password change are rejected."""
    password_changed_at = datetime.utcnow()
    user = _user_model(password_changed_at=password_changed_at)

    assert not user.is_token_issued_after_password_change(
        issued_at=password_changed_at - timedelta(seconds=1)
    )


def test_authenticate_device_rejects_inactive_user_without_activation(
    monkeypatch,
):
    """Ensure deactivated users cannot exchange a verified device code."""
    from zenml.enums import OAuthDeviceStatus
    from zenml.zen_server.exceptions import OAuthError

    client_id = uuid4()
    updated_calls = []
    inactive_user = SimpleNamespace(id=uuid4(), active=False)
    device = SimpleNamespace(
        id=uuid4(),
        client_id=client_id,
        status=OAuthDeviceStatus.VERIFIED,
        expires=datetime.utcnow() + timedelta(minutes=10),
        user=inactive_user,
        failed_auth_attempts=0,
        trusted_device=False,
        verify_device_code=lambda code: code == "valid-code",
    )

    store = SimpleNamespace(
        get_internal_authorized_device=lambda **kwargs: device,
        update_internal_authorized_device=lambda **kwargs: (
            updated_calls.append(kwargs) or device
        ),
    )
    config = SimpleNamespace(
        max_failed_device_auth_attempts=5,
        jwt_token_expire_minutes=60,
        device_expiration_minutes=60,
        trusted_device_expiration_minutes=120,
    )
    monkeypatch.setattr(auth, "zen_store", lambda: store)
    monkeypatch.setattr(auth, "server_config", lambda: config)

    with pytest.raises(OAuthError) as exc_info:
        auth.authenticate_device(client_id=client_id, device_code="valid-code")

    assert exc_info.value.error == "access_denied"
    assert updated_calls == []

    # Invalid device code does not leak account state before verification.
    with pytest.raises(OAuthError) as bad_code_exc:
        auth.authenticate_device(client_id=client_id, device_code="wrong-code")

    assert bad_code_exc.value.error == "access_denied"
    assert "invalid device code" in bad_code_exc.value.error_description
    assert len(updated_calls) == 1


def test_password_change_check_allows_fresh_user_tokens():
    """Ensure user JWTs issued after a password change are valid."""
    password_changed_at = datetime.utcnow()
    user = _user_model(password_changed_at=password_changed_at)

    assert user.is_token_issued_after_password_change(
        issued_at=password_changed_at + timedelta(seconds=1)
    )


def test_password_change_check_skips_service_accounts():
    """Ensure service accounts are governed by API key generation checks."""
    password_changed_at = datetime.utcnow()
    user = _user_model(
        password_changed_at=password_changed_at, is_service_account=True
    )

    assert user.is_token_issued_after_password_change(
        issued_at=password_changed_at - timedelta(seconds=1)
    )
