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
"""Tests for the monitoring loop of the dynamic pipeline runner."""

import threading
from types import SimpleNamespace
from typing import List, Tuple
from unittest.mock import Mock
from uuid import uuid4

import pytest
from requests.exceptions import RetryError

from zenml.constants import ENV_ZENML_DYNAMIC_PIPELINE_MONITORING_DELAY
from zenml.enums import ExecutionStatus
from zenml.execution.pipeline.dynamic.runner import DynamicPipelineRunner

RUNNER_MODULE = "zenml.execution.pipeline.dynamic.runner"
STEP_RUN_ID = uuid4()


def _step_run(status: ExecutionStatus) -> SimpleNamespace:
    return SimpleNamespace(
        id=STEP_RUN_ID,
        name="my_step",
        status=status,
        duration=None,
        version=1,
        spec=None,
        config=SimpleNamespace(
            step_operator=None,
            command=None,
            retry=SimpleNamespace(max_retries=1),
        ),
    )


def _runner_monitoring_one_step(
    monkeypatch: pytest.MonkeyPatch,
    infra_status: ExecutionStatus,
    client: Mock,
) -> Tuple[DynamicPipelineRunner, List[List[str]]]:
    """Build a runner whose monitoring loop makes two passes over one step.

    Returns:
        The runner and the invocation IDs it monitors after each pass.
    """
    monkeypatch.setenv(ENV_ZENML_DYNAMIC_PIPELINE_MONITORING_DELAY, "0")
    monkeypatch.setattr(f"{RUNNER_MODULE}.Client", lambda: client)

    runner = object.__new__(DynamicPipelineRunner)
    runner._shutdown_requested = False
    runner._steps_to_monitor = {"my_step": _step_run(ExecutionStatus.RUNNING)}
    runner._orchestrator = Mock()
    runner._orchestrator.get_isolated_step_status.return_value = infra_status
    runner._on_step_finished = Mock()

    monitored_after_pass: List[List[str]] = []

    def _end_pass(timeout: float) -> None:
        monitored_after_pass.append(list(runner._steps_to_monitor))
        runner._shutdown_requested = len(monitored_after_pass) == 2

    runner._monitoring_event = SimpleNamespace(
        wait=_end_pass, clear=lambda: None
    )
    return runner, monitored_after_pass


def test_retrying_step_is_relaunched_once_after_fetching_its_step_run_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A `RETRYING` step is relaunched on the pass after a failed fetch."""
    client = Mock()
    client.get_run_step.side_effect = [
        RetryError("429 Too Many Requests"),
        _step_run(ExecutionStatus.RETRYING),
    ]
    step_class = Mock()
    monkeypatch.setattr("zenml.config.step_configurations.Step", step_class)
    runner, monitored_after_pass = _runner_monitoring_one_step(
        monkeypatch, infra_status=ExecutionStatus.FAILED, client=client
    )
    runner._lifecycle_lock = threading.RLock()
    runner._failure_detected = False
    runner._queue_concurrent_isolated_step = Mock()
    runner._future_registry = Mock()

    runner._monitoring_loop()

    assert monitored_after_pass == [["my_step"], []]
    runner._queue_concurrent_isolated_step.assert_called_once_with(
        step=step_class.return_value
    )
    runner._future_registry.rebind_step_execution_future.assert_called_once_with(
        invocation_id="my_step",
        future=runner._queue_concurrent_isolated_step.return_value,
    )


def test_step_is_monitored_again_when_publishing_its_status_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A step whose status update fails is resolved on the next pass."""
    failed_step_run = _step_run(ExecutionStatus.FAILED)
    client = Mock()
    client.get_run_step.return_value = _step_run(ExecutionStatus.RUNNING)
    monkeypatch.setattr(
        f"{RUNNER_MODULE}.publish_failed_step_run",
        Mock(
            side_effect=[
                RetryError("429 Too Many Requests"),
                failed_step_run,
            ]
        ),
    )
    runner, monitored_after_pass = _runner_monitoring_one_step(
        monkeypatch, infra_status=ExecutionStatus.FAILED, client=client
    )

    runner._monitoring_loop()

    assert monitored_after_pass == [["my_step"], []]
    runner._on_step_finished.assert_called_once_with(step_run=failed_step_run)
