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
"""Local filesystem permissions for workspace operations."""

import os

from zenml.constants import (
    ENV_ZENML_SERVER,
    ENV_ZENML_SERVER_ALLOW_LOCAL_FILE_ACCESS,
    handle_bool_env_var,
)


def is_server_process() -> bool:
    """Check the server marker established during startup.

    Returns:
        Whether the current process runs the ZenML server.
    """
    return ENV_ZENML_SERVER in os.environ


def local_artifact_access_allowed() -> bool:
    """Check permission to use a local artifact store in this process.

    Returns:
        Whether local artifact operations are allowed in the current process.
    """
    return not is_server_process() or handle_bool_env_var(
        ENV_ZENML_SERVER_ALLOW_LOCAL_FILE_ACCESS, False
    )
