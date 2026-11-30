"""Tests for the `zenml pipeline runs retry` command."""

from importlib import import_module
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from click.testing import CliRunner

from zenml.enums import ExecutionStatus

pipeline_module = import_module("zenml.cli.pipeline")


@pytest.mark.parametrize("server_retries", [True, False])
def test_retry_uses_the_server_and_falls_back_to_the_client(
    monkeypatch, server_retries: bool
) -> None:
    """The server retries the run; a store that cannot leaves it to the client."""
    snapshot = SimpleNamespace(
        runnable=True, stack=SimpleNamespace(id=uuid4())
    )
    run = SimpleNamespace(
        id=uuid4(),
        name="run",
        status=ExecutionStatus.FAILED,
        snapshot=snapshot,
    )
    client = MagicMock()
    client.get_pipeline_run.return_value = run
    if not server_retries:
        client.zen_store.retry_run.side_effect = NotImplementedError
    temporary_active_stack = MagicMock()
    stack = temporary_active_stack.return_value.__enter__.return_value
    monkeypatch.setattr(pipeline_module, "Client", lambda: client)
    monkeypatch.setattr(
        pipeline_module.cli_utils,
        "temporary_active_stack",
        temporary_active_stack,
    )

    result = CliRunner().invoke(
        pipeline_module.runs.commands["retry"], [str(run.id)]
    )

    assert result.exit_code == 0, result.output
    client.zen_store.retry_run.assert_called_once_with(run_id=run.id)
    assert stack.orchestrator.resume_run.called is not server_retries
