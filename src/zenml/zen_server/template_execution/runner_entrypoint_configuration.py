#  Copyright (c) ZenML GmbH 2024. All Rights Reserved.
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
"""Runner entrypoint configuration."""

from zenml.client import Client
from zenml.entrypoints.base_entrypoint_configuration import (
    BaseEntrypointConfiguration,
)
from zenml.pipelines.run_utils import deploy_pipeline, get_placeholder_run


class RunnerEntrypointConfiguration(BaseEntrypointConfiguration):
    """Runner entrypoint configuration."""

    def run(self) -> None:
        """Run the entrypoint configuration.

        This method runs the pipeline defined by the deployment given as input
        to the entrypoint configuration.

        Raises:
            RuntimeError: If the active stack is not the stack of the
                deployment or if the orchestrator is local.
        """
        deployment = self.load_deployment()

        stack = Client().active_stack
        if not deployment.stack or stack.id != deployment.stack.id:
            raise RuntimeError(
                f"The active stack `{stack.id}` does not match the stack of "
                f"deployment `{deployment.id}`"
            )

        if stack.orchestrator.config.is_local:
            raise RuntimeError(
                "Unable to run pipeline from the server with local "
                f"orchestrator `{stack.orchestrator.name}`"
            )

        placeholder_run = get_placeholder_run(deployment_id=deployment.id)
        deploy_pipeline(
            deployment=deployment,
            stack=stack,
            placeholder_run=placeholder_run,
        )
