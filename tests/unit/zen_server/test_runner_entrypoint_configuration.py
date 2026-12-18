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
"""Runner entrypoint configuration tests."""

from types import SimpleNamespace
from typing import Tuple
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pytest

from zenml.zen_server.template_execution import (
    runner_entrypoint_configuration as runner,
)


def _run_entrypoint(
    monkeypatch: pytest.MonkeyPatch,
    deployment_stack_id: UUID,
    active_stack_id: UUID,
    is_local: bool,
) -> Tuple[MagicMock, MagicMock]:
    """Run the entrypoint with a mocked client.

    Args:
        monkeypatch: Pytest monkeypatch fixture.
        deployment_stack_id: ID of the deployment stack.
        active_stack_id: ID of the active stack.
        is_local: Whether the orchestrator is local.

    Returns:
        The deploy and placeholder-run mocks.
    """
    deployment = SimpleNamespace(
        id=uuid4(), stack=SimpleNamespace(id=deployment_stack_id)
    )
    stack = MagicMock(id=active_stack_id)
    stack.orchestrator.config.is_local = is_local
    client = MagicMock(active_stack=stack)
    deploy_pipeline = MagicMock()
    get_placeholder_run = MagicMock()

    monkeypatch.setattr(runner, "Client", lambda: client)
    monkeypatch.setattr(
        runner.RunnerEntrypointConfiguration,
        "load_deployment",
        lambda self: deployment,
    )
    monkeypatch.setattr(runner, "deploy_pipeline", deploy_pipeline)
    monkeypatch.setattr(runner, "get_placeholder_run", get_placeholder_run)

    arguments = runner.RunnerEntrypointConfiguration.get_entrypoint_arguments(
        deployment_id=deployment.id
    )
    try:
        runner.RunnerEntrypointConfiguration(arguments=arguments).run()
    except RuntimeError:
        deploy_pipeline.assert_not_called()
        get_placeholder_run.assert_not_called()
        raise

    return deploy_pipeline, get_placeholder_run


def test_runner_rejects_stack_mismatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The runner rejects an active stack that is not the deployment stack."""
    with pytest.raises(RuntimeError, match="does not match the stack"):
        _run_entrypoint(
            monkeypatch,
            deployment_stack_id=uuid4(),
            active_stack_id=uuid4(),
            is_local=False,
        )


def test_runner_rejects_local_orchestrator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The runner rejects local orchestrators."""
    stack_id = uuid4()
    with pytest.raises(RuntimeError, match="local orchestrator"):
        _run_entrypoint(
            monkeypatch,
            deployment_stack_id=stack_id,
            active_stack_id=stack_id,
            is_local=True,
        )


def test_runner_executes_on_deployment_stack(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The runner deploys on the deployment stack."""
    stack_id = uuid4()
    deploy_mock, _ = _run_entrypoint(
        monkeypatch,
        deployment_stack_id=stack_id,
        active_stack_id=stack_id,
        is_local=False,
    )

    assert deploy_mock.called
