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
"""Server capability snapshot and shared MCP App context envelope for ZenML."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

_PRO_CLOUD_URL = "https://cloud.zenml.io"


def safe_http_url(url: object, *, allow_query: bool = False) -> str | None:
    """Return `url` stripped of trailing slash if it is a safe http(s) URL.

    Refuses non-http(s) schemes, missing hosts, invalid ports, embedded
    credentials, and (by default) query strings or fragments.

    Args:
        url: Candidate URL value.
        allow_query: Whether to allow query or fragment components.

    Returns:
        Normalized http(s) URL or None.
    """
    if not isinstance(url, str):
        return None
    cleaned = url.strip()
    if not cleaned:
        return None
    try:
        parsed = urlsplit(cleaned)
        _ = parsed.port
    except ValueError:
        return None
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        return None
    if not allow_query and (parsed.query or parsed.fragment):
        return None
    return cleaned.rstrip("/")


def _origin(url: str) -> str | None:
    try:
        parsed = urlsplit(url)
        _ = parsed.port
    except ValueError:
        return None
    if (
        parsed.scheme in {"http", "https"}
        and parsed.hostname
        and parsed.username is None
        and parsed.password is None
    ):
        return f"{parsed.scheme}://{parsed.netloc}"
    return None


@dataclass(frozen=True)
class ServerCapabilities:
    """Capabilities of one connected ZenML server.

    Attributes:
        is_pro: Whether the server is a ZenML Pro deployment.
        server_version: Version string reported by the server, if known.
        features: Enabled feature flags reported by the control plane.
        features_known: Whether `features` was explicitly reported (always True
            for OSS servers, which have no Pro feature entitlements).
        dashboard_url: Validated http(s) dashboard base URL, if available.
        brand_url: Validated http(s) brand lockup URL (ZenML Pro only; None on
            OSS so the lockup renders unlinked).
    """

    is_pro: bool = False
    server_version: str | None = None
    features: frozenset[str] = frozenset()
    features_known: bool = True
    dashboard_url: str | None = None
    brand_url: str | None = None

    @classmethod
    def from_server_info(
        cls,
        info: Mapping[str, Any],
        *,
        server_url: str | None = None,
    ) -> ServerCapabilities:
        """Build capabilities from a `/api/v1/info` response dict.

        Standalone `/api/v1/info` does not expose Pro feature entitlements, so
        Pro deployments keep `features_known=False` (`features: null` in the
        context envelope) while OSS deployments report `features_known=True`
        (`features: []`).

        Args:
            info: Parsed `/api/v1/info` JSON body.
            server_url: Fallback server URL if `info` omits `server_url`.

        Returns:
            Normalized server capabilities.
        """
        is_pro = info.get("deployment_type") == "cloud"
        raw_version = info.get("version")
        version = (
            raw_version.strip()
            if isinstance(raw_version, str) and raw_version.strip()
            else None
        )
        dashboard = safe_http_url(
            info.get("dashboard_url") or info.get("server_url") or server_url
        )
        brand: str | None = None
        if is_pro:
            brand = (
                safe_http_url(info.get("pro_dashboard_url"))
                or (_origin(dashboard) if dashboard else None)
                or _PRO_CLOUD_URL
            )
        return cls(
            is_pro=is_pro,
            server_version=version,
            features=frozenset(),
            features_known=not is_pro,
            dashboard_url=dashboard,
            brand_url=brand,
        )

    def context_envelope(
        self,
        *,
        access_level: str,
        hosted: bool = False,
        multi_workspace: bool = False,
    ) -> dict[str, Any]:
        """Build the standardized `context` envelope for MCP App views.

        Args:
            access_level: Connection access level (`read`, `write`, or `full`).
            hosted: Whether running behind the hosted ZenML Labs MCP server.
            multi_workspace: Whether the caller can reach multiple workspaces.

        Returns:
            Compact JSON-serializable `context` dict.
        """
        return {
            "is_pro": self.is_pro,
            "server_version": self.server_version,
            "features": sorted(self.features) if self.features_known else None,
            "access_level": access_level,
            "can_write": access_level != "read",
            "hosted": hosted,
            "multi_workspace": multi_workspace,
            "dashboard_url": safe_http_url(self.dashboard_url),
            "brand_url": safe_http_url(self.brand_url),
        }


def unknown_context_envelope(
    *,
    access_level: str,
    hosted: bool = False,
    multi_workspace: bool = False,
) -> dict[str, Any]:
    """Build a `context` envelope when server capabilities were not supplied.

    Leaves server-specific fields as `None` rather than reporting an OSS
    server with no features.

    Args:
        access_level: Connection access level (`read`, `write`, or `full`).
        hosted: Whether running behind the hosted ZenML Labs MCP server.
        multi_workspace: Whether the caller can reach multiple workspaces.

    Returns:
        Compact JSON-serializable `context` dict with unknown server fields.
    """
    return {
        "is_pro": None,
        "server_version": None,
        "features": None,
        "access_level": access_level,
        "can_write": access_level != "read",
        "hosted": hosted,
        "multi_workspace": multi_workspace,
        "dashboard_url": None,
        "brand_url": None,
    }
