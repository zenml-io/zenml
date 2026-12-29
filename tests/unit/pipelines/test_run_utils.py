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
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pytest_mock import MockerFixture

from zenml.enums import ExecutionStatus, StackComponentType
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


def _make_component(
    component_type: StackComponentType,
    flavor_name: str,
    configuration: dict[str, object] | None = None,
) -> SimpleNamespace:
    """Create a minimal component stub for stack validation tests."""
    return SimpleNamespace(
        type=component_type,
        flavor_name=flavor_name,
        configuration=configuration or {},
    )


def test_validate_stack_is_runnable_from_server_allows_multiple_step_operators(
    mocker: MockerFixture,
) -> None:
    """Stacks with multiple remote step operators pass server validation."""
    stack = SimpleNamespace(
        components={
            StackComponentType.ORCHESTRATOR: [
                _make_component(StackComponentType.ORCHESTRATOR, "kubernetes")
            ],
            StackComponentType.ARTIFACT_STORE: [
                _make_component(StackComponentType.ARTIFACT_STORE, "s3")
            ],
            StackComponentType.STEP_OPERATOR: [
                _make_component(
                    StackComponentType.STEP_OPERATOR, "kubernetes"
                ),
                _make_component(StackComponentType.STEP_OPERATOR, "sagemaker"),
            ],
        }
    )

    flavor_model = SimpleNamespace(is_custom=False)
    zen_store = mocker.Mock()
    zen_store.list_flavors.return_value = [flavor_model]
    flavor = mocker.Mock()
    flavor.config_class.return_value = SimpleNamespace(is_local=False)
    mocker.patch.object(run_utils.Flavor, "from_model", return_value=flavor)

    run_utils.validate_stack_is_runnable_from_server(
        zen_store=zen_store, stack=stack
    )

    queried = [
        (call.args[0].type, call.args[0].name)
        for call in zen_store.list_flavors.call_args_list
    ]
    assert queried == [
        (StackComponentType.ORCHESTRATOR, "kubernetes"),
        (StackComponentType.ARTIFACT_STORE, "s3"),
        (StackComponentType.STEP_OPERATOR, "kubernetes"),
        (StackComponentType.STEP_OPERATOR, "sagemaker"),
    ]


def test_validate_stack_is_runnable_from_server_rejects_custom_secondary_step_operator(
    mocker: MockerFixture,
) -> None:
    """A custom non-default step operator is rejected."""
    stack = SimpleNamespace(
        components={
            StackComponentType.ORCHESTRATOR: [
                _make_component(StackComponentType.ORCHESTRATOR, "kubernetes")
            ],
            StackComponentType.STEP_OPERATOR: [
                _make_component(
                    StackComponentType.STEP_OPERATOR, "kubernetes"
                ),
                _make_component(StackComponentType.STEP_OPERATOR, "custom_op"),
            ],
        }
    )

    flavors_by_name = {
        "kubernetes": SimpleNamespace(is_custom=False),
        "custom_op": SimpleNamespace(is_custom=True),
    }

    zen_store = mocker.Mock()
    zen_store.list_flavors.side_effect = lambda flt: [
        flavors_by_name[flt.name]
    ]
    flavor = mocker.Mock()
    flavor.config_class.return_value = SimpleNamespace(is_local=False)
    mocker.patch.object(run_utils.Flavor, "from_model", return_value=flavor)

    with pytest.raises(ValueError, match="custom flavor"):
        run_utils.validate_stack_is_runnable_from_server(
            zen_store=zen_store, stack=stack
        )


def test_validate_stack_is_runnable_from_server_checks_each_same_flavor_config(
    mocker: MockerFixture,
) -> None:
    """Every component's configuration is validated even when sharing a flavor."""
    stack = SimpleNamespace(
        components={
            StackComponentType.ORCHESTRATOR: [
                _make_component(StackComponentType.ORCHESTRATOR, "kubernetes")
            ],
            StackComponentType.EXPERIMENT_TRACKER: [
                _make_component(
                    StackComponentType.EXPERIMENT_TRACKER,
                    "mlflow",
                    configuration={"tracking_uri": "https://mlflow.example"},
                ),
                _make_component(
                    StackComponentType.EXPERIMENT_TRACKER,
                    "mlflow",
                    configuration={"tracking_uri": "file:///mlruns"},
                ),
            ],
        }
    )

    zen_store = mocker.Mock()
    zen_store.list_flavors.return_value = [SimpleNamespace(is_custom=False)]

    def _config_class(tracking_uri: str | None = None) -> SimpleNamespace:
        return SimpleNamespace(
            is_local=bool(tracking_uri and tracking_uri.startswith("file://"))
        )

    mocker.patch.object(
        run_utils.Flavor,
        "from_model",
        return_value=SimpleNamespace(config_class=_config_class),
    )

    with pytest.raises(ValueError, match="local stack components"):
        run_utils.validate_stack_is_runnable_from_server(
            zen_store=zen_store, stack=stack
        )
