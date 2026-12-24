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
"""Initialization of the boxd integration.

The boxd integration provides a sandbox flavor that runs sandbox sessions in
boxd machines: full Linux VMs that can be snapshotted, restored and forked.
"""

from typing import List, Type

from zenml.integrations.constants import BOXD
from zenml.integrations.integration import Integration
from zenml.stack import Flavor

BOXD_SANDBOX_FLAVOR = "boxd"


class BoxdIntegration(Integration):
    """Definition of the boxd integration for ZenML."""

    NAME = BOXD
    REQUIREMENTS = ["boxd>=0.3.9,<0.4"]

    @classmethod
    def flavors(cls) -> List[Type[Flavor]]:
        """Declare the stack component flavors for the boxd integration.

        Returns:
            List of stack component flavors for this integration.
        """
        from zenml.integrations.boxd.flavors import BoxdSandboxFlavor

        return [BoxdSandboxFlavor]
