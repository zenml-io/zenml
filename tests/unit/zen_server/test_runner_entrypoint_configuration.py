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
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pytest

from zenml.zen_server.pipeline_execution import (
    runner_entrypoint_configuration as runner,
)


def _run_entrypoint(
    monkeypatch: pytest.MonkeyPatch,
    snapshot_stack_id: UUID,
    active_stack_id: UUID,
    is_local: bool,
    resume: bool,
) -> tuple[MagicMock, MagicMock]:
    """Run the entrypoint with a mocked client.

    Args:
        monkeypatch: Pytest monkeypatch fixture.
        snapshot_stack_id: ID of the snapshot stack.
        active_stack_id: ID of the active stack.
        is_local: Whether the orchestrator is local.
        resume: Whether to resume the run.

    Returns:
        The submit and resume mocks.
    """
    snapshot = SimpleNamespace(
        id=uuid4(), stack=SimpleNamespace(id=snapshot_stack_id)
    )
    stack = MagicMock(id=active_stack_id)
    stack.orchestrator.config.is_local = is_local
    client = MagicMock(active_stack=stack)
    submit_pipeline = MagicMock()

    monkeypatch.setattr(runner, "Client", lambda: client)
    monkeypatch.setattr(
        runner.RunnerEntrypointConfiguration,
        "_load_snapshot",
        lambda self: snapshot,
    )
    monkeypatch.setattr(runner, "submit_pipeline", submit_pipeline)

    arguments = runner.RunnerEntrypointConfiguration.get_entrypoint_arguments(
        snapshot_id=snapshot.id, run_id=uuid4(), resume=resume
    )
    try:
        runner.RunnerEntrypointConfiguration(arguments=arguments).run()
    except RuntimeError:
        submit_pipeline.assert_not_called()
        stack.orchestrator.resume_run.assert_not_called()
        raise

    return submit_pipeline, stack.orchestrator.resume_run


@pytest.mark.parametrize("resume", [False, True])
def test_runner_rejects_stack_mismatch(
    monkeypatch: pytest.MonkeyPatch, resume: bool
) -> None:
    """The runner rejects an active stack that is not the snapshot stack."""
    with pytest.raises(RuntimeError, match="does not match the stack"):
        _run_entrypoint(
            monkeypatch,
            snapshot_stack_id=uuid4(),
            active_stack_id=uuid4(),
            is_local=False,
            resume=resume,
        )


@pytest.mark.parametrize("resume", [False, True])
def test_runner_rejects_local_orchestrator(
    monkeypatch: pytest.MonkeyPatch, resume: bool
) -> None:
    """The runner rejects local orchestrators."""
    stack_id = uuid4()
    with pytest.raises(RuntimeError, match="local orchestrator"):
        _run_entrypoint(
            monkeypatch,
            snapshot_stack_id=stack_id,
            active_stack_id=stack_id,
            is_local=True,
            resume=resume,
        )


@pytest.mark.parametrize("resume", [False, True])
def test_runner_executes_on_snapshot_stack(
    monkeypatch: pytest.MonkeyPatch, resume: bool
) -> None:
    """The runner submits or resumes on the snapshot stack."""
    stack_id = uuid4()
    submit_mock, resume_mock = _run_entrypoint(
        monkeypatch,
        snapshot_stack_id=stack_id,
        active_stack_id=stack_id,
        is_local=False,
        resume=resume,
    )

    assert submit_mock.called is not resume
    assert resume_mock.called is resume
