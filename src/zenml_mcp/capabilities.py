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
"""Capability-true gating and shared MCP App context envelope for ZenML."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

_PRO_CLOUD_URL = "https://cloud.zenml.io"
_PEP440_RE = re.compile(
    r"^v?(?:(?P<epoch>\d+)!)?"
    r"(?P<release>\d+(?:\.\d+)*)"
    r"(?:[._-]?(?P<pre_l>alpha|beta|preview|pre|rc|a|b|c)[._-]?(?P<pre_n>\d*))?"
    r"(?:(?:-(?P<post_n1>\d+))|(?:[._-]?(?:post|rev|r)[._-]?(?P<post_n2>\d*)))?"
    r"(?:[._-]?dev[._-]?(?P<dev_n>\d*))?"
    r"(?:\+[a-z0-9]+(?:[._-][a-z0-9]+)*)?$",
    re.IGNORECASE,
)
_PRE_RANK = {
    "a": 0,
    "alpha": 0,
    "b": 1,
    "beta": 1,
    "c": 2,
    "rc": 2,
    "pre": 2,
    "preview": 2,
}
_VersionKey = tuple[
    int, tuple[int, ...], tuple[int, int], tuple[int, int], tuple[int, int]
]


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


def _parse_version(version: str | None) -> _VersionKey | None:
    """Parse a PEP 440 version string into a comparable sort key.

    Uses only the Python standard library so `zenml_mcp` preserves its
    dependency boundary without importing ZenML core or `packaging`.

    Args:
        version: Version string, or None.

    Returns:
        Comparable PEP 440 sort key, or None when absent or unparsable.
    """
    if not version:
        return None
    cleaned = version.strip()
    if not cleaned:
        return None
    match = _PEP440_RE.fullmatch(cleaned)
    if match is None:
        return None
    epoch = int(match.group("epoch") or 0)
    release = [int(part) for part in match.group("release").split(".")]
    while len(release) > 1 and release[-1] == 0:
        release.pop()
    pre_l = match.group("pre_l")
    post_raw = match.group("post_n1")
    if post_raw is None:
        post_raw = match.group("post_n2")
    dev_raw = match.group("dev_n")
    has_post = post_raw is not None
    has_dev = dev_raw is not None

    if pre_l is None and not has_post and has_dev:
        pre_key = (-1, 0)
    elif pre_l is None:
        pre_key = (3, 0)
    else:
        pre_key = (_PRE_RANK[pre_l.lower()], int(match.group("pre_n") or 0))
    post_key = (1, int(post_raw or 0)) if has_post else (-1, 0)
    dev_key = (0, int(dev_raw or 0)) if has_dev else (1, 0)
    return (epoch, tuple(release), pre_key, post_key, dev_key)


def parse_features(raw: object) -> tuple[frozenset[str], bool]:
    """Parse enabled feature flags from an info or workspace status payload.

    Args:
        raw: Feature list, comma-separated string, or None.

    Returns:
        `(features, known)` where `known` is True when features were supplied.
    """
    if isinstance(raw, (list, tuple, set, frozenset)):
        return (
            frozenset(
                item.strip()
                for item in raw
                if isinstance(item, str) and item.strip()
            ),
            True,
        )
    if isinstance(raw, str):
        items = [part.strip() for part in raw.split(",") if part.strip()]
        return frozenset(items), True
    return frozenset(), False


@dataclass(frozen=True)
class CapabilityRequirement:
    """Server capability required by a tool, resource, prompt, or MCP App.

    Attributes:
        pro_only: Requires a ZenML Pro deployment.
        required_features: Feature flags that must be enabled on the server.
        min_version: Minimum ZenML server version required.
    """

    pro_only: bool = False
    required_features: frozenset[str] = frozenset()
    min_version: str | None = None

    def __post_init__(self) -> None:
        """Validate `min_version` eagerly so misconfigured gates fail loudly.

        Raises:
            ValueError: If `min_version` is not a valid PEP 440 version string.
        """
        if (
            self.min_version is not None
            and _parse_version(self.min_version) is None
        ):
            raise ValueError(
                f"Invalid min_version in CapabilityRequirement: {self.min_version!r}"
            )


@dataclass(frozen=True)
class ServerCapabilities:
    """Capabilities of one connected ZenML server.

    Attributes:
        is_pro: Whether the server is a ZenML Pro deployment.
        server_version: Version string reported by the server, if known.
        features: Enabled feature flags reported by the server or control plane.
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

        Args:
            info: Parsed `/api/v1/info` JSON body.
            server_url: Fallback server URL if `info` omits `server_url`.

        Returns:
            Normalized server capabilities.
        """
        meta = info.get("metadata")
        meta_dict = meta if isinstance(meta, Mapping) else {}
        is_pro = info.get("deployment_type") == "cloud"
        raw_version = info.get("version")
        version = (
            raw_version.strip()
            if isinstance(raw_version, str) and raw_version.strip()
            else None
        )
        raw_features = info.get("enabled_features")
        if raw_features is None:
            raw_features = meta_dict.get("enabled_features")
        features, known = parse_features(raw_features)
        if not is_pro:
            features, known = frozenset(), True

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
            features=features,
            features_known=known,
            dashboard_url=dashboard,
            brand_url=brand,
        )

    def supports(self, requirement: CapabilityRequirement | None) -> bool:
        """Return whether this server satisfies `requirement`.

        Args:
            requirement: Required capabilities, or None if always supported.

        Returns:
            True when the server supports the requirement.
        """
        if requirement is None:
            return True
        if requirement.pro_only and not self.is_pro:
            return False
        if requirement.required_features:
            if not self.is_pro:
                return False
            if (
                self.features_known
                and not requirement.required_features.issubset(self.features)
            ):
                return False
        if requirement.min_version is not None:
            needed = _parse_version(requirement.min_version)
            actual = _parse_version(self.server_version)
            if needed is not None and actual is not None and actual < needed:
                return False
        return True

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


def is_supported(
    requirement: CapabilityRequirement | None,
    capabilities: ServerCapabilities | None,
) -> bool:
    """Single shared capability predicate for tools, resources, and apps.

    When `capabilities` is None (unknown), everything without an unsatisfied
    known restriction is allowed so callers that do not pass startup info keep
    the full surface.

    Args:
        requirement: Capability required by the tool, resource, or app.
        capabilities: Connected server capabilities, or None when unknown.

    Returns:
        True if the item should be exposed.
    """
    if requirement is None or capabilities is None:
        return True
    return capabilities.supports(requirement)


def is_supported_for_any(
    requirement: CapabilityRequirement | None,
    capabilities_list: Iterable[ServerCapabilities],
) -> bool:
    """Return True if `requirement` is supported by at least one server.

    Args:
        requirement: Capability required by the tool, resource, or app.
        capabilities_list: Capabilities of every reachable server.

    Returns:
        True if `requirement` is None or any server satisfies it.
    """
    if requirement is None:
        return True
    return any(cap.supports(requirement) for cap in capabilities_list)
