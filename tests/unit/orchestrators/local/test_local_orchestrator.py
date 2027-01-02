#  Copyright (c) ZenML GmbH 2023. All Rights Reserved.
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

import signal
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest

from zenml.enums import ExecutionMode, ExecutionStatus, StackComponentType
from zenml.exceptions import RunInterruptedException
from zenml.orchestrators import LocalOrchestrator, LocalOrchestratorFlavor


def test_local_orchestrator_flavor_attributes():
    """Tests that the basic attributes of the local orchestrator flavor are set
    correctly."""

    flavor = LocalOrchestratorFlavor()
    assert flavor.type == StackComponentType.ORCHESTRATOR
    assert flavor.name == "local"


def _make_local_orchestrator() -> LocalOrchestrator:
    return LocalOrchestrator(
        name="default",
        id=uuid4(),
        config=LocalOrchestratorFlavor().config_class(),
        flavor="local",
        type=StackComponentType.ORCHESTRATOR,
        user=uuid4(),
        created=datetime.now(),
        updated=datetime.now(),
    )


@pytest.mark.parametrize(
    "execution_mode",
    [ExecutionMode.FAIL_FAST, ExecutionMode.CONTINUE_ON_FAILURE],
)
def test_local_orchestrator_sigterm_marks_run_and_step_terminated(
    execution_mode: ExecutionMode,
):
    """Tests that SIGTERM during submit_pipeline marks unfinished step and run."""
    orchestrator = _make_local_orchestrator()
    run_id = uuid4()
    step_id = uuid4()
    placeholder_run = SimpleNamespace(id=run_id)
    step_1 = SimpleNamespace(spec=SimpleNamespace(upstream_steps=[]))
    step_2 = SimpleNamespace(spec=SimpleNamespace(upstream_steps=[]))
    snapshot = SimpleNamespace(
        pipeline_configuration=SimpleNamespace(execution_mode=execution_mode),
        step_configurations={"step_1": step_1, "step_2": step_2},
    )

    mock_step_run = SimpleNamespace(id=step_id, status=ExecutionStatus.RUNNING)
    mock_pipeline_run = SimpleNamespace(
        id=run_id,
        status=ExecutionStatus.RUNNING,
        steps={"step_1": mock_step_run},
    )
    mock_client = MagicMock()
    mock_client.get_pipeline_run.return_value = mock_pipeline_run

    executed_steps = []

    def _run_step(step):
        executed_steps.append(step)
        signal.raise_signal(signal.SIGTERM)

    previous_handler = signal.getsignal(signal.SIGTERM)

    with (
        patch.object(orchestrator, "run_init_hook"),
        patch.object(
            orchestrator,
            "requires_resources_in_orchestration_environment",
            return_value=False,
        ),
        patch.object(orchestrator, "run_step", side_effect=_run_step),
        patch(
            "zenml.orchestrators.local.local_orchestrator.Client",
            return_value=mock_client,
        ),
        patch(
            "zenml.orchestrators.local.local_orchestrator.publish_utils.publish_step_run_status_update"
        ) as mock_step_update,
        patch(
            "zenml.orchestrators.local.local_orchestrator.publish_utils.publish_failed_pipeline_run"
        ) as mock_run_fail,
    ):
        with pytest.raises(RunInterruptedException):
            orchestrator.submit_pipeline(
                snapshot=snapshot,
                stack=MagicMock(),
                base_environment={},
                step_environments={"step_1": {}, "step_2": {}},
                placeholder_run=placeholder_run,
            )

    assert len(executed_steps) == 1
    assert orchestrator._orchestrator_run_id is None
    assert signal.getsignal(signal.SIGTERM) == previous_handler
    mock_step_update.assert_called_once()
    assert mock_step_update.call_args.kwargs["step_run_id"] == step_id
    assert (
        mock_step_update.call_args.kwargs["status"] == ExecutionStatus.FAILED
    )
    mock_run_fail.assert_called_once_with(run_id)


def test_local_orchestrator_sigterm_marks_stopping_run_as_stopped():
    """Tests that SIGTERM on a STOPPING run/step marks them as STOPPED."""
    orchestrator = _make_local_orchestrator()
    run_id = uuid4()
    step_id = uuid4()
    placeholder_run = SimpleNamespace(id=run_id)
    snapshot = SimpleNamespace(
        pipeline_configuration=SimpleNamespace(
            execution_mode=ExecutionMode.FAIL_FAST
        ),
        step_configurations={
            "step_1": SimpleNamespace(spec=SimpleNamespace(upstream_steps=[]))
        },
    )

    mock_step_run = SimpleNamespace(id=step_id, status=ExecutionStatus.RUNNING)
    mock_pipeline_run = SimpleNamespace(
        id=run_id,
        status=ExecutionStatus.STOPPING,
        steps={"step_1": mock_step_run},
    )
    mock_client = MagicMock()
    mock_client.get_pipeline_run.return_value = mock_pipeline_run

    with (
        patch.object(orchestrator, "run_init_hook"),
        patch.object(
            orchestrator,
            "requires_resources_in_orchestration_environment",
            return_value=False,
        ),
        patch.object(
            orchestrator,
            "run_step",
            side_effect=lambda step: signal.raise_signal(signal.SIGTERM),
        ),
        patch(
            "zenml.orchestrators.local.local_orchestrator.Client",
            return_value=mock_client,
        ),
        patch(
            "zenml.orchestrators.local.local_orchestrator.publish_utils.publish_step_run_status_update"
        ) as mock_step_update,
        patch(
            "zenml.orchestrators.local.local_orchestrator.publish_utils.publish_pipeline_run_status_update"
        ) as mock_run_update,
    ):
        with pytest.raises(RunInterruptedException):
            orchestrator.submit_pipeline(
                snapshot=snapshot,
                stack=MagicMock(),
                base_environment={},
                step_environments={"step_1": {}},
                placeholder_run=placeholder_run,
            )

    assert (
        mock_step_update.call_args.kwargs["status"] == ExecutionStatus.STOPPED
    )
    assert mock_run_update.call_args.kwargs["pipeline_run_id"] == run_id
    assert (
        mock_run_update.call_args.kwargs["status"] == ExecutionStatus.STOPPED
    )


def test_local_orchestrator_dynamic_pipeline_sigterm():
    """Tests that SIGTERM during submit_dynamic_pipeline marks unfinished run."""
    orchestrator = _make_local_orchestrator()
    run_id = uuid4()
    placeholder_run = SimpleNamespace(id=run_id)
    mock_pipeline_run = SimpleNamespace(
        id=run_id,
        status=ExecutionStatus.RUNNING,
        steps={},
    )
    mock_client = MagicMock()
    mock_client.get_pipeline_run.return_value = mock_pipeline_run
    previous_handler = signal.getsignal(signal.SIGTERM)

    mock_runner = MagicMock()
    mock_runner.run_pipeline.side_effect = lambda: signal.raise_signal(
        signal.SIGTERM
    )

    with (
        patch(
            "zenml.execution.pipeline.dynamic.runner.DynamicPipelineRunner",
            return_value=mock_runner,
        ),
        patch(
            "zenml.orchestrators.local.local_orchestrator.Client",
            return_value=mock_client,
        ),
        patch(
            "zenml.orchestrators.local.local_orchestrator.publish_utils.publish_failed_pipeline_run"
        ) as mock_run_fail,
    ):
        with pytest.raises(RunInterruptedException):
            orchestrator.submit_dynamic_pipeline(
                snapshot=MagicMock(),
                stack=MagicMock(),
                environment={},
                placeholder_run=placeholder_run,
            )

    assert orchestrator._orchestrator_run_id is None
    assert signal.getsignal(signal.SIGTERM) == previous_handler
    mock_run_fail.assert_called_once_with(run_id)


def test_local_orchestrator_sigterm_continues_after_step_update_failure():
    """Tests that a failing step update does not skip remaining steps/run."""
    orchestrator = _make_local_orchestrator()
    run_id = uuid4()
    step_1_id = uuid4()
    step_2_id = uuid4()
    placeholder_run = SimpleNamespace(id=run_id)

    mock_step_1 = SimpleNamespace(id=step_1_id, status=ExecutionStatus.RUNNING)
    mock_step_2 = SimpleNamespace(id=step_2_id, status=ExecutionStatus.RUNNING)
    mock_pipeline_run = SimpleNamespace(
        id=run_id,
        status=ExecutionStatus.RUNNING,
        steps={"step_1": mock_step_1, "step_2": mock_step_2},
    )
    mock_client = MagicMock()
    mock_client.get_pipeline_run.return_value = mock_pipeline_run

    def _update_step(step_run_id, **kwargs):
        if step_run_id == step_1_id:
            raise RuntimeError("transient step update failure")

    with (
        patch(
            "zenml.orchestrators.local.local_orchestrator.Client",
            return_value=mock_client,
        ),
        patch(
            "zenml.orchestrators.local.local_orchestrator.publish_utils.publish_step_run_status_update",
            side_effect=_update_step,
        ) as mock_step_update,
        patch(
            "zenml.orchestrators.local.local_orchestrator.publish_utils.publish_failed_pipeline_run"
        ) as mock_run_fail,
    ):
        orchestrator._mark_run_terminated(placeholder_run)

    assert [
        call.kwargs["step_run_id"] for call in mock_step_update.call_args_list
    ] == [step_1_id, step_2_id]
    mock_run_fail.assert_called_once_with(run_id)
