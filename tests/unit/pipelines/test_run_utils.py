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
from uuid import uuid4

from pytest_mock import MockerFixture

from zenml.enums import ExecutionStatus
from zenml.pipelines import run_utils


def test_default_run_name() -> None:
    """Tests the default run name value."""
    assert (
        run_utils.get_default_run_name(pipeline_name="my_pipeline")
        == "my_pipeline-{date}-{time}"
    )


def test_wait_fetches_full_run_only_when_finished(
    mocker: MockerFixture,
) -> None:
    """Intermediate polls only need the status, even if the run ends in failure."""
    run_id = uuid4()
    client = mocker.patch.object(run_utils, "Client").return_value
    sleep = mocker.patch("zenml.pipelines.run_utils.time").sleep
    client.zen_store.get_run_status.side_effect = [
        ExecutionStatus.QUEUED,
        ExecutionStatus.RUNNING,
        ExecutionStatus.FAILED,
    ]
    failed = mocker.Mock(status=ExecutionStatus.FAILED)
    client.get_pipeline_run.return_value = failed

    assert run_utils.wait_for_pipeline_run_to_finish(run_id) is failed
    assert (
        client.zen_store.get_run_status.call_args_list
        == [mocker.call(run_id)] * 3
    )
    client.get_pipeline_run.assert_called_once_with(run_id)
    assert sleep.call_args_list == [mocker.call(1), mocker.call(2)]


def test_wait_continues_if_run_resumes_during_fetch(
    mocker: MockerFixture,
) -> None:
    """A failed run can resume between the status check and the full read."""
    run_id = uuid4()
    client = mocker.patch.object(run_utils, "Client").return_value
    sleep = mocker.patch("zenml.pipelines.run_utils.time").sleep
    client.zen_store.get_run_status.side_effect = [
        ExecutionStatus.FAILED,
        ExecutionStatus.COMPLETED,
    ]
    completed = mocker.Mock(status=ExecutionStatus.COMPLETED)
    client.get_pipeline_run.side_effect = [
        mocker.Mock(status=ExecutionStatus.RESUMING),
        completed,
    ]

    assert run_utils.wait_for_pipeline_run_to_finish(run_id) is completed
    sleep.assert_called_once_with(1)
