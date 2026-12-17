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
"""Validate Google credential configuration before handing it to an SDK."""

import json
import os
from typing import Annotated, Any, Literal, Union
from urllib.parse import parse_qs, urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    TypeAdapter,
    ValidationError,
    field_validator,
)

from zenml.constants import ENV_ZENML_SERVER

_STS_ORIGIN = r"https://sts(?:[.][a-z]+-[a-z]+[0-9]+[.]rep)?(?:[.]mtls)?[.]googleapis[.]com"
_IMPERSONATION_URL = (
    r"https://iamcredentials[.]googleapis[.]com/v1/projects/-/serviceAccounts/"
    r"(?:[a-zA-Z0-9._+-]+@[a-zA-Z0-9.-]+[.]gserviceaccount[.]com|[0-9]+)"
    r":generateAccessToken"
)


class _CredentialPolicy(BaseModel):
    """Strict policy fields that never normalize SDK inputs."""

    model_config = ConfigDict(strict=True, extra="forbid")

    @field_validator(
        "token_uri",
        "token_info_url",
        "service_account_impersonation_url",
        "regional_cred_verification_url",
        "region_url",
        "url",
        "imdsv2_session_token_url",
        "headers",
        "metadata",
        "audience",
        mode="before",
        check_fields=False,
    )
    @classmethod
    def reject_explicit_null(cls, value: Any) -> Any:
        """Allow optional policy fields to be omitted, but not explicitly null.

        Args:
            value: An explicitly supplied field value.

        Returns:
            The non-null value for field validation.

        Raises:
            ValueError: If the value is explicitly null.
        """
        if value is None:
            raise ValueError("Credential policy fields must not be null.")
        return value


class _AWSCredentialSource(_CredentialPolicy):
    """AWS metadata endpoints supported by provider-generated configurations."""

    environment_id: Literal["aws1"]
    regional_cred_verification_url: (
        Literal[
            "https://sts.{region}.amazonaws.com?Action=GetCallerIdentity&Version=2011-06-15"
        ]
        | None
    ) = None
    region_url: (
        Literal[
            "http://169.254.169.254/latest/meta-data/placement/availability-zone",
            "http://[fd00:ec2::254]/latest/meta-data/placement/availability-zone",
        ]
        | None
    ) = None
    url: (
        Literal[
            "http://169.254.169.254/latest/meta-data/iam/security-credentials",
            "http://[fd00:ec2::254]/latest/meta-data/iam/security-credentials",
        ]
        | None
    ) = None
    imdsv2_session_token_url: (
        Literal[
            "http://169.254.169.254/latest/api/token",
            "http://[fd00:ec2::254]/latest/api/token",
        ]
        | None
    ) = None


class _AzureHeaders(_CredentialPolicy):
    """Allowed Azure metadata request header."""

    metadata: Literal["true", "True"] | None = Field(
        default=None, alias="Metadata"
    )


class _AzureTokenFormat(_CredentialPolicy):
    """Azure metadata response field containing the subject token."""

    type: Literal["json"]
    subject_token_field_name: Literal["access_token"]


class _AzureQuery(_CredentialPolicy):
    """Allow each supported Azure query parameter at most once."""

    api_version: (
        list[
            Annotated[
                str,
                StringConstraints(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}\z"),
            ]
        ]
        | None
    ) = Field(default=None, alias="api-version", min_length=1, max_length=1)
    resource: list[Annotated[str, StringConstraints(min_length=1)]] | None = (
        Field(default=None, min_length=1, max_length=1)
    )


class _AzureCredentialSource(_CredentialPolicy):
    """Azure managed identity metadata source."""

    url: str = Field(
        pattern=r"^http://169[.]254[.]169[.]254/metadata/identity/oauth2/token(?:[?][^#\\\s]+)?\z"
    )
    headers: _AzureHeaders | None = None
    format: _AzureTokenFormat

    @field_validator("url")
    @classmethod
    def validate_query(cls, value: str) -> str:
        """Validate the URL query without normalizing the credential source.

        Args:
            value: Azure metadata URL with a validated origin and path.

        Returns:
            The original URL.

        Raises:
            ValidationError: If the query has unsupported or repeated parameters.
        """  # noqa: DOC502
        _AzureQuery.model_validate(
            parse_qs(urlsplit(value).query, keep_blank_values=True)
        )
        return value


class _ExternalAccountCredentials(_CredentialPolicy):
    """Google federation destinations and SDK-owned non-endpoint options."""

    type: Literal["external_account"]
    universe_domain: Literal["googleapis.com"] = "googleapis.com"
    audience: str | None = Field(default=None, min_length=1)
    token_url: str = Field(pattern=r"^" + _STS_ORIGIN + r"/v1/token\z")
    token_info_url: (
        Annotated[
            str,
            StringConstraints(
                pattern=r"^" + _STS_ORIGIN + r"/v1/introspect\z"
            ),
        ]
        | None
    ) = None
    service_account_impersonation_url: (
        Annotated[
            str, StringConstraints(pattern=r"^" + _IMPERSONATION_URL + r"\z")
        ]
        | None
    ) = None

    # Leave unrelated SDK options unchanged, including their validation.
    service_account_impersonation: Any = None
    quota_project_id: Any = None
    client_id: Any = None
    client_secret: Any = None
    workforce_pool_user_project: Any = None


class _AWSExternalAccountCredentials(_ExternalAccountCredentials):
    """AWS subject tokens must come from an AWS metadata source."""

    subject_token_type: Literal["urn:ietf:params:aws:token-type:aws4_request"]
    credential_source: _AWSCredentialSource


class _AzureExternalAccountCredentials(_ExternalAccountCredentials):
    """Azure JWT subject tokens must come from an Azure metadata source."""

    subject_token_type: Literal["urn:ietf:params:oauth:token-type:jwt"]
    credential_source: _AzureCredentialSource


class _OAuthCredentials(_CredentialPolicy):
    """Restrict OAuth destinations while leaving other fields to the SDK."""

    model_config = ConfigDict(strict=True, extra="ignore")

    type: Literal["service_account", "authorized_user"]
    universe_domain: Literal["googleapis.com"] = "googleapis.com"
    token_uri: (
        Literal[
            "https://oauth2.googleapis.com/token",
            "https://accounts.google.com/o/oauth2/token",
            "https://www.googleapis.com/oauth2/v4/token",
        ]
        | None
    ) = None


def validate_google_credentials(
    value: str, expected_type: str
) -> dict[str, Any]:
    """Parse credentials and enforce server restrictions before SDK loading.

    Args:
        value: Credential JSON after optional base64 decoding.
        expected_type: Credential type required by the authentication method.

    Returns:
        The original credential dictionary, without model defaults or coercion.

    Raises:
        ValueError: If the credential format or destination is unsupported.
    """
    try:
        info = json.loads(value)
    except (ValueError, RecursionError):
        raise ValueError("Invalid Google credential JSON.") from None
    if not isinstance(info, dict) or info.get("type") != expected_type:
        raise ValueError(
            f"Expected Google credentials of type {expected_type}."
        )
    if ENV_ZENML_SERVER not in os.environ:
        return info
    try:
        if expected_type == "external_account":
            TypeAdapter(
                Annotated[
                    Union[
                        _AWSExternalAccountCredentials,
                        _AzureExternalAccountCredentials,
                    ],
                    Field(discriminator="subject_token_type"),
                ]
            ).validate_python(info)
        else:
            _OAuthCredentials.model_validate(info)
    except ValidationError:
        # Pydantic errors can contain credential values. Expose only the policy
        # failure, never its input or nested validation details.
        if expected_type == "external_account":
            raise ValueError(
                "Unsupported Google credential source or endpoint. Use a "
                "provider-generated AWS or Azure federation configuration "
                "on the ZenML server."
            ) from None
        raise ValueError(
            "Unsupported Google OAuth token URI or universe domain."
        ) from None
    return info
