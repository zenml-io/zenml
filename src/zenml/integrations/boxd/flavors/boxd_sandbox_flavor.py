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
"""boxd sandbox flavor."""

from typing import TYPE_CHECKING, Dict, Optional, Type

from pydantic import Field

from zenml.integrations.boxd import BOXD_SANDBOX_FLAVOR
from zenml.sandboxes import (
    BaseSandboxConfig,
    BaseSandboxFlavor,
    BaseSandboxSettings,
)
from zenml.utils.secret_utils import SecretField

if TYPE_CHECKING:
    from zenml.integrations.boxd.sandboxes import BoxdSandbox


class BoxdSandboxSettings(BaseSandboxSettings):
    """Per-step settings for the boxd sandbox."""

    from_snapshot: Optional[str] = Field(
        default=None,
        description="Name of a boxd snapshot to boot new sessions from, for "
        "example a machine with your toolchain already installed. If not "
        "set, sessions boot the default boxd image (Ubuntu 24.04 with "
        "Python, Node.js and Docker). Examples: 'agent-base'",
    )
    vcpu: Optional[int] = Field(
        default=None,
        description="Number of vCPUs for a new sandbox machine. boxd sizes "
        "are 1, 2, 4 or 8 vCPUs with 4 GiB of memory per vCPU. If not set, "
        "the organization's default size applies. Ignored when booting from "
        "a snapshot, which keeps the size it was taken with. Examples: 2, 4",
    )
    memory: Optional[str] = Field(
        default=None,
        description="Memory for a new sandbox machine, matching the vCPU "
        "count. If not set, the organization's default size applies. "
        "Ignored when booting from a snapshot. Examples: '8G', '16G'",
    )
    region: Optional[str] = Field(
        default=None,
        description="boxd region to create sandbox machines in. If not set, "
        "the API key's default region applies. Examples: 'fra', 'nyc'",
    )
    delete_after: int = Field(
        default=86400,
        ge=0,
        description="Lifetime of a sandbox machine in seconds: boxd deletes "
        "the machine this long after it is created, whatever it is doing. "
        "A safety net for sessions that are never destroyed, since closing "
        "a session does NOT delete its machine; only destroy() or this "
        "timer does. 0 keeps the machine until destroy(). Examples: 3600 "
        "(1 hour), 86400 (1 day, default), 0 (no timer)",
    )
    labels: Dict[str, str] = Field(
        default_factory=dict,
        description="Extra labels to set on sandbox machines, on top of the "
        "component, run and step run labels ZenML sets. Keys are 1-63 "
        "characters of a-z, 0-9, '.', '_', '/' and '-'. "
        "Examples: {'team': 'research'}",
    )


class BoxdSandboxConfig(BaseSandboxConfig, BoxdSandboxSettings):
    """Configuration for the boxd sandbox component."""

    api_key: Optional[str] = SecretField(
        default=None,
        description="boxd API key that creates and reaches sandbox machines. "
        "Create one in the boxd console or with `boxd auth keys create`. "
        "If not set, the boxd SDK reads the BOXD_API_KEY environment "
        "variable. Examples: '{{boxd.api_key}}' (a ZenML secret reference)",
    )
    org: Optional[str] = Field(
        default=None,
        description="boxd organization that sandbox machines are created "
        "in. If not set, the API key's organization is used. "
        "Examples: 'my-team'",
    )
    name_prefix: str = Field(
        default="zenml-sandbox",
        description="Name prefix for the sandbox machines and snapshots "
        "this component creates. A random suffix keeps names unique. "
        "Examples: 'zenml-sandbox' (default), 'agent-evals'",
    )

    @property
    def is_remote(self) -> bool:
        """Checks if this stack component is running remotely.

        boxd sandboxes always run in boxd's cloud, so they require a remote
        ZenML server rather than a local database.

        Returns:
            Always True, since boxd sandboxes run remotely.
        """
        return True


class BoxdSandboxFlavor(BaseSandboxFlavor):
    """boxd sandbox flavor."""

    @property
    def name(self) -> str:
        """Flavor name.

        Returns:
            ``"boxd"``.
        """
        return BOXD_SANDBOX_FLAVOR

    @property
    def docs_url(self) -> Optional[str]:
        """URL to user-facing docs for this flavor.

        Returns:
            The flavor docs URL.
        """
        return self.generate_default_docs_url()

    @property
    def sdk_docs_url(self) -> Optional[str]:
        """URL to SDK docs for this flavor.

        Returns:
            The flavor SDK docs URL.
        """
        return self.generate_default_sdk_docs_url()

    @property
    def logo_url(self) -> str:
        """Dashboard logo URL.

        Returns:
            The flavor logo URL.
        """
        return "https://public-flavor-logos.s3.eu-central-1.amazonaws.com/sandbox/boxd.png"

    @property
    def config_class(self) -> Type[BoxdSandboxConfig]:
        """Config class.

        Returns:
            ``BoxdSandboxConfig``.
        """
        return BoxdSandboxConfig

    @property
    def implementation_class(self) -> Type["BoxdSandbox"]:
        """Implementation class.

        Returns:
            ``BoxdSandbox``.
        """
        from zenml.integrations.boxd.sandboxes import BoxdSandbox

        return BoxdSandbox
